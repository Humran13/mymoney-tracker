"""Web views for the monthly fresh start ("Start New Month") workflow."""

import uuid
from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import checkpoints
from .models import BalanceCheckpoint, FinancialAccount


def _month_choices(today, count=12):
    months, current = [], checkpoints.month_start(today)
    for _ in range(count):
        months.append(current)
        current = (current - timedelta(days=1)).replace(day=1)
    return months


def _parse_month(raw, today):
    try:
        year, month = str(raw).split("-")[:2]
        return date(int(year), int(month), 1)
    except (ValueError, TypeError):
        return checkpoints.month_start(today)


def _entries_from_post(request, accounts):
    entries = []
    for account in accounts:
        mode = request.POST.get(f"mode_{account.pk}", "")
        raw = request.POST.get(f"balance_{account.pk}", "")
        if mode == "":
            # A typed amount means "entered actual balance"; blank means "leave
            # unverified". A blank is NEVER read as zero; only an explicit 0 is.
            mode = checkpoints.MODE_ACTUAL if str(raw).strip() != "" else checkpoints.MODE_SKIP
        entries.append({"account": account, "mode": mode, "balance": raw})
    return entries


def _context(request, month, accounts, plan=None, key=None):
    today = timezone.localdate()
    rows = []
    for account in accounts:
        rows.append(
            {
                "account": account,
                "calculated": (
                    checkpoints.calculated_before(account, month) if month >= account.balance_start_date else None
                ),
                "existing": BalanceCheckpoint.objects.filter(
                    account=account, effective_date=month, voided_at__isnull=True
                ).first(),
                "mode": request.POST.get(f"mode_{account.pk}", ""),
                "balance": request.POST.get(f"balance_{account.pk}", ""),
            }
        )
    return {
        "month": month,
        "months": _month_choices(today),
        "rows": rows,
        "plan": plan,
        "operation_key": key or uuid.uuid4(),
        "status": checkpoints.month_status(request.user, month),
        "held": checkpoints.held_funds_view(request.user, month - timedelta(days=1)),
        "notes": request.POST.get("notes", ""),
    }


@login_required
def start_month(request):
    today = timezone.localdate()
    accounts = list(
        FinancialAccount.objects.filter(user=request.user, status=FinancialAccount.Status.ACTIVE).order_by("name")
    )
    month = _parse_month(request.POST.get("month") or request.GET.get("month"), today)
    if request.method != "POST":
        return render(request, "accounts/start_month.html", _context(request, month, accounts))

    entries = _entries_from_post(request, accounts)
    key = request.POST.get("operation_key") or str(uuid.uuid4())
    if request.POST.get("step") == "edit":
        return render(request, "accounts/start_month.html", _context(request, month, accounts, key=key))
    if request.POST.get("step") == "confirm":
        try:
            created = checkpoints.start_month(
                user=request.user,
                month=month,
                entries=entries,
                actor=request.user,
                notes=request.POST.get("notes", ""),
                operation_key=uuid.UUID(str(key)),
            )
        except (ValidationError, ValueError) as exc:
            for message in getattr(exc, "messages", [str(exc)]):
                messages.error(request, message)
            return render(request, "accounts/start_month.html", _context(request, month, accounts))
        messages.success(
            request,
            f"{month:%B %Y} started: {len(created)} account(s) verified. Your earlier history is unchanged.",
        )
        return redirect("accounts:checkpoint_list")

    plan = checkpoints.build_plan(request.user, month, entries)
    context = _context(request, month, accounts, plan=plan, key=key)
    context["confirming"] = not plan["errors"]
    return render(request, "accounts/start_month.html", context)


@login_required
@require_POST
def dismiss_fresh_start(request):
    checkpoints.dismiss_reminder(request.user)
    return redirect("dashboard:home")


@login_required
def checkpoint_list(request):
    today = timezone.localdate()
    months = [checkpoints.month_status(request.user, m) for m in _month_choices(today, 6)]
    items = list(
        BalanceCheckpoint.objects.filter(user=request.user)
        .select_related("account")
        .order_by("-effective_date", "account__name")
    )
    for cp in items:
        cp.variance = checkpoints.live_variance(cp) if cp.is_active else None
    return render(request, "accounts/checkpoint_list.html", {"months": months, "items": items})


@login_required
def checkpoint_edit(request, pk):
    cp = get_object_or_404(BalanceCheckpoint, pk=pk, user=request.user, voided_at__isnull=True)
    context = {"cp": cp, "version": cp.updated_at.isoformat(), "raw": cp.verified_balance}
    if request.method != "POST":
        return render(request, "accounts/checkpoint_edit.html", context)
    raw = request.POST.get("verified_balance", "")
    context["raw"] = raw
    try:
        preview = checkpoints.preview_update(cp, raw)
    except ValidationError as exc:
        for message in exc.messages:
            messages.error(request, message)
        return render(request, "accounts/checkpoint_edit.html", context)
    if request.POST.get("step") != "confirm":
        return render(request, "accounts/checkpoint_edit.html", {**context, "preview": preview})
    try:
        checkpoints.update_checkpoint(
            user=request.user,
            checkpoint_id=cp.pk,
            verified_balance=raw,
            notes=request.POST.get("notes", cp.notes),
            actor=request.user,
            version=request.POST.get("version"),
        )
    except ValidationError as exc:
        for message in exc.messages:
            messages.error(request, message)
        return render(request, "accounts/checkpoint_edit.html", context)
    messages.success(request, "Verified balance corrected. Other months' verified balances are unchanged.")
    return redirect("accounts:checkpoint_list")


@login_required
@require_POST
def checkpoint_remove(request, pk):
    get_object_or_404(BalanceCheckpoint, pk=pk, user=request.user, voided_at__isnull=True)
    try:
        checkpoints.void_checkpoint(
            user=request.user, checkpoint_id=pk, reason=request.POST.get("reason", ""), actor=request.user
        )
        messages.success(request, "Verified balance removed. The account falls back to its previous starting point.")
    except ValidationError as exc:
        for message in exc.messages:
            messages.error(request, message)
    return redirect("accounts:checkpoint_list")
