"""社員ごとの勤怠状況AI分析の受入条件（要件定義書 23章 T24）。

利用できる人は、利用者の指示により F15 から変更している。一般社員は本人の集計だけ、
業務管理者は全社員の集計を表示できる。Gemini の実行は、検証環境で許可した業務管理者だけ。
"""

import json
from datetime import date, datetime, timedelta
from io import StringIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from attendance.models import BreakInterval, WorkSession
from management.models import EmploymentInfo

from . import gemini, runs
from .aggregate import analyze, summary_lines
from .forms import period_range, read_period
from .models import AiQuotaSlot, AiSetting, AnalysisReference, AnalysisRun, SyntheticEmployee
from .references import build_metrics

Employee = get_user_model()
JST = ZoneInfo("Asia/Tokyo")
PASSWORD = "AiTest_2026!Password"
NOVEMBER = (date(2026, 11, 1), date(2026, 11, 30))
TODAY = date(2026, 12, 3)
AI_ENVIRONMENT = override_settings(
    AI_PRODUCTION=False, AI_DATA_MODE="synthetic", AI_ANALYSIS_ENABLED=True, GEMINI_API_KEY="test-key",
    AI_REGION="JP", AI_DAILY_LIMIT=3, AI_FREE_TIER_DAILY_LIMIT=20,
    AI_ALLOWED_EMPLOYEE_NUMBERS=frozenset({"10001"}), OPERATIONS_EMPLOYEE_NUMBERS=frozenset({"10001"}),
)


def answer(**changes):
    return json.dumps({
        "overview": "記録を確認しました。", "trend": "前月との比較はありません。",
        "checks": "確認候補はありません。", "missing": "所定情報が不足しています。", **changes,
    }, ensure_ascii=False)


class AnalysisFixture:
    def setUp(self):
        self.admin = self.create("10001", is_business_admin=True)
        self.employee = self.create("20001")
        self.other = self.create("20002")

    def create(self, number, **extra):
        return Employee.objects.create_user(
            number, PASSWORD, last_name="架空", first_name=number, hire_date=date(2026, 4, 1), **extra,
        )

    def work(self, day, start=9, hours=9, breaks=((3, 1),), employee=None):
        """hours=None は退勤未記録。"""
        begin = datetime(day.year, day.month, day.day, start, tzinfo=JST)
        session = WorkSession.objects.create(
            employee=employee or self.employee, work_date=day, clock_in_at=begin,
            clock_out_at=None if hours is None else begin + timedelta(hours=hours),
            status="working" if hours is None else "completed",
        )
        for offset, length in breaks:
            BreakInterval.objects.create(
                work_session=session, started_at=begin + timedelta(hours=offset),
                ended_at=begin + timedelta(hours=offset + length),
            )
        return session

    def analyze(self, period=NOVEMBER, employee=None):
        return analyze(employee or self.employee, *period, today=TODAY)


class PeriodTests(TestCase):
    def test_six_periods_across_year_end(self):
        today = date(2027, 2, 10)
        expected = {
            "this_month": date(2027, 2, 1), "3months": date(2026, 12, 1),
            "6months": date(2026, 9, 1), "12months": date(2026, 3, 1),
        }
        for key, start in expected.items():
            self.assertEqual(period_range(key, today), (start, today), key)
        self.assertEqual(period_range("last_month", today), (date(2027, 1, 1), date(2027, 1, 31)))

    def test_custom_period_limits(self):
        today = timezone.localdate()

        def valid(days_before, end=today):
            start = end - timedelta(days=days_before)
            return read_period({"period": "custom", "start": f"{start}", "end": f"{end}"})[0].is_valid()

        self.assertTrue(valid(365))
        self.assertFalse(valid(366))
        self.assertFalse(valid(-1))
        self.assertFalse(valid(0, today + timedelta(days=1)))


class AggregateTests(AnalysisFixture, TestCase):
    def test_night_shift_multiple_breaks_and_zero_seconds(self):
        self.work(date(2026, 11, 30), start=22, hours=9, breaks=((2, 1), (5, 1)))
        self.work(date(2026, 11, 2), hours=0, breaks=())
        result = self.analyze()
        self.assertEqual((result.work_seconds, result.break_seconds), (7 * 3600, 2 * 3600))
        self.assertEqual((result.completed_days, result.incomplete_count), (2, 0))

    def test_incomplete_work_is_counted_but_not_added(self):
        self.work(date(2026, 11, 2))
        self.work(date(2026, 11, 5), hours=None, breaks=())
        result = self.analyze()
        self.assertEqual((result.record_days, result.completed_days), (2, 1))
        self.assertEqual(result.work_seconds, 8 * 3600)
        self.assertEqual(result.reason_counts, {"退勤未記録": 1})
        self.assertIn("未完了勤務が1件", "".join(summary_lines(result)))

    def test_no_record_has_no_summary(self):
        result = self.analyze()
        self.assertFalse(result.has_record)
        self.assertEqual(summary_lines(result), [])

    def test_work_outside_employment_is_excluded(self):
        EmploymentInfo.objects.filter(employee=self.employee).update(hire_date=date(2026, 11, 10))
        self.employee = Employee.objects.get(pk=self.employee.pk)
        self.work(date(2026, 11, 2))
        self.work(date(2026, 11, 10))
        result = self.analyze()
        self.assertEqual((result.record_days, result.excluded_count), (1, 1))

    def test_summary_never_judges_lateness_or_absence(self):
        self.work(date(2026, 11, 2), start=13, hours=3, breaks=())
        text = "".join(summary_lines(self.analyze()))
        for word in ("遅刻", "早退", "欠勤", "残業"):
            self.assertNotIn(word, text)

    def test_reference_metrics_need_every_day_and_match_hand_calculation(self):
        period = (date(2026, 11, 2), date(2026, 11, 4))
        self.work(period[0], start=10, hours=10)  # 1時間の遅刻候補、実働9時間（所定8時間）
        self.work(period[1])
        for offset in range(3):
            self.assertFalse(build_metrics(self.analyze(period), today=TODAY).complete)
            AnalysisReference.objects.create(
                employee=self.employee, work_date=period[0] + timedelta(days=offset), is_workday=True,
                scheduled_start="09:00", scheduled_end="18:00", scheduled_seconds=8 * 3600,
                source="schedule", reason="試験", confirmed_by=self.admin, confirmed_at=timezone.now(),
            )
        metrics = dict(build_metrics(self.analyze(period), today=TODAY).rows)
        self.assertEqual(metrics["出勤率"], "66.7%（2日／3日）")
        self.assertEqual(metrics["遅刻の候補"], "1件")
        self.assertEqual(metrics["所定超過の参考時間"], "1時間00分")


class AccessTests(AnalysisFixture, TestCase):
    def test_employee_sees_only_own_analysis(self):
        self.work(date(2026, 11, 2))
        self.work(date(2026, 11, 3), employee=self.other)
        self.client.force_login(self.employee)
        with patch("django.utils.timezone.localdate", return_value=TODAY):
            page = self.client.get(reverse("attendance:analysis"), {
                "period": "custom", "start": "2026-11-01", "end": "2026-11-30", "employee": self.other.pk,
            })
        self.assertEqual(page.context["analysis"].employee, self.employee)
        self.assertEqual(page.context["analysis"].record_days, 1)
        for url in (
            reverse("management:analysis_list"), reverse("management:analysis_history"),
            reverse("management:ai_settings"),
            reverse("management:analysis_detail", args=[self.employee.pk]),
            reverse("management:analysis_reference", args=[self.employee.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, 403, url)

    def test_manager_screens_open_without_gemini(self):
        self.work(date(2026, 11, 2))
        self.client.force_login(self.admin)
        for name in ("analysis_list", "analysis_history", "ai_settings"):
            self.assertEqual(self.client.get(reverse(f"management:{name}")).status_code, 200, name)
        for period in ("this_month", "last_month", "3months", "6months", "12months"):
            page = self.client.get(
                reverse("management:analysis_detail", args=[self.employee.pk]), {"period": period},
            )
            self.assertNotContains(page, "AIで分析")
        with patch("analysis.gemini.generate") as send:
            url = reverse("management:analysis_run", args=[self.employee.pk])
            self.assertEqual(self.client.post(url, {"period": "last_month"}).status_code, 403)
            for name in ("ai_setting_edit", "ai_connection_test"):
                self.assertEqual(self.client.get(reverse(f"management:{name}")).status_code, 403)
        send.assert_not_called()


@AI_ENVIRONMENT
class GeminiTests(AnalysisFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.work(date(2026, 11, 2))
        SyntheticEmployee.objects.create(employee=self.employee, reason="試験")
        AiSetting.objects.create(pk=1, enabled=True)
        patcher = patch("analysis.gemini.generate", return_value=answer())
        self.send = patcher.start()
        self.addCleanup(patcher.stop)

    def execute(self, employee=None):
        target = employee or self.employee
        # 送信は別スレッドで行う。TestCase のトランザクション内でも DB を使わないため問題ない。
        return runs.execute(
            user=self.admin, analysis=self.analyze(employee=target),
            refresh=lambda: self.analyze(employee=target),
        )

    def test_success_uses_one_slot_and_same_result_is_reused(self):
        run = self.execute()
        self.assertEqual(run.status, AnalysisRun.Status.SUCCEEDED)
        self.assertEqual(self.execute().pk, run.pk)
        self.send.assert_called_once()
        self.assertEqual(runs.quota_used(), (1, 0))

    def test_payload_has_no_personal_information(self):
        text = json.dumps(gemini.build_payload(self.analyze()), ensure_ascii=False)
        for value in ("20001", "架空", "2026"):
            self.assertNotIn(value, text)

    def test_nothing_is_sent_when_a_condition_is_missing(self):
        for change in (
            {"AI_PRODUCTION": True}, {"AI_DATA_MODE": "off"}, {"AI_ANALYSIS_ENABLED": False},
            {"GEMINI_API_KEY": ""}, {"AI_REGION": "US"}, {"AI_FREE_TIER_DAILY_LIMIT": 0},
            {"AI_ALLOWED_EMPLOYEE_NUMBERS": frozenset()},
        ):
            with self.subTest(change), override_settings(**change), self.assertRaises(runs.AnalysisRefused):
                self.execute()
        self.work(date(2026, 11, 2), employee=self.other)
        with self.assertRaises(runs.AnalysisRefused):  # 架空データと確認していない社員
            self.execute(employee=self.other)
        self.send.assert_not_called()
        self.assertFalse(AiQuotaSlot.objects.exists())

    @override_settings(AI_DAILY_LIMIT=20)
    def test_invalid_answers_are_not_shown(self):
        answers = {
            "invalid_json": "申し訳ありません", "invalid_schema": json.dumps({"overview": "x"}),
            "ungrounded": answer(overview="実働は999時間です。"),
            "forbidden_content": answer(checks="意欲が低下しています。"),
        }
        for code, text in answers.items():
            self.send.return_value = text
            run = self.execute()
            self.assertEqual((run.status, run.error, run.result), (AnalysisRun.Status.FAILED, code, {}))

    def test_daily_limit_and_unsent_error(self):
        self.send.side_effect = gemini.GeminiError("no_key", sent=False)
        self.execute()
        self.assertEqual(runs.quota_used(), (0, 0))
        self.send.side_effect = gemini.GeminiError("rate_limit", sent=True)
        for _ in range(3):
            self.execute()
        with self.assertRaises(runs.AnalysisRefused):
            self.execute()

    def test_answer_is_discarded_when_attendance_changed(self):
        run = runs.start(user=self.admin, analysis=self.analyze())[0]
        self.work(date(2026, 11, 3))
        finished = runs._finish(run.pk, self.admin, self.analyze, {"overview": "古い要約"}, "")
        self.assertEqual((finished.status, finished.result), (AnalysisRun.Status.DISCARDED, {}))

    def test_late_answer_after_timeout_is_ignored(self):
        run = runs.start(user=self.admin, analysis=self.analyze())[0]
        AnalysisRun.objects.filter(pk=run.pk).update(deadline=timezone.now())
        runs.expire_runs()
        finished = runs._finish(run.pk, self.admin, self.analyze, {"overview": "遅れた要約"}, "")
        self.assertEqual((finished.status, finished.result), (AnalysisRun.Status.TIMEOUT, {}))

    def test_second_request_while_running_does_not_send(self):
        runs.start(user=self.admin, analysis=self.analyze())
        self.assertIsNone(runs.start(user=self.admin, analysis=self.analyze())[1])
        self.assertEqual(AiQuotaSlot.objects.count(), 1)

    def test_old_result_text_is_purged(self):
        run = self.execute()
        AnalysisRun.objects.filter(pk=run.pk).update(started_at=timezone.now() - timedelta(days=181))
        call_command("purge_analysis_results", stdout=StringIO())
        run.refresh_from_db()
        self.assertEqual(run.result, {})

    def test_history_and_result_need_permission(self):
        self.execute()
        manager = self.create("30001", is_business_admin=True)
        detail = reverse("management:analysis_detail", args=[self.employee.pk])
        period = {"period": "custom", "start": "2026-11-01", "end": "2026-11-30"}
        with patch("django.utils.timezone.localdate", return_value=TODAY):
            self.client.force_login(manager)
            self.assertNotContains(self.client.get(detail, period), "記録を確認しました。")
            self.assertNotIn("page_obj", self.client.get(reverse("management:analysis_history")).context)
            self.client.force_login(self.admin)
            self.assertContains(self.client.get(detail, period), "記録を確認しました。")
            self.assertContains(self.client.get(reverse("management:analysis_history")), "分析詳細へ")

    def test_setting_needs_reauthentication(self):
        self.client.force_login(self.admin)
        data = {"model": "gemini-3.6-flash", "daily_limit": 2, "reason": "試験"}
        url = reverse("management:ai_setting_edit")
        self.client.post(url, {**data, "current_password": "wrong"})
        self.assertTrue(runs.configuration().enabled)
        self.client.post(url, {**data, "current_password": PASSWORD})
        self.assertFalse(runs.configuration().enabled)

    def test_synthetic_registration_needs_confirmation(self):
        options = {"operator_number": "10001", "reason": "試験", "stdout": StringIO()}
        with self.assertRaises(CommandError):
            call_command("register_synthetic_employees", **options)
        with override_settings(AI_PRODUCTION=True), self.assertRaises(CommandError):
            call_command("register_synthetic_employees", confirm_fictional=True, **options)
        call_command("register_synthetic_employees", confirm_fictional=True, **options)
        self.assertEqual(SyntheticEmployee.objects.count(), Employee.objects.count())
