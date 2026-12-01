from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db import transaction as db_transaction
from django.db.models import Sum

from .models import AccountPosting, BalanceCheckpoint, FinancialAccount, Transfer, balance_start_date


def sync_postings(source_obj, specs, *, user):
    """Replace every AccountPosting tied to source_obj with the given specs,
    atomically. This is the only path that writes postings, so re-saving an
    edited transaction/transfer/repayment can never leave duplicate or
    stale postings behind — the old set is always deleted first."""
    content_type = ContentType.objects.get_for_model(source_obj)
    with db_transaction.atomic():
        AccountPosting.objects.filter(content_type=content_type, object_id=source_obj.pk).delete()
        AccountPosting.objects.bulk_create(
            [
                AccountPosting(
                    user=user,
                    content_type=content_type,
                    object_id=source_obj.pk,
                    **spec,
                )
                for spec in specs
            ]
        )


def delete_postings(source_obj):
    content_type = ContentType.objects.get_for_model(source_obj)
    AccountPosting.objects.filter(content_type=content_type, object_id=source_obj.pk).delete()


def active_checkpoint(account: FinancialAccount, as_of=None):
    """Latest un-voided checkpoint taking effect on/before `as_of` (any date if
    None). A checkpoint dated after `as_of` is invisible, which is what keeps
    every earlier month's figures exactly as they were."""
    qs = BalanceCheckpoint.objects.filter(account=account, voided_at__isnull=True)
    if as_of is not None:
        qs = qs.filter(effective_date__lte=as_of)
    return qs.order_by("-effective_date").first()


def balance_base(account: FinancialAccount, as_of=None):
    """(base_amount, first_date_that_counts) for a balance as of `as_of`:
    the latest verified checkpoint if one applies, else the original opening."""
    checkpoint = active_checkpoint(account, as_of)
    if checkpoint is not None and checkpoint.effective_date >= balance_start_date(account):
        return checkpoint.verified_balance, checkpoint.effective_date
    return account.opening_balance, balance_start_date(account)


def balance_cutoff(account: FinancialAccount):
    """Postings dated before this do not change the account's *current* balance."""
    return balance_base(account)[1]


def account_balance_as_of(account: FinancialAccount, as_of=None) -> Decimal:
    """Balance at the END of `as_of` (current balance when None):
    base + postings in [base date, as_of]. The one formula every report uses."""
    base, start = balance_base(account, as_of)
    postings = account.postings.filter(occurred_on__gte=start)
    if as_of is not None:
        postings = postings.filter(occurred_on__lte=as_of)
    return base + (postings.aggregate(total=Sum("amount"))["total"] or Decimal("0.00"))


def account_balance(account: FinancialAccount) -> Decimal:
    """Current balance: latest verified checkpoint (or the original opening
    balance) plus postings from that point on. Postings dated before the
    starting point are history, already reflected in the verified figure."""
    return account_balance_as_of(account)


def bulk_account_balances(user, accounts=None) -> dict:
    accounts = accounts if accounts is not None else FinancialAccount.objects.filter(user=user)
    # One query per account is deliberate: each has its own start/checkpoint,
    # users hold a handful of accounts, and correctness outranks micro-tuning.
    return {account.id: account_balance(account) for account in accounts}


def total_cash_on_hand(user) -> Decimal:
    balances = bulk_account_balances(user, FinancialAccount.objects.filter(user=user, status=FinancialAccount.Status.ACTIVE))
    return sum(balances.values(), Decimal("0.00"))


@db_transaction.atomic
def create_transfer(*, user, from_account, to_account, amount, fee_amount, occurred_on, description=""):
    if from_account.id == to_account.id:
        raise ValueError("Cannot transfer to the same account.")
    transfer = Transfer.objects.create(
        user=user,
        from_account=from_account,
        to_account=to_account,
        amount=amount,
        fee_amount=fee_amount or Decimal("0.00"),
        occurred_on=occurred_on,
        description=description,
    )
    _post_transfer(transfer)
    return transfer


@db_transaction.atomic
def update_transfer(transfer: Transfer, **fields):
    for key, value in fields.items():
        setattr(transfer, key, value)
    transfer.full_clean()
    transfer.save()
    _post_transfer(transfer)
    return transfer


def _post_transfer(transfer: Transfer):
    specs = [
        dict(
            account=transfer.from_account,
            amount=-transfer.amount,
            source_type=AccountPosting.SourceType.TRANSFER_OUT,
            occurred_on=transfer.occurred_on,
            description=transfer.description or f"Transfer to {transfer.to_account.name}",
        ),
        dict(
            account=transfer.to_account,
            amount=transfer.amount,
            source_type=AccountPosting.SourceType.TRANSFER_IN,
            occurred_on=transfer.occurred_on,
            description=transfer.description or f"Transfer from {transfer.from_account.name}",
        ),
    ]
    if transfer.fee_amount and transfer.fee_amount > 0:
        specs.append(
            dict(
                account=transfer.from_account,
                amount=-transfer.fee_amount,
                source_type=AccountPosting.SourceType.FEE,
                occurred_on=transfer.occurred_on,
                description=f"Transfer fee: {transfer.description}".strip(": "),
            )
        )
    sync_postings(transfer, specs, user=transfer.user)


@db_transaction.atomic
def delete_transfer(transfer: Transfer):
    delete_postings(transfer)
    transfer.delete()
