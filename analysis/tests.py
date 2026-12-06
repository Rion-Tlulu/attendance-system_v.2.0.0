"""社員別勤怠分析・Gemini 連携のテスト（要件定義書 23章 T21・T22・T24）。"""

import json
from datetime import date, datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from attendance.models import BreakInterval, WorkSession

from . import ai, periods
from .metrics import build_analysis
from .models import AiQuota, AiSettings, AnalysisReference, AnalysisRun

JST = ZoneInfo("Asia/Tokyo")
PASSWORD = "TestOnly_2026!Password"
Employee = get_user_model()
TODAY = date(2026, 12, 5)


def at(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=JST)


def completed(employee, day, start=9, end=18):
    return WorkSession.objects.create(
        employee=employee, work_date=day, clock_in_at=at(day, start), clock_out_at=at(day, end),
        status=WorkSession.Status.COMPLETED,
    )


def good_response(**overrides):
    data = {
        "overall_comment": "未完了勤務が2件あります。",
        "trend": "比較できる前月がありません",
        "check_candidates": "退勤未記録を確認してください。",
        "data_shortage": "所定情報が不足しています。",
        "metric_ids": ["incomplete_count"],
    }
    data.update(overrides)
    return json.dumps(data, ensure_ascii=False)


class PeriodTests(TestCase):
    def test_period_choices(self):
        self.assertEqual(periods.resolve("this_month", today=TODAY), periods.Period("this_month", date(2026, 12, 1), TODAY))
        self.assertEqual(periods.resolve("last_month", today=TODAY).end, date(2026, 11, 30))
        self.assertEqual(periods.resolve("3m", today=TODAY).start, date(2026, 10, 1))
        self.assertEqual(periods.resolve("12m", today=TODAY).start, date(2026, 1, 1))
        custom = periods.resolve("custom", "2025-12-20", "2026-01-10", today=TODAY)
        self.assertEqual(custom.days, 22)

    def test_custom_period_limits(self):
        for start, end in [("2026-12-02", "2026-12-01"), ("2026-12-01", "2026-12-06"), ("2025-01-01", "2026-01-02")]:
            with self.subTest(start=start, end=end), self.assertRaises(periods.PeriodError):
                periods.resolve("custom", start, end, today=TODAY)


    def test_month_link_query(self):
        self.assertEqual(periods.month_link_query(date(2026, 12, 1), today=TODAY), {"period": "this_month"})
        self.assertEqual(periods.month_link_query(date(2026, 11, 1), today=TODAY), {"period": "last_month"})
        self.assertEqual(
            periods.month_link_query(date(2026, 2, 1), today=TODAY),
            {"period": "custom", "start": "2026-02-01", "end": "2026-02-28"},
        )
        self.assertIsNone(periods.month_link_query(date(2027, 1, 1), today=TODAY))


@mock.patch("django.utils.timezone.localdate", return_value=TODAY)
class MetricsTests(TestCase):
    def setUp(self):
        self.employee = Employee.objects.create_user(
            employee_number="60001", password=PASSWORD, hire_date=date(2026, 1, 1),
        )

    def last_month(self):
        return periods.resolve("last_month", today=TODAY)

    def test_incomplete_counts_by_session_and_reason(self, _today):
        for day in range(2, 5):
            completed(self.employee, date(2026, 11, day))
        # 退勤未記録 1 件と、日時の逆転 1 件（別の勤務）。
        WorkSession.objects.create(
            employee=self.employee, work_date=date(2026, 11, 5), clock_in_at=at(date(2026, 11, 5), 9),
            status=WorkSession.Status.WORKING,
        )
        WorkSession.objects.create(
            employee=self.employee, work_date=date(2026, 11, 12), clock_in_at=at(date(2026, 11, 12), 18),
            clock_out_at=at(date(2026, 11, 12), 9), status=WorkSession.Status.COMPLETED,
        )
        result = build_analysis(self.employee, self.last_month(), audience="admin")
        self.assertEqual(result.incomplete_count, 2)
        self.assertEqual(dict(result.reasons)["退勤未記録"], 1)
        self.assertEqual(dict(result.reasons)["日時の逆転"], 1)
        self.assertEqual([item.day.day for item in result.review_days], [5, 12])
        self.assertIn("#day-2026-11-05", result.review_days[0].url)
        self.assertEqual(result.completed_days, 3)
        self.assertEqual(result.work_seconds, 3 * 9 * 3600)
        own = build_analysis(self.employee, self.last_month(), audience="employee")
        self.assertEqual(own.review_days[0].url, reverse("attendance:daily", args=[2026, 11, 5]))

    def test_clock_out_and_break_end_missing_count_once_overall(self, _today):
        day = date(2026, 11, 5)
        session = WorkSession.objects.create(
            employee=self.employee, work_date=day, clock_in_at=at(day, 9), status=WorkSession.Status.ON_BREAK,
        )
        BreakInterval.objects.create(work_session=session, started_at=at(day, 12))
        result = build_analysis(self.employee, self.last_month())
        self.assertEqual(result.incomplete_count, 1)
        self.assertEqual(dict(result.reasons), {"退勤未記録": 1, "休憩終了未記録": 1})

    def test_no_records_and_zero_completed_are_distinguished(self, _today):
        result = build_analysis(self.employee, self.last_month())
        self.assertFalse(result.has_records)
        self.assertEqual(result.summary_lines, [])
        WorkSession.objects.create(
            employee=self.employee, work_date=date(2026, 11, 5), clock_in_at=at(date(2026, 11, 5), 9),
            status=WorkSession.Status.WORKING,
        )
        result = build_analysis(self.employee, self.last_month())
        self.assertTrue(result.has_records)
        self.assertEqual(result.attendance_days, 1)
        self.assertEqual(result.completed_days, 0)
        self.assertIsNone(result.avg_work_seconds)
        self.assertIn("完了した勤務はありません。", result.summary_lines)

    def test_comparison_rules(self, _today):
        this_month = build_analysis(self.employee, periods.resolve("this_month", today=TODAY))
        self.assertIn("終了していない", this_month.comparisons[0].reason)
        completed(self.employee, date(2026, 11, 2))
        result = build_analysis(self.employee, self.last_month())
        self.assertIn("前月の記録がない", result.comparisons[0].reason)
        completed(self.employee, date(2026, 10, 2), 9, 17)
        result = build_analysis(self.employee, self.last_month())
        self.assertTrue(result.comparisons[0].available)
        self.assertIn("前月より実働が1時間00分増加。", result.summary_lines)
        custom = build_analysis(self.employee, periods.resolve("custom", "2026-11-02", "2026-11-20", today=TODAY))
        self.assertIn("一部", custom.comparisons[0].reason)

    def test_outside_employment_is_not_counted(self, _today):
        completed(self.employee, date(2025, 12, 20))
        result = build_analysis(self.employee, periods.resolve("custom", "2025-12-01", "2026-01-31", today=TODAY))
        self.assertEqual(result.attendance_days, 0)
        self.assertIn("在籍期間外", result.outside_note)

    def test_fingerprint_changes_when_review_day_moves(self, _today):
        WorkSession.objects.create(
            employee=self.employee, work_date=date(2026, 11, 5), clock_in_at=at(date(2026, 11, 5), 9),
            status=WorkSession.Status.WORKING,
        )
        before = build_analysis(self.employee, self.last_month()).fingerprint
        WorkSession.objects.filter(work_date=date(2026, 11, 5)).update(work_date=date(2026, 11, 12))
        after = build_analysis(self.employee, self.last_month())
        self.assertNotEqual(before, after.fingerprint)
        self.assertEqual(after.review_days[0].day, date(2026, 11, 12))

    def test_reference_metrics(self, _today):
        completed(self.employee, date(2026, 11, 2), 10, 18)
        manager = Employee.objects.create_user(employee_number="60009", password=PASSWORD, is_business_admin=True)
        for day in (2, 3):
            AnalysisReference.objects.create(
                employee=self.employee, work_date=date(2026, 11, day), is_scheduled=True,
                scheduled_start=datetime(2026, 1, 1, 9).time(), scheduled_end=datetime(2026, 1, 1, 18).time(),
                scheduled_work_seconds=7 * 3600, basis="schedule", reason="勤務表", confirmed_by=manager,
            )
        result = build_analysis(self.employee, self.last_month(), audience="admin", include_references=True)
        self.assertEqual(result.references["scheduled_days"], 2)
        self.assertEqual(result.references["attendance_rate"], 50.0)
        self.assertEqual(result.references["late_candidates"], 1)
        # 単なる打刻なしは欠勤に数えない。
        self.assertEqual(result.references["confirmed_absence"], 0)

    def test_ai_payload_has_no_personal_data(self, _today):
        completed(self.employee, date(2026, 11, 2))
        payload = json.dumps(build_analysis(self.employee, self.last_month()).ai_payload(), ensure_ascii=False)
        for secret in ("60001", "2026-11-02", "employee"):
            self.assertNotIn(secret, payload)


class AnalysisAccessTests(TestCase):
    def setUp(self):
        self.employee = Employee.objects.create_user(employee_number="61001", password=PASSWORD, hire_date=date(2020, 1, 1))
        self.manager = Employee.objects.create_user(
            employee_number="61002", password=PASSWORD, is_business_admin=True, hire_date=date(2020, 1, 1),
        )

    def test_employee_sees_only_own_analysis(self):
        self.client.force_login(self.employee)
        response = self.client.get(reverse("attendance:analysis"), {"employee": self.manager.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["employee"], self.employee)
        self.assertContains(response, "定型要約（Django）")
        self.assertNotContains(response, "AI で分析")
        for name, args in [("analysis_list", []), ("analysis_detail", [self.manager.pk]),
                           ("analysis_history", []), ("analysis_settings", [])]:
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(f"management:{name}", args=args)).status_code, 403)

    def test_anonymous_is_redirected(self):
        self.assertEqual(self.client.get(reverse("attendance:analysis")).status_code, 302)
        self.assertEqual(self.client.get(reverse("management:analysis_list")).status_code, 302)

    def test_manager_pages_render(self):
        self.client.force_login(self.manager)
        for name, args in [("analysis_list", []), ("analysis_detail", [self.employee.pk]),
                           ("analysis_references", [self.employee.pk]), ("analysis_history", []),
                           ("analysis_settings", [])]:
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(f"management:{name}", args=args)).status_code, 200)
        response = self.client.get(reverse("management:analysis_detail", args=[self.employee.pk]),
                                   {"period": "custom", "start": "2030-01-01", "end": "2030-01-02"})
        self.assertContains(response, "終了日は今日以前")

    def test_e02_and_a04_link_to_analysis_for_the_month(self):
        self.client.force_login(self.employee)
        today = timezone.localdate()
        response = self.client.get(reverse("attendance:monthly"))
        self.assertContains(response, reverse("attendance:analysis") + "?period=this_month")
        self.client.force_login(self.manager)
        response = self.client.get(
            reverse("management:employee_month", args=[self.employee.pk, today.year, today.month])
        )
        self.assertContains(
            response, reverse("management:analysis_detail", args=[self.employee.pk]) + "?period=this_month"
        )

    def test_reference_save_increments_version_and_rejects_bad_values(self):
        self.client.force_login(self.manager)
        url = reverse("management:analysis_references", args=[self.employee.pk])
        data = {"work_date": "2026-11-02", "is_scheduled": "on", "scheduled_start": "18:00",
                "scheduled_end": "09:00", "basis": "schedule", "reason": "勤務表"}
        self.assertEqual(self.client.post(url, data).status_code, 400)
        data.update(scheduled_start="09:00", scheduled_end="18:00", scheduled_hours="8")
        self.client.post(url, data)
        self.client.post(url, data)
        item = AnalysisReference.objects.get(employee=self.employee)
        self.assertEqual(item.version, 2)
        self.assertEqual(item.scheduled_work_seconds, 8 * 3600)

    @override_settings(APP_ENVIRONMENT="production")
    def test_production_settings_show_gemini_disabled_and_reject_changes(self):
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(reverse("management:analysis_settings")), "Gemini 無効")
        response = self.client.post(reverse("management:analysis_settings"), {"action": "test", "password": PASSWORD})
        self.assertEqual(response.status_code, 403)
        self.assertContains(self.client.get(reverse("management:analysis_history")), "利用できません")


AI_ON = dict(
    APP_ENVIRONMENT="verification", AI_ANALYSIS_ENABLED=True, AI_DATA_MODE="synthetic",
    GEMINI_API_KEY="test-key", AI_FREE_TIER_DAILY_LIMIT=10, AI_DAILY_LIMIT=10,
    AI_ALLOWED_USERS=["62001", "62002"], OPERATIONS_STAFF_NUMBERS=["62002"],
)


@override_settings(**AI_ON)
class GeminiTests(TestCase):
    def setUp(self):
        self.employee = Employee.objects.create_user(employee_number="62001", password=PASSWORD, hire_date=date(2020, 1, 1))
        self.manager = Employee.objects.create_user(
            employee_number="62002", password=PASSWORD, is_business_admin=True, hire_date=date(2020, 1, 1),
        )
        AiSettings.objects.create(pk=1, enabled=True)
        today = timezone.localdate()
        self.month = periods.add_months(today.replace(day=1), -1)
        for day in (2, 3):
            completed(self.employee, self.month.replace(day=day))
        WorkSession.objects.create(
            employee=self.employee, work_date=self.month.replace(day=5),
            clock_in_at=at(self.month.replace(day=5), 9), status=WorkSession.Status.WORKING,
        )
        self.client.force_login(self.employee)
        self.url = reverse("attendance:analysis_generate")

    def generate(self):
        return self.client.post(self.url, {"period": "last_month"})

    def test_success_is_counted_once_and_reused(self):
        with mock.patch.object(ai, "call_gemini", return_value=good_response(overall_comment="未完了勤務が1件あります。")) as api:
            self.generate()
            self.generate()
        self.assertEqual(api.call_count, 1)
        run = AnalysisRun.objects.get()
        self.assertEqual(run.status, AnalysisRun.Status.SUCCEEDED)
        self.assertEqual(AiQuota.objects.filter(state=AiQuota.State.SENT).count(), 1)
        prompt = api.call_args.kwargs["prompt"]
        self.assertNotIn("62001", prompt)
        response = self.client.get(reverse("attendance:analysis"), {"period": "last_month"})
        self.assertContains(response, "未完了勤務が1件あります。")

    def test_unsupported_numbers_and_personal_data_are_discarded(self):
        for text in (good_response(overall_comment="未完了勤務が7件あります。"),
                     good_response(check_candidates="11月5日 09:00 を確認してください。"),
                     "not json"):
            AnalysisRun.objects.all().delete()
            with self.subTest(text=text), mock.patch.object(ai, "call_gemini", return_value=text):
                self.generate()
                self.assertEqual(AnalysisRun.objects.get().status, AnalysisRun.Status.INVALID)

    def test_timeout_then_manual_retry_counts_two_and_late_reply_is_not_saved(self):
        def slow(**kwargs):
            AnalysisRun.objects.update(deadline=timezone.now() - timedelta(seconds=1))
            return good_response(overall_comment="未完了勤務が1件あります。")

        with mock.patch.object(ai, "call_gemini", side_effect=slow):
            self.generate()
        first = AnalysisRun.objects.get()
        self.assertEqual(first.status, AnalysisRun.Status.TIMEOUT)
        self.assertEqual(first.result, {})
        with mock.patch.object(ai, "call_gemini", return_value=good_response(overall_comment="未完了勤務が1件あります。")):
            self.generate()
        self.assertEqual(AnalysisRun.objects.filter(status=AnalysisRun.Status.SUCCEEDED).count(), 1)
        self.assertEqual(AiQuota.objects.filter(state=AiQuota.State.SENT).count(), 2)

    def test_daily_limit_blocks_sending(self):
        AiSettings.objects.filter(pk=1).update(daily_limit=1)
        with mock.patch.object(ai, "call_gemini", side_effect=OSError("network")) as api:
            self.generate()
            self.generate()
        self.assertEqual(api.call_count, 1)
        self.assertTrue(AnalysisRun.objects.filter(status=AnalysisRun.Status.LIMITED).exists())

    def test_gates_reject_without_sending(self):
        cases = [
            dict(APP_ENVIRONMENT="production"), dict(AI_DATA_MODE="off"), dict(GEMINI_API_KEY=""),
            dict(AI_ALLOWED_USERS=[]), dict(AI_FREE_TIER_DAILY_LIMIT=0),
        ]
        for case in cases:
            with self.subTest(case=case), override_settings(**case), \
                    mock.patch.object(ai, "call_gemini") as api:
                self.generate()
                api.assert_not_called()
        self.assertFalse(AiQuota.objects.exists())

    def test_employee_cannot_generate_for_other_employee(self):
        with mock.patch.object(ai, "call_gemini") as api:
            response = self.client.post(
                reverse("management:analysis_generate", args=[self.manager.pk]), {"period": "last_month"},
            )
        self.assertEqual(response.status_code, 403)
        api.assert_not_called()

    def test_settings_change_requires_reauth(self):
        self.client.force_login(self.manager)
        url = reverse("management:analysis_settings")
        data = {"action": "save", "model_name": "gemini-2.5-flash-lite", "daily_limit": "5",
                "enabled": "on", "reason": "検証", "password": "wrong"}
        self.client.post(url, data)
        self.assertEqual(AiSettings.current().daily_limit, None)
        data["password"] = PASSWORD
        self.client.post(url, data)
        self.assertEqual(AiSettings.current().daily_limit, 5)
        self.assertEqual(AiSettings.current().model_name, "gemini-2.5-flash-lite")
