"""Monthly fresh start: balance checkpoints, reporting and safety.

Realistic UGX story used throughout: MTN Mobile Money opens 1 Sep 2026 with
UGX 1,000,000, a UGX 200,000 expense is recorded on 10 Nov, so the ledger says
UGX 800,000 at the start of December. The user actually holds UGX 500,000, so
the 1 Dec checkpoint carries a -300,000 reconciliation variance.
"""

import uuid
from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounting import services as accounting_services
from apps.accounting.models import HeldFund, ReimbursementClaim
from apps.accounts import checkpoints
from apps.accounts.models import AccountPosting, BalanceCheckpoint, FinancialAccount
from apps.accounts.services import account_balance, account_balance_as_of, create_transfer
from apps.closing.services import balance_as_of, day_breakdown
from apps.core.models import AuditEvent
from apps.debts import services as debt_services
from apps.debts.models import Borrowing
from apps.reports.cash_flow import period_cash_flow
from apps.reports.services import compute_monthly_report
from apps.transactions.services import create_transaction, update_transaction
from apps.users.models import User

D = Decimal
SEP1, NOV10, NOV20, NOV30 = date(2026, 9, 1), date(2026, 11, 10), date(2026, 11, 20), date(2026, 11, 30)
DEC1, DEC5, DEC31 = date(2026, 12, 1), date(2026, 12, 5), date(2026, 12, 31)
JAN1 = date(2027, 1, 1)
TODAY_AFTER_DEC = date(2026, 12, 15)


def entry(account, balance=None, mode=checkpoints.MODE_ACTUAL):
    return {"account": account, "mode": mode, "balance": balance}


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="fresh@example.com", password="StrongPass123!")
        self.mtn = self.account("MTN Mobile Money", "1000000", FinancialAccount.AccountType.MOBILE_MONEY_MTN)

    def account(self, name, opening, kind=FinancialAccount.AccountType.CASH, user=None, start=SEP1, currency="UGX"):
        return FinancialAccount.objects.create(
            user=user or self.user, name=name, account_type=kind, currency_code=currency,
            opening_balance=D(opening), opening_balance_date=start,
        )

    def txn(self, kind, amount, day, account=None, fee="0", scope="personal"):
        return create_transaction(
            user=self.user, account=account or self.mtn, kind=kind, category=None, amount=D(amount),
            fee_amount=D(fee), date=day, description=f"{kind} {amount}", scope=scope,
        )

    def start(self, month, entries, user=None, **kwargs):
        return checkpoints.start_month(
            user=user or self.user, month=month, entries=entries, today=kwargs.pop("today", TODAY_AFTER_DEC), **kwargs
        )

    def november_then_december_checkpoint(self):
        self.txn("expense", "200000", NOV10)
        return self.start(DEC1, [entry(self.mtn, "500000")])[0]


class CheckpointCalculationTests(Base):
    def test_first_checkpoint_sets_december_without_touching_history_or_opening_fields(self):
        self.txn("expense", "200000", NOV10)
        postings_before = list(AccountPosting.objects.order_by("pk").values_list("pk", "amount", "occurred_on"))
        self.assertEqual(account_balance(self.mtn), D("800000"))
        cp = self.start(DEC1, [entry(self.mtn, "500000")])[0]
        self.mtn.refresh_from_db()
        self.assertEqual(cp.calculated_balance, D("800000.00"))
        self.assertEqual(cp.difference, D("-300000.00"))
        self.assertEqual(account_balance(self.mtn), D("500000"))
        self.assertEqual(account_balance_as_of(self.mtn, NOV30), D("800000"))  # November untouched
        self.assertEqual((self.mtn.opening_balance, self.mtn.opening_balance_date), (D("1000000"), SEP1))
        self.assertEqual(postings_before, list(AccountPosting.objects.order_by("pk").values_list("pk", "amount", "occurred_on")))
        self.txn("income", "100000", DEC5)
        self.assertEqual(account_balance(self.mtn), D("600000"))  # December flows normally

    def test_checkpoint_day_postings_count_exactly_once(self):
        self.txn("expense", "200000", NOV10)
        self.start(DEC1, [entry(self.mtn, "500000")])
        self.txn("income", "40000", DEC1)
        self.assertEqual(account_balance_as_of(self.mtn, DEC1), D("540000"))
        self.assertEqual(account_balance_as_of(self.mtn, NOV30), D("800000"))

    def test_multiple_accounts_one_submission_and_partial_verification(self):
        airtel = self.account("Airtel Money", "150000", FinancialAccount.AccountType.MOBILE_MONEY_AIRTEL)
        bank = self.account("Bank", "2000000", FinancialAccount.AccountType.BANK)
        cash = self.account("Cash Wallet", "50000")
        created = self.start(
            DEC1,
            [entry(self.mtn, "500000"), entry(airtel, "120000"), entry(bank, "1850000"), entry(cash, mode=checkpoints.MODE_SKIP)],
        )
        self.assertEqual(len(created), 3)
        self.assertEqual({c.account.name: c.difference for c in created}, {
            "MTN Mobile Money": D("-500000"), "Airtel Money": D("-30000"), "Bank": D("-150000")})
        self.assertEqual(account_balance(cash), D("50000"))  # skipped: unchanged
        status = checkpoints.month_status(self.user, DEC1)
        self.assertEqual((status["opening"], status["verified_count"], status["account_count"]), ("partial", 3, 4))

    def test_blank_is_not_zero_but_explicit_zero_is_allowed(self):
        with self.assertRaises(ValidationError):
            self.start(DEC1, [entry(self.mtn, "")])
        with self.assertRaises(ValidationError):
            self.start(DEC1, [entry(self.mtn, None)])
        self.assertEqual(BalanceCheckpoint.objects.count(), 0)
        cp = self.start(DEC1, [entry(self.mtn, "0")])[0]
        self.assertEqual(cp.verified_balance, D("0.00"))
        self.assertEqual(account_balance(self.mtn), D("0"))

    def test_use_calculated_balance_records_no_variance(self):
        self.txn("expense", "200000", NOV10)
        cp = self.start(DEC1, [entry(self.mtn, mode=checkpoints.MODE_CALCULATED)])[0]
        self.assertEqual((cp.verified_balance, cp.difference), (D("800000"), D("0")))
        self.assertEqual(cp.source, BalanceCheckpoint.Source.CALCULATED)

    def test_consecutive_checkpoints_each_month_keeps_its_own_base(self):
        self.txn("expense", "200000", NOV10)
        self.start(DEC1, [entry(self.mtn, "500000")])
        self.txn("expense", "50000", DEC5)
        self.start(JAN1, [entry(self.mtn, "400000")], today=date(2027, 1, 10))
        self.assertEqual(account_balance_as_of(self.mtn, DEC31), D("450000"))  # Dec: 500k - 50k
        self.assertEqual(account_balance(self.mtn), D("400000"))
        cp_jan = BalanceCheckpoint.objects.get(effective_date=JAN1)
        self.assertEqual(cp_jan.calculated_balance, D("450000"))
        self.assertEqual(cp_jan.difference, D("-50000"))

    def test_skipped_months_stay_unverified_and_return_after_long_inactivity(self):
        self.txn("expense", "100000", date(2026, 10, 5))
        self.start(date(2026, 11, 1), [entry(self.mtn, "850000")], today=date(2026, 11, 3))
        self.start(date(2027, 4, 1), [entry(self.mtn, "300000")], today=date(2027, 4, 9))
        for month in (date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1), date(2027, 3, 1)):
            self.assertEqual(checkpoints.month_status(self.user, month)["opening"], "not_verified")
        self.assertEqual(checkpoints.month_status(self.user, date(2027, 4, 1))["opening"], "verified")
        self.assertEqual(account_balance_as_of(self.mtn, date(2027, 3, 31)), D("850000"))
        self.assertEqual(account_balance(self.mtn), D("300000"))
        self.assertEqual(BalanceCheckpoint.objects.get(effective_date=date(2027, 4, 1)).calculated_balance, D("850000"))

    def test_invalid_dates_and_balances_are_rejected(self):
        for month in (date(2026, 12, 15), date(2027, 6, 1), date(2026, 8, 1)):  # mid-month, future, before account
            with self.assertRaises(ValidationError, msg=str(month)):
                self.start(month, [entry(self.mtn, "1")])
        with self.assertRaises(ValidationError):
            self.start(DEC1, [entry(self.mtn, "-5")])
        with self.assertRaises(ValidationError):
            self.start(DEC1, [entry(self.mtn, "abc")])
        with self.assertRaises(ValidationError):
            self.start(DEC1, [entry(self.mtn, "NaN")])
        self.assertEqual(BalanceCheckpoint.objects.count(), 0)

    def test_new_account_keeps_its_own_start_date(self):
        late = self.account("New wallet", "10000", start=date(2026, 12, 15))
        with self.assertRaises(ValidationError):
            self.start(DEC1, [entry(late, "10000")])
        self.assertEqual(account_balance(late), D("10000"))
        self.assertEqual(late.opening_balance_date, date(2026, 12, 15))

    def test_empty_account_and_archived_account(self):
        empty = self.account("Empty", "0")
        self.assertEqual(self.start(DEC1, [entry(empty, "0")])[0].verified_balance, D("0"))
        archived = self.account("Old", "5")
        archived.status = FinancialAccount.Status.ARCHIVED
        archived.save()
        with self.assertRaises(ValidationError):
            self.start(DEC1, [entry(archived, "5")])

    def test_other_currency_is_never_added_to_ugx_cash(self):
        usd = self.account("USD savings", "900", currency="USD")
        self.start(DEC1, [entry(self.mtn, "500000"), entry(usd, "950")])
        view = checkpoints.held_funds_view(self.user, DEC1)
        self.assertEqual(view["cash"], D("500000"))  # 950 USD not mixed in


class HistoryProtectionTests(Base):
    def test_backdated_and_edited_earlier_transactions_do_not_move_verified_cash(self):
        self.november_then_december_checkpoint()
        postings_before = AccountPosting.objects.count()
        late = self.txn("expense", "50000", NOV20)  # forgotten November entry
        self.assertEqual(AccountPosting.objects.count(), postings_before + 1)  # added once, nothing deleted
        self.assertEqual(account_balance_as_of(self.mtn, NOV30), D("750000"))  # November updates
        self.assertEqual(account_balance_as_of(self.mtn, DEC1), D("500000"))  # December authoritative
        self.assertEqual(account_balance(self.mtn), D("500000"))
        cp = BalanceCheckpoint.objects.get()
        self.assertEqual(cp.difference, D("-300000"))  # snapshot of what the user saw
        self.assertEqual(checkpoints.live_variance(cp), D("-250000"))  # explanation updates
        update_transaction(late, amount=D("80000"))
        self.assertEqual(account_balance(self.mtn), D("500000"))
        self.assertEqual(checkpoints.live_variance(cp), D("-220000"))  # 500k verified vs 720k calculated
        self.assertEqual(account_balance_as_of(self.mtn, NOV30), D("720000"))

    def test_later_checkpoint_never_rewrites_earlier_months(self):
        self.november_then_december_checkpoint()
        before = (balance_as_of(self.user, NOV30), account_balance_as_of(self.mtn, DEC31))
        self.start(JAN1, [entry(self.mtn, "123456")], today=date(2027, 1, 5))
        self.assertEqual(before, (balance_as_of(self.user, NOV30), account_balance_as_of(self.mtn, DEC31)))

    def test_editing_a_checkpoint_keeps_later_ones_and_writes_audit(self):
        cp = self.november_then_december_checkpoint()
        self.start(JAN1, [entry(self.mtn, "400000")], today=date(2027, 1, 5))
        preview = checkpoints.preview_update(cp, "600000")
        self.assertEqual((preview["delta"], preview["new_variance"], preview["affected_until"]), (D("100000"), D("-200000"), date(2026, 12, 31)))
        updated = checkpoints.update_checkpoint(user=self.user, checkpoint_id=cp.pk, verified_balance="600000", actor=self.user)
        self.assertEqual(updated.verified_balance, D("600000"))
        self.assertEqual(account_balance_as_of(self.mtn, DEC31), D("600000"))
        self.assertEqual(account_balance(self.mtn), D("400000"))  # January untouched
        event = AuditEvent.objects.filter(object_type="BalanceCheckpoint", object_id=str(cp.pk), action="update").latest("id")
        self.assertEqual(event.metadata["before"]["verified_balance"], "500000.00")
        self.assertEqual(event.metadata["after"]["verified_balance"], "600000.00")

    def test_stale_edit_is_refused(self):
        cp = self.november_then_december_checkpoint()
        with self.assertRaises(ValidationError):
            checkpoints.update_checkpoint(user=self.user, checkpoint_id=cp.pk, verified_balance="1", version="2000-01-01T00:00:00+00:00")
        cp.refresh_from_db()
        self.assertEqual(cp.verified_balance, D("500000"))

    def test_void_checkpoint_reverts_base_audits_and_allows_a_new_one(self):
        cp = self.november_then_december_checkpoint()
        self.start(JAN1, [entry(self.mtn, "400000")], today=date(2027, 1, 5))
        with self.assertRaises(ValidationError):
            checkpoints.void_checkpoint(user=self.user, checkpoint_id=cp.pk, reason=" ")
        checkpoints.void_checkpoint(user=self.user, checkpoint_id=cp.pk, reason="Entered wrong month", actor=self.user)
        self.assertEqual(account_balance_as_of(self.mtn, DEC31), D("800000"))  # back to the ledger
        self.assertEqual(account_balance(self.mtn), D("400000"))  # January intact
        self.assertEqual(BalanceCheckpoint.objects.filter(voided_at__isnull=False).count(), 1)
        self.assertEqual(self.start(DEC1, [entry(self.mtn, "480000")])[0].verified_balance, D("480000"))
        self.assertTrue(AuditEvent.objects.filter(object_type="BalanceCheckpoint", description__startswith="Removed").exists())

    def test_duplicate_month_and_duplicate_submission_are_rejected(self):
        key = uuid.uuid4()
        self.start(DEC1, [entry(self.mtn, "500000")], operation_key=key)
        with self.assertRaises(ValidationError):
            self.start(DEC1, [entry(self.mtn, "500000")], operation_key=key)
        with self.assertRaises(ValidationError):
            self.start(DEC1, [entry(self.mtn, "450000")], operation_key=uuid.uuid4())
        self.assertEqual(BalanceCheckpoint.objects.filter(voided_at__isnull=True).count(), 1)

    def test_failure_rolls_back_every_account_and_the_idempotency_key(self):
        airtel = self.account("Airtel Money", "150000")
        key = uuid.uuid4()
        with self.assertRaises(ValidationError):
            self.start(DEC1, [entry(self.mtn, "500000"), entry(airtel, "")], operation_key=key)
        self.assertEqual(BalanceCheckpoint.objects.count(), 0)
        self.assertFalse(AuditEvent.objects.filter(object_type="BalanceCheckpoint").exists())
        self.assertEqual(len(self.start(DEC1, [entry(self.mtn, "500000"), entry(airtel, "120000")], operation_key=key)), 2)

    def test_debt_edit_preview_ignores_postings_dated_before_the_checkpoint(self):
        from apps.debts.editing import posting_delta

        self.november_then_december_checkpoint()
        spec = dict(account=self.mtn, amount=D("999"), source_type=AccountPosting.SourceType.INCOME, occurred_on=NOV20, description="")
        dummy = Borrowing(user=self.user)
        dummy.pk = 0
        self.assertEqual(posting_delta(dummy, [spec]), {})  # before checkpoint: history only
        self.assertEqual(posting_delta(dummy, [{**spec, "occurred_on": DEC5}]), {self.mtn: D("999")})


class ReportingTests(Base):
    def setUp(self):
        super().setUp()
        self.november_then_december_checkpoint()
        self.txn("income", "100000", DEC5)

    def test_variance_is_not_income_expense_or_a_posting(self):
        report = compute_monthly_report(self.user, 2026, 12)
        self.assertEqual(report["total_income"], D("100000"))
        self.assertEqual(report["total_expenses"], D("0"))
        self.assertEqual(report["reconciliation_adjustments"], D("-300000"))
        self.assertFalse(AccountPosting.objects.filter(amount=D("-300000")).exists())
        self.assertFalse(AccountPosting.objects.filter(source_type=AccountPosting.SourceType.ADJUSTMENT).exists())
        november = compute_monthly_report(self.user, 2026, 11)
        self.assertEqual(november["reconciliation_adjustments"], D("0"))
        self.assertEqual(november["total_expenses"], D("200000"))

    def test_rollforward_identity_and_history_hold(self):
        report = compute_monthly_report(self.user, 2026, 12)
        self.assertEqual(report["opening_balance"], D("800000"))
        self.assertEqual(report["closing_balance"], D("600000"))
        self.assertEqual(
            report["opening_balance"] + report["recorded_net_movement"] + report["reconciliation_adjustments"],
            report["closing_balance"],
        )
        november = compute_monthly_report(self.user, 2026, 11)
        self.assertEqual(november["closing_balance"], D("800000"))
        self.assertEqual(november["opening_balance"] + november["recorded_net_movement"], november["closing_balance"])

    def test_cash_flow_keeps_real_movements_and_shows_adjustment_apart(self):
        cash = period_cash_flow(self.user, DEC1, DEC31)
        self.assertEqual((cash["received"], cash["spent"], cash["reconciliation_adjustments"]), (D("100000"), D("0"), D("-300000")))
        nov = period_cash_flow(self.user, date(2026, 11, 1), NOV30)
        self.assertEqual((nov["spent"], nov["reconciliation_adjustments"]), (D("200000"), D("0")))

    def test_daily_closing_and_monthly_report_agree(self):
        day = day_breakdown(self.user, DEC1)
        self.assertEqual(day["opening_balance"], D("800000"))
        self.assertEqual(day["closing_balance"], D("500000"))
        self.assertEqual(day["reconciliation_adjustment"], D("-300000"))
        self.assertEqual(day["opening_balance"] + day["received"] - day["spent"] + day["reconciliation_adjustment"], day["closing_balance"])
        self.assertEqual(day_breakdown(self.user, DEC31)["closing_balance"], compute_monthly_report(self.user, 2026, 12)["closing_balance"])
        self.assertEqual(day_breakdown(self.user, NOV30)["reconciliation_adjustment"], D("0"))

    def test_transfers_net_to_zero_and_do_not_disturb_roll_forward(self):
        bank = self.account("Bank", "1000000", FinancialAccount.AccountType.BANK)
        self.start(DEC1, [entry(bank, "1000000")])
        create_transfer(user=self.user, from_account=bank, to_account=self.mtn, amount=D("100000"), fee_amount=D("0"), occurred_on=DEC5)
        report = compute_monthly_report(self.user, 2026, 12)
        self.assertEqual(
            report["opening_balance"] + report["recorded_net_movement"] + report["reconciliation_adjustments"],
            report["closing_balance"],
        )

    def test_balance_review_page_agrees_with_central_balance(self):
        from apps.accounts.reconciliation import account_reconciliation

        info = account_reconciliation(self.mtn)
        self.assertEqual(info["current_balance"], account_balance(self.mtn))
        self.assertEqual(info["current_balance"], D("600000"))

    def test_completeness_indicator_separates_balances_from_activity(self):
        status = checkpoints.month_status(self.user, DEC1)
        self.assertEqual(status["opening"], "verified")
        self.assertEqual(status["activity"], "recorded")
        self.assertNotIn("complete", status["opening_label"].lower())
        nov = checkpoints.month_status(self.user, date(2026, 11, 1))
        self.assertEqual(nov["opening"], "not_verified")


class CarryForwardTests(Base):
    def test_charity_funds_debts_inventory_and_reimbursements_carry_forward(self):
        fund = accounting_services.create_held_fund(user=self.user, owner_name="Hope Orphanage")
        accounting_services.save_held_entry(
            user=self.user, fund=fund, kind="receipt", account=self.mtn, amount=D("200000"), fee_amount=D("0"),
            fee_bearer="owner", date=NOV10, description="Donation", notes="",
        )
        borrowing = debt_services.create_borrowing(
            user=self.user, lender_name="SACCO", amount=D("2000000"), date_borrowed=NOV10,
            receiving_account=self.mtn, due_date=None, interest_amount=D("0"), notes="",
        )
        lot = accounting_services.save_inventory_lot(
            user=self.user, product_name="Headsets", account=self.mtn, acquisition_date=NOV10,
            quantity=D("10"), purchase_cost=D("100000"),
        )
        claim = accounting_services.create_reimbursement(
            user=self.user, responsible_party="Client A", account=self.mtn, purchase_amount=D("60000"),
            purchase_date=NOV10, description="Printing",
        )
        before = (
            fund.outstanding(), borrowing.outstanding(), lot.quantity_remaining(), lot.landed_cost, claim.outstanding(),
            HeldFund.objects.count(),
        )
        # Ledger: 1,000,000 + 200,000 + 2,000,000 - 100,000 - 60,000 = 3,040,000; user actually holds 500,000.
        cp = self.start(DEC1, [entry(self.mtn, "500000")])[0]
        self.assertEqual(cp.calculated_balance, D("3040000"))
        for obj in (fund, borrowing, lot, claim):
            obj.refresh_from_db()
        after = (
            fund.outstanding(), borrowing.outstanding(), lot.quantity_remaining(), lot.landed_cost, claim.outstanding(),
            HeldFund.objects.count(),
        )
        self.assertEqual(before, after)
        self.assertEqual(borrowing.outstanding(), D("2000000"))
        self.assertEqual(fund.outstanding(), D("200000"))
        self.assertEqual(ReimbursementClaim.objects.get().outstanding(), D("60000"))
        view = checkpoints.held_funds_view(self.user, DEC1)
        self.assertEqual((view["cash"], view["held"], view["net_cash"]), (D("500000"), D("200000"), D("300000")))
        december = compute_monthly_report(self.user, 2026, 12)
        self.assertEqual(december["held_funds_liability"], D("200000"))
        self.assertEqual(december["net_cash_after_held_funds"], D("300000"))
        self.assertEqual((december["total_income"], december["held_received"]), (D("0"), D("0")))  # not income

    def test_lending_receivable_carries_forward(self):
        lending = debt_services.create_lending(
            user=self.user, borrower_name="Peter", amount=D("300000"), date_lent=NOV10,
            source_account=self.mtn, due_date=None, interest_amount=D("0"), notes="",
        )
        self.start(DEC1, [entry(self.mtn, "500000")])
        lending.refresh_from_db()
        self.assertEqual(lending.outstanding(), D("300000"))


class IsolationAndPagesTests(Base):
    def setUp(self):
        super().setUp()
        self.other = User.objects.create_user(email="other@example.com", password="StrongPass123!")
        self.other_account = self.account("Other MTN", "777", user=self.other)
        self.user.profile.first_time_setup_complete = True
        self.user.profile.save()
        self.client.force_login(self.user)

    def month_post(self, **extra):
        month = checkpoints.month_start(timezone.localdate())
        data = {"month": month.strftime("%Y-%m"), f"balance_{self.mtn.pk}": "500000", "step": "preview"}
        data.update(extra)
        return month, data

    def test_service_rejects_other_users_account(self):
        with self.assertRaises(ValidationError):
            self.start(DEC1, [entry(self.other_account, "5")])
        self.assertEqual(BalanceCheckpoint.objects.count(), 0)

    def test_web_flow_preview_confirm_and_double_submit(self):
        month, data = self.month_post()
        page = self.client.get("/accounts/start-month/")
        self.assertContains(page, "Start New Month")
        key = str(uuid.uuid4())
        preview = self.client.post("/accounts/start-month/", {**data, "operation_key": key})
        self.assertContains(preview, "Reconciliation difference")
        self.assertEqual(BalanceCheckpoint.objects.count(), 0)  # preview saves nothing
        confirm = {**data, "step": "confirm", "operation_key": key}
        self.assertEqual(self.client.post("/accounts/start-month/", confirm).status_code, 302)
        self.assertEqual(BalanceCheckpoint.objects.get().verified_balance, D("500000"))
        again = self.client.post("/accounts/start-month/", confirm)
        self.assertEqual(again.status_code, 200)  # refused, not duplicated
        self.assertEqual(BalanceCheckpoint.objects.count(), 1)

    def test_web_blank_is_left_unverified_and_zero_is_explicit(self):
        month, data = self.month_post()
        data[f"balance_{self.mtn.pk}"] = ""
        resp = self.client.post("/accounts/start-month/", data)
        self.assertContains(resp, "Choose at least one account")
        data[f"balance_{self.mtn.pk}"] = "0"
        resp = self.client.post("/accounts/start-month/", {**data, "step": "confirm", "operation_key": str(uuid.uuid4())})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(BalanceCheckpoint.objects.get().verified_balance, D("0"))

    def test_web_cross_user_edit_remove_are_404_and_forged_account_is_ignored(self):
        cp = BalanceCheckpoint.objects.create(
            user=self.other, account=self.other_account, effective_date=DEC1, verified_balance=D("1"), calculated_balance=D("777"))
        self.assertEqual(self.client.get(f"/accounts/balance-checkpoints/{cp.pk}/edit/").status_code, 404)
        self.assertEqual(self.client.post(f"/accounts/balance-checkpoints/{cp.pk}/remove/", {"reason": "x"}).status_code, 404)
        month, data = self.month_post()
        data[f"balance_{self.other_account.pk}"] = "999"
        self.client.post("/accounts/start-month/", {**data, "step": "confirm", "operation_key": str(uuid.uuid4())})
        self.assertFalse(BalanceCheckpoint.objects.filter(account=self.other_account, verified_balance=D("999")).exists())

    def test_edit_and_remove_pages(self):
        month, data = self.month_post()
        self.client.post("/accounts/start-month/", {**data, "step": "confirm", "operation_key": str(uuid.uuid4())})
        cp = BalanceCheckpoint.objects.get()
        edit = f"/accounts/balance-checkpoints/{cp.pk}/edit/"
        self.assertContains(self.client.post(edit, {"verified_balance": "450000", "version": cp.updated_at.isoformat()}), "Review before saving")
        cp.refresh_from_db()
        self.assertEqual(cp.verified_balance, D("500000"))  # preview did not save
        self.client.post(edit, {"step": "confirm", "verified_balance": "450000", "version": cp.updated_at.isoformat()})
        cp.refresh_from_db()
        self.assertEqual(cp.verified_balance, D("450000"))
        self.assertContains(self.client.get("/accounts/balance-checkpoints/"), "Verified balances")
        self.client.post(f"/accounts/balance-checkpoints/{cp.pk}/remove/", {"reason": "Wrong"})
        cp.refresh_from_db()
        self.assertIsNotNone(cp.voided_at)

    def test_reminder_shows_dismisses_and_never_blocks(self):
        self.mtn.opening_balance_date = date(2020, 1, 1)
        self.mtn.save()
        home = self.client.get("/")
        self.assertContains(home, "fresh-start-reminder")
        self.assertEqual(self.client.post("/accounts/start-month/dismiss/").status_code, 302)
        self.assertNotContains(self.client.get("/"), "fresh-start-reminder")

    def test_reminder_hidden_once_verified(self):
        self.mtn.opening_balance_date = date(2020, 1, 1)
        self.mtn.save()
        month, data = self.month_post()
        self.client.post("/accounts/start-month/", {**data, "step": "confirm", "operation_key": str(uuid.uuid4())})
        self.assertNotContains(self.client.get("/"), "fresh-start-reminder")

    def test_reports_pages_render_with_checkpoints(self):
        month, data = self.month_post()
        self.client.post("/accounts/start-month/", {**data, "step": "confirm", "operation_key": str(uuid.uuid4())})
        self.assertContains(self.client.get(f"/reports/?year={month.year}&month={month.month}"), "Balance roll-forward")
        self.assertEqual(self.client.get(f"/reports/export/csv/?year={month.year}&month={month.month}").status_code, 200)
        self.assertEqual(self.client.get("/accounts/").status_code, 200)


class ApiTests(Base):
    def setUp(self):
        super().setUp()
        self.other = User.objects.create_user(email="other@example.com", password="StrongPass123!")
        self.other_account = self.account("Other MTN", "777", user=self.other)
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        self.month = checkpoints.month_start(timezone.localdate()).isoformat()

    def test_api_preview_create_edit_void_and_isolation(self):
        body = {"month": self.month, "entries": [{"account": self.mtn.pk, "mode": "actual", "balance": "500000"}]}
        preview = self.api.post("/api/v1/balance-checkpoints/start-month/", {**body, "preview": True}, format="json")
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()["rows"][0]["difference"], "-500000.00")
        self.assertEqual(BalanceCheckpoint.objects.count(), 0)
        created = self.api.post("/api/v1/balance-checkpoints/start-month/", body, format="json")
        self.assertEqual(created.status_code, 201)
        cp_id = created.json()[0]["id"]
        self.assertEqual(D(str(self.api.get("/api/v1/accounts/").json()["results"][0]["balance"])), D("500000"))
        patched = self.api.patch(f"/api/v1/balance-checkpoints/{cp_id}/", {"verified_balance": "450000"}, format="json")
        self.assertEqual(patched.json()["verified_balance"], "450000.00")
        self.assertEqual(self.api.post("/api/v1/balance-checkpoints/start-month/", body, format="json").status_code, 400)
        foreign = BalanceCheckpoint.objects.create(
            user=self.other, account=self.other_account, effective_date=DEC1, verified_balance=D("1"), calculated_balance=D("777"))
        self.assertEqual(len(self.api.get("/api/v1/balance-checkpoints/").json()["results"]), 1)
        self.assertEqual(self.api.post(f"/api/v1/balance-checkpoints/{foreign.pk}/void/", {"reason": "x"}, format="json").status_code, 404)
        self.assertEqual(self.api.post(f"/api/v1/balance-checkpoints/{cp_id}/void/", {"reason": ""}, format="json").status_code, 400)
        self.assertEqual(self.api.post(f"/api/v1/balance-checkpoints/{cp_id}/void/", {"reason": "typo"}, format="json").status_code, 200)

    def test_api_rejects_blank_balance_foreign_account_and_bad_month(self):
        for entries in (
            [{"account": self.mtn.pk, "mode": "actual", "balance": ""}],
            [{"account": self.mtn.pk, "mode": "actual"}],
            [{"account": self.other_account.pk, "mode": "actual", "balance": "5"}],
        ):
            resp = self.api.post("/api/v1/balance-checkpoints/start-month/", {"month": self.month, "entries": entries}, format="json")
            self.assertEqual(resp.status_code, 400, entries)
        bad = self.api.post("/api/v1/balance-checkpoints/start-month/", {"month": "2026-12-15", "entries": [{"account": self.mtn.pk, "balance": "1"}]}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(BalanceCheckpoint.objects.count(), 0)

    def test_api_and_web_produce_identical_results(self):
        twin = User.objects.create_user(email="twin@example.com", password="StrongPass123!")
        twin_mtn = self.account("MTN Mobile Money", "1000000", user=twin)
        self.txn("expense", "200000", NOV10)
        create_transaction(user=twin, account=twin_mtn, kind="expense", category=None, amount=D("200000"),
                           fee_amount=D("0"), date=NOV10, description="e")
        self.api.post("/api/v1/balance-checkpoints/start-month/",
                      {"month": self.month, "entries": [{"account": self.mtn.pk, "balance": "500000"}]}, format="json")
        web = self.client_class()
        web.force_login(twin)
        key = str(uuid.uuid4())
        month_key = self.month[:7]
        web.post("/accounts/start-month/", {"month": month_key, f"balance_{twin_mtn.pk}": "500000", "step": "confirm", "operation_key": key})
        a, b = BalanceCheckpoint.objects.get(user=self.user), BalanceCheckpoint.objects.get(user=twin)
        self.assertEqual((a.verified_balance, a.calculated_balance, a.difference), (b.verified_balance, b.calculated_balance, b.difference))
        self.assertEqual(account_balance(self.mtn), account_balance(twin_mtn))
