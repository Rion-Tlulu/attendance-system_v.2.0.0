"""社員証QRコード打刻のデータ（要件定義書 v2.0.0 の11・22章）。"""

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class ClockTerminal(models.Model):
    """QR打刻に使う端末（ブラウザープロファイル）の登録。

    登録した区分・割当社員は変更しない。交換・再割当は、無効化してから新しく登録する。
    """

    class Kind(models.TextChoices):
        SHARED = "shared", "共用PC"
        DEDICATED = "dedicated", "社員専用PC"
        # 運用担当の登録なしで QR画面を開いた PC。全社員が使え、ログイン画面の扱いは変えない。
        OPEN = "open", "自動登録"

    class Status(models.TextChoices):
        PENDING = "pending", "設定待ち"
        ACTIVE = "active", "有効"
        DISABLED = "disabled", "無効"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField("端末名", max_length=60)
    kind = models.CharField("区分", max_length=20, choices=Kind.choices)
    assigned_employee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="clock_terminals", verbose_name="割当社員",
    )
    status = models.CharField(
        "状態", max_length=20, choices=Status.choices, default=Status.PENDING,
    )
    # 設定コードと端末の資格情報は、ハッシュだけを保存する。
    setup_code_hash = models.CharField(max_length=64, blank=True, editable=False)
    setup_expires_at = models.DateTimeField("設定コードの期限", null=True, blank=True)
    credential_hash = models.CharField(
        max_length=64, unique=True, null=True, blank=True, editable=False,
    )
    # 認証世代。通常ログイン・無効化・復元照合で進め、それより前のQR打刻要求を失効させる。
    generation = models.PositiveIntegerField("認証世代", default=1)
    failure_count = models.PositiveIntegerField("連続失敗回数", default=0)
    locked_until = models.DateTimeField("一時停止の期限", null=True, blank=True)

    created_at = models.DateTimeField("登録日時", default=timezone.now, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="+", verbose_name="登録者",
    )
    activated_at = models.DateTimeField("設定完了日時", null=True, blank=True)
    last_seen_at = models.DateTimeField("最終通信", null=True, blank=True)
    disabled_at = models.DateTimeField("失効日時", null=True, blank=True)
    disabled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="+", verbose_name="無効化した担当者",
    )
    disable_reason = models.CharField("失効理由", max_length=500, blank=True)
    # DB の外の失効記録（preservation.py）に書き込めた日時。
    preserved_at = models.DateTimeField("失効の保全日時", null=True, blank=True)

    class Meta:
        verbose_name = "打刻端末"
        verbose_name_plural = "打刻端末"
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(kind__in=("shared", "open"), assigned_employee__isnull=True)
                    | models.Q(kind="dedicated", assigned_employee__isnull=False)
                ),
                name="terminal_assignment_matches_kind",
            ),
        ]

    def __str__(self):
        return f"{self.name}（{self.get_kind_display()}）"

    @property
    def is_shared(self):
        return self.kind == self.Kind.SHARED


class EmployeeQrCard(models.Model):
    """社員証のQRコード。QRにはランダムな識別子だけを含める。"""

    class Status(models.TextChoices):
        ACTIVE = "active", "発行済み"
        REVOKED = "revoked", "失効"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    employee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="qr_cards",
        verbose_name="社員",
    )
    token_hash = models.CharField("照合用ハッシュ", max_length=64, unique=True, editable=False)
    # 再表示用。失効したら消す。復号の鍵は DB の外に置く（keys.py）。
    token_encrypted = models.TextField("識別子（暗号化）", blank=True, editable=False)
    key_id = models.CharField("鍵ID", max_length=16, editable=False)
    status = models.CharField(
        "状態", max_length=20, choices=Status.choices, default=Status.ACTIVE,
    )
    issued_at = models.DateTimeField("発行日時", default=timezone.now, editable=False)
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="+", verbose_name="発行者",
    )
    issue_reason = models.CharField("発行理由", max_length=500)
    revoked_at = models.DateTimeField("失効日時", null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name="+", verbose_name="失効者",
    )
    revoke_reason = models.CharField("失効理由", max_length=500, blank=True)
    preserved_at = models.DateTimeField("失効の保全日時", null=True, blank=True)

    class Meta:
        verbose_name = "社員証QRコード"
        verbose_name_plural = "社員証QRコード"
        ordering = ["-issued_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["employee"], condition=models.Q(status="active"),
                name="unique_active_qr_card_per_employee",
            ),
        ]

    def __str__(self):
        return f"{self.employee.employee_number} / {self.get_status_display()}"


class QrOperation(models.Model):
    """C04 が発行する、最長5分・一回限りの読取操作。"""

    class Result(models.TextChoices):
        RECORDED = "recorded", "記録"
        REJECTED = "rejected", "拒否"

    id = models.UUIDField("操作ID", primary_key=True, default=uuid.uuid4, editable=False)
    terminal = models.ForeignKey(
        ClockTerminal, on_delete=models.PROTECT, related_name="operations", verbose_name="端末",
    )
    generation = models.PositiveIntegerField("端末の認証世代")
    issued_at = models.DateTimeField("発行日時", default=timezone.now)
    expires_at = models.DateTimeField("期限")
    processed_at = models.DateTimeField("処理日時", null=True, blank=True)
    result = models.CharField("結果", max_length=20, choices=Result.choices, blank=True)
    # 同じ社員証の再送かを確かめるためのハッシュ（識別子そのものは保存しない）。
    submitted_hash = models.CharField(max_length=64, blank=True, editable=False)
    message = models.CharField("案内", max_length=200, blank=True)
    clock_event = models.ForeignKey(
        "attendance.ClockEvent", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+", verbose_name="原打刻",
    )

    class Meta:
        verbose_name = "QR打刻操作"
        verbose_name_plural = "QR打刻操作"
        ordering = ["-issued_at"]

    def __str__(self):
        return f"{self.pk} / {self.get_result_display() or '未処理'}"


class QrSystemState(models.Model):
    """QR打刻全体の停止状態（1行だけ）。バックアップから復元したDBは停止した状態で始まる。"""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    on_hold = models.BooleanField("照合待ちで停止中", default=False)
    changed_at = models.DateTimeField("変更日時", default=timezone.now)

    class Meta:
        verbose_name = "QR打刻の停止状態"
        verbose_name_plural = "QR打刻の停止状態"
        constraints = [
            models.CheckConstraint(condition=models.Q(id=1), name="qr_system_state_single_row"),
        ]
