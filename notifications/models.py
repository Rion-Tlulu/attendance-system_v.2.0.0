from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.functional import cached_property


class Notification(models.Model):
    """ログインユーザーごとの通知"""

    class Kind(models.TextChoices):
        CORRECTION_SUBMITTED = ("correction_submitted", "修正申請の提出")
        CORRECTION_APPROVED = ("correction_approved", "修正申請の承認")
        CORRECTION_RETURNED = ("correction_returned", "修正申請の差戻し")
        ATTENDANCE_INCOMPLETE = ("attendance_incomplete", "未完了勤務")
        GENERAL = ("general", "一般のお知らせ")
        INCOMPLETE = ("incomplete", "未完了勤怠のお知らせ")
        MONTH_FINALIZED = ("month_finalized", "月次確定")
        MONTH_REOPENED = ("month_reopened", "月次確定解除")

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
        verbose_name="通知先",
    )

    kind = models.CharField("通知種別", max_length=40, choices=Kind.choices)

    title = models.CharField("タイトル", max_length=120)

    body = models.TextField("本文", max_length=1000)

    # reverse()で生成したアプリ内URLを保存
    target_path = models.CharField("移動先", max_length=255, blank=True)

    is_management = models.BooleanField("管理業務通知", default=False)

    # 同じ業務イベントの重複通知を防止
    event_key = models.CharField(
        "イベント識別子", max_length=180, unique=True, null=True, blank=True
    )

    created_at = models.DateTimeField("作成日時", default=timezone.now, editable=False)

    read_at = models.DateTimeField("既読日時", null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        verbose_name = "通知"
        verbose_name_plural = "通知"

        indexes = [
            models.Index(fields=["recipient", "-created_at"], name="notify_recipient_date_idx"),
            models.Index(fields=["recipient", "read_at"], name="notify_recipient_read_idx"),
        ]

    def __str__(self):
        return self.title

    @property
    def is_read(self):
        return self.read_at is not None

    @property
    def is_resolved(self):
        """通知先の現在の業務状態を確認する。"""
        if not self.event_key:
            return False
        if self.kind == self.Kind.INCOMPLETE:
            from attendance.models import IncompleteOccurrence, WorkSession

            parts = self.event_key.split(":")
            if len(parts) >= 4 and not parts[1].isdigit():
                return not IncompleteOccurrence.objects.filter(
                    occurrence_id=parts[1], ended_at__isnull=True
                ).exists()
            if len(parts) >= 2 and parts[1].isdigit():
                return not WorkSession.objects.filter(
                    pk=int(parts[1]),
                    status__in=(WorkSession.Status.WORKING, WorkSession.Status.ON_BREAK),
                ).exists()
        if self.kind == self.Kind.CORRECTION_SUBMITTED:
            from corrections.models import CorrectionRequest

            parts = self.event_key.split(":")
            if len(parts) >= 2 and parts[1].isdigit():
                return not CorrectionRequest.objects.filter(
                    pk=int(parts[1]), status=CorrectionRequest.Status.PENDING
                ).exists()
        return False

    # 対応状況（13章）。既読状態とは別に、対象の業務状態から判定する。
    WORKFLOW_LABELS = {
        "action": "対応が必要",
        "done": "対応済み",
        "result": "結果通知",
        "info": "お知らせ",
    }

    # 通知の種別（13章 N01〜N04）。画面には種別名を文字で表示する。
    KIND_LABELS = {
        Kind.CORRECTION_SUBMITTED: "修正申請の到着",
        Kind.CORRECTION_APPROVED: "申請の処理結果",
        Kind.CORRECTION_RETURNED: "申請の処理結果",
        Kind.INCOMPLETE: "未完了記録の確認",
        Kind.ATTENDANCE_INCOMPLETE: "未完了記録の確認",
        Kind.MONTH_FINALIZED: "月次確定と解除",
        Kind.MONTH_REOPENED: "月次確定と解除",
        Kind.GENERAL: "お知らせ",
    }

    @cached_property
    def workflow_key(self):
        if self.kind in (
            self.Kind.CORRECTION_SUBMITTED,
            self.Kind.INCOMPLETE,
            self.Kind.ATTENDANCE_INCOMPLETE,
        ):
            return "done" if self.is_resolved else "action"
        if self.kind in (
            self.Kind.CORRECTION_APPROVED,
            self.Kind.CORRECTION_RETURNED,
            self.Kind.MONTH_FINALIZED,
            self.Kind.MONTH_REOPENED,
        ):
            return "result"
        return "info"

    @property
    def workflow_label(self):
        return self.WORKFLOW_LABELS[self.workflow_key]

    @property
    def kind_label(self):
        return self.KIND_LABELS.get(self.kind, "お知らせ")

    # 種別タグの見た目（色・アイコン）。色だけに頼らず、必ず種別名の文字と併用する（10章）。
    KIND_TAGS = {
        Kind.CORRECTION_SUBMITTED: ("submitted", "fa-solid fa-inbox"),
        Kind.CORRECTION_APPROVED: ("approved", "fa-solid fa-circle-check"),
        Kind.CORRECTION_RETURNED: ("returned", "fa-solid fa-rotate-left"),
        Kind.INCOMPLETE: ("incomplete", "fa-solid fa-triangle-exclamation"),
        Kind.ATTENDANCE_INCOMPLETE: ("incomplete", "fa-solid fa-triangle-exclamation"),
        Kind.MONTH_FINALIZED: ("monthly", "fa-solid fa-lock"),
        Kind.MONTH_REOPENED: ("monthly", "fa-solid fa-lock-open"),
        Kind.GENERAL: ("info", "fa-solid fa-circle-info"),
    }

    @property
    def kind_tag(self):
        """種別タグのクラス名用キー（submitted・approved・returned・incomplete・monthly・info）。"""
        return self.KIND_TAGS.get(self.kind, ("info", ""))[0]

    @property
    def kind_icon(self):
        return self.KIND_TAGS.get(self.kind, ("", "fa-solid fa-circle-info"))[1]

    # 移動先の画面名（通知パネル・一覧のリンク文言）。
    TARGET_LABELS = {
        "attendance:daily": "日別詳細へ",
        "attendance:monthly": "自分の勤怠へ",
        "attendance:home": "打刻ホームへ",
        "corrections:detail": "申請詳細へ",
        "corrections:list": "申請履歴へ",
        "management:corrections": "申請一覧へ",
        "management:correction_detail": "申請詳細へ",
        "management:employee_month": "月次詳細へ",
        "management:attendance_list": "勤怠一覧へ",
    }

    @property
    def target_label(self):
        from django.urls import Resolver404, resolve
        from urllib.parse import urlsplit

        try:
            view_name = resolve(urlsplit(self.target_path or "").path).view_name
        except Resolver404:
            return "対象画面へ"
        return self.TARGET_LABELS.get(view_name, "対象画面へ")
