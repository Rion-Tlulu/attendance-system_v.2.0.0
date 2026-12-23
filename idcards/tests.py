"""デジタル社員証と QR 打刻のテスト（要件定義書 26章の T20〜T26・T29 のうち自動で確認できる項目）。"""

import uuid
from datetime import date, datetime, timedelta
from io import StringIO
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from attendance.models import BreakInterval, ClockEvent, MonthlyClosing, WorkSession
from attendance.services import record_clock_action
from auditlog.models import AuditLog
from management.initial_passwords import set_initial_password

from . import keys, qr, services
from .models import IDCard

Employee = get_user_model()
JST = ZoneInfo("Asia/Tokyo")
PASSWORD = "TestOnly_2026!Pw"


def jst(*args):
    return datetime(*args, tzinfo=JST)


class at:
    """現在時刻を固定する（打刻・社員証・QR の判定はすべて timezone.now を使う）。"""

    def __init__(self, moment):
        self.patch = mock.patch("django.utils.timezone.now", return_value=moment)

    def __enter__(self):
        return self.patch.__enter__()

    def __exit__(self, *args):
        return self.patch.__exit__(*args)


class CardTestCase(TestCase):
    def setUp(self):
        self.addCleanup(keys.open_reception)
        self.admin = self.make_employee("90001", "高橋", "直樹", is_business_admin=True)
        self.admin2 = self.make_employee("90002", "鈴木", "花子", is_business_admin=True)
        self.employee = self.make_employee("10001", "佐藤", "健一")

    def make_employee(self, number, last, first, **extra):
        extra.setdefault("department", "システム部")
        extra.setdefault("hire_date", date(2020, 4, 1))
        return Employee.objects.create_user(
            employee_number=number, password=PASSWORD, last_name=last, first_name=first, **extra,
        )

    def status(self, employee=None):
        return services.card_status(services.current_employee((employee or self.employee).pk))

    def issue(self, employee=None, *, actor=None, reason="初回発行", operation_id=None, state=None):
        employee = employee or self.employee
        return services.issue_card(
            actor_id=(actor or self.admin).pk, employee_id=employee.pk,
            operation_id=operation_id or uuid.uuid4(),
            expected_state=self.status(employee).token if state is None else state,
            reason=reason,
        )

    def token_of(self, card):
        return keys.decrypt_token(card.token_encrypted, keys.load_key())


class IssueAndDisplayTests(CardTestCase):
    def test_issue_records_one_card_and_one_history_without_the_qr_value(self):
        card = self.issue()
        token = self.token_of(card)
        self.assertTrue(keys.is_well_formed(token))
        self.assertEqual(card.expires_at, card.issued_at + timedelta(days=30))
        self.assertNotIn("ATTID1", card.token_encrypted + card.token_digest)
        for value in ("10001", "佐藤", "健一"):
            self.assertNotIn(value, token)
        log = AuditLog.objects.get(action=AuditLog.Action.ID_CARD_ISSUE)
        self.assertEqual((log.before_data, log.after_data), ({"status": "未発行"}, {"status": "有効"}))
        self.assertEqual(log.details["issue_id"], card.issue_id)
        self.assertNotIn(token, str([log.details, log.reason, log.before_data, log.after_data]))

    def test_admin_page_issues_and_never_shows_the_qr(self):
        self.client.force_login(self.admin)
        url = reverse("management:id_card", args=[self.employee.pk])
        page = self.client.get(url)
        self.assertContains(page, "社員証の発行")
        self.assertContains(page, "初回発行")
        response = self.client.post(url, {
            "operation_id": str(uuid.uuid4()), "state": "none", "reason": "初回発行",
        })
        self.assertRedirects(response, url)
        card = IDCard.objects.get()
        page = self.client.get(url)
        self.assertContains(page, "社員証の再発行")
        self.assertNotContains(page, self.token_of(card))
        self.assertNotContains(page, "data-qr-url")

    def test_only_other_admins_can_manage_cards(self):
        url = reverse("management:id_card", args=[self.employee.pk])
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.admin)
        own = reverse("management:id_card", args=[self.admin.pk])
        self.client.post(own, {"operation_id": str(uuid.uuid4()), "state": "none", "reason": "自分用"})
        self.assertFalse(IDCard.objects.exists())
        technical = Employee.objects.create_superuser(employee_number="99999", password=PASSWORD)
        self.assertEqual(
            self.client.get(reverse("management:id_card", args=[technical.pk])).status_code, 404,
        )

    def test_issue_requires_active_employed_and_changed_password(self):
        for changes in (
            {"is_active": False}, {"must_change_password": True},
            {"retirement_date": timezone.localdate() - timedelta(days=1)},
            {"hire_date": timezone.localdate() + timedelta(days=1)},
        ):
            number = str(20000 + Employee.objects.count())
            employee = self.make_employee(number, "対象", "外")
            for name, value in changes.items():
                setattr(employee, name, value)
            employee.save()
            with self.subTest(changes=changes), self.assertRaises(services.CardError):
                self.issue(employee)

    def test_owner_sees_card_and_fetches_qr_only_for_own_card(self):
        self.issue()
        self.client.force_login(self.employee)
        page = self.client.get(reverse("idcards:card"))
        self.assertNotContains(page, "デモ用")
        for text in ("佐藤 健一", "社員番号 10001", "有効", "QRを表示", "共有せず"):
            self.assertContains(page, text)
        self.assertNotContains(page, "ATTID1")
        response = self.client.post(reverse("idcards:qr"))
        self.assertEqual(response.status_code, 200)
        rows = response.json()["rows"]
        self.assertEqual(len(rows), len(rows[0]))
        self.assertIn("no-store", response["Cache-Control"])
        # 余白は四辺とも4セル
        self.assertTrue(all(set(row) == {"0"} for row in rows[:4] + rows[-4:]))
        self.assertTrue(all(row[:4] == "0000" and row[-4:] == "0000" for row in rows))

        other = self.make_employee("10002", "田中", "一郎")
        self.client.force_login(other)
        self.assertEqual(self.client.post(reverse("idcards:qr")).status_code, 409)
        self.assertContains(self.client.get(reverse("idcards:card")), "まだ発行されていません")

    def test_expired_card_cannot_be_displayed(self):
        card = self.issue()
        with at(card.expires_at - timedelta(seconds=1)):
            self.assertEqual(self.status().state, services.VALID)
        with at(card.expires_at):
            self.assertEqual(self.status().state, services.EXPIRED)

    def test_resend_returns_the_first_result_and_rejects_changed_content_or_stale_state(self):
        operation_id = uuid.uuid4()
        first = self.issue(operation_id=operation_id, state="none")
        again = self.issue(operation_id=operation_id, state="none")
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(IDCard.objects.count(), 1)
        with self.assertRaises(services.CardError):
            self.issue(operation_id=operation_id, state="none", reason="別の内容")
        with self.assertRaises(services.CardError):
            self.issue(actor=self.admin2, state="none")
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.ID_CARD_ISSUE).count(), 1)

    def test_rejected_request_is_recorded_separately(self):
        self.issue()
        self.client.force_login(self.admin)
        response = self.client.post(reverse("management:id_card", args=[self.employee.pk]), {
            "operation_id": str(uuid.uuid4()), "state": "none", "reason": "古い画面",
        })
        self.assertEqual(response.status_code, 409)
        failed = AuditLog.objects.get(action=AuditLog.Action.ID_CARD_REISSUE)
        self.assertEqual(failed.details["result"], "失敗")
        self.assertEqual(IDCard.objects.count(), 1)

    def test_card_history_view_shows_names_and_statuses(self):
        self.issue()
        self.issue(reason="保存画像を誤って削除したため")
        self.client.force_login(self.admin)
        page = self.client.get(reverse("management:audit_history"), {"action": "id_card", "q": "10001"})
        for text in ("社員証の履歴", "対象社員", "再発行の詳細", "保存画像を誤って削除したため", "発行ID", "成功"):
            self.assertContains(page, text)


class RevocationTests(CardTestCase):
    def assert_revoked(self):
        card = IDCard.objects.filter(employee=self.employee).order_by("-pk").first()
        self.assertIsNotNone(card.revoked_at)
        self.assertEqual(card.token_encrypted, "")
        self.assertEqual(self.status().state, services.REVOKED)

    def test_name_number_and_department_changes_revoke(self):
        for name, value in (("first_name", "次郎"), ("last_name", "伊藤"),
                            ("department", "営業部"), ("employee_number", "10009")):
            with self.subTest(field=name):
                self.issue()
                employee = services.current_employee(self.employee.pk)
                setattr(employee, name, value)
                employee.save()
                self.assert_revoked()

    def test_deactivation_revokes_and_reactivation_does_not_restore(self):
        self.issue()
        employee = services.current_employee(self.employee.pk)
        employee.is_active = False
        employee.save()
        self.assert_revoked()
        employee.is_active = True
        employee.save()
        self.assert_revoked()

    def test_initial_password_reissue_revokes_but_normal_change_keeps(self):
        self.issue()
        employee = services.current_employee(self.employee.pk)
        employee.set_password("Another_2026!Pw")
        employee.save()
        self.assertEqual(self.status().state, services.VALID)
        set_initial_password(employee)
        employee.save()
        self.assert_revoked()

    def test_removing_admin_role_keeps_the_card(self):
        third = self.make_employee("90003", "山本", "三郎", is_business_admin=True)
        self.issue(third)
        third.is_business_admin = False
        third.save()
        self.assertEqual(self.status(third).state, services.VALID)

    def test_leave_date_revokes_after_the_day_except_for_a_continuing_night_shift(self):
        with at(jst(2026, 12, 20, 9, 0)):
            self.issue()
        employee = services.current_employee(self.employee.pk)
        WorkSession.objects.create(
            employee=employee, work_date=date(2026, 12, 21), status=WorkSession.Status.WORKING,
            clock_in_at=jst(2026, 12, 21, 22, 0),
        )
        with at(jst(2026, 12, 21, 23, 0)):
            employee.retirement_date = date(2026, 12, 21)
            employee.save()
        with at(jst(2026, 12, 22, 6, 0)):
            self.assertEqual(self.status().state, services.VALID)
        WorkSession.objects.update(
            status=WorkSession.Status.COMPLETED, clock_out_at=jst(2026, 12, 22, 7, 0),
        )
        with at(jst(2026, 12, 22, 7, 1)):
            self.assertEqual(self.status().state, services.REVOKED)
            self.assertEqual(services.sweep_expired(), (1, 0))

    def test_admin_revocation_then_separate_reissue(self):
        self.issue()
        self.client.force_login(self.admin)
        url = reverse("management:id_card_revoke", args=[self.employee.pk])
        self.assertContains(self.client.get(url), "失効しますか")
        self.client.post(url, {"operation_id": str(uuid.uuid4()), "state": self.status().token, "reason": ""})
        self.assertEqual(self.status().state, services.VALID)
        response = self.client.post(url, {
            "operation_id": str(uuid.uuid4()), "state": self.status().token, "reason": "紛失",
        })
        self.assertRedirects(response, reverse("management:id_card", args=[self.employee.pk]))
        self.assert_revoked()
        self.issue(reason="紛失による再発行")
        self.assertEqual(self.status().state, services.VALID)
        self.assertEqual(IDCard.objects.filter(revoked_at__isnull=True).count(), 1)

    def test_owner_can_stop_own_card(self):
        self.issue()
        self.client.force_login(self.employee)
        url = reverse("idcards:stop")
        self.assertContains(self.client.get(url), "社員証を停止しますか")
        response = self.client.post(url, {"operation_id": str(uuid.uuid4()), "state": self.status().token})
        self.assertRedirects(response, reverse("idcards:card"))
        self.assert_revoked()
        log = AuditLog.objects.get(action=AuditLog.Action.ID_CARD_STOP)
        self.assertEqual(log.actor, self.employee)
        self.assertEqual(self.client.post(reverse("idcards:qr")).status_code, 409)


class Reader:
    """未ログインのブラウザー1つ分の QR 打刻画面。"""

    def __init__(self, test):
        self.test = test
        self.client = Client()
        self.client.get(reverse("idcards:reception"))
        self.operation_id = None

    def start(self):
        response = self.client.post(reverse("idcards:start"))
        self.operation_id = response.json()["operation_id"]

    def send(self, action, *, request_id=None, **data):
        return self.client.post(reverse("idcards:action", args=[action]), {
            "operation_id": self.operation_id, "request_id": request_id or str(uuid.uuid4()), **data,
        })

    def scan(self, token):
        self.start()
        return self.send("read", token=token)


class QrClockTests(CardTestCase):
    NOW = jst(2026, 12, 21, 9, 0)

    def setUp(self):
        super().setUp()
        with at(self.NOW - timedelta(days=1)):
            self.card = self.issue()
        self.token = self.token_of(self.card)
        self.reader = Reader(self)

    def scan(self, moment=None, token=None):
        with at(moment or self.NOW):
            return self.reader.scan(token or self.token)

    def send(self, action, moment, **data):
        with at(moment):
            return self.reader.send(action, **data)

    def events(self):
        return list(ClockEvent.objects.order_by("recorded_at").values_list("kind", flat=True))

    def assert_no_personal_data(self, response):
        for value in ("佐藤", "健一", "10001", "システム部"):
            self.assertNotIn(value, response.content.decode("unicode_escape"))

    def test_scan_clocks_in_without_logging_in(self):
        response = self.scan()
        body = response.json()
        self.assertEqual((body["result"], body["title"], body["time"]), ("recorded", "佐藤さん。出勤を打刻しました。", "09:00"))
        self.assertEqual(body["message"], "佐藤さん。おはようございます。本日もよろしくお願いいたします。")
        # 挨拶に使う名字のほかは返さない。
        for value in ("健一", "10001", "システム部"):
            self.assertNotIn(value, response.content.decode("unicode_escape"))
        self.assertNotIn("sessionid", self.reader.client.cookies)
        self.assertNotIn("_auth_user_id", self.reader.client.session)
        event = ClockEvent.objects.get()
        self.assertEqual((event.route, event.id_card, event.recorded_at), ("qr", self.card, self.NOW))
        log = AuditLog.objects.get(action=AuditLog.Action.CLOCK)
        self.assertEqual((log.details["route"], log.details["issue_id"]), ("qr", self.card.issue_id))

    def test_clock_in_greeting_follows_the_time_of_day(self):
        for hour, opening in ((3, "こんばんは"), (4, "おはようございます"), (11, "こんにちは"), (18, "こんばんは")):
            with self.subTest(hour=hour):
                self.assertEqual(
                    qr._greeting(ClockEvent.Kind.CLOCK_IN, jst(2026, 12, 21, hour, 0)),
                    f"{opening}。本日もよろしくお願いいたします。",
                )

    def test_resend_returns_the_first_result_without_a_second_record(self):
        request_id = str(uuid.uuid4())
        with at(self.NOW):
            self.reader.start()
            first = self.reader.send("read", token=self.token, request_id=request_id)
            again = self.reader.send("read", token=self.token, request_id=request_id)
            changed = self.reader.send("read", token=keys.new_token(), request_id=request_id)
        self.assertEqual(first.json(), again.json())
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(self.events(), ["clock_in"])

    def test_cooldown_then_clock_out_only_after_confirmation(self):
        self.scan()
        for seconds in (59, 60):
            body = self.scan(self.NOW + timedelta(seconds=seconds)).json()
            self.assertEqual(body["message"], "打刻ホームで記録を確認してください。")
        response = self.scan(self.NOW + timedelta(seconds=61))
        self.assertEqual(response.json()["result"], "confirm")
        self.assertEqual(response.json()["seconds"], 120)
        self.assertEqual(self.events(), ["clock_in"])
        moment = self.NOW + timedelta(seconds=90)
        body = self.send("confirm", moment).json()
        self.assertEqual((body["result"], body["title"], body["time"]), ("recorded", "佐藤さん。退勤を打刻しました。", "09:01"))
        self.assertEqual(body["message"], "佐藤さん。お疲れさまでした。本日もありがとうございました。")
        self.assertEqual(self.events(), ["clock_in", "clock_out"])
        self.assertEqual(WorkSession.objects.get().clock_out_at, moment)

    def test_cooldown_also_applies_after_a_normal_clock(self):
        with at(self.NOW):
            record_clock_action(employee_id=self.employee.pk, kind="clock_in", operation_id=uuid.uuid4())
        body = self.scan(self.NOW + timedelta(seconds=30)).json()
        self.assertEqual(body["message"], "打刻ホームで記録を確認してください。")

    def test_break_and_finished_day_record_nothing(self):
        self.scan()
        session = WorkSession.objects.get()
        session.status = WorkSession.Status.ON_BREAK
        session.save()
        BreakInterval.objects.create(work_session=session, started_at=self.NOW + timedelta(hours=3))
        body = self.scan(self.NOW + timedelta(hours=4)).json()
        self.assertEqual((body["result"], body["title"]), ("break", "休憩中です"))
        BreakInterval.objects.update(ended_at=self.NOW + timedelta(hours=4))
        session.status = WorkSession.Status.COMPLETED
        session.clock_out_at = self.NOW + timedelta(hours=9)
        session.save()
        body = self.scan(self.NOW + timedelta(hours=10)).json()
        self.assertEqual(body["title"], "本日の勤務は終了しています")
        self.assertEqual(self.events(), ["clock_in"])

    def candidate(self):
        self.scan()
        self.started = self.NOW + timedelta(hours=9)
        self.assertEqual(self.scan(self.started).json()["result"], "confirm")

    def test_confirmation_expires_after_120_seconds_and_can_be_extended(self):
        self.candidate()
        body = self.send("extend", self.started + timedelta(seconds=119)).json()
        self.assertEqual((body["result"], body["seconds"]), ("confirm", 120))
        body = self.send("confirm", self.started + timedelta(seconds=239)).json()
        self.assertEqual(body["title"], "確認の期限が切れました")
        self.assertEqual(self.send("confirm", self.started + timedelta(seconds=240)).status_code, 409)
        self.assertEqual(self.events(), ["clock_in"])

    def test_cancel_then_old_confirm_is_refused(self):
        self.candidate()
        self.assertEqual(self.send("cancel", self.started).json()["result"], "cancelled")
        self.assertEqual(self.send("confirm", self.started).status_code, 409)
        self.assertEqual(self.send("extend", self.started).status_code, 409)
        self.assertEqual(self.events(), ["clock_in"])

    def test_candidate_is_bound_to_the_reading_session(self):
        self.candidate()
        other = Reader(self)
        other.operation_id = self.reader.operation_id
        with at(self.started):
            self.assertEqual(other.send("confirm").status_code, 409)
        self.assertEqual(self.events(), ["clock_in"])

    def test_changes_while_confirming_are_refused(self):
        self.candidate()
        with at(self.started + timedelta(seconds=10)):
            record_clock_action(employee_id=self.employee.pk, kind="clock_out", operation_id=uuid.uuid4())
        body = self.send("confirm", self.started + timedelta(seconds=20)).json()
        self.assertEqual(body["title"], "勤務の状態が変わりました")
        self.assertEqual(self.events(), ["clock_in", "clock_out"])

    def test_revocation_while_confirming_is_refused(self):
        self.candidate()
        employee = services.current_employee(self.employee.pk)
        with at(self.started):
            employee.is_active = False
            employee.save()
        self.assertEqual(self.send("confirm", self.started).status_code, 409)
        self.assertEqual(self.events(), ["clock_in"])

    def test_night_shift_is_recorded_on_the_start_date(self):
        self.scan(jst(2026, 12, 21, 22, 0))
        response = self.scan(jst(2026, 12, 22, 6, 59))
        self.assertEqual(response.json()["message"], "前日以前の勤務を終了します。")
        self.assert_no_personal_data(response)
        self.assertNotIn("22:00", response.content.decode("unicode_escape"))
        self.send("confirm", jst(2026, 12, 22, 7, 0))
        session = WorkSession.objects.get()
        self.assertEqual((session.work_date, session.clock_out_at), (date(2026, 12, 21), jst(2026, 12, 22, 7, 0)))

    def test_finalized_month_and_not_employed_are_refused(self):
        MonthlyClosing.objects.create(
            employee=self.employee, target_month=date(2026, 12, 1),
            status=MonthlyClosing.Status.FINALIZED, finalized_by=self.admin, finalized_at=self.NOW,
        )
        self.assertEqual(self.scan().json()["title"], "この勤務日は打刻できません")
        self.assertEqual(self.events(), [])

    def test_unusable_cards_share_one_message_without_personal_data(self):
        unknown = self.scan(token=keys.new_token())
        with at(self.card.expires_at):
            expired = self.reader.scan(self.token)
        with at(self.NOW):
            services.revoke_by_admin(
                actor_id=self.admin.pk, employee_id=self.employee.pk, operation_id=uuid.uuid4(),
                expected_state=self.status().token, reason="紛失",
            )
        revoked = self.scan()
        for response in (unknown, expired, revoked):
            self.assertEqual(response.json()["title"], "この社員証では打刻できません")
            self.assert_no_personal_data(response)
        self.assertEqual(self.events(), [])

    def test_five_unknown_values_block_for_60_seconds(self):
        for index in range(4):
            self.scan(self.NOW + timedelta(seconds=index), keys.new_token())
        self.assertEqual(self.scan(self.NOW + timedelta(seconds=4)).json()["result"], "recorded")
        base = self.NOW + timedelta(hours=1)
        for index in range(5):
            response = self.scan(base + timedelta(seconds=index), keys.new_token())
            self.assertEqual(response.status_code, 200)
        fifth = base + timedelta(seconds=4)
        self.assertEqual(self.scan(fifth + timedelta(seconds=59)).status_code, 429)
        self.assertEqual(self.scan(fifth + timedelta(seconds=60)).json()["result"], "confirm")

    def test_resends_and_revoked_cards_are_not_counted(self):
        with at(self.NOW):
            self.reader.start()
            request_id, unknown = str(uuid.uuid4()), keys.new_token()
            for _ in range(6):
                self.reader.send("read", token=unknown, request_id=request_id)
        self.assertEqual(self.scan(self.NOW + timedelta(seconds=1)).json()["result"], "recorded")

    def test_login_lockout_also_stops_qr(self):
        login = Client()
        for _ in range(5):
            login.post(reverse("accounts:login"), {"username": "10001", "password": "wrong-password"})
        with at(timezone.now()):
            body = self.reader.scan(self.token_of(self.issue(reason="再確認"))).json()
        self.assertEqual(body["title"], "一時的に打刻できません")
        self.assertEqual(self.events(), [])

    def test_logged_in_users_cannot_use_qr(self):
        client = Client()
        client.force_login(self.employee)
        self.assertRedirects(
            client.get(reverse("idcards:reception")), reverse("attendance:home"),
            fetch_redirect_response=False,
        )
        self.assertEqual(client.post(reverse("idcards:start")).status_code, 403)

    def test_posts_require_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        self.assertEqual(client.post(reverse("idcards:start")).status_code, 403)

    def test_login_page_links_to_qr(self):
        self.assertContains(Client().get(reverse("accounts:login")), reverse("idcards:reception"))


class OperationCommandTests(CardTestCase):
    def test_restore_closes_reception_revokes_all_and_old_images_stay_unusable(self):
        old = self.issue()
        token = self.token_of(old)
        call_command("idcards", "restore", stdout=StringIO())
        self.assertFalse(keys.reception_is_open())
        self.assertEqual(self.status().state, services.REVOKED)
        reader = Reader(self)
        self.assertEqual(reader.scan(token).status_code, 503)
        call_command("idcards", "open", stdout=StringIO())
        self.assertEqual(reader.scan(token).json()["title"], "この社員証では打刻できません")
        new = self.issue(reason="復元後の再発行")
        self.assertEqual(reader.scan(self.token_of(new)).json()["result"], "recorded")

    def test_sweep_clears_expired_ciphertext(self):
        card = self.issue()
        with at(card.expires_at + timedelta(seconds=1)):
            call_command("idcards", "sweep", stdout=StringIO())
        card.refresh_from_db()
        self.assertEqual(card.token_encrypted, "")

    def test_issue_fails_safely_when_the_key_is_lost(self):
        self.issue()
        keys.key_path().unlink()
        other = self.make_employee("10002", "田中", "一郎")
        with self.assertRaises(services.CardError):
            self.issue(other)
        self.assertEqual(IDCard.objects.count(), 1)

    def test_unknown_command_is_rejected(self):
        with self.assertRaises(CommandError):
            call_command("idcards", "destroy")
