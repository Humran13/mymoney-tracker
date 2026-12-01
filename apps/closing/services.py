from datetime import timedelta
from decimal import Decimal

from django.db.models import Sum

from apps.accounts.models import AccountPosting, BalanceCheckpoint, FinancialAccount, balance_start_date
from apps.accounts.services import account_balance_as_of


def balance_as_of(user, date):
    """Total balance across active accounts as of `date`, counting only
    postings inside each account's starting window — used to reconstruct a
    historical day's opening and closing position without storing a mutable
    snapshot.

    Returns None if `date` falls before any active account's starting date
    (declared, or derived from when the account was created): the
    opening_balance figure is only known to be true from that date onwards, so
    any total computed for an earlier date would either double-count postings
    already baked into opening_balance, or invent a number that was never
    actually recorded. Callers must show "balance unavailable" rather than a 0
    or a guess."""
    accounts = list(FinancialAccount.objects.filter(user=user, status=FinancialAccount.Status.ACTIVE))
    if any(date < balance_start_date(a) for a in accounts):
        return None
    # Checkpoint-aware: a verified balance dated after `date` is invisible here,
    # so a later fresh start never rewrites an earlier day's closing figure.
    return sum((account_balance_as_of(a, date) for a in accounts), Decimal("0.00"))


def day_breakdown(user, date):
    """Cash in / cash out for one day.

    Internal transfers are deliberately excluded from cash received/paid out:
    moving money between the user's own accounts doesn't make them any richer
    or poorer, and counting both legs would inflate both sides of the same
    figure (Phase 13, accounting rule 7). They remain in `by_type` and in the
    two explicit `transfers_*` keys so the closing page can still show them,
    and a transfer *fee* — which is a genuine cost — stays in `spent`.
    """
    postings = AccountPosting.objects.filter(user=user, occurred_on=date)
    totals = dict(postings.values_list("source_type").annotate(total=Sum("amount")))
    received = sum(
        (v for k, v in totals.items() if k in (AccountPosting.SourceType.INCOME, AccountPosting.SourceType.BORROW_RECEIVE, AccountPosting.SourceType.LEND_REPAY, AccountPosting.SourceType.HELD_RECEIVE, AccountPosting.SourceType.REIMBURSE_IN, AccountPosting.SourceType.SALE_RECEIVE)),
        Decimal("0.00"),
    )
    spent = sum(
        (-v for k, v in totals.items() if k in (AccountPosting.SourceType.EXPENSE, AccountPosting.SourceType.FEE, AccountPosting.SourceType.LEND_SEND, AccountPosting.SourceType.BORROW_REPAY, AccountPosting.SourceType.BILL_PAYMENT, AccountPosting.SourceType.HELD_DISTRIBUTE, AccountPosting.SourceType.HELD_OWNER_FEE, AccountPosting.SourceType.REIMBURSE_BUY, AccountPosting.SourceType.INVENTORY_BUY, AccountPosting.SourceType.BUSINESS_FEE)),
        Decimal("0.00"),
    )
    opening_balance = balance_as_of(user, date - timedelta(days=1))
    closing_balance = balance_as_of(user, date)
    return {
        "opening_balance": opening_balance,
        "closing_balance": closing_balance,
        "balance_unavailable": opening_balance is None or closing_balance is None,
        "received": received,
        "spent": spent,
        "net": received - spent,
        "reconciliation_adjustment": reconciliation_adjustments(user, date, date),
        "by_type": totals,
        "transfers_in": totals.get(AccountPosting.SourceType.TRANSFER_IN, Decimal("0.00")),
        "transfers_out": -totals.get(AccountPosting.SourceType.TRANSFER_OUT, Decimal("0.00")),
    }


def reconciliation_adjustments(user, start, end):
    """Sum of (verified - calculated) for active monthly checkpoints taking
    effect in [start, end] on active accounts. Reported separately from cash
    received/paid out: it is a correction of the starting position, never
    income or an expense, and it creates no ledger posting."""
    from apps.accounts.checkpoints import live_variance

    total = Decimal("0.00")
    for checkpoint in BalanceCheckpoint.objects.filter(
        user=user,
        voided_at__isnull=True,
        effective_date__gte=start,
        effective_date__lte=end,
        account__status=FinancialAccount.Status.ACTIVE,
    ).select_related("account"):
        total += live_variance(checkpoint)
    return total
