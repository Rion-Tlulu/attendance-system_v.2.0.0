"""AI勤怠分析のテスト（要件定義書 31章 T30〜T38 のうち、自動で確かめられる部分）。

Ollama の代わりに、テスト用の小さな HTTP サーバーを同じPCで動かす。実際のモデルは呼ばない。
"""

import json
import logging
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from attendance.models import BreakInterval, MonthlyClosing, WorkSession
from attendance.reporting import build_monthly_report
from auditlog.models import AuditLog
from corrections.models import CorrectionRequest
from management.models import EmploymentInfo

from . import insights, ollama, runner
from .summary import (
    SCOPE_ALL,
    SCOPE_INDIVIDUAL,
    SCOPE_SELF,
    MonthTotals,
    build_summary,
    duration_text,
    summarize,
)

JST = ZoneInfo("Asia/Tokyo")
HOUR = 3600
NOW = datetime(2026, 12, 25, 16, 0, tzinfo=JST)
OCTOBER, NOVEMBER, DECEMBER = date(2026, 10, 1), date(2026, 11, 1), date(2026, 12, 1)
MODEL = "qwen3:1.7b"
DIGEST = "a" * 64

ENABLED = {
    "AI_ANALYSIS_ENABLED": True, "AI_ANALYSIS_MODEL": MODEL, "AI_ANALYSIS_MODEL_DIGEST": DIGEST,
}


def totals(month, people=1, finalized=1, work=0, rest=0, days=0, incomplete=0, who=0):
    return MonthTotals(month, people, finalized, work, rest, days, incomplete, who)


def own_example(**options):
    """28章の本人の例。"""
    return summarize(
        SCOPE_SELF, totals(NOVEMBER, work=152 * HOUR, rest=19 * HOUR, days=19),
        totals(OCTOBER, work=150 * HOUR, rest=20 * HOUR, days=20),
        **{"in_progress": False, "generated_at": NOW, **options},
    )


def company_example():
    """28章の全社員の例。"""
    return summarize(
        SCOPE_ALL, totals(NOVEMBER, 10, 8, 1350 * HOUR, 180 * HOUR, 180, 3, 2),
        totals(OCTOBER, 10, 10, 1425 * HOUR, 190 * HOUR, 190),
        in_progress=False, generated_at=NOW,
    )


def table(summary):
    return {row.key: (row.current, row.previous, row.difference) for row in summary.rows}


def item(finding):
    return {"trend": finding.trend, "evidence": finding.evidence, "check": finding.check}


# ------------------------------------------------------------
# 表示・比較・回答の検証（DB を使わない）
# ------------------------------------------------------------


class SummaryTableTests(SimpleTestCase):
    def test_own_example(self):
        self.assertEqual(table(own_example()), {
            "work": ("152時間", "150時間", "2時間増"),
            "days": ("19日", "20日", "1日減"),
            "average": ("8時間", "7時間30分", "30分増"),
            "break": ("19時間", "20時間", "1時間減"),
            "incomplete": ("0件", "0件", "変化なし"),
        })

    def test_company_example(self):
        self.assertEqual(table(company_example()), {
            "people": ("10人", "10人", "変化なし"),
            "work": ("1,350時間", "1,425時間", "75時間減"),
            "days": ("180日", "190日", "10日減"),
            "average": ("7時間30分", "7時間30分", "変化なし"),
            "break": ("180時間", "190時間", "10時間減"),
            "incomplete": ("3件（2人）", "0件（0人）", "3件増"),
        })

    def test_month_in_progress_has_no_difference(self):
        summary = own_example(in_progress=True)
        self.assertFalse(summary.shows_difference)
        self.assertTrue(all(row.direction is None for row in summary.rows))

    def test_seconds_are_compared_before_display(self):
        self.assertEqual(
            [duration_text(value) for value in (0, 59, 60, 3659, 3600)],
            ["0時間", "1分未満", "1分", "1時間", "1時間"],
        )
        summary = summarize(
            SCOPE_SELF, totals(NOVEMBER, work=HOUR + 30, days=1),
            totals(OCTOBER, work=HOUR, days=1), in_progress=False, generated_at=NOW,
        )
        self.assertEqual(table(summary)["work"], ("1時間", "1時間", "1分未満"))

    def test_zero_denominator_and_missing_previous_month(self):
        summary = summarize(
            SCOPE_SELF, totals(NOVEMBER, finalized=0, incomplete=2, who=1),
            totals(OCTOBER, people=0, finalized=0), in_progress=False, generated_at=NOW,
        )
        self.assertEqual(table(summary)["average"], ("算出不可", "—", "—"))
        self.assertEqual(table(summary)["incomplete"], ("2件", "—", "—"))
        self.assertTrue(summary.lacks_comparison)
        self.assertIn("未完了の勤務が2件", summary.blocked_reason)


class AnswerTests(SimpleTestCase):
    def setUp(self):
        self.summary = own_example()
        self.findings = insights.available_findings(self.summary)

    def parse(self, items):
        return insights.parse_answer(json.dumps({"items": items}), self.findings)

    def test_text_is_built_from_verified_ids_and_django_numbers(self):
        selected = self.parse([item(self.findings["work_up_days_down"])])
        self.assertEqual(insights.answer_lines(self.summary, selected), [
            "勤務日数は1日減り、実働合計は2時間増えました。1日平均は30分増えています。",
            "日別の実働を確認しましょう。",
        ])

    def test_repeated_content_is_shown_once(self):
        chosen = ["work_up_days_down", "average_up", "break_down"]
        selected = self.parse([item(self.findings[key]) for key in chosen])
        self.assertEqual(
            insights.answer_lines(self.summary, selected)[1:],
            ["休憩合計は1時間減りました。", "日別の実働を確認しましょう。"],
        )

    def test_incomplete_text_for_company(self):
        summary = company_example()
        findings = insights.available_findings(summary)
        self.assertEqual(insights.answer_lines(summary, [findings["incomplete_present"]]), [
            "2人に計3件の未完了があります。継続中の勤務が含まれるか確認してください。",
        ])

    def test_nothing_selected_is_allowed(self):
        self.assertEqual(
            insights.answer_lines(self.summary, self.parse([])), [insights.NOTHING_SELECTED]
        )

    def test_invalid_answers_are_rejected(self):
        good = item(self.findings["average_up"])
        invalid = [
            "", "分析しました", "[]", "null", '{"items": null}', '{"items": [1]}',
            '{"items": [], "items": []}', "[" * 100000,
            json.dumps({"items": [], "note": "勤務態度が良くありません"}),
            json.dumps({"items": [good] * 4}),
            json.dumps({"items": [{**good, "comment": "<b>x</b>"}]}),
            json.dumps({"items": [{**good, "evidence": "average_down"}]}),
            json.dumps({"items": [{**good, "evidence": "health_risk"}]}),
            json.dumps({"items": [{**good, "trend": "decrease"}]}),
            json.dumps({"items": [{**good, "check": "https://example.com/"}]}),
            json.dumps({"items": [{**good, "check": ["daily_work"]}]}),
        ]
        for content in invalid:
            with self.subTest(content=content[:60]), self.assertRaises(insights.InvalidAnswer):
                insights.parse_answer(content, self.findings)

    def test_month_in_progress_offers_no_comparison(self):
        findings = insights.available_findings(own_example(in_progress=True))
        self.assertEqual(list(findings), ["month_overview"])


# ------------------------------------------------------------
# テスト用の Ollama
# ------------------------------------------------------------


class FakeOllama:
    """/api/status・/api/tags・/api/chat だけを返す。受け取った内容を requests に残す。"""

    def __init__(self):
        self.requests = []
        self.cloud_disabled = True
        self.models = [{"name": MODEL, "digest": DIGEST}]
        self.answer = None  # None なら、渡された候補の先頭を選ぶ
        self.reply = {}
        self.status = 200
        self.on_chat = lambda: None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                fake.requests.append((self.path, None, dict(self.headers)))
                self.send({
                    "/api/status": {"cloud": {"disabled": fake.cloud_disabled}},
                    "/api/tags": {"models": fake.models},
                }[self.path])

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append((self.path, body, dict(self.headers)))
                fake.on_chat()
                content = fake.answer
                if content is None:
                    first = json.loads(body["messages"][1]["content"])["findings"][0]
                    first.pop("priority", None)
                    content = json.dumps({"items": [first]})
                self.send({
                    "model": body["model"], "done": True, "done_reason": "stop",
                    "message": {"role": "assistant", "content": content}, **fake.reply,
                })

            def send(self, value):
                data = json.dumps(value).encode()
                try:
                    self.send_response(fake.status)
                    if fake.status == 302:
                        self.send_header("Location", "http://example.com/")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # 中止で接続が切れた場合

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    @property
    def chats(self):
        return [body for path, body, _headers in self.requests if path == "/api/chat"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FakeOllamaMixin:
    def setUp(self):
        super().setUp()
        self.fake = FakeOllama()
        self.addCleanup(self.fake.close)
        patcher = mock.patch.object(ollama, "PORT", self.fake.port)
        patcher.start()
        self.addCleanup(patcher.stop)
        logger = logging.getLogger("django.request")
        self.addCleanup(logger.setLevel, logger.level)
        logger.setLevel(logging.ERROR)


@override_settings(**ENABLED)
class OllamaClientTests(FakeOllamaMixin, SimpleTestCase):
    def generate(self, seconds=5):
        summary = own_example()
        findings = insights.available_findings(summary)
        return ollama.generate(
            insights.build_messages(summary, findings), insights.answer_schema(findings),
            ollama.Cancellation(seconds),
        )

    def assert_code(self, code, **options):
        with self.assertRaises(ollama.OllamaError) as caught:
            self.generate(**options)
        self.assertEqual(caught.exception.code, code)

    def test_destination_is_fixed_to_this_pc(self):
        self.assertEqual(ollama.HOST, "127.0.0.1")
        source = (settings.BASE_DIR / "analysis" / "ollama.py").read_text(encoding="utf-8")
        self.assertIn("\nPORT = 11434\n", source)
        self.assertNotIn("environ", source)

    def test_proxy_settings_are_ignored_and_no_credentials_are_sent(self):
        with mock.patch.dict("os.environ", {
            "HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9",
            "OLLAMA_API_KEY": "secret-key", "OLLAMA_HOST": "http://example.com",
        }):
            self.generate()
        self.assertEqual(
            [path for path, _body, _headers in self.fake.requests],
            ["/api/status", "/api/tags", "/api/chat"],
        )
        self.assertNotIn("secret-key", str(self.fake.requests))
        self.assertNotIn("Authorization", str(self.fake.requests))
        body = self.fake.chats[0]
        self.assertNotIn("tools", body)
        self.assertEqual((body["model"], body["stream"], body["think"]), (MODEL, False, False))

    def test_cloud_must_be_disabled(self):
        for value in (False, None, "true"):
            with self.subTest(value=value):
                self.fake.cloud_disabled = value
                self.assert_code(ollama.SETUP)
        self.assertEqual(self.fake.chats, [])

    def test_only_the_registered_local_model_is_used(self):
        for models in (
            [], [{"name": MODEL, "digest": "b" * 64}], [{"name": "qwen3:4b", "digest": DIGEST}],
            [{"name": MODEL, "digest": DIGEST, "remote_host": "https://ollama.com"}],
        ):
            with self.subTest(models=models):
                self.fake.models = models
                self.assert_code(ollama.SETUP)
        self.assertEqual(self.fake.chats, [])

    def test_unregistered_or_cloud_model_names(self):
        for name, digest in (
            ("", ""), (MODEL, ""), (MODEL, "a" * 12), ("qwen3-coder:480b-cloud", DIGEST),
            ("http://example.com", DIGEST),
        ):
            with self.subTest(name=name, digest=digest), self.settings(
                AI_ANALYSIS_MODEL=name, AI_ANALYSIS_MODEL_DIGEST=digest
            ):
                self.assertFalse(ollama.is_configured())
                self.assert_code(ollama.SETUP)
        self.assertEqual(self.fake.requests, [])

    def test_redirect_is_not_followed(self):
        self.fake.status = 302
        self.assert_code(ollama.STOPPED)
        self.assertEqual(len(self.fake.requests), 1)

    def test_unexpected_replies(self):
        for reply in (
            {"model": "other:1b"}, {"done": False}, {"done_reason": "length"}, {"message": None},
            {"message": {"content": "{}", "tool_calls": [{"function": {"name": "x"}}]}},
            {"padding": "x" * ollama.MAX_RESPONSE_BYTES},
        ):
            with self.subTest(reply=str(reply)[:50]):
                self.fake.reply = reply
                self.assert_code(ollama.INVALID)

    def test_not_running(self):
        self.fake.close()
        with mock.patch.object(ollama, "CONNECT_TIMEOUT", 0.3):
            self.assert_code(ollama.STOPPED)

    def test_time_limit(self):
        self.assertEqual(settings.AI_ANALYSIS_TIMEOUT_SECONDS, 60)
        released = threading.Event()
        self.addCleanup(released.set)
        self.fake.on_chat = lambda: released.wait(5)
        started = time.monotonic()
        self.assert_code(ollama.TIMEOUT, seconds=0.5)
        self.assertLess(time.monotonic() - started, 3)

    def test_cancel_stops_waiting(self):
        released = threading.Event()
        self.addCleanup(released.set)
        control = ollama.Cancellation(20)

        def cancel_during_generation():
            control.cancel()
            released.wait(5)

        self.fake.on_chat = cancel_during_generation
        started = time.monotonic()
        with self.assertRaises(ollama.OllamaError) as caught:
            ollama.generate([{}, {"content": '{"findings": [{}]}'}], {}, control)
        self.assertEqual(caught.exception.code, ollama.CANCELLED)
        self.assertLess(time.monotonic() - started, 3)

    def test_only_one_run_on_this_pc(self):
        with runner.single_run():
            with self.assertRaises(runner.AnalysisError) as caught, runner.single_run():
                self.fail("2件目を始められないこと")
            self.assertEqual(caught.exception.code, runner.BUSY)
        with runner.single_run():
            pass


# ------------------------------------------------------------
# DB を使う集計・画面・実行
# ------------------------------------------------------------


class AnalysisTestCase(FakeOllamaMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.employee = cls.make_employee("10001", "佐藤", "健一")
        cls.admin = cls.make_employee("10002", "高橋", "直樹", is_business_admin=True)

    @staticmethod
    def make_employee(number, last_name="架空", first_name="社員", *, hire=date(2026, 1, 1),
                      leave=None, **fields):
        employee = get_user_model().objects.create_user(
            employee_number=number, password="Analysis_2026!", last_name=last_name,
            first_name=first_name, must_change_password=False, **fields,
        )
        EmploymentInfo.objects.update_or_create(
            employee=employee, defaults={"hire_date": hire, "leave_date": leave}
        )
        return get_user_model().objects.get(pk=employee.pk)

    @staticmethod
    def work(employee, day, hours=8, *, start=9, breaks=((180, 60),), status="completed"):
        """実働 hours 時間の勤務を作る。breaks は（出勤からの分, 長さの分）。"""
        clock_in = datetime(day.year, day.month, day.day, start, tzinfo=JST)
        rest = sum(length for _offset, length in breaks)
        done = status == "completed"
        session = WorkSession.objects.create(
            employee=employee, work_date=day, status=status,
            clock_in_at=None if status == "no_record" else clock_in,
            clock_out_at=clock_in + timedelta(hours=hours, minutes=rest) if done else None,
        )
        for offset, length in breaks if done else ():
            begin = clock_in + timedelta(minutes=offset)
            BreakInterval.objects.create(
                work_session=session, started_at=begin, ended_at=begin + timedelta(minutes=length)
            )
        return session

    def setUp(self):
        super().setUp()
        patcher = mock.patch("django.utils.timezone.now", return_value=NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

    def own(self, month=NOVEMBER):
        return build_summary(SCOPE_SELF, month, employee=self.employee)

    def sample_months(self):
        for number in range(1, 20):
            self.work(self.employee, NOVEMBER.replace(day=number), 8)
        for number in range(1, 21):
            self.work(self.employee, OCTOBER.replace(day=number), 7.5)

    def run_own(self, month=NOVEMBER, *, summary=None, client=None, **values):
        summary = summary or self.own(month)
        return (client or self.client).post(reverse("analysis:run"), {
            "month": month.strftime("%Y-%m"), "token": summary.token, "run_id": uuid.uuid4().hex,
            **values,
        }, headers={"accept": "application/json"})

    def run_admin(self, scope=SCOPE_ALL, month=NOVEMBER, employee=None, **values):
        summary = build_summary(scope, month, employee=employee)
        return self.client.post(reverse("management:ai_analysis_run"), {
            "month": month.strftime("%Y-%m"), "token": summary.token, "scope": scope,
            "run_id": uuid.uuid4().hex, **({"employee": employee.pk} if employee else {}), **values,
        }, headers={"accept": "application/json"})


class SummaryDataTests(AnalysisTestCase):
    def test_own_example_from_records(self):
        self.sample_months()
        self.assertEqual(table(self.own()), table(own_example()))

    def test_records_that_count_and_do_not_count(self):
        day = NOVEMBER.replace
        self.work(self.employee, day(day=30), 8, start=22)  # 夜勤は出勤日の月
        self.work(self.employee, day(day=2), 7, breaks=((60, 30), (180, 45)))
        self.work(self.employee, day(day=3), 0, breaks=())  # 0時間も1日
        self.work(self.employee, day(day=4), status="working")
        self.work(self.employee, day(day=5), status="no_record")  # 全取消・移動元
        current = self.own().current
        self.assertEqual(
            (current.work_seconds, current.break_seconds, current.completed_days),
            (15 * HOUR, 135 * 60, 3),
        )
        self.assertEqual((current.incomplete_count, current.incomplete_people), (1, 1))
        report = build_monthly_report(self.employee, NOVEMBER)
        self.assertEqual(
            (report.total_work_seconds, report.total_break_seconds, report.incomplete_count),
            (current.work_seconds, current.break_seconds, current.incomplete_count),
        )

    def test_finalized_month_uses_the_closing_and_pending_requests_are_ignored(self):
        self.work(self.employee, NOVEMBER, 8)
        MonthlyClosing.objects.create(
            employee=self.employee, target_month=NOVEMBER, status="finalized", version=2,
            finalized_by=self.admin, finalized_at=NOW, snapshot={
                "hire_date": "2026-01-01", "leave_date": None, "work_seconds": 100 * HOUR,
                "break_seconds": 10 * HOUR, "recorded_days": 10, "incomplete_count": 0,
            },
        )
        summary = self.own()
        self.assertTrue(summary.current.is_finalized)
        self.assertEqual(table(summary)["average"][0], "10時間")
        MonthlyClosing.objects.update(status="reopened", version=3)
        reopened = self.own()
        self.assertEqual(table(reopened)["work"][0], "8時間")
        self.assertNotEqual(reopened.token, summary.token)

        CorrectionRequest.objects.create(
            employee=self.employee, requested_by=self.employee, work_date=NOVEMBER,
            reason="架空の理由", proposal={"kind": "cancel"},
        )
        self.assertEqual(self.own().token, reopened.token)

    def test_company_totals_include_everyone_employed_in_the_month(self):
        people = [self.make_employee(f"2{number:04d}") for number in range(26)]
        stopped = self.make_employee("30001", is_active=False)
        left = self.make_employee("30002", leave=date(2026, 11, 1))
        self.make_employee("30003", leave=date(2026, 10, 31))
        self.make_employee("30004", hire=date(2026, 12, 1))
        technical = self.make_employee("30005", is_staff=True)
        for person in [*people, stopped, left, technical]:
            self.work(person, NOVEMBER, 8)
        with self.assertNumQueries(7):
            summary = build_summary(SCOPE_ALL, NOVEMBER)
        # 26人・停止中・当月退社・業務管理者・一般社員
        self.assertEqual(summary.current.people, 30)
        self.assertEqual(summary.current.completed_days, 28)
        self.assertEqual(summary.current.work_seconds, 28 * 8 * HOUR)
        # 10月は、10月末に退社した1人を加える
        self.assertEqual(summary.previous.people, 31)


@override_settings(**ENABLED)
class OwnAnalysisTests(AnalysisTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.employee)

    def test_page_and_result(self):
        self.sample_months()
        page = self.client.get(reverse("analysis:own"), {"month": "2026-11"})
        for text in ("自分のAI勤怠分析", "152時間", "2時間増", "7時間30分", "2026/12/25 16:00",
                     "このPCで分析します", "?month=2026-10", "?month=2026-12"):
            self.assertContains(page, text)
        self.assertContains(page, f'href="{reverse("attendance:monthly")}?month=2026-11"')
        self.assertEqual(self.fake.requests, [])  # 開いただけでは Ollama に接続しない

        response = self.run_own()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"lines": [
            "勤務日数は1日減り、実働合計は2時間増えました。1日平均は30分増えています。",
            "日別の実働を確認しましょう。",
        ]})
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(len(self.fake.chats), 1)

    def test_only_aggregates_are_sent_and_nothing_is_stored(self):
        secret = self.make_employee("77777", "機密姓", "機密名")
        self.work(secret, NOVEMBER)
        self.client.force_login(secret)
        self.fake.answer = json.dumps({"items": [], "note": "回答の目印"})
        with self.assertLogs("attendance", "DEBUG") as logs:
            logging.getLogger("attendance").debug("開始")
            response = self.run_own(
                summary=build_summary(SCOPE_SELF, NOVEMBER, employee=secret)
            )
        self.assertEqual(response.json()["code"], ollama.INVALID)
        sent = json.dumps(self.fake.chats, ensure_ascii=False)
        for value in ("77777", "機密", "2026-11-01", "employee"):
            self.assertNotIn(value, sent)
        payload = json.loads(self.fake.chats[0]["messages"][1]["content"])
        self.assertEqual(set(payload), {
            "month", "previous_month", "in_progress", "comparable", "current", "previous",
            "findings",
        })
        log = AuditLog.objects.get(action=AuditLog.Action.AI_ANALYSIS)
        self.assertEqual(
            set(log.details), {"scope", "target_month", "model", "result", "duration_seconds"}
        )
        self.assertEqual((log.before_data, log.after_data, log.reason), ({}, {}, ""))
        self.assertNotIn("回答の目印", f"{logs.output}{log.details}{response.content.decode()}")

    def test_month_in_progress_and_future_month(self):
        self.work(self.employee, DECEMBER)
        page = self.client.get(reverse("analysis:own"))
        self.assertContains(page, "今月は途中経過のため、前月との差は表示していません。")
        self.assertContains(page, "12月（途中経過）")
        self.assertNotContains(page, "前月差")
        self.assertNotContains(page, "?month=2027-01")
        self.assertEqual(self.run_own(DECEMBER).status_code, 200)

        self.assertEqual(
            self.client.get(reverse("analysis:own"), {"month": "2027-01"}).status_code, 400
        )
        self.assertEqual(self.run_own(date(2027, 1, 1)).status_code, 400)

    def test_ai_is_not_called_without_completed_work(self):
        self.assertContains(
            self.client.get(reverse("analysis:own"), {"month": "2026-11"}),
            "11月の勤務記録がないため、分析できません。",
        )
        self.assertEqual(self.run_own().json()["code"], runner.NO_DATA)
        self.work(self.employee, NOVEMBER, status="working")
        self.assertIn("未完了の勤務が1件あります", self.run_own().json()["message"])
        self.assertEqual(self.fake.requests, [])
        self.assertFalse(AuditLog.objects.filter(action="ai_analysis").exists())

    def test_other_people_cannot_be_specified(self):
        self.work(self.employee, NOVEMBER)
        page = self.client.get(reverse("analysis:own"), {"employee": self.admin.pk})
        self.assertEqual(page.status_code, 403)
        self.assertEqual(self.run_own(employee=self.admin.pk).status_code, 403)
        self.assertEqual(self.fake.requests, [])

    def test_accounts_that_cannot_use_it(self):
        self.work(self.employee, NOVEMBER)
        token = self.own()
        technical = self.make_employee("90001", is_staff=True)
        self.client.force_login(technical)
        self.assertEqual(self.client.get(reverse("analysis:own")).status_code, 403)
        self.assertEqual(self.run_own(summary=token).status_code, 403)

        first = self.make_employee("90002")
        get_user_model().objects.filter(pk=first.pk).update(must_change_password=True)
        self.client.force_login(first)
        self.assertRedirects(
            self.client.get(reverse("analysis:own")), reverse("accounts:password_change")
        )
        self.assertEqual(self.run_own(summary=token).status_code, 403)

        self.client.force_login(self.employee)
        get_user_model().objects.filter(pk=self.employee.pk).update(is_active=False)
        self.assertEqual(self.run_own(summary=token).status_code, 403)

        # QR 打刻の画面を開いただけの、未ログインの利用者
        self.client.logout()
        self.client.get(reverse("idcards:reception"))
        self.assertEqual(self.client.get(reverse("analysis:own")).status_code, 302)
        self.assertEqual(self.run_own(summary=token).status_code, 403)
        self.assertEqual(self.fake.requests, [])

    def test_csrf_and_method(self):
        client = self.client_class(enforce_csrf_checks=True)
        client.force_login(self.employee)
        self.assertEqual(self.run_own(client=client).status_code, 403)
        self.assertEqual(self.client.get(reverse("analysis:run")).status_code, 405)
        self.assertEqual(self.fake.requests, [])

    def test_result_is_discarded_when_something_changes_during_generation(self):
        session = self.work(self.employee, NOVEMBER)
        people = get_user_model().objects.filter(pk=self.employee.pk)

        def change_work():
            session.version += 1
            session.save()

        cases = {
            runner.STALE: (change_work, lambda: None),
            runner.FORBIDDEN: (
                lambda: people.update(is_active=False), lambda: people.update(is_active=True),
            ),
        }
        for code, (change, restore) in cases.items():
            with self.subTest(code=code), mock.patch.object(
                ollama, "generate", side_effect=lambda *args, change=change: (change(), '{"items": []}')[1]
            ):
                response = self.run_own()
                self.assertEqual(response.json()["code"], code)
                self.assertNotIn("lines", response.json())
            restore()

        with mock.patch.object(
            ollama, "generate", side_effect=lambda *args: (self.client.logout(), '{"items": []}')[1]
        ):
            self.assertEqual(self.run_own().json()["code"], runner.FORBIDDEN)
        self.assertEqual(
            set(AuditLog.objects.filter(action="ai_analysis").values_list("details__result", flat=True)),
            {"失敗"},
        )

    def test_displayed_table_must_be_current(self):
        self.work(self.employee, NOVEMBER)
        displayed = self.own()
        self.work(self.employee, NOVEMBER.replace(day=2))
        response = self.run_own(summary=displayed)
        self.assertEqual((response.json()["code"], response.json()["action"]), ("stale", "reload"))
        self.assertEqual(self.fake.requests, [])

    def test_busy_and_cancel(self):
        self.work(self.employee, NOVEMBER)
        with runner.single_run():
            self.assertEqual(self.run_own().json()["code"], runner.BUSY)
        self.assertEqual(self.fake.requests, [])

        run_id = uuid.uuid4()
        other = self.client_class()
        other.force_login(self.admin)

        def cancel_while_generating(*args):
            url = reverse("analysis:cancel")
            self.assertEqual(other.post(url, {"run_id": run_id}).json(), {"cancelled": False})
            self.assertEqual(self.client.post(url, {"run_id": run_id}).json(), {"cancelled": True})
            # 中止しても、処理が終わるまでは次を始めない
            self.assertEqual(self.run_own().json()["code"], runner.BUSY)
            return '{"items": []}'

        with mock.patch.object(ollama, "generate", side_effect=cancel_while_generating):
            response = self.run_own(run_id=run_id.hex)
        self.assertEqual(response.json()["code"], ollama.CANCELLED)
        self.assertEqual(AuditLog.objects.get(action="ai_analysis").details["result"], "中止")
        self.assertEqual(self.run_own().status_code, 200)

    def test_attendance_data_is_not_changed(self):
        self.sample_months()

        def state():
            return [
                list(model.objects.order_by("pk").values())
                for model in (WorkSession, BreakInterval, CorrectionRequest, MonthlyClosing)
            ]

        before = state()
        self.assertEqual(self.run_own().status_code, 200)
        self.assertEqual(state(), before)

    def test_no_transaction_is_open_during_generation(self):
        """生成中に書き込みロックを持たない（打刻を待たせない）。"""
        self.work(self.employee, NOVEMBER)
        from django.db import connection
        depth = len(connection.savepoint_ids)

        def check(*args):
            self.assertEqual(len(connection.savepoint_ids), depth)
            return '{"items": []}'

        with mock.patch.object(ollama, "generate", side_effect=check):
            self.assertEqual(self.run_own().status_code, 200)

    @override_settings(AI_ANALYSIS_ENABLED=False)
    def test_disabled_until_setup_is_finished(self):
        self.work(self.employee, NOVEMBER)
        page = self.client.get(reverse("analysis:own"), {"month": "2026-11"})
        self.assertContains(page, "このPCでOllamaの設定が完了していません。")
        self.assertContains(page, f'{reverse("accounts:guide")}#ai-setup')
        self.assertContains(self.client.get(reverse("accounts:guide")), 'id="ai-setup"')
        self.assertContains(page, "8時間")
        response = self.run_own()
        self.assertEqual((response.json()["code"], response.json()["action"]), ("setup", "setup"))
        self.assertEqual(self.fake.requests, [])

    def test_page_uses_only_assets_on_this_pc(self):
        page = self.client.get(reverse("analysis:own")).content.decode()
        self.assertIn('data-assets="local"', page)
        self.assertNotIn("https://", page)
        self.assertNotIn("http://", page)
        css = settings.BASE_DIR / "static"
        for name in ("css/local-fonts.css", "vendor/fontawesome/css/solid.min.css"):
            self.assertNotIn("url(http", (css / name).read_text(encoding="utf-8"))
        # ほかの画面は、これまで通り Google Fonts と CDN を使う（09章）
        self.assertContains(self.client.get(reverse("attendance:home")), "fonts.googleapis.com")


@override_settings(**ENABLED)
class AdminAnalysisTests(AnalysisTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.work(self.employee, NOVEMBER)

    def test_all_employees_is_the_default(self):
        page = self.client.get(reverse("management:ai_analysis"), {"month": "2026-11"})
        self.assertContains(page, "対象人数")
        self.assertContains(page, "11月の確定状況")
        self.assertContains(page, f'{reverse("management:attendance_list")}?month=2026-11')
        self.assertEqual(self.run_admin().status_code, 200)
        self.assertEqual(len(self.fake.chats), 1)

    def test_individual(self):
        url = reverse("management:ai_analysis")
        self.assertContains(self.client.get(url, {"scope": "individual"}), "対象社員を選んで")
        page = self.client.get(
            url, {"scope": "individual", "employee": self.employee.pk, "month": "2026-11"}
        )
        self.assertContains(page, "佐藤 健一（10001）")
        self.assertContains(
            page, reverse("management:employee_month", args=[self.employee.pk, 2026, 11])
        )
        self.assertContains(page, f"scope=individual&amp;employee={self.employee.pk}&amp;month=2026-10")
        self.assertEqual(self.run_admin(SCOPE_INDIVIDUAL, employee=self.employee).status_code, 200)
        self.assertNotIn("佐藤", json.dumps(self.fake.chats, ensure_ascii=False))

        technical = self.make_employee("90001", is_staff=True)
        for value in (technical.pk, "", "abc", "9" * 30):
            with self.subTest(value=value):
                response = self.client.post(reverse("management:ai_analysis_run"), {
                    "scope": "individual", "employee": value, "month": "2026-11",
                    "run_id": uuid.uuid4().hex, "token": "x",
                })
                self.assertEqual(response.status_code, 400)

    def test_employee_cannot_use_it(self):
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(reverse("management:ai_analysis")).status_code, 403)
        self.assertEqual(self.run_admin().status_code, 403)
        self.assertEqual(self.fake.requests, [])
        self.assertNotContains(
            self.client.get(reverse("attendance:home")), reverse("management:ai_analysis")
        )

    def test_role_removed_during_generation(self):
        people = get_user_model().objects.filter(pk=self.admin.pk)
        with mock.patch.object(
            ollama, "generate",
            side_effect=lambda *args: (
                people.update(is_business_admin=False), '{"items": []}'
            )[1],
        ):
            response = self.run_admin()
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("lines", response.json())

    def test_history_shows_only_the_required_items(self):
        self.run_admin()
        self.run_admin(SCOPE_INDIVIDUAL, employee=self.employee)
        AuditLog.objects.filter(action="ai_analysis").update(occurred_at=NOW)
        page = self.client.get(reverse("management:audit_history"), {"action": "ai_analysis"})
        self.assertContains(page, "AI勤怠分析の実行履歴")
        for text in ("全社員", "社員別", "2026年11月", "成功", "1秒", MODEL, "高橋 直樹"):
            self.assertContains(page, text)
        self.assertContains(page, f"<dd>{self.employee.pk}</dd>")
        self.assertNotContains(page, "佐藤")
        log = AuditLog.objects.filter(action="ai_analysis").first()
        detail = self.client.get(reverse("management:audit_detail", args=[log.pk]))
        self.assertContains(detail, "所要時間")
        self.assertNotContains(detail, "その他の項目")
