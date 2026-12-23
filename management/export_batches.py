"""確定版から作る CSV 出力（出力 ID の発行・取得・失効。要件定義書 08章 F08）。

日次明細と月次集計は、同じ出力 ID に固定した社員ごとの現行確定版から作る。
取得のたびに権限・確定版・検査状態・番号重複を照合し、条件を失った出力 ID は失効させる。
取得の成否は監査履歴（AuditLog の CSV_EXPORT）に残す。
"""

import csv
import io
from calendar import monthrange
from collections import Counter
from datetime import date, datetime

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from attendance.models import MonthlyClosing
from attendance.validation import month_integrity_issues
from auditlog.models import AuditLog
from config.db_errors import SAVE_FAILURE_ERRORS, UNCONFIRMED_SAVE_MESSAGE, log_save_failure

from .access import business_admin_required
from .csv_format import csv_safe
from .models import ExportBatch


def _jst(value):
    return timezone.localtime(datetime.fromisoformat(value)).strftime("%Y-%m-%d %H:%M:%S") if value else ""


def export_roster(employees, closings):
    """発行前の確認画面に表示する対象者（番号・氏名・部署）と、固定する確定版の組を返す。"""
    roster = []
    for employee in sorted(employees, key=lambda item: item.pk):
        closing = closings.get(employee.pk)
        frozen = (closing.snapshot or {}) if closing else {}
        roster.append({
            "employee_id": employee.pk,
            "closing_id": closing.pk if closing else None,
            "version": closing.version if closing else None,
            "employee_number": frozen.get("employee_number", employee.employee_number),
            "name": frozen.get("name", employee.display_name),
            "department": frozen.get("department", employee.department),
        })
    return roster


def export_confirmation(actor_id, target_month, roster):
    payload = {"actor": actor_id, "month": target_month.isoformat(), "roster": roster}
    return signing.Signer(salt="management.export-confirmation").sign_object(payload)


def verify_export_confirmation(token, actor_id, target_month, roster):
    try:
        payload = signing.Signer(salt="management.export-confirmation").unsign_object(token or "")
    except (signing.BadSignature, ValueError):
        payload = None
    if payload != {"actor": actor_id, "month": target_month.isoformat(), "roster": roster}:
        raise ValueError("対象社員・対象月・確定版を再確認してから出力IDを作成してください。")


def lock_export_actor(actor_id):
    actor = get_object_or_404(get_user_model().objects.select_for_update(), pk=actor_id)
    if not actor.is_active or not actor.is_business_admin:
        raise PermissionDenied
    return actor


def export_closings(employees, target_month, *, lock=False):
    queryset = MonthlyClosing.objects.filter(
        employee_id__in=[employee.pk for employee in employees],
        target_month=target_month,
        status=MonthlyClosing.Status.FINALIZED,
    ).order_by("employee_id")
    if lock:
        queryset = queryset.select_for_update()
    return {closing.employee_id: closing for closing in queryset}


def frozen_dates(snapshot):
    return tuple(
        date.fromisoformat(snapshot[field]) if snapshot.get(field) else None
        for field in ("hire_date", "leave_date")
    )


def export_snapshot_error(closing, target_month):
    if closing is None or closing.status != MonthlyClosing.Status.FINALIZED:
        return "現行の確定版がありません。"
    snapshot = closing.snapshot or {}
    integrity = closing.integrity_check_result or {}
    if (snapshot.get("data_version") != closing.version
            or integrity.get("data_version") != closing.version
            or integrity.get("issue_count") != 0):
        return "確定版が未検査か、不整合があります。再照合・再確定してください。"
    hire, leave = frozen_dates(snapshot)
    month_end = target_month.replace(day=monthrange(target_month.year, target_month.month)[1])
    if (not snapshot.get("daily") or (hire and hire > month_end)
            or (leave and leave < target_month)):
        return "確定版に対象月の在籍日がありません。"
    return ""


def duplicate_snapshot_numbers(target_month, numbers):
    # 対象範囲外の社員との同月の番号重複も、旧データの引継ぎ時には出力を止める（11章）。
    stored_numbers = MonthlyClosing.objects.filter(
        target_month=target_month, status=MonthlyClosing.Status.FINALIZED,
        snapshot__employee_number__in=numbers,
    ).values_list("snapshot__employee_number", flat=True)
    counts = Counter(stored_numbers)
    return {number for number in numbers if counts[number] > 1}


def export_issues(employees, closings, target_month):
    issues = {}
    numbers = [
        closing.snapshot.get("employee_number") for closing in closings.values()
        if closing.snapshot and closing.snapshot.get("employee_number")
    ]
    duplicate_numbers = duplicate_snapshot_numbers(target_month, numbers)
    for employee in employees:
        closing = closings.get(employee.pk)
        snapshot = (closing.snapshot or {}) if closing else {}
        issue = export_snapshot_error(closing, target_month)
        if not issue:
            if snapshot.get("employee_number") in duplicate_numbers:
                issue = "確定版の社員番号が重複しています。番号訂正後に再確定してください。"
            elif month_integrity_issues(employee, target_month, dates=frozen_dates(snapshot)):
                issue = "勤務に不整合があります。再照合・再確定してください。"
        if issue:
            issues[employee.pk] = issue
    return issues


def create_export_batch(actor, employees, target_month, *, confirmation=None):
    """出力IDを発行し、対象社員ごとの現行確定版を固定する。呼び出し側でトランザクションを開始しておく。

    0人・確定版なし・不整合・番号重複などがあれば ValueError（範囲全体の発行を拒否。08章）。
    """
    if not employees:
        raise ValueError("対象社員がいません。")
    closings = export_closings(employees, target_month, lock=True)
    roster = export_roster(employees, closings)
    if confirmation is not None:
        verify_export_confirmation(confirmation, actor.pk, target_month, roster)
    issues = export_issues(employees, closings, target_month)
    if issues:
        raise ValueError(" ".join(
            f"{item['employee_number']}（{item['name']}）: {issues[item['employee_id']]}"
            for item in roster if item["employee_id"] in issues
        ))
    return ExportBatch.objects.create(
        created_by=actor, target_month=target_month,
        manifest=[{"employee_id": closing.employee_id, "closing_id": closing.pk,
                   "version": closing.version} for closing in closings.values()],
    )


def invalidate_batches_for_closing(closing):
    """解除・再確定された確定版を含む出力IDを失効させる。最初の失効日時と理由を保持する（再確定後も残す）。"""
    batches = ExportBatch.objects.filter(target_month=closing.target_month, invalidated_at__isnull=True)
    affected = [
        pk for pk, manifest in batches.values_list("pk", "manifest").iterator()
        if any(item["closing_id"] == closing.pk for item in manifest)
    ]
    batches.filter(pk__in=affected).update(
        invalidated_at=closing.unlocked_at,
        invalidation_reason="対象社員の月次確定が解除されました。新しい出力IDで両方を取得してください。",
    )


def current_snapshots(batch, *, lock=True):
    """出力IDに固定した確定版を返す。1人でも解除・再確定・出力停止なら ValueError（日次・月次とも取得不可）。"""
    if batch.invalidated_at:
        raise ValueError(batch.invalidation_reason)
    manifest = batch.manifest
    ids = [item["closing_id"] for item in manifest]
    queryset = MonthlyClosing.objects.filter(pk__in=ids).order_by("employee_id")
    if lock:
        queryset = queryset.select_for_update()
        # 解除と同じ順序で、確定行のロックを取ってから出力IDの状態を読み直す。
    closings = {closing.pk: closing for closing in queryset}
    if lock:
        batch.refresh_from_db(fields=["invalidated_at", "invalidation_reason"])
        if batch.invalidated_at:
            raise ValueError(batch.invalidation_reason)
    snapshots = []
    if not manifest:
        raise ValueError("出力IDに対象社員が記録されていません。")
    for item in manifest:
        closing = closings.get(item["closing_id"])
        if (closing is None or closing.status != MonthlyClosing.Status.FINALIZED
                or closing.version != item["version"] or closing.target_month != batch.target_month
                or closing.employee_id != item["employee_id"]):
            raise ValueError("出力IDの確定版が変更されました。新しい出力IDで両方を取得してください。")
        snapshots.append(closing.snapshot or {})
    by_employee = {closing.employee_id: closing for closing in closings.values()}
    employees = [closing.employee for closing in closings.values()]
    # 出力 ID の発行後に業務対象から外れた技術管理用アカウントは出力しない。
    if any(employee.is_staff or employee.is_superuser for employee in employees):
        raise ValueError("出力対象に業務管理の対象外のアカウントが含まれています。")
    issues = export_issues(employees, by_employee, batch.target_month)
    if issues:
        raise ValueError(" ".join(
            f"{(closing.snapshot or {}).get('employee_number', closing.employee.employee_number)}: "
            f"{issues[closing.employee_id]}"
            for closing in closings.values() if closing.employee_id in issues
        ))
    return snapshots


def write_snapshot_csv(snapshots, output_format):
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    if output_format == "daily":
        writer.writerow(["社員番号", "氏名", "部署", "勤務日", "出勤日時", "退勤日時",
                         "休憩秒数", "実働秒数", "記録状態", "確定状態", "データ版"])
        for snapshot in snapshots:
            common = [csv_safe(snapshot[key]) for key in ("employee_number", "name", "department")]
            for day in snapshot["daily"]:
                writer.writerow([
                    *common, day["day"], _jst(day["clock_in_at"]), _jst(day["clock_out_at"]),
                    day["break_seconds"] if day["break_seconds"] is not None else "",
                    day["work_seconds"] if day["work_seconds"] is not None else "",
                    day["record_state"], "確定済み", snapshot["data_version"],
                ])
    else:
        writer.writerow(["社員番号", "氏名", "部署", "対象月", "勤務記録日数", "実働秒数合計",
                         "休憩秒数合計", "未完了件数", "確定日時", "データ版"])
        for snapshot in snapshots:
            common = [csv_safe(snapshot[key]) for key in ("employee_number", "name", "department")]
            writer.writerow([
                *common, snapshot["target_month"], snapshot["recorded_days"],
                snapshot["work_seconds"], snapshot["break_seconds"], snapshot["incomplete_count"],
                _jst(snapshot["finalized_at"]), snapshot["data_version"],
            ])
    return "\ufeff" + output.getvalue()


@never_cache
@business_admin_required
@require_GET
def batch_detail(request, output_id):
    batch = get_object_or_404(ExportBatch, output_id=output_id)
    try:
        current_snapshots(batch, lock=False)
    except ValueError as exc:
        return render(request, "management/export_batch.html", {
            "batch": batch, "invalidation_reason": str(exc),
        })
    return render(request, "management/export_batch.html", {"batch": batch})


@never_cache
@business_admin_required
@require_POST
def batch_download(request, output_id, output_format):
    if output_format not in {"daily", "monthly"}:
        return HttpResponseBadRequest("出力種別が不正です。")
    try:
        with transaction.atomic():
            actor = lock_export_actor(request.user.pk)
            return _batch_download(request, actor, output_id, output_format)
    except SAVE_FAILURE_ERRORS:
        log_save_failure("batch_download", output_id=str(output_id), output_format=output_format)
        batch = get_object_or_404(ExportBatch, output_id=output_id)
        return render(request, "management/export_batch.html", {
            "batch": batch, "error": UNCONFIRMED_SAVE_MESSAGE,
        }, status=503)


def _batch_download(request, actor, output_id, output_format):
    batch = get_object_or_404(ExportBatch, output_id=output_id)
    try:
        snapshots = current_snapshots(batch)
    except ValueError as exc:
        if batch.invalidated_at is None:
            invalidated_at = timezone.now()
            ExportBatch.objects.filter(pk=batch.pk, invalidated_at__isnull=True).update(
                invalidated_at=invalidated_at, invalidation_reason=str(exc),
            )
            batch.refresh_from_db(fields=["invalidated_at", "invalidation_reason"])
        # 08章：取得履歴は出力ID・種別・取得者・日時・成否を記録する（失敗も残す）。
        AuditLog.objects.create(
            actor=actor, action=AuditLog.Action.CSV_EXPORT,
            target_model="ExportBatch", target_id=str(batch.output_id),
            before_data={}, after_data={"downloaded": output_format, "result": "failed"},
            reason="確定版CSVの取得（失敗）",
            details={"output_id": str(batch.output_id), "format": output_format,
                     "target_month": batch.target_month.isoformat(), "manifest": batch.manifest,
                     "result": "failed", "failure_reason": str(exc)},
        )
        return render(request, "management/export_batch.html", {
            "batch": batch, "invalidation_reason": batch.invalidation_reason,
        }, status=409)
    response = HttpResponse(write_snapshot_csv(snapshots, output_format), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="attendance_{batch.target_month:%Y%m}_{batch.output_id}_{output_format}.csv"'
    )
    response["Cache-Control"] = "no-store"
    AuditLog.objects.create(
        actor=actor, action=AuditLog.Action.CSV_EXPORT,
        target_model="ExportBatch", target_id=str(batch.output_id),
        before_data={}, after_data={"downloaded": output_format, "result": "success"},
        reason="確定版CSVの取得",
        details={"output_id": str(batch.output_id), "format": output_format,
                 "target_month": batch.target_month.isoformat(), "manifest": batch.manifest,
                 "result": "success"},
    )
    return response


@never_cache
@business_admin_required
@require_POST
def single_month_batch(request, employee_id, year, month):
    try:
        target_month = date(year, month, 1)
    except (ValueError, OverflowError):
        return HttpResponseBadRequest("対象月が不正です。")
    try:
        with transaction.atomic():
            actor = lock_export_actor(request.user.pk)
            employee = get_object_or_404(
                get_user_model().objects.select_for_update(), pk=employee_id,
                is_staff=False, is_superuser=False,
            )
            batch = create_export_batch(
                actor, [employee], target_month, confirmation=request.POST.get("confirmation", ""),
            )
    except ValueError as exc:
        return HttpResponseBadRequest(str(exc))
    except SAVE_FAILURE_ERRORS:
        log_save_failure("single_month_batch", employee_id=employee_id, month=target_month)
        messages.error(request, UNCONFIRMED_SAVE_MESSAGE)
        return redirect("management:employee_month", employee_id=employee_id, year=year, month=month)
    return redirect("management:batch_detail", output_id=batch.output_id)
