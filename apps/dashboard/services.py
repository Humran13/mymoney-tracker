from datetime import date, timedelta
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.utils import timezone

from apps.accounts.models import FinancialAccount
from apps.accounts.services import bulk_account_balances
from apps.bills.models import RecurringBill
from apps.budgets.models import Budget
from apps.closing.services import day_breakdown
from apps.core.currency import format_money
from apps.debts.models import Borrowing, Lending
from apps.goals.models import SavingsGoal
from apps.goals.services import savings_target_calculator
from apps.reports.services import compute_monthly_report
from apps.accounting.reporting import period_summary
from apps.accounts import checkpoints as checkpoint_services

ANALYSIS_URL_NAME = "reports:income_vs_expenses"


def resolve_month(value, today=None):
    """Parse a `YYYY-MM` dashboard month selector. Anything unparseable or
    out of a sane range falls back to the current month rather than erroring —
    this is a display filter, not a data write."""
    if today is None:
        today = timezone.localdate()
    if value:
        try:
            year_str, month_str = value.split("-")
            year, month = int(year_str), int(month_str)
            if 2000 <= year <= 2100 and 1 <= month <= 12:
                return year, month
        except (ValueError, AttributeError):
            pass
    return today.year, today.month


def month_links(year, month, today=None):
    if today is None:
        today = timezone.localdate()
    first = date(year, month, 1)
    previous = first - relativedelta(months=1)
    following = first + relativedelta(months=1)
    return {
        "previous": previous.strftime("%Y-%m"),
        "next": following.strftime("%Y-%m"),
        "next_disabled": following > today,
    }


def health_warnings(user, report, goals, *, month_label=None, month_is_current=True):
    """Each warning carries the page that explains it, so the dashboard figure
    is never a dead end (Phase 13, improvement 1: the "expenses exceed income"
    line has to be clickable, not just asserted)."""
    from django.urls import reverse

    warnings = []
    analysis_url = reverse(ANALYSIS_URL_NAME)
    income = report["total_income"]
    expenses = report["total_expenses"]

    if expenses > income and (income > 0 or expenses > 0):
        shortfall = expenses - income
        when = "this month" if month_is_current else (month_label or "this month")
        warnings.append(
            {
                "text": (
                    f"Your expenses exceed your income {when} by "
                    f"{format_money(shortfall, user.profile.currency_code)}."
                ),
                "url": analysis_url,
                "link_text": "See where the money went",
            }
        )

    overdue_borrowings = [b for b in Borrowing.objects.filter(user=user, status=Borrowing.Status.ACTIVE) if b.is_overdue()]
    if overdue_borrowings:
        warnings.append(
            {"text": f"You have {len(overdue_borrowings)} overdue repayment(s) to lenders.", "url": None, "link_text": None}
        )

    overdue_lendings = [lend for lend in Lending.objects.filter(user=user, status=Lending.Status.ACTIVE) if lend.is_overdue()]
    if overdue_lendings:
        warnings.append(
            {
                "text": f"{len(overdue_lendings)} borrower(s) have overdue repayments owed to you.",
                "url": None,
                "link_text": None,
            }
        )

    for budget in Budget.objects.filter(user=user, month=report["start"]):
        if budget.percent_used() >= 100:
            warnings.append(
                {
                    "text": f"Your '{budget.category.name}' budget is fully used ({budget.percent_used()}%).",
                    "url": None,
                    "link_text": None,
                }
            )

    for goal in goals:
        if goal.status != SavingsGoal.Status.ACTIVE or not goal.deadline:
            continue
        calc = savings_target_calculator(goal)
        if calc["shortfall"] and calc["shortfall"] > 0:
            warnings.append(
                {
                    "text": f"Your current savings pace is below target for '{goal.name}'.",
                    "url": None,
                    "link_text": None,
                }
            )

    return warnings


TREND_PERIOD_CHOICES = [
    ("24h", "Last 24 Hours"),
    ("7d", "Last 7 Days"),
    ("30d", "Last 30 Days"),
    ("3m", "Last 3 Months"),
    ("6m", "Last 6 Months"),
    ("12m", "Last 12 Months"),
    ("this_year", "This Year"),
    ("last_year", "Last Year"),
    ("all_time", "All Time"),
    ("custom", "Custom Date Range"),
]
TREND_PERIOD_LABELS = dict(TREND_PERIOD_CHOICES)
TREND_DEFAULT_PERIOD = "6m"

#: Honest statement of what "Last 24 Hours" can and cannot mean here. A
#: Transaction/AccountPosting stores a calendar `date` only — no wall-clock
#: time — so a true rolling 24-hour window genuinely cannot be reconstructed.
#: Rather than fabricate an hourly curve (or, worse, use `created_at` as if it
#: were when the money moved), the 24-hour option reports today's calendar-day
#: total and says so, in the chart title and under it.
TREND_24H_NOTE = (
    "Your transactions are recorded by calendar date, not by time of day, so this shows "
    "everything recorded today rather than an exact rolling 24-hour window."
)


def spending_trend(user, period=TREND_DEFAULT_PERIOD, start=None, end=None):
    """Expense totals for the selected period, bucketed by day/month/year
    depending on the span. Buckets with no expenses are included (as 0),
    never skipped — the trend line must show a full, continuous period."""
    from django.db.models import Sum

    from apps.transactions.models import Transaction

    today = timezone.localdate()

    if period == "custom" and start and end and start <= end:
        start_date, end_date = start, end
    else:
        period = period if period in TREND_PERIOD_LABELS and period != "custom" else TREND_DEFAULT_PERIOD
        start_date = end_date = None

    if period == "24h":
        # See TREND_24H_NOTE: only a calendar day is knowable, so "last 24
        # hours" is honestly reported as today.
        end_date = start_date = today
    elif period == "7d":
        end_date, start_date = today, today - timedelta(days=6)
    elif period == "30d":
        end_date, start_date = today, today - timedelta(days=29)
    elif period == "3m":
        end_date = today
        start_date = today.replace(day=1) - relativedelta(months=2)
    elif period == "6m":
        end_date = today
        start_date = today.replace(day=1) - relativedelta(months=5)
    elif period == "12m":
        end_date = today
        start_date = today.replace(day=1) - relativedelta(months=11)
    elif period == "this_year":
        end_date = today
        start_date = today.replace(month=1, day=1)
    elif period == "last_year":
        start_date = today.replace(year=today.year - 1, month=1, day=1)
        end_date = today.replace(year=today.year - 1, month=12, day=31)
    elif period == "all_time":
        first_tx = Transaction.objects.filter(user=user).order_by("date").first()
        start_date = first_tx.date if first_tx else today
        end_date = today
    # else: period == "custom" — start_date/end_date already set above

    span_days = (end_date - start_date).days

    if period in ("24h", "7d", "30d"):
        granularity = "day"
    elif period == "custom":
        granularity = "day" if span_days <= 62 else "month" if span_days <= 730 else "year"
    elif period == "all_time":
        granularity = "year" if span_days > 730 else "month"
    else:
        granularity = "month"

    labels, totals = [], []
    base_qs = Transaction.objects.filter(user=user, kind="expense", scope=Transaction.Scope.PERSONAL)

    if granularity == "day":
        d = start_date
        while d <= end_date:
            total = base_qs.filter(date=d).aggregate(t=Sum("amount"))["t"] or Decimal("0.00")
            total += period_summary(user, d, d)["additional_personal_expenses"]
            labels.append("Today" if period == "24h" else d.strftime("%d %b"))
            totals.append(float(total))
            d += timedelta(days=1)
    elif granularity == "month":
        cur = start_date.replace(day=1)
        end_month = end_date.replace(day=1)
        while cur <= end_month:
            bucket_end = min(cur + relativedelta(months=1, days=-1), end_date)
            total = base_qs.filter(date__gte=cur, date__lte=bucket_end).aggregate(t=Sum("amount"))["t"] or Decimal("0.00")
            total += period_summary(user, cur, bucket_end)["additional_personal_expenses"]
            labels.append(cur.strftime("%b %Y"))
            totals.append(float(total))
            cur += relativedelta(months=1)
    else:  # year
        for year in range(start_date.year, end_date.year + 1):
            bucket_start = max(date(year, 1, 1), start_date)
            bucket_end = min(date(year, 12, 31), end_date)
            total = base_qs.filter(date__gte=bucket_start, date__lte=bucket_end).aggregate(t=Sum("amount"))["t"] or Decimal("0.00")
            total += period_summary(user, bucket_start, bucket_end)["additional_personal_expenses"]
            labels.append(str(year))
            totals.append(float(total))

    if period == "custom":
        title = f"Spending trend ({start_date.strftime('%d %b %Y')} – {end_date.strftime('%d %b %Y')})"
    elif period == "24h":
        title = "Spending trend (Last 24 Hours — today so far)"
    else:
        title = f"Spending trend ({TREND_PERIOD_LABELS[period]})"

    return {
        "labels": labels,
        "totals": totals,
        "title": title,
        "note": TREND_24H_NOTE if period == "24h" else None,
        "period": period,
        "start": start_date.isoformat(),
        "end": end_date.isoformat(),
    }


def compute_dashboard(user, month_param=None):
    today = timezone.localdate()
    year, month = resolve_month(month_param, today)
    accounts = FinancialAccount.objects.filter(user=user, status=FinancialAccount.Status.ACTIVE)
    balances = bulk_account_balances(user, accounts)
    total_balance = sum(balances.values(), Decimal("0.00"))

    today_breakdown = day_breakdown(user, today)
    # Exactly one monthly aggregation for the whole page: the comparison card
    # and the warning text read the same dict, so they can never disagree.
    report = compute_monthly_report(user, year, month)
    month_label = report["start"].strftime("%B %Y")
    month_is_current = (year, month) == (today.year, today.month)

    goals = list(SavingsGoal.objects.filter(user=user, status=SavingsGoal.Status.ACTIVE))
    upcoming_bills = [b for b in RecurringBill.objects.filter(user=user, status=RecurringBill.Status.ACTIVE) if b.is_due_soon(7) or b.is_overdue()]
    overdue_bills = [b for b in upcoming_bills if b.is_overdue()]

    warnings = health_warnings(user, report, goals, month_label=month_label, month_is_current=month_is_current)
    profile = user.profile
    trend = spending_trend(
        user,
        profile.dashboard_trend_period or TREND_DEFAULT_PERIOD,
        profile.dashboard_trend_start,
        profile.dashboard_trend_end,
    )

    return {
        "today": today,
        "accounts": accounts,
        "balances": balances,
        "total_balance": total_balance,
        "today_received": today_breakdown["received"],
        "today_spent": today_breakdown["spent"],
        "today_net": today_breakdown["net"],
        "monthly_income": report["total_income"],
        "monthly_expenses": report["total_expenses"],
        "monthly_difference": report["total_income"] - report["total_expenses"],
        "business_revenue": report["business_revenue"],
        "business_cogs": report["cost_of_goods_sold"],
        "business_gross_profit": report["business_gross_profit"],
        "business_net_profit": report["business_net_profit"],
        "held_funds_liability": report["held_funds_liability"],
        "net_cash_after_held_funds": report["net_cash_after_held_funds"],
        "fresh_start_reminder": checkpoint_services.reminder_due(user, today),
        "reimbursement_receivable": report["reimbursement_receivable"],
        "customer_receivable": report["customer_receivable"],
        "month_value": f"{year:04d}-{month:02d}",
        "month_label": month_label,
        "month_is_current": month_is_current,
        "month_links": month_links(year, month, today),
        "money_owed_by_me": sum((b.outstanding() for b in Borrowing.objects.filter(user=user, status=Borrowing.Status.ACTIVE)), Decimal("0.00")),
        "money_owed_to_me": sum((l.outstanding() for l in Lending.objects.filter(user=user, status=Lending.Status.ACTIVE)), Decimal("0.00")),
        "upcoming_bills": upcoming_bills,
        "overdue_bills_count": len(overdue_bills),
        "goals": goals,
        "warnings": warnings,
        "trend_labels": trend["labels"],
        "trend_totals": trend["totals"],
        "trend_title": trend["title"],
        "trend_note": trend.get("note"),
        "trend_period": trend["period"],
        "trend_start": profile.dashboard_trend_start,
        "trend_end": profile.dashboard_trend_end,
        "trend_period_choices": TREND_PERIOD_CHOICES,
    }

