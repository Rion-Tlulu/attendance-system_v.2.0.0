"""QR 社員証・打刻端末・QR 打刻の操作（要件定義書 22章 F14）。

QR に入れるのは推測困難なランダム識別子だけ。DB には照合用ハッシュと、
再表示用に暗号化したトークンだけを保存する（暗号鍵は DB・Git と別に管理。qrcards/crypto.py）。
"""

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class QrCard(models.Model):
    """QR 社員証。有効なカードは 1 人最大 1 枚（DB 制約）。"""

    class Status(models.TextChoices):
        ACTIVE = "active", "発行済み"
        REVOKED = "revoked", "失効"

    class Source(models.TextChoices):
        AUTO_CREATE = "auto_create", "社員登録時の自動発行"
        MIGRATION = "migration", "移行時の自動発行"
        INITIAL_RETRY = "initial_retry", "初回発行の再試行"
        REISSUE = "reissue", "再発行"
        REACTIVATION = "reactivation", "再有効化後の発行"
        OPERATIONS = "operations", "承認を得た業務管理者による発行"

    employee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="qr_cards", verbose_name="社員",
    )
    lookup_hash = models.CharField("照合用ハッシュ", max_length=64, unique=True, editable=False)
    token_encrypted = models.TextField("暗号化トークン", editable=False)
    key_id = models.CharField("鍵ID", max_length=16, editable=False)
    status = models.CharField("状態", max_length=10, choices=Status.choices, default=Status.ACTIVE)
    source = models.CharField("発行元", max_length=20, choices=Source.choices)
    issued_at = models.DateTimeField("発行日時", default=timezone.now)
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="+", verbose_name="発行者",
    )
    revoked_at = models.DateTimeField("失効日時", null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="+", verbose_name="失効実行者",
    )
    revoke_reason = models.CharField("失効理由", max_length=500, blank=True)

    class Meta:
        verbose_name = "QR 社員証"
        verbose_name_plural = "QR 社員証"
        ordering = ["-issued_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["employee"], condition=models.Q(status="active"),
                name="unique_active_qr_card_per_employee",
            ),
        ]

    def __str__(self):
        return f"QR 社員証 #{self.pk}（{self.get_status_display()}）"


class ClockDevice(models.Model):
    """任意登録した打刻端末（共用 PC／社員専用 PC）。A09。"""

    class Kind(models.TextChoices):
        SHARED = "shared", "共用 PC"
        DEDICATED = "dedicated", "社員専用 PC"

    class Status(models.TextChoices):
        PENDING = "pending", "設定待ち"
        ACTIVE = "active", "有効"
        DISABLED = "disabled", "無効"

    name = models.CharField("端末名", max_length=50)
    kind = models.CharField("区分", max_length=10, choices=Kind.choices)
    assigned_employee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="clock_devices", verbose_name="割当社員",
    )
    status = models.CharField("状態", max_length=10, choices=Status.choices, default=Status.PENDING)
    setup_code_hash = models.CharField("設定コードのハッシュ", max_length=64, blank=True, editable=False)
    setup_code_expires_at = models.DateTimeField("設定コードの有効期限", null=True, blank=True)
    credential_hash = models.CharField(
        "端末資格情報のハッシュ", max_length=64, blank=True, editable=False, db_index=True,
    )
    # 無効化・再割当・復元で上げる。古い世代の QR 要求を拒否する（11章）。
    auth_generation = models.PositiveIntegerField("認証世代", default=1)
    registered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="+", verbose_name="登録者",
    )
    registered_at = models.DateTimeField("登録日時", default=timezone.now)
    activated_at = models.DateTimeField("設定完了日時", null=True, blank=True)
    disabled_at = models.DateTimeField("無効化日時", null=True, blank=True)
    disabled_reason = models.CharField("失効理由", max_length=500, blank=True)
    last_seen_at = models.DateTimeField("最終通信", null=True, blank=True)

    class Meta:
        verbose_name = "打刻端末"
        verbose_name_plural = "打刻端末"
        ordering = ["name", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(kind="dedicated", assigned_employee__isnull=False)
                    | models.Q(kind="shared", assigned_employee__isnull=True)
                ),
                name="clock_device_assignment_matches_kind",
            ),
        ]

    def __str__(self):
        return f"{self.name}（{self.get_kind_display()}）"


class QrScanOperation(models.Model):
    """C04 で発行する一回限りの読取操作 ID（最長 5 分。22章）。"""

    class Status(models.TextChoices):
        ISSUED = "issued", "読取待ち"
        SUCCEEDED = "succeeded", "打刻済み"
        REJECTED = "rejected", "打刻しない"
        EXPIRED = "expired", "失効"

    operation_id = models.UUIDField("操作ID", default=uuid.uuid4, unique=True, editable=False)
    browser_hash = models.CharField("ブラウザー一時状態のハッシュ", max_length=64, db_index=True)
    device = models.ForeignKey(
        ClockDevice, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
    )
    device_generation = models.PositiveIntegerField(null=True, blank=True)
    shared_entry = models.BooleanField("共用専用の入口", default=False)
    issued_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    processed_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ISSUED)
    # 再送判定用（同一カードかどうか）。QR 識別子そのものは保存しない。
    card_lookup_hash = models.CharField(max_length=64, blank=True)
    # 結果（種別・時刻・案内）。氏名・社員番号は含めない。
    result = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "QR 読取操作"
        verbose_name_plural = "QR 読取操作"


class QrAttemptCounter(models.Model):
    """QR 打刻の連続失敗回数（ブラウザー・送信元・登録端末ごと。既定は連続 5 回で 15 分）。"""

    scope_key = models.CharField(max_length=80, unique=True)
    failures = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class QrServiceState(models.Model):
    """QR 打刻全体の停止状態（復元後・鍵の障害時。11・22章）。1 行だけ使う。"""

    suspended = models.BooleanField(default=False)
    reason = models.CharField(max_length=500, blank=True)
    changed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "QR 打刻の運用状態"
        verbose_name_plural = "QR 打刻の運用状態"

    @classmethod
    def current(cls):
        state = cls.objects.filter(pk=1).first()
        return state or cls(pk=1, suspended=False)
