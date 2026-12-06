"""QR 社員証の発行・再発行・失効と、QR 打刻の利用可否（22章 F14・F14-03）。"""

import io
import logging
from dataclasses import dataclass

import qrcode
import qrcode.image.pure
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from attendance.validation import employment_dates
from auditlog.models import AuditLog

from . import crypto
from .ledger import QrLedgerError, sync_revocations
from .models import QrCard, QrServiceState

logger = logging.getLogger("attendance.qrcards")


class QrCardError(Exception):
    """発行・再発行・失効ができない（理由を利用者に示す）。"""


# ---------------------------------------------------------------------------
# 利用可否（A03 の「QR 打刻」列・A08）
# ---------------------------------------------------------------------------

AVAILABLE = "available"
ACTION_NEEDED = "action_needed"
NOT_APPLICABLE = "not_applicable"

STATUS_LABELS = {
    AVAILABLE: "利用可",
    ACTION_NEEDED: "要対応",
    NOT_APPLICABLE: "対象外",
}


@dataclass
class Eligibility:
    status: str
    reason: str
    card: QrCard | None

    @property
    def label(self):
        return STATUS_LABELS[self.status]


def is_technical_account(employee):
    return bool(employee.is_staff or employee.is_superuser)


def retired_by(employee, today=None):
    """退社日の翌日 00:00（日本時間）以降なら True（22章「退社日をまたぐ勤務」）。"""
    today = today or timezone.localdate()
    _, leave_date = employment_dates(employee)
    return leave_date is not None and today > leave_date


def eligibility(employee, *, card=None, card_loaded=False, today=None):
    """社員ごとの QR 打刻の利用可否と理由。端末と当日の勤務状態は打刻時に判定する。"""
    today = today or timezone.localdate()
    if not card_loaded:
        card = active_card(employee)
    if is_technical_account(employee):
        return Eligibility(NOT_APPLICABLE, "技術管理用アカウントは対象外です。", card)
    if not employee.is_active:
        return Eligibility(NOT_APPLICABLE, "利用停止中です。", card)
    hire_date, leave_date = employment_dates(employee)
    if hire_date is not None and today < hire_date:
        return Eligibility(NOT_APPLICABLE, "入社日前のため在籍期間外です。", card)
    if leave_date is not None and today > leave_date:
        return Eligibility(NOT_APPLICABLE, "退社日を過ぎたため在籍期間外です。", card)
    if card is None:
        if QrCard.objects.filter(employee=employee).exists():
            return Eligibility(ACTION_NEEDED, "QR 社員証が失効しています。再発行が必要です。", None)
        return Eligibility(ACTION_NEEDED, "QR 社員証が未発行です。初回発行を再試行してください。", None)
    if employee.must_change_password:
        return Eligibility(ACTION_NEEDED, "初回パスワード変更が済んでいません。", card)
    return Eligibility(AVAILABLE, "QR 打刻を利用できます。", card)


def service_suspended():
    """QR 打刻全体の停止（復元後の照合前・鍵の障害）。理由を返す。停止していなければ空文字。"""
    state = QrServiceState.current()
    if state.suspended:
        return state.reason or "復元後の照合が終わるまで QR 打刻を停止しています。"
    if not crypto.key_available():
        return "QR 社員証の暗号鍵を利用できないため、QR 打刻を停止しています。通常ログインで打刻してください。"
    # バックアップから復元すると、失効済みのカード・無効化済みの端末が有効に戻ることがある。
    # 失効台帳と照合し、食い違いがあれば照合が済むまで止める（安全側）。
    from .ledger import mismatches

    try:
        found = mismatches()
    except QrLedgerError:
        return "失効台帳を確認できないため、QR 打刻を停止しています。通常ログインで打刻してください。"
    if found["cards"] or found["devices"]:
        return "復元後の失効照合が済んでいないため、QR 打刻を停止しています。通常ログインで打刻してください。"
    return ""


def active_card(employee):
    return QrCard.objects.filter(employee=employee, status=QrCard.Status.ACTIVE).first()


def admin_card_requires_approval(employee):
    """業務管理者のカードは、対象者以外の業務管理者の承認と理由を記録してから業務管理者が扱う。"""
    return bool(employee.is_business_admin)


# ---------------------------------------------------------------------------
# 発行・再発行・失効
# ---------------------------------------------------------------------------


def _audit(action, *, actor, employee, card, before=None, reason="", details=None):
    AuditLog.objects.create(
        actor=actor,
        target_employee=employee,
        action=action,
        target_model="QrCard",
        target_id=str(card.pk) if card else "",
        before_data=before or {},
        after_data={"card_id": card.pk, "status": card.status} if card else {},
        reason=reason,
        details=details or {},
    )


def _check_issuable(employee):
    if is_technical_account(employee):
        raise QrCardError("技術管理用アカウントには QR 社員証を発行しません。")
    if not employee.is_active:
        raise QrCardError("利用停止中の社員には発行できません。")
    if retired_by(employee):
        raise QrCardError("退社日を過ぎた社員には発行・再発行できません。")


def _create_card(employee, *, source, actor):
    token = crypto.new_token()
    return QrCard.objects.create(
        employee=employee,
        lookup_hash=crypto.lookup_hash(token),
        token_encrypted=crypto.encrypt(token),
        key_id=crypto.current_key_id(),
        source=source,
        issued_by=actor,
    )


def _revoke(card, *, actor, reason):
    card.status = QrCard.Status.REVOKED
    card.revoked_at = timezone.now()
    card.revoked_by = actor
    card.revoke_reason = reason[:500]
    card.save(update_fields=["status", "revoked_at", "revoked_by", "revoke_reason"])


def _sync_ledger_after_commit():
    def _sync():
        try:
            sync_revocations()
        except QrLedgerError:
            # DB の失効は維持する。qr_cards ledger-sync または画面の再試行で保全し直す。
            logger.exception("QR 失効台帳への保全に失敗しました。")

    transaction.on_commit(_sync)


def ensure_initial_card(employee, *, actor, source=QrCard.Source.AUTO_CREATE):
    """初回カードを 1 枚だけ発行する。発行履歴があれば何もしない（再送・再試行で重複させない）。

    戻り値は (カード, 今回発行したか)。発行履歴があって有効カードがない場合は (None, False)。
    """
    Employee = get_user_model()
    with transaction.atomic():
        employee = Employee.objects.select_for_update().get(pk=employee.pk)
        current = active_card(employee)
        if current is not None:
            return current, False
        if QrCard.objects.filter(employee=employee).exists():
            return None, False
        _check_issuable(employee)
        card = _create_card(employee, source=source, actor=actor)
        _audit(
            AuditLog.Action.QR_CARD_ISSUE, actor=actor, employee=employee, card=card,
            reason=QrCard.Source(source).label, details={"source": source},
        )
        return card, True


def try_initial_issue(employee, *, actor, source=QrCard.Source.AUTO_CREATE):
    """社員登録の直後に呼ぶ。失敗しても社員登録・初期パスワードは維持する（22章）。"""
    try:
        card, _ = ensure_initial_card(employee, actor=actor, source=source)
    except (QrCardError, crypto.QrKeyUnavailable) as exc:
        logger.warning("QR 社員証の初回発行に失敗しました: employee_id=%s reason=%s", employee.pk, exc)
        return None
    except Exception:  # DB の競合など。社員登録は成功しているため、未発行として案内する。
        logger.exception("QR 社員証の初回発行に失敗しました: employee_id=%s", employee.pk)
        return None
    return card


def try_reactivation_issue(employee):
    """再有効化後の新規発行。失敗しても再有効化は維持し、A03 で「要対応」と表示する。"""
    try:
        with transaction.atomic():
            employee = get_user_model().objects.select_for_update().get(pk=employee.pk)
            if active_card(employee) is not None:
                return None
            _check_issuable(employee)
            card = _create_card(employee, source=QrCard.Source.REACTIVATION, actor=None)
            _audit(
                AuditLog.Action.QR_CARD_ISSUE, actor=None, employee=employee, card=card,
                reason=QrCard.Source.REACTIVATION.label, details={"source": QrCard.Source.REACTIVATION},
            )
            return card
    except Exception:
        logger.exception("再有効化後の QR 社員証の発行に失敗しました: employee_id=%s", employee.pk)
        return None


def reissue_card(employee, *, actor, reason, source=QrCard.Source.REISSUE):
    """旧カードの失効と新カードの発行を一括で行う。"""
    if not reason.strip():
        raise QrCardError("再発行の理由を入力してください。")
    Employee = get_user_model()
    with transaction.atomic():
        employee = Employee.objects.select_for_update().get(pk=employee.pk)
        _check_issuable(employee)
        previous = active_card(employee)
        before = {}
        if previous is not None:
            _revoke(previous, actor=actor, reason=f"再発行：{reason}")
            before = {"card_id": previous.pk, "status": QrCard.Status.ACTIVE}
        card = _create_card(employee, source=source, actor=actor)
        _audit(
            AuditLog.Action.QR_CARD_REISSUE, actor=actor, employee=employee, card=card,
            before=before, reason=reason,
        )
        _sync_ledger_after_commit()
        return card


def revoke_card(employee, *, actor, reason):
    """有効カードを失効させる（紛失など）。未処理の QR 要求にも反映される（打刻時に状態を照合）。"""
    if not reason.strip():
        raise QrCardError("失効の理由を入力してください。")
    with transaction.atomic():
        card = QrCard.objects.select_for_update().filter(
            employee=employee, status=QrCard.Status.ACTIVE,
        ).first()
        if card is None:
            raise QrCardError("有効な QR 社員証はありません。")
        _revoke(card, actor=actor, reason=reason)
        _audit(
            AuditLog.Action.QR_CARD_REVOKE, actor=actor, employee=employee, card=card,
            before={"card_id": card.pk, "status": QrCard.Status.ACTIVE}, reason=reason,
        )
        _sync_ledger_after_commit()
        return card


def revoke_for_status_change(employee, *, reason):
    """利用停止・退社日経過時の自動失効（呼び出し側のトランザクションで実行する）。"""
    card = QrCard.objects.select_for_update().filter(
        employee=employee, status=QrCard.Status.ACTIVE,
    ).first()
    if card is None:
        return None
    _revoke(card, actor=None, reason=reason)
    _audit(
        AuditLog.Action.QR_CARD_REVOKE, actor=None, employee=employee, card=card,
        before={"card_id": card.pk, "status": QrCard.Status.ACTIVE}, reason=reason,
        details={"automatic": True},
    )
    _sync_ledger_after_commit()
    return card


def expire_retired_cards(today=None):
    """退社日を過ぎた社員の有効カードを失効させる。退社日を後から変えても復活させない。"""
    today = today or timezone.localdate()
    count = 0
    candidates = QrCard.objects.filter(
        status=QrCard.Status.ACTIVE, employee__employment_info__leave_date__lt=today,
    ).select_related("employee")
    for card in candidates:
        with transaction.atomic():
            if revoke_for_status_change(card.employee, reason="退社日の翌日を過ぎたため失効"):
                count += 1
    return count


# ---------------------------------------------------------------------------
# 画像
# ---------------------------------------------------------------------------


def card_token(card):
    """有効カードの QR に入れる値を復号する。失効カードは返さない。"""
    if card is None or card.status != QrCard.Status.ACTIVE:
        raise QrCardError("有効な QR 社員証がありません。")
    return crypto.decrypt(card.token_encrypted)


def card_png(card, *, box_size=8):
    """QR コードの PNG（バイト列）。応答は呼び出し側で no-store にする。"""
    token = card_token(card)
    image = qrcode.make(
        token, image_factory=qrcode.image.pure.PyPNGImage,
        box_size=box_size, border=4,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
    )
    buffer = io.BytesIO()
    image.save(buffer)
    return buffer.getvalue()
