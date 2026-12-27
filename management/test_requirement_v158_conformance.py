"""要件定義書 v1.5.8 との差分を直した箇所の回帰テスト。

打刻ホーム（E01）・修正申請（E03・A02）・勤怠一覧（A01）・操作履歴（A05）・代理申請の結果通知（N02）を確認する。
"""

from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.db import OperationalError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from attendance.models import BreakInterval, ClockEvent, MonthlyClosing, WorkSession
from attendance.templatetags.f11_charts import f11_employee_chart
from auditlog.models import AuditLog
from corrections.models import CorrectionRequest
from corrections.services import current_values, submit_correction
from management.services import AdminActionError, review_correction
from management.templatetags.a01_dashboard import a01_snapshot
from notifications.models import Notification

JST = ZoneInfo("Asia/Tokyo")
PASSWORD = "TestPassword_2026!"


def at(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute), tzinfo=JST)


class ConformanceTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        Employee = get_user_model()
        cls.today = timezone.localdate()
        common = {"password": PASSWORD, "hire_date": date(2020, 1, 1)}
        cls.manager = Employee.objects.create_user(
            "97001", is_business_admin=True, last_name="管理", first_name="一郎", **common)
        cls.other_manager = Employee.objects.create_user("97002", is_business_admin=True, **common)
        cls.third_manager = Employee.objects.create_user("97003", is_business_admin=True, **common)
        cls.employee = Employee.objects.create_user("97101", last_name="佐々木", first_name="花子", **common)

    def add_session(self, day, start=9, end=18, **values):
        return WorkSession.objects.create(
            employee=self.employee, work_date=day, clock_in_at=at(day, start),
            clock_out_at=at(day, end), status=WorkSession.Status.COMPLETED, **values)

    def submit(self, session, *, start, **values):
        proposal = {**current_values(session), "clock_in_at": at(session.work_date, start).isoformat()}
        return submit_correction(
            employee_id=self.employee.pk, work_day=session.work_date,
            expected_version=session.version, proposal=proposal, reason="打刻の誤り", **values)


class ClockHomeTests(ConformanceTestCase):
    """E01（04・06章）"""

    def test_clock_in_is_not_offered_outside_employment_period(self):
        self.employee.retirement_date = self.today - timedelta(days=1)
        self.employee.save()
        self.client.force_login(self.employee)

        response = self.client.get(reverse("attendance:home"))

        self.assertEqual(response.context["buttons"], [])
        self.assertContains(response, "在籍期間外のため出勤できません")

    def test_clock_in_is_not_saved_when_logout_fails(self):
        """打刻とログアウトは両方とも保存するか、両方とも取り消す（04章）。"""
        self.client.force_login(self.employee)
        button = self.client.get(reverse("attendance:home")).context["buttons"][0]
        data = {"action": button["kind"], "operation_id": button["operation_id"], "work_date": self.today.isoformat()}

        with patch.object(SessionStore, "delete", side_effect=OperationalError("database is locked")):
            response = self.client.post(reverse("attendance:clock_action"), data)

        self.assertRedirects(response, reverse("attendance:home"))
        self.assertFalse(ClockEvent.objects.exists())


class CorrectionSubmitTests(ConformanceTestCase):
    """E03（04・07章）"""

    def test_rejected_submission_shows_reason_and_keeps_input(self):
        first, second = self.today - timedelta(days=3), self.today - timedelta(days=2)
        WorkSession.objects.create(
            employee=self.employee, work_date=first, clock_in_at=at(first, 22),
            clock_out_at=at(second, 7), status=WorkSession.Status.COMPLETED)
        url = reverse("corrections:create", args=[second.year, second.month, second.day])
        self.client.force_login(self.employee)
        confirm = self.client.post(url, {
            "clock_in_at": f"{second}T06:00", "clock_out_at": f"{second}T15:00", "reason": "打刻を忘れたため",
            "breaks-TOTAL_FORMS": "0", "breaks-INITIAL_FORMS": "0",
        })

        response = self.client.post(url, {"confirm_token": confirm.context["confirm_token"]})

        self.assertContains(response, "別の勤務と時間が重複しています。")
        self.assertContains(response, "打刻を忘れたため")
        self.assertContains(response, f"{second}T06:00")
        self.assertFalse(CorrectionRequest.objects.exists())


class ReviewTests(ConformanceTestCase):
    """A02（05・07章）"""

    def detail(self, correction):
        self.client.force_login(self.manager)
        return self.client.get(reverse("management:correction_detail", args=[correction.pk]))

    def test_approved_request_keeps_values_at_submission(self):
        session = self.add_session(self.today - timedelta(days=2))
        before = current_values(session)
        correction = self.submit(session, start=8)
        review_correction(manager_id=self.manager.pk, correction_id=correction.pk, action="approve")

        response = self.detail(correction)

        self.assertEqual(response.context["original_values"], before)
        self.assertNotEqual(response.context["current_values"], before)

    def test_request_can_be_returned_but_not_approved_after_record_changed(self):
        session = self.add_session(self.today - timedelta(days=2))
        correction = self.submit(session, start=8)
        WorkSession.objects.filter(pk=session.pk).update(version=session.version + 1)

        self.assertContains(self.detail(correction), "申請後に勤務データが変更されています。この申請は承認できません。")
        with self.assertRaises(AdminActionError):
            review_correction(manager_id=self.manager.pk, correction_id=correction.pk, action="approve")
        review_correction(
            manager_id=self.manager.pk, correction_id=correction.pk, action="return", return_reason="再申請してください")

        correction.refresh_from_db()
        self.assertEqual(correction.status, CorrectionRequest.Status.RETURNED)

    def test_proxy_result_notification_opens_monthly_detail(self):
        """N02：代理申請の結果は代理申請者へ通知し、A04 を開く（13章・T16）。"""
        session = self.add_session(self.today - timedelta(days=2))
        self.employee.is_active = False
        self.employee.save()
        correction = self.submit(
            session, start=8, actor_id=self.other_manager.pk, proxy_reason="退職したため", evidence="入退室記録")
        review_correction(manager_id=self.manager.pk, correction_id=correction.pk, action="approve")

        notice = Notification.objects.get(kind=Notification.Kind.CORRECTION_APPROVED)
        day = session.work_date
        path = reverse("management:employee_month", args=[self.employee.pk, day.year, day.month])
        self.assertEqual(notice.recipient, self.other_manager)
        self.assertEqual(notice.target_path, f"{path}#day-{day.isoformat()}")
        self.client.force_login(self.other_manager)
        self.assertContains(self.client.get(path), reverse("management:correction_detail", args=[correction.pk]))


class ManagementListTests(ConformanceTestCase):
    """A01・A05（05・06章）"""

    def test_inconsistent_session_is_incomplete_in_list_and_monthly_detail(self):
        """退勤済みでも休憩の日時に矛盾がある勤務は、A01 と A04 の両方で未完了に数える。"""
        day = date(2026, 10, 5)
        session = self.add_session(day)
        BreakInterval.objects.create(work_session=session, started_at=at(day, 19), ended_at=at(day, 20))
        self.client.force_login(self.manager)

        monthly = self.client.get(reverse("management:employee_month", args=[self.employee.pk, 2026, 10]))
        listing = self.client.get(
            reverse("management:attendance_list"), {"month": "2026-10", "employee": self.employee.pk})

        self.assertEqual(monthly.context["report"].incomplete_count, 1)
        # 画面の値はテンプレートタグが作るため、同じリクエストでタグを呼んで確認する。
        snapshot = a01_snapshot({"request": listing.wsgi_request})
        self.assertEqual(snapshot["incomplete_count"], 1)
        self.assertEqual(snapshot["focus"]["incomplete_days"], [day])
        self.assertEqual(sum(row["value"] for row in snapshot["incomplete_chart"]["rows"]), 1)

    def test_audit_history_can_be_searched_by_name(self):
        AuditLog.objects.create(
            actor=self.manager, target_employee=self.employee, action=AuditLog.Action.EMPLOYEE_UPDATE,
            target_model="Employee", target_id=str(self.employee.pk), before_data={}, after_data={}, reason="確認")
        self.client.force_login(self.manager)
        url = reverse("management:audit_history")

        for keyword, count in (("佐々木 花子", 1), ("管理", 1), ("97101", 1), ("該当しない名前", 0)):
            with self.subTest(keyword=keyword):
                self.assertContains(self.client.get(url, {"q": keyword}), f"操作履歴一覧（{count}件）")


class MonthSelectTests(ConformanceTestCase):
    """左メニューの「月次詳細と出力」（21章・T19）"""

    def setUp(self):
        self.url = reverse("management:month_select")

    def test_menu_opens_selection_and_then_monthly_detail(self):
        self.client.force_login(self.manager)

        page = self.client.get(self.url)
        self.assertContains(page, f'<a href="{self.url}" class="side-link side-link--current" aria-current="page">')
        self.assertContains(page, "対象月と対象社員を選んで")

        self.assertRedirects(
            self.client.get(self.url, {"month": "2026-10", "employee": self.employee.pk}),
            reverse("management:employee_month", args=[self.employee.pk, 2026, 10]))

    def test_invalid_selection_is_explained(self):
        self.client.force_login(self.manager)
        for employee in ("", "x", "9" * 30):
            with self.subTest(employee=employee):
                response = self.client.get(self.url, {"month": "2026-10", "employee": employee})
                self.assertContains(response, "対象社員を選択してください。")
        response = self.client.get(self.url, {"month": "9999-12", "employee": self.employee.pk})
        self.assertContains(response, "指定できない年月です。")

    def test_technical_accounts_are_not_selectable(self):
        get_user_model().objects.create_superuser("97901", PASSWORD)
        self.client.force_login(self.manager)
        for url in (self.url, reverse("management:employee_month", args=[self.employee.pk, 2026, 10])):
            with self.subTest(url=url):
                numbers = [item.employee_number for item in self.client.get(url).context["month_employees"]]
                self.assertIn("97101", numbers)
                self.assertNotIn("97901", numbers)


class OwnMonthTests(ConformanceTestCase):
    """E02（08・18章）"""

    def test_chart_uses_finalized_version(self):
        day = date(2026, 10, 5)
        self.add_session(day)
        MonthlyClosing.objects.create(
            employee=self.employee, target_month=date(2026, 10, 1), status=MonthlyClosing.Status.FINALIZED,
            finalized_by=self.manager, finalized_at=timezone.now(), snapshot={
                "daily": [{"day": day.isoformat(), "clock_in_at": None, "clock_out_at": None,
                           "work_seconds": 3600, "break_seconds": 0, "record_state": "記録済み"}],
                "work_seconds": 3600, "break_seconds": 0, "incomplete_count": 0,
            })
        self.client.force_login(self.employee)

        response = self.client.get(reverse("attendance:monthly"), {"month": "2026-10"})

        self.assertEqual(response.context["completed_work_days"], 1)
        chart = f11_employee_chart({"request": response.wsgi_request})
        rows = {row["date"]: row["seconds"] for row in chart["rows"]}
        self.assertEqual(rows[day.isoformat()], 3600)


class OutOfRangeDateTests(ConformanceTestCase):
    """T03：扱えない年月日の URL・検索条件で、サーバーエラーを返さない。"""

    def test_huge_numbers_in_urls_are_not_found(self):
        huge = 10 ** 20
        self.client.force_login(self.manager)
        for name, args in (
            ("attendance:daily", [huge, 1, 1]),
            ("corrections:create", [2026, huge, 1]),
            ("management:employee_month", [self.employee.pk, huge, 1]),
        ):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 404)
        self.assertEqual(
            self.client.post(reverse("management:month_csv", args=[self.employee.pk, huge, 1])).status_code, 400)
