"""Monthly balance checkpoints ("Start New Month").

A checkpoint records the balance the user *verified* at the start of a month.
It coexists with the ledger: no posting is created, changed or deleted, and
`FinancialAccount.opening_balance` is never touched. The gap between what the
ledger calculated and what the user verified is the **reconciliation
variance** - shown on its own, never as income, expense, loan principal or
cash flow.

Boundary rule (explicit, tested): a checkpoint dated D is the balance at the
START of D, before any posting dated D. Balance on/after D is
`verified + postings dated >= D`, so D's own postings are counted exactly once
and earlier postings are history. Only month starts (day 1) are accepted;
mid-month resumption is intentionally unsupported because a balance observed
during a day cannot be split safely from that day's already-recorded postings.
"""

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.core.audit import log_audit_event
from apps.core.models import IdempotencyKey

from .models import AccountPosting, BalanceCheckpoint, FinancialAccount, balance_start_date
from .services import account_balance_as_of

ZERO = Decimal("0.00")
MODE_ACTUAL = "actual"
MODE_CALCULATED = "calculated"
MODE_SKIP = "skip"
MODES = (MODE_ACTUAL, MODE_CALCULATED, MODE_SKIP)
MAX_AMOUNT = Decimal("9999999999999999.99")


def month_start(value: date) -> date:
    return value.replace(day=1)


def month_end(month: date) -> date:
    return (month.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def calculated_before(account: FinancialAccount, effective_date: date) -> Decimal:
    """What the ledger says the account held at the start of `effective_date`
    (= end of the previous day). A checkpoint dated `effective_date` or later is
    invisible to this, so it never feeds its own variance. On the account's own
    starting date the calculated figure is its opening balance."""
    day_before = effective_date - timedelta(days=1)
    if day_before < balance_start_date(account):
        return account.opening_balance
    return account_balance_as_of(account, day_before)


def live_variance(checkpoint: BalanceCheckpoint) -> Decimal:
    """Verified minus what the ledger *currently* calculates. Moves if an older
    transaction is later back-dated or edited; the verified balance does not."""
    return checkpoint.verified_balance - calculated_before(checkpoint.account, checkpoint.effective_date)


def parse_amount(raw):
    """Blank/None -> None (NOT zero). Explicit '0' -> Decimal('0.00')."""
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        value = raw
    else:
        text = str(raw).strip().replace(",", "")
        if text == "":
            return None
        try:
            value = Decimal(text)
        except InvalidOperation:
            raise ValidationError(f"'{raw}' is not a valid amount.")
    if not value.is_finite():
        raise ValidationError(f"'{raw}' is not a valid amount.")
    return value.quantize(Decimal("0.01"))


def _validate_month(account, month, today=None):
    today = today or timezone.localdate()
    if month.day != 1:
        raise ValidationError("Choose the first day of a month.")
    if month > today:
        raise ValidationError("You cannot verify the opening balance of a future month.")
    if month < balance_start_date(account):
        raise ValidationError(f"{account.name} did not start until {balance_start_date(account):%d %b %Y}.")


def build_plan(user, month, entries, *, today=None):
    """Read-only validation + preview. `entries` is a list of
    {"account": FinancialAccount-or-id, "mode": ..., "balance": raw}.
    Nothing is written. A blank 'actual' balance is an error, never zero."""
    rows, errors = [], []
    seen = set()
    owned = {a.pk: a for a in FinancialAccount.objects.filter(user=user, status=FinancialAccount.Status.ACTIVE)}
    for entry in entries:
        account_id = getattr(entry["account"], "pk", entry["account"])
        mode = entry.get("mode") or MODE_SKIP
        account = owned.get(account_id)
        if account is None:
            errors.append("One of the accounts is not available.")
            continue
        if account.pk in seen:
            errors.append(f"{account.name} was submitted twice.")
            continue
        seen.add(account.pk)
        if mode not in MODES:
            errors.append(f"{account.name}: unknown choice.")
            continue
        if mode == MODE_SKIP:
            continue
        try:
            _validate_month(account, month, today)
            calculated = calculated_before(account, month)
            if mode == MODE_CALCULATED:
                verified = calculated
            else:
                verified = parse_amount(entry.get("balance"))
                if verified is None:
                    raise ValidationError("Enter the actual balance (type 0 if it is empty).")
                if verified < 0:
                    raise ValidationError("A verified balance cannot be negative.")
                if verified > MAX_AMOUNT:
                    raise ValidationError("That amount is too large.")
        except ValidationError as exc:
            errors.append(f"{account.name}: {' '.join(exc.messages)}")
            continue
        existing = BalanceCheckpoint.objects.filter(account=account, effective_date=month, voided_at__isnull=True).first()
        rows.append(
            {
                "account": account,
                "mode": mode,
                "calculated": calculated,
                "verified": verified,
                "difference": verified - calculated,
                "existing": existing,
            }
        )
    if not rows and not errors:
        errors.append("Choose at least one account to verify.")
    return {"month": month, "rows": rows, "errors": errors, "verified_count": len(rows)}


def _snapshot(cp):
    return {
        "account": cp.account.name,
        "effective_date": cp.effective_date.isoformat(),
        "verified_balance": str(cp.verified_balance),
        "calculated_balance": str(cp.calculated_balance),
        "notes": cp.notes,
        "voided": cp.voided_at is not None,
    }


def _claim(user, key, scope):
    if key is None:
        return
    _, created = IdempotencyKey.objects.get_or_create(user=user, key=key, defaults={"scope": scope})
    if not created:
        raise ValidationError("This month was already submitted.")


@transaction.atomic
def start_month(*, user, month, entries, actor=None, notes="", operation_key=None, today=None):
    """Create the month's checkpoints for every chosen account, all or nothing.
    An account that already has an active checkpoint for the month is refused
    (use `update_checkpoint`); a duplicate submission is refused."""
    _claim(user, operation_key, "start_month")
    # Lock the user's accounts in a stable order so concurrent submissions serialize.
    list(FinancialAccount.objects.select_for_update().filter(user=user).order_by("pk"))
    plan = build_plan(user, month, entries, today=today)
    if plan["errors"]:
        raise ValidationError(plan["errors"])
    created = []
    for row in plan["rows"]:
        if row["existing"] is not None:
            raise ValidationError(
                f"{row['account'].name} already has a verified balance for {month:%B %Y}. Edit it instead."
            )
        checkpoint = BalanceCheckpoint(
            user=user,
            account=row["account"],
            effective_date=month,
            verified_balance=row["verified"],
            calculated_balance=row["calculated"],
            source=BalanceCheckpoint.Source.CALCULATED if row["mode"] == MODE_CALCULATED else BalanceCheckpoint.Source.ENTERED,
            notes=notes[:255],
            created_by=actor if getattr(actor, "pk", None) else user,
        )
        checkpoint.full_clean()
        try:
            with transaction.atomic():
                checkpoint.save()
        except IntegrityError:
            raise ValidationError(f"{row['account'].name} already has a verified balance for {month:%B %Y}.")
        log_audit_event(
            actor or user,
            "create",
            affected_user=user,
            obj=checkpoint,
            description=f"Verified {row['account'].name} opening balance for {month:%B %Y}",
            metadata={"after": _snapshot(checkpoint), "variance": str(row["difference"])},
        )
        created.append(checkpoint)
    return created


def _closed_days(user, start, end):
    from apps.closing.models import DailyClosing

    qs = DailyClosing.objects.filter(user=user, is_closed=True, date__gte=start)
    if end is not None:
        qs = qs.filter(date__lt=end)
    return qs.count()


def preview_update(checkpoint, verified_balance):
    """Read-only: what changing a checkpoint would do to the account/period."""
    new = parse_amount(verified_balance)
    if new is None:
        raise ValidationError("Enter the corrected balance (type 0 if it is empty).")
    if new < 0:
        raise ValidationError("A verified balance cannot be negative.")
    if new > MAX_AMOUNT:
        raise ValidationError("That amount is too large.")
    account = checkpoint.account
    calculated = calculated_before(account, checkpoint.effective_date)
    later = (
        BalanceCheckpoint.objects.filter(account=account, voided_at__isnull=True, effective_date__gt=checkpoint.effective_date)
        .order_by("effective_date")
        .first()
    )
    return {
        "checkpoint": checkpoint,
        "old": checkpoint.verified_balance,
        "new": new,
        "delta": new - checkpoint.verified_balance,
        "calculated": calculated,
        "new_variance": new - calculated,
        "affected_until": (later.effective_date - timedelta(days=1)) if later else None,
        "closed_days": _closed_days(checkpoint.user, checkpoint.effective_date, later.effective_date if later else None),
    }


@transaction.atomic
def update_checkpoint(*, user, checkpoint_id, verified_balance, notes=None, actor=None, version=None):
    cp = BalanceCheckpoint.objects.select_for_update().select_related("account").get(
        pk=checkpoint_id, user=user, voided_at__isnull=True
    )
    if version is not None and cp.updated_at.isoformat() != str(version):
        raise ValidationError("This balance was changed elsewhere. Reload and try again.")
    new = parse_amount(verified_balance)
    if new is None:
        raise ValidationError("Enter the corrected balance (type 0 if it is empty).")
    if new > MAX_AMOUNT:
        raise ValidationError("That amount is too large.")
    before = _snapshot(cp)
    cp.verified_balance = new
    cp.calculated_balance = calculated_before(cp.account, cp.effective_date)
    cp.source = BalanceCheckpoint.Source.ENTERED
    if notes is not None:
        cp.notes = notes[:255]
    cp.full_clean()
    cp.save()
    log_audit_event(
        actor or user,
        "update",
        affected_user=user,
        obj=cp,
        description=f"Corrected {cp.account.name} opening balance for {cp.effective_date:%B %Y}",
        metadata={"before": before, "after": _snapshot(cp)},
    )
    return cp


@transaction.atomic
def void_checkpoint(*, user, checkpoint_id, reason, actor=None):
    """Remove a checkpoint from calculations (the row is kept for audit). Later
    checkpoints are untouched; balances revert to the previous applicable base."""
    cp = BalanceCheckpoint.objects.select_for_update().select_related("account").get(
        pk=checkpoint_id, user=user, voided_at__isnull=True
    )
    if not (reason or "").strip():
        raise ValidationError("Give a reason for removing this verified balance.")
    before = _snapshot(cp)
    cp.voided_at = timezone.now()
    cp.void_reason = reason.strip()[:255]
    cp.save(update_fields=["voided_at", "void_reason", "updated_at"])
    log_audit_event(
        actor or user,
        "update",
        affected_user=user,
        obj=cp,
        description=f"Removed {cp.account.name} verified balance for {cp.effective_date:%B %Y}",
        metadata={"before": before, "reason": cp.void_reason},
    )
    return cp


# --- Status, reminder and the charity-aware cash view -----------------------


def _accounts_for_month(user, month):
    return [
        a
        for a in FinancialAccount.objects.filter(user=user, status=FinancialAccount.Status.ACTIVE)
        if balance_start_date(a) <= month
    ]


def month_status(user, month):
    """Two separate facts: confidence in opening balances, and what activity was
    recorded. Neither implies the other."""
    from apps.closing.models import DailyClosing

    accounts = _accounts_for_month(user, month)
    end = month_end(month)
    verified = (
        BalanceCheckpoint.objects.filter(user=user, voided_at__isnull=True, effective_date=month, account__in=accounts)
        .values("account")
        .distinct()
        .count()
    )
    if not accounts:
        opening, opening_label = "none", "No accounts to verify"
    elif verified == 0:
        opening, opening_label = "not_verified", "Not verified"
    elif verified < len(accounts):
        opening, opening_label = "partial", f"Partially verified ({verified} of {len(accounts)})"
    else:
        opening, opening_label = "verified", "Opening balances verified"
    postings = AccountPosting.objects.filter(user=user, occurred_on__gte=month, occurred_on__lte=end)
    active_days = postings.values("occurred_on").distinct().count()
    closed = DailyClosing.objects.filter(user=user, is_closed=True, date__gte=month, date__lte=end).count()
    days = (end - month).days + 1
    if not postings.exists():
        activity, activity_label = "none", "No activity recorded"
    elif closed >= days:
        activity, activity_label = "closed", "Every day closed"
    else:
        activity, activity_label = "recorded", f"Activity on {active_days} of {days} days; {closed} days closed"
    return {
        "month": month,
        "opening": opening,
        "opening_label": opening_label,
        "verified_count": verified,
        "account_count": len(accounts),
        "activity": activity,
        "activity_label": activity_label,
        "activity_days": active_days,
        "days_in_month": days,
        "closed_days": closed,
    }


def reminder_due(user, today=None):
    """Gentle prompt: this month has accounts that predate it, none are
    verified, and the user has not dismissed the reminder for this month."""
    today = today or timezone.localdate()
    month = month_start(today)
    profile = getattr(user, "profile", None)
    if profile is not None and profile.fresh_start_dismissed_month == month:
        return None
    eligible = [a for a in _accounts_for_month(user, month) if balance_start_date(a) < month]
    if not eligible:
        return None
    status = month_status(user, month)
    if status["opening"] != "not_verified":
        return None
    return {"month": month, "status": status}


def dismiss_reminder(user, today=None):
    profile = user.profile
    profile.fresh_start_dismissed_month = month_start(today or timezone.localdate())
    profile.save(update_fields=["fresh_start_dismissed_month"])


def held_funds_view(user, as_of):
    """Actual cash vs money held for others. 'Net cash after obligations' is a
    cash-based indicator only, not net worth. Held funds are UGX-only, so only
    UGX accounts are netted; other currencies are never added in."""
    from apps.accounting.reporting import position_summary

    held = position_summary(user, as_of)["held_funds_liability"]
    cash = ZERO
    for account in FinancialAccount.objects.filter(user=user, status=FinancialAccount.Status.ACTIVE, currency_code="UGX"):
        cash += account_balance_as_of(account, as_of)
    return {"cash": cash, "held": held, "net_cash": cash - held}


def monthly_checkpoint_summary(user, start, end):
    """Checkpoints taking effect in [start, end], each with its live variance."""
    rows = []
    total = ZERO
    for cp in BalanceCheckpoint.objects.filter(
        user=user,
        voided_at__isnull=True,
        effective_date__gte=start,
        effective_date__lte=end,
        account__status=FinancialAccount.Status.ACTIVE,
    ).select_related("account"):
        variance = live_variance(cp)
        rows.append({"checkpoint": cp, "variance": variance, "calculated": calculated_before(cp.account, cp.effective_date)})
        total += variance
    return {"rows": rows, "total_variance": total}


def net_posting_movement(user, start, end):
    """Recorded net movement across active accounts in [start, end]: every
    posting inside each account's valid window (transfers net to zero)."""
    total = ZERO
    for account in FinancialAccount.objects.filter(user=user, status=FinancialAccount.Status.ACTIVE):
        lo = max(start, balance_start_date(account))
        if lo > end:
            continue
        total += (
            AccountPosting.objects.filter(account=account, occurred_on__gte=lo, occurred_on__lte=end).aggregate(
                t=Sum("amount")
            )["t"]
            or ZERO
        )
    return total
