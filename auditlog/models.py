from django.conf import settings
from django.db import models
from django.utils import timezone


class AuditLog(models.Model):
    """
    勤怠管理システムの業務操作に関する監査履歴。

    打刻、修正申請、承認・差戻し、
    月次確定、社員管理、CSV出力などを記録する。
    """

    # ==========================================
    # 操作種別
    # ==========================================

    class Action(models.TextChoices):

        # --------------------------------------
        # 打刻操作
        # --------------------------------------

        CLOCK = (
            "clock",
            "打刻",
        )

        # --------------------------------------
        # 修正申請
        # --------------------------------------

        CORRECTION_SUBMIT = (
            "correction_submit",
            "修正申請の提出",
        )

        CORRECTION_WITHDRAW = (
            "correction_withdraw",
            "修正申請の取下げ",
        )

        CORRECTION_APPROVE = (
            "correction_approve",
            "修正申請の承認",
        )

        CORRECTION_RETURN = (
            "correction_return",
            "修正申請の差戻し",
        )

        # --------------------------------------
        # 月次勤怠
        # --------------------------------------

        MONTH_FINALIZE = (
            "month_finalize",
            "月次確定",
        )

        # 以前の実装との互換性のため保持
        MONTH_UNLOCK = (
            "month_unlock",
            "月次確定解除",
        )

        # Phase 9の確定解除処理で使用
        MONTH_REOPEN = (
            "month_reopen",
            "月次勤怠の確定解除",
        )

        # --------------------------------------
        # 社員管理
        # --------------------------------------

        EMPLOYEE_CREATE = (
            "employee_create",
            "社員の登録",
        )

        EMPLOYEE_UPDATE = (
            "employee_update",
            "社員情報変更",
        )

        EMPLOYEE_DISABLE = (
            "employee_disable",
            "社員利用無効化",
        )

        ROLE_CHANGE = (
            "role_change",
            "権限変更",
        )

        DEPARTMENT_CREATE = ("department_create", "部署の登録")
        DEPARTMENT_UPDATE = ("department_update", "部署情報変更")

        # --------------------------------------
        # CSV出力
        # --------------------------------------

        CSV_EXPORT = (
            "csv_export",
            "CSV出力",
        )

        # --------------------------------------
        # 認証
        # --------------------------------------

        AUTH_FAILURE = (
            "auth_failure",
            "認証失敗",
        )

        # --------------------------------------
        # QR 社員証・QR 打刻・打刻端末（22章）
        # QR 識別子・画像・暗号鍵は記録しない。
        # --------------------------------------

        QR_CARD_ISSUE = ("qr_card_issue", "QR 社員証の発行")
        QR_CARD_REISSUE = ("qr_card_reissue", "QR 社員証の再発行")
        QR_CARD_REVOKE = ("qr_card_revoke", "QR 社員証の失効")
        QR_CARD_VIEW = ("qr_card_view", "QR 社員証の表示")
        QR_CARD_DOWNLOAD = ("qr_card_download", "QR 社員証の PNG 保存")
        QR_CARD_PRINT = ("qr_card_print", "QR 社員証の印刷画面表示")
        QR_CARD_APPROVAL = ("qr_card_approval", "業務管理者の QR 社員証の承認")
        QR_CLOCK = ("qr_clock", "QR 打刻")
        DEVICE_REGISTER = ("device_register", "打刻端末の登録")
        DEVICE_ACTIVATE = ("device_activate", "打刻端末の設定完了")
        DEVICE_DISABLE = ("device_disable", "打刻端末の無効化")

        # --------------------------------------
        # 社員別勤怠分析・Gemini 連携（23章）
        # API キー・送信本文・応答本文は記録しない。
        # --------------------------------------

        AI_ANALYSIS = ("ai_analysis", "AI 勤怠分析の生成")
        AI_SETTINGS = ("ai_settings", "AI 機能設定の変更")
        AI_CONNECTION_TEST = ("ai_connection_test", "Gemini 接続テスト")
        ANALYSIS_REFERENCE = ("analysis_reference", "分析用参照情報の登録")

    # ==========================================
    # 操作実行者
    # ==========================================

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="performed_audits",
        verbose_name="実行者",
    )

    # ==========================================
    # 操作対象社員
    # ==========================================

    target_employee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="targeted_audits",
        verbose_name="対象社員",
    )

    # ==========================================
    # 操作種別
    # ==========================================

    action = models.CharField(
        "操作種別",
        max_length=40,
        choices=Action.choices,
    )

    # ==========================================
    # 操作対象
    # ==========================================

    target_model = models.CharField(
        "対象モデル",
        max_length=100,
        blank=True,
    )

    target_id = models.CharField(
        "対象レコードID",
        max_length=100,
        blank=True,
    )

    # ==========================================
    # 変更前・変更後の情報
    # ==========================================

    before_data = models.JSONField(
        "変更前",
        default=dict,
    )

    after_data = models.JSONField(
        "変更後",
        default=dict,
    )

    # ==========================================
    # 操作理由
    # ==========================================

    reason = models.TextField(
        "理由",
        blank=True,
    )

    # ==========================================
    # 補足情報
    # ==========================================

    details = models.JSONField(
        "補足情報",
        default=dict,
    )

    # ==========================================
    # 操作日時
    # ==========================================

    occurred_at = models.DateTimeField(
        "実行日時",
        default=timezone.now,
        editable=False,
    )

    # ==========================================
    # モデル設定
    # ==========================================

    class Meta:
        verbose_name = "操作履歴"
        verbose_name_plural = "操作履歴"

        # 新しい操作から表示
        ordering = ["-occurred_at"]

        indexes = [
            models.Index(
                fields=["-occurred_at"],
                name="audit_occurred_idx",
            ),
            models.Index(
                fields=["action", "-occurred_at"],
                name="audit_action_date_idx",
            ),
        ]

    # ==========================================
    # 文字列表現
    # ==========================================

    def __str__(self):
        return f"{self.get_action_display()}" f" / {self.occurred_at}"
