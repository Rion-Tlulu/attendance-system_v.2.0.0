"""社員別勤怠分析（23章 F15）。

- AnalysisReference：分析用参照情報（所定情報・確認済みの欠勤・免除・承認済み残業）。
  既存の勤怠記録・月次確定・CSV には影響させない。
- AnalysisRun：AI 分析の実行（開発・検証環境の架空データのみ）。
- AiQuota：Gemini 無料枠の日次利用枠（米国太平洋時間の日付で区切る）。
- AiSettings：A13 で変更できる設定（環境変数で許可された範囲内だけ）。
"""

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class AnalysisReference(models.Model):
    """社員・勤務日ごとの分析用参照情報。見直すたびに版を上げ、前後の値を監査に残す。"""

    class Basis(models.TextChoices):
        SCHEDULE = "schedule", "勤務表"
        DOCUMENT = "document", "届出・書類"
        CONFIRMED = "confirmed", "本人・上長への確認"
        OTHER = "other", "その他"

    employee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="analysis_references", verbose_name="社員",
    )
    work_date = models.DateField("勤務日")
    is_scheduled = models.BooleanField("所定出勤日", default=True)
    scheduled_start = models.TimeField("所定開始", null=True, blank=True)
    scheduled_end = models.TimeField("所定終了", null=True, blank=True)
    scheduled_work_seconds = models.PositiveIntegerField("所定実働（秒）", null=True, blank=True)
    confirmed_absence = models.BooleanField("確認済みの欠勤", default=False)
    exempted = models.BooleanField("遅刻・早退の免除", default=False)
    approved_overtime_seconds = models.PositiveIntegerField("承認済み残業（秒）", null=True, blank=True)
    basis = models.CharField("根拠種別", max_length=20, choices=Basis.choices)
    version = models.PositiveIntegerField("版", default=1)
    reason = models.CharField("理由", max_length=500)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="+", verbose_name="確認者",
    )
    confirmed_at = models.DateTimeField("確認日時", default=timezone.now)

    class Meta:
        verbose_name = "分析用参照情報"
        verbose_name_plural = "分析用参照情報"
        ordering = ["employee_id", "work_date"]
        constraints = [
            models.UniqueConstraint(fields=["employee", "work_date"], name="unique_analysis_reference_day"),
        ]

    def __str__(self):
        return f"{self.employee_id} {self.work_date} v{self.version}"


class AnalysisRun(models.Model):
    """AI 分析の 1 回の試行。受付時に試行 ID と 15 秒の期限を記録する。"""

    class Status(models.TextChoices):
        PENDING = "pending", "処理中"
        SUCCEEDED = "succeeded", "成功"
        FAILED = "failed", "通信失敗"
        TIMEOUT = "timeout", "タイムアウト"
        INVALID = "invalid", "不正な応答"
        LIMITED = "limited", "上限到達"
        REJECTED = "rejected", "送信拒否"

    class Audience(models.TextChoices):
        EMPLOYEE = "employee", "本人画面（E04）"
        ADMIN = "admin", "管理者画面（A11）"

    attempt_id = models.UUIDField("試行ID", default=uuid.uuid4, unique=True, editable=False)
    employee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="analysis_runs", verbose_name="対象社員",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="+", verbose_name="実行者",
    )
    period_kind = models.CharField("期間の種類", max_length=20)
    period_start = models.DateField("期間の開始")
    period_end = models.DateField("期間の終了")
    fingerprint = models.CharField("参照版ハッシュ", max_length=64)
    reference_label = models.CharField("参照版", max_length=300, blank=True)
    environment = models.CharField("環境区分", max_length=20)
    data_mode = models.CharField("データ区分", max_length=20)
    audience = models.CharField("公開範囲", max_length=10, choices=Audience.choices)
    model_name = models.CharField("モデル", max_length=60)
    prompt_version = models.CharField("指示の版", max_length=20)
    status = models.CharField("状態", max_length=10, choices=Status.choices, default=Status.PENDING)
    error_kind = models.CharField("エラー分類", max_length=40, blank=True)
    accepted_at = models.DateTimeField("受付日時", default=timezone.now)
    deadline = models.DateTimeField("期限")
    sent_at = models.DateTimeField("送信日時", null=True, blank=True)
    completed_at = models.DateTimeField("完了日時", null=True, blank=True)
    result = models.JSONField("結果", default=dict, blank=True)
    result_deleted_at = models.DateTimeField("本文の削除日時", null=True, blank=True)

    class Meta:
        verbose_name = "AI 分析の実行"
        verbose_name_plural = "AI 分析の実行"
        ordering = ["-accepted_at", "-pk"]
        indexes = [
            models.Index(fields=["employee", "fingerprint", "status"], name="analysis_run_reuse_idx"),
        ]


class AiQuota(models.Model):
    """日次利用枠の 1 件。外部送信の前に仮確保し、送信したら計上する。"""

    class State(models.TextChoices):
        RESERVED = "reserved", "仮確保"
        SENT = "sent", "送信済み（計上）"
        UNKNOWN = "unknown", "送信有無が不明"
        RELEASED = "released", "取消（枠を戻した）"

    attempt_id = models.UUIDField("試行ID", unique=True)
    environment = models.CharField("環境区分", max_length=20)
    quota_day = models.DateField("日次の区切り（米国太平洋時間）")
    state = models.CharField("状態", max_length=10, choices=State.choices, default=State.RESERVED)
    purpose = models.CharField("用途", max_length=20, default="analysis")
    created_at = models.DateTimeField("作成日時", default=timezone.now)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        verbose_name = "AI 利用枠"
        verbose_name_plural = "AI 利用枠"
        indexes = [models.Index(fields=["environment", "quota_day", "state"], name="ai_quota_day_idx")]


class AiSettings(models.Model):
    """A13 で変更できる設定。環境変数の許可（AI_ANALYSIS_ENABLED 等）を超えて有効にはできない。"""

    enabled = models.BooleanField("AI 分析を使う", default=False)
    model_name = models.CharField("モデル", max_length=60, blank=True)
    daily_limit = models.PositiveIntegerField("日次上限", null=True, blank=True)
    last_error = models.CharField("直近のエラー", max_length=200, blank=True)
    last_error_at = models.DateTimeField("直近のエラー日時", null=True, blank=True)
    last_test_at = models.DateTimeField("直近の接続テスト", null=True, blank=True)
    last_test_ok = models.BooleanField("接続テストの結果", null=True, blank=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        verbose_name = "AI 機能設定"
        verbose_name_plural = "AI 機能設定"

    @classmethod
    def current(cls):
        state = cls.objects.filter(pk=1).first()
        return state or cls(pk=1)
