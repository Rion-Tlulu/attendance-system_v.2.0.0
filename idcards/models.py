"""デジタル社員証と QR 打刻の保存項目（要件定義書 25章）。

QR の値そのものは保存しない。照合用ダイジェストと、再表示用の暗号文だけを持つ。
鍵は DB と別のファイルに置く（idcards/keys.py）。
"""

import uuid

from django.conf import settings
from django.db import models


class IDCard(models.Model):
    """発行した社員証1件。失効しても履歴として残す。"""

    employee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="id_cards",
        verbose_name="社員",
    )
    version = models.PositiveIntegerField("版", default=1)
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="issued_id_cards",
        verbose_name="発行者",
    )
    issued_at = models.DateTimeField("発行日時")
    expires_at = models.DateTimeField("有効期限")
    issue_reason = models.CharField("発行の理由", max_length=500)
    revoked_at = models.DateTimeField("失効日時", null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="revoked_id_cards", verbose_name="失効の実行者",
    )
    revoke_reason = models.CharField("失効の理由", max_length=500, blank=True)
    token_digest = models.CharField("照合用ダイジェスト", max_length=64, unique=True)
    # 失効・期限切れの後は空にする（再表示できないようにする）。
    token_encrypted = models.TextField("再表示用の暗号文", blank=True)
    # 発行時の社員番号・氏名・部署。変わっていれば、その社員証は失効とみなす。
    holder_snapshot = models.JSONField("発行時の本人情報", default=dict)

    class Meta:
        verbose_name = "社員証"
        verbose_name_plural = "社員証"
        ordering = ["-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["employee"], condition=models.Q(revoked_at__isnull=True),
                name="unique_unrevoked_id_card_per_employee",
            ),
        ]

    @property
    def issue_id(self):
        """画面と操作履歴に出す発行 ID。"""
        return f"ID-{self.pk:03d}"

    def __str__(self):
        return f"{self.issue_id}（社員ID {self.employee_id}）"


class IDCardOperation(models.Model):
    """発行・失効・利用停止の操作 ID（同じ操作の再送は元の結果を返す）。"""

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+",
    )
    operation_id = models.UUIDField()
    kind = models.CharField(max_length=20)
    request_data = models.JSONField(default=dict)
    card = models.ForeignKey(IDCard, on_delete=models.PROTECT, related_name="operations")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["actor", "operation_id"], name="unique_id_card_operation_per_actor",
            ),
        ]


class QrReader(models.Model):
    """QR 打刻画面の読取セッション（ログインセッションではない）。"""

    token_hash = models.CharField(max_length=64, unique=True)
    # 形式が正しく未登録だった値を受け付けた時刻（UNIX 秒）。
    unknown_times = models.JSONField(default=list)
    blocked_until = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField()


class QrOperation(models.Model):
    """読取開始から打刻・中止までの1回分。退勤の確認候補もここに持つ。"""

    class Status(models.TextChoices):
        OPEN = "open", "読取待ち"
        CANDIDATE = "candidate", "退勤の確認中"
        RECORDED = "recorded", "記録済み"
        CANCELLED = "cancelled", "中止"
        EXPIRED = "expired", "期限切れ"
        REJECTED = "rejected", "記録しない"

    reader = models.ForeignKey(QrReader, on_delete=models.CASCADE, related_name="operations")
    operation_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    card = models.ForeignKey(
        IDCard, on_delete=models.CASCADE, null=True, blank=True, related_name="+",
    )
    work_session = models.ForeignKey(
        "attendance.WorkSession", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    session_version = models.PositiveIntegerField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField()


class QrRequest(models.Model):
    """読取・延長・確定・中止の各要求。同じ要求の再送には元の結果だけを返す。"""

    operation = models.ForeignKey(QrOperation, on_delete=models.CASCADE, related_name="requests")
    request_id = models.UUIDField()
    action = models.CharField(max_length=10)
    # QR の値そのものは残さない。
    payload_digest = models.CharField(max_length=64, blank=True)
    status_code = models.PositiveSmallIntegerField(default=200)
    response = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["operation", "request_id"], name="unique_qr_request",
            ),
        ]
