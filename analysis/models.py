"""社員ごとの勤怠分析のデータ（要件定義書 v2.0.0 の23章）。勤怠記録・月次確定・CSV は変更しない。"""

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class AnalysisReference(models.Model):
    """分析用参照情報。遅刻・早退・欠勤・残業の参考値だけに使う。"""

    class Absence(models.TextChoices):
        NONE = "", "なし"
        CONFIRMED = "confirmed", "確認済みの欠勤"

    class Source(models.TextChoices):
        SCHEDULE = "schedule", "勤務予定表"
        LEAVE = "leave", "休暇・欠勤の管理資料"
        OVERTIME = "overtime", "残業の承認資料"
        OTHER = "other", "その他の確認資料"

    employee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="analysis_references",
        verbose_name="社員",
    )
    work_date = models.DateField("勤務日")
    is_workday = models.BooleanField("所定出勤日")
    scheduled_start = models.TimeField("所定開始", null=True, blank=True)
    scheduled_end = models.TimeField("所定終了", null=True, blank=True)
    scheduled_seconds = models.PositiveIntegerField("所定実働（秒）", null=True, blank=True)
    absence = models.CharField("欠勤", max_length=20, choices=Absence.choices, blank=True, default="")
    is_exempt = models.BooleanField("遅刻・早退の免除", default=False)
    approved_overtime_seconds = models.PositiveIntegerField("承認済み残業（秒）", default=0)
    source = models.CharField("入力元", max_length=20, choices=Source.choices)
    version = models.PositiveIntegerField("版", default=1)
    reason = models.CharField("理由", max_length=500)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", verbose_name="確認者",
    )
    confirmed_at = models.DateTimeField("確認日時", default=timezone.now)

    class Meta:
        verbose_name = "分析用参照情報"
        verbose_name_plural = "分析用参照情報"
        ordering = ["work_date"]
        constraints = [
            models.UniqueConstraint(
                fields=["employee", "work_date"], name="unique_analysis_reference_per_day",
            ),
        ]

    def __str__(self):
        return f"{self.employee_id} / {self.work_date} / 版{self.version}"


class SyntheticEmployee(models.Model):
    """架空データであることを、サーバー側の手順（運用コマンド）で確認した社員。"""

    employee = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="synthetic_mark",
        verbose_name="社員",
    )
    confirmed_at = models.DateTimeField("確認日時", default=timezone.now)
    reason = models.CharField("確認した内容", max_length=500)

    class Meta:
        verbose_name = "架空データの社員"
        verbose_name_plural = "架空データの社員"

    def __str__(self):
        return str(self.employee_id)


class AnalysisRun(models.Model):
    """Gemini による AI 要約の1回の試行（検証環境だけ）。"""

    class Status(models.TextChoices):
        RUNNING = "running", "処理中"
        SUCCEEDED = "succeeded", "生成済み"
        FAILED = "failed", "失敗"
        TIMEOUT = "timeout", "タイムアウト"
        DISCARDED = "discarded", "破棄"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    employee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="analysis_runs",
        verbose_name="対象社員",
    )
    period_start = models.DateField("開始日")
    period_end = models.DateField("終了日")
    # 集計条件・値・参照版・確認事項・モデル・指示の版が同じかを表すハッシュ。
    fingerprint = models.CharField("参照版", max_length=64)
    environment = models.CharField("環境区分", max_length=20)
    model = models.CharField("モデル", max_length=60)
    prompt_version = models.PositiveIntegerField("指示の版")
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+", verbose_name="実行者",
    )
    started_at = models.DateTimeField("開始日時", default=timezone.now)
    deadline = models.DateTimeField("期限")
    completed_at = models.DateTimeField("完了日時", null=True, blank=True)
    status = models.CharField(
        "結果", max_length=20, choices=Status.choices, default=Status.RUNNING,
    )
    error = models.CharField("エラー分類", max_length=40, blank=True)
    # 生成結果。保存期限（既定180日）を過ぎたら空にする。
    result = models.JSONField("生成結果", default=dict, blank=True)

    class Meta:
        verbose_name = "AI分析の実行"
        verbose_name_plural = "AI分析の実行"
        ordering = ["-started_at"]
        constraints = [
            # 同じ条件の分析を同時に2回送らない。
            models.UniqueConstraint(
                fields=["employee", "fingerprint"], condition=models.Q(status="running"),
                name="unique_running_analysis",
            ),
        ]

    def __str__(self):
        return f"{self.employee_id} / {self.started_at} / {self.get_status_display()}"


class AiQuotaSlot(models.Model):
    """外部送信の日次利用枠。境界は米国太平洋時間の午前0時。"""

    class State(models.TextChoices):
        RESERVED = "reserved", "確保中"
        SENT = "sent", "送信済み"
        RELEASED = "released", "未送信"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    quota_day = models.DateField("日次境界の日付", db_index=True)
    state = models.CharField(max_length=20, choices=State.choices, default=State.RESERVED)
    purpose = models.CharField("用途", max_length=20)
    error = models.CharField("エラー分類", max_length=40, blank=True)
    reserved_at = models.DateTimeField("確保日時", default=timezone.now)

    class Meta:
        verbose_name = "AI利用枠"
        verbose_name_plural = "AI利用枠"
        ordering = ["-reserved_at"]

    def __str__(self):
        return f"{self.quota_day} / {self.get_state_display()}"


class AiSetting(models.Model):
    """A13 で変更する設定（1行だけ）。サーバー設定で許可された範囲だけに効く。"""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    enabled = models.BooleanField("AI分析を有効にする", default=False)
    model = models.CharField("モデル", max_length=60, blank=True)
    daily_limit = models.PositiveSmallIntegerField("日次上限（回）", null=True, blank=True)

    class Meta:
        verbose_name = "AI機能設定"
        verbose_name_plural = "AI機能設定"
        constraints = [
            models.CheckConstraint(condition=models.Q(id=1), name="ai_setting_single_row"),
        ]
