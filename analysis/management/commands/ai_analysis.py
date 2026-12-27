"""AI勤怠分析の準備を確かめるコマンド（要件定義書 29章）。

  python manage.py ai_analysis status  クラウド機能の状態と、登録できるモデルを表示する
  python manage.py ai_analysis trial   架空の集計だけで試し、待ち時間と表示文を確認する

初めて動かす PC では、GPU の準備などで最初の1回だけ数分かかることがある。trial は、その準備を
済ませてから、画面と同じ制限時間（60秒）で測り直す。

どちらも DB の勤怠を読まず、同じPCの Ollama とだけ通信する。モデルの取得や設定の変更はしない。
"""

import time
from datetime import date

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from ... import insights, ollama
from ...summary import SCOPE_ALL, SCOPE_SELF, MonthTotals, summarize

HOUR = 3600
FIRST_RUN_SECONDS = 300


def trial_summaries():
    """要件定義書 28章の架空データ（本人・全社員）。"""

    november, october = date(2026, 11, 1), date(2026, 10, 1)
    yield "本人", summarize(
        SCOPE_SELF,
        MonthTotals(november, 1, 1, 152 * HOUR, 19 * HOUR, 19),
        MonthTotals(october, 1, 1, 150 * HOUR, 20 * HOUR, 20),
        in_progress=False, generated_at=timezone.now(),
    )
    yield "全社員", summarize(
        SCOPE_ALL,
        MonthTotals(november, 10, 8, 1350 * HOUR, 180 * HOUR, 180, 3, 2),
        MonthTotals(october, 10, 10, 1425 * HOUR, 190 * HOUR, 190),
        in_progress=False, generated_at=timezone.now(),
    )


class Command(BaseCommand):
    help = "AI勤怠分析の準備（Ollama とモデル）を確認します。"

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["status", "trial"])

    def handle(self, *args, **options):
        try:
            if options["action"] == "status":
                self.show_status()
            else:
                self.run_trial()
        except ollama.OllamaError as exc:
            raise CommandError(str(exc)) from None

    def show_status(self):
        control = ollama.Cancellation(10)
        disabled = ollama.cloud_is_disabled(control)
        self.stdout.write(
            "クラウド機能：無効（ローカル専用）" if disabled else
            "クラウド機能：有効、または確認できません。"
            "ユーザー環境変数 OLLAMA_NO_CLOUD を 1 にし、Ollama を起動し直してください。"
        )
        models = ollama.installed_models(control)
        if not models:
            self.stdout.write("モデル：ありません。ollama pull qwen3:1.7b で取得してください。")
        for name, digest in sorted(models.items()):
            self.stdout.write(f"\n.env に登録する内容（{name}）")
            self.stdout.write(f"AI_ANALYSIS_MODEL={name}\nAI_ANALYSIS_MODEL_DIGEST={digest}")
        registered = ollama.registered_model()
        matches = bool(registered) and models.get(registered[0]) == registered[1]
        self.stdout.write(f"\n登録済みのモデル：{'一致しています' if matches else '未登録、または一致しません'}")
        self.stdout.write(f"AI勤怠分析：{'有効' if settings.AI_ANALYSIS_ENABLED else '無効'}")

    def run_trial(self):
        if ollama.registered_model() is None:
            raise CommandError(
                ".env に AI_ANALYSIS_MODEL と AI_ANALYSIS_MODEL_DIGEST を登録してください"
                "（python manage.py ai_analysis status で確認できます）。"
            )
        self.stdout.write("初回の準備を含めて試しています。数分かかることがあります。")
        summaries = list(trial_summaries())
        self.try_once("初回・本人", summaries[0][1], FIRST_RUN_SECONDS)
        for label, summary in summaries:
            self.try_once(label, summary, settings.AI_ANALYSIS_TIMEOUT_SECONDS)
        self.stdout.write("\n架空データの試験に成功しました。")

    def try_once(self, label, summary, limit):
        findings = insights.available_findings(summary)
        started = time.monotonic()
        content = ollama.generate(
            insights.build_messages(summary, findings), insights.answer_schema(findings),
            ollama.Cancellation(limit),
        )
        seconds = time.monotonic() - started
        try:
            selected = insights.parse_answer(content, findings)
        except insights.InvalidAnswer as exc:
            raise CommandError(f"{label}：回答が検査に合いません（{exc}）") from None
        self.stdout.write(f"\n[{label}] {seconds:.1f}秒")
        for line in insights.answer_lines(summary, selected):
            self.stdout.write(f"  {line}")
