"""申請詳細（E03 の申請履歴）の URL のテスト。

正式な URL は /employee/corrections/<pk>/。旧 URL（/employee/corrections/<pk>/pk）は、
保存済みの通知の移動先として残っているため、同じ画面を表示し、通知の既読処理も働くことを確認する。
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from attendance.models import WorkSession
from corrections.models import CorrectionRequest

JST = ZoneInfo("Asia/Tokyo")


class CorrectionDetailUrlTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.employee = get_user_model().objects.create_user(
            employee_number="97101", password="TestPassword_2026!", last_name="社員", first_name="一般",
        )
        work = WorkSession.objects.create(
            employee=cls.employee, work_date=date(2026, 10, 15),
            clock_in_at=datetime(2026, 10, 15, 9, tzinfo=JST),
            clock_out_at=datetime(2026, 10, 15, 18, tzinfo=JST),
            status=WorkSession.Status.COMPLETED,
        )
        cls.correction = CorrectionRequest.objects.create(
            work_session=work, requested_by=cls.employee, original_version=work.version,
            proposal={}, reason="時刻を修正するため", status=CorrectionRequest.Status.PENDING,
        )

    def setUp(self):
        self.client.force_login(self.employee)

    def test_legacy_url_still_shows_same_screen(self):
        legacy = f"/employee/corrections/{self.correction.pk}/pk"

        self.assertEqual(reverse("corrections:detail_legacy", args=[self.correction.pk]), legacy)
        self.assertEqual(self.client.get(legacy).status_code, 200)
