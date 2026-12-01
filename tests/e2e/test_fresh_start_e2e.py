"""Start New Month in a real browser: layout at phone/tablet/desktop widths,
preview-before-save, blank-vs-zero validation, and the confirmed result."""

import datetime

import pytest

from apps.accounts.models import BalanceCheckpoint, FinancialAccount

WIDTHS = [320, 375, 768, 1280]


def _no_overflow(page, width):
    scroll_width = page.evaluate("document.documentElement.scrollWidth")
    assert scroll_width <= width + 2, f"horizontal overflow at {width}px: scrollWidth={scroll_width}"


@pytest.fixture
def started_account(seeded_user):
    user, account = seeded_user
    account.opening_balance_date = datetime.date(2020, 1, 1)
    account.save()
    other = FinancialAccount.objects.create(
        user=user, name="Airtel Money", account_type="mobile_money_airtel",
        opening_balance=150000, opening_balance_date=datetime.date(2020, 1, 1),
    )
    return user, account, other


@pytest.mark.parametrize("width", WIDTHS)
def test_start_month_flow_has_no_overflow_and_saves_after_preview(signed_in_page, started_account, live_server, width):
    page, user, wallet = signed_in_page
    _, wallet, airtel = started_account
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{live_server.url}/accounts/start-month/")
    page.wait_for_load_state("networkidle")
    _no_overflow(page, width)

    page.fill(f"#balance_{wallet.pk}", "350,000")
    page.fill(f"#balance_{airtel.pk}", "0")  # explicit zero is a real answer
    page.get_by_role("button", name="Review differences").click()
    page.wait_for_load_state("networkidle")
    preview = page.get_by_test_id("preview")
    preview.wait_for(state="visible")
    assert "Reconciliation difference" in preview.inner_text()
    assert BalanceCheckpoint.objects.count() == 0  # nothing saved by previewing
    _no_overflow(page, width)

    with page.expect_navigation():
        page.get_by_role("button", name="Confirm and start").click()
    page.wait_for_load_state("networkidle")
    assert "/accounts/balance-checkpoints/" in page.url
    _no_overflow(page, width)
    saved = {c.account.name: c.verified_balance for c in BalanceCheckpoint.objects.select_related("account")}
    assert saved["Cash Wallet"] == 350000
    assert saved["Airtel Money"] == 0


def test_blank_everywhere_is_not_treated_as_zero(signed_in_page, started_account, live_server):
    page, _, _ = signed_in_page
    page.goto(f"{live_server.url}/accounts/start-month/")
    page.get_by_role("button", name="Review differences").click()
    page.wait_for_load_state("networkidle")
    assert "Choose at least one account" in page.inner_text("body")
    assert BalanceCheckpoint.objects.count() == 0


def test_edit_page_preview_at_320px(signed_in_page, started_account, live_server):
    page, user, wallet = signed_in_page
    BalanceCheckpoint.objects.create(
        user=user, account=wallet, effective_date=datetime.date.today().replace(day=1),
        verified_balance=500000, calculated_balance=500000,
    )
    cp = BalanceCheckpoint.objects.get()
    page.set_viewport_size({"width": 320, "height": 800})
    page.goto(f"{live_server.url}/accounts/balance-checkpoints/{cp.pk}/edit/")
    page.fill("#verified_balance", "450000")
    page.get_by_role("button", name="Preview change").click()
    page.get_by_test_id("preview").wait_for(state="visible")
    _no_overflow(page, 320)
    page.goto(f"{live_server.url}/accounts/balance-checkpoints/")
    page.wait_for_load_state("networkidle")
    _no_overflow(page, 320)
