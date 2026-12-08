import base64
import calendar
import hashlib
import hmac
import json
import os
import struct
import time
from contextlib import contextmanager
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import quote, unquote

import pytest
from playwright.sync_api import Page, expect, sync_playwright
from utils.learning_helper import BASE_URL, goto, settle


PAY_RUNS_URL = f"{BASE_URL}/payroll/pay-runs"
# Admin Payroll pages sit behind an authenticator check. The tests reuse a verified HR session saved here; when it
# has expired they verify again with PAYROLL_HR_TOTP_SECRET (preferred) or the next unused code from
# PAYROLL_HR_RECOVERY_CODES (comma separated, each works once).
HR_STATE = os.path.expanduser(os.environ.get("PAYROLL_HR_STATE", "~/.organice/payroll_hr_state.json"))
USED_CODES = HR_STATE + ".used-codes"
# Dedicated QA employee for the proration tests. Its baseline is hire = relieving = 2024-01-01, which keeps it out
# of every real pay run; a test opens the dates it needs and restores the baseline afterwards.
QA_EMPLOYEE_ID = 247
QA_EMPLOYEE = "AutoUser_tNuUc"
QA_EMPLOYEE_EMAIL = "zoBUb@testmail.com"
QA_BASELINE = ("2024-01-01", "2024-01-01")
NOT_RELIEVED = "2099-12-31"
# policy leave type ids on the "Morning" leave policy both employees are on
LOP_LEAVE = 57
QA_REASON = "QA payroll"
LOP_LINE = "LOP"
# rupees of rounding drift allowed between our figures and the app's (it rounds every component separately)
TOLERANCE = 2


def api_headers(page: Page):
    # the meta csrf token goes stale after the SPA login, the XSRF cookie doesn't
    token = unquote(next(c["value"] for c in page.context.cookies() if c["name"] == "XSRF-TOKEN"))
    return {"X-XSRF-TOKEN": token, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}


def page_props(page: Page):
    return json.loads(page.locator("[data-page]").first.get_attribute("data-page"))["props"]


def props_at(page: Page, url):
    goto(page, url)
    return page_props(page)


def dev_login(page: Page, role):
    page.goto(BASE_URL)
    page.get_by_test_id(f"dev-login-link-{role}").click()
    page.wait_for_url(lambda url: "/dashboard" in url or "/payroll" in url)
    settle(page)


def totp(secret):
    key = base64.b32decode(secret.upper().replace(" ", "") + "=" * (-len(secret.replace(" ", "")) % 8))
    digest = hmac.new(key, struct.pack(">Q", int(time.time()) // 30), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def next_recovery_code():
    codes = [c.strip() for c in os.environ.get("PAYROLL_HR_RECOVERY_CODES", "").split(",") if c.strip()]
    used = set(open(USED_CODES).read().split()) if os.path.exists(USED_CODES) else set()
    unused = [c for c in codes if c not in used]
    if not unused:
        return None
    with open(USED_CODES, "a") as f:
        f.write(unused[0] + "\n")
    return unused[0]


def verify_payroll(page: Page):
    """Gets past the Payroll authenticator check, or fails with what to set."""
    goto(page, f"{BASE_URL}/payroll")
    if "/payroll/security/verify" not in page.url:
        return
    secret = os.environ.get("PAYROLL_HR_TOTP_SECRET")
    code = totp(secret) if secret else next_recovery_code()
    if not code:
        pytest.fail("The saved Payroll HR session has expired. Set PAYROLL_HR_TOTP_SECRET, or "
                    "PAYROLL_HR_RECOVERY_CODES (unused HR recovery codes), and run again.")
    if not secret:
        page.get_by_role("button", name="Use a recovery code instead").click()
        page.get_by_placeholder("XXXXX-XXXXX").fill(code)
    else:
        page.locator("main input").first.fill(code)
    page.keyboard.press("Enter")
    page.wait_for_url(lambda url: "/payroll/security" not in url, timeout=15000)


def open_hr(browser):
    """HR page with Payroll unlocked; the verified session is saved for the next test."""
    state = HR_STATE if os.path.exists(HR_STATE) else None
    context = browser.new_context(storage_state=state, viewport={"width": 1600, "height": 900})
    page = context.new_page()
    page.goto(f"{BASE_URL}/payroll")
    if "/dashboard" not in page.url and "/payroll" not in page.url:
        dev_login(page, "hr")
    verify_payroll(page)
    os.makedirs(os.path.dirname(HR_STATE), exist_ok=True)
    context.storage_state(path=HR_STATE)
    return page


def open_admin(browser):
    page = browser.new_context(viewport={"width": 1600, "height": 900}).new_page()
    dev_login(page, "admin")
    return page


def open_browser(p):
    """(browser, hr, admin): HR runs payroll, admin edits employee dates and leaves."""
    browser = p.chromium.launch(headless=os.environ.get("HEADLESS") == "1")
    return browser, open_hr(browser), open_admin(browser)


def employee_row(admin: Page, email):
    users = props_at(admin, f"{BASE_URL}/users?search={quote(email)}")["users"]["data"]
    return next(u for u in users if u["email"].lower() == email.lower())


def save_employee_dates(admin: Page, email, hire, relieving):
    goto(admin, f"{BASE_URL}/users?search={quote(email)}")
    admin.locator("main tr").filter(has_text=email).first.get_by_role("button", name="Edit").click()
    admin.locator("#hire_date").fill(hire)
    admin.locator("#relieving_date").fill(relieving or "")
    admin.get_by_role("button", name="Save changes").click()
    expect(admin.get_by_text("Employee details updated successfully.").first).to_be_visible(timeout=10000)
    row = employee_row(admin, email)
    assert (row["hire_date"], row["relieving_date"]) == (hire, relieving), \
        f"dates not saved for {email}: {row['hire_date']} / {row['relieving_date']}"


@contextmanager
def employee_dates(admin: Page, hire, relieving=None, email=QA_EMPLOYEE_EMAIL):
    """Sets an employee's hire / relieving dates for the test and puts the old ones back afterwards.
    A relieving date can't be removed once saved (an empty field is ignored), so for the QA employee "not relieved"
    is a far-future date, and other employees are never given one they didn't already have."""
    row = employee_row(admin, email)
    before = (row["hire_date"], row["relieving_date"])
    if email == QA_EMPLOYEE_EMAIL:
        before = QA_BASELINE
        relieving = relieving or NOT_RELIEVED
    else:
        assert relieving == before[1], f"refusing to change {email}'s relieving date: it couldn't be removed again"
    save_employee_dates(admin, email, hire, relieving)
    try:
        yield
    finally:
        save_employee_dates(admin, email, *before)


def apply_leave(admin: Page, start, end=None, user_id=QA_EMPLOYEE_ID, leave_type=LOP_LEAVE, half=None, tag=""):
    """Applies a leave on the employee's behalf and returns its id, or None when the app refuses it.
    half: 'first_session' / 'second_session' for a half-day leave."""
    reason = f"{QA_REASON} {tag}".strip()
    goto(admin, f"{BASE_URL}/leave/dashboard")
    admin.request.post(f"{BASE_URL}/leave", headers=api_headers(admin), max_redirects=0, multipart={
        "leaveId": "", "start_date": str(start), "end_date": str(end or start), "reason": reason,
        "policy_leave_type_id": str(leave_type), "day_type": "half" if half else "full",
        "start_half_session": half or "", "end_half_session": half or "", "supporting_document": "",
        "user_id": str(user_id), "user_ids": "", "shift": "morning", "is_short_notice": "0"})
    rows = props_at(admin, f"{BASE_URL}/leave/manageRequests?status=pending")["leaveRequests"]["data"]
    created = [r for r in rows if r["user_id"] == user_id and r["reason"] == reason
               and r["start_date"] == str(start) and r["status"] == "pending"]
    return created[0]["id"] if created else None


def set_leave_status(admin: Page, leave_id, status):
    response = admin.request.patch(f"{BASE_URL}/leave/{leave_id}/status", data={"status": status, "action_reason": QA_REASON},
                                   headers=api_headers(admin), max_redirects=0)
    assert response.status in (200, 302, 303), f"setting leave {leave_id} to {status} failed: {response.status}"


def cancel_leave(admin: Page, leave_id):
    response = admin.request.fetch(f"{BASE_URL}/leave/{leave_id}/cancel", method="DELETE",
                                   data={"status": "cancel", "action_reason": QA_REASON},
                                   headers=api_headers(admin), max_redirects=0)
    assert response.status in (200, 302, 303), f"cancelling leave {leave_id} failed: {response.status}"


def delete_leave(admin: Page, leave_id):
    admin.request.delete(f"{BASE_URL}/leave/{leave_id}", headers=api_headers(admin), max_redirects=0)


@contextmanager
def leaves(admin: Page, *specs, user_id=QA_EMPLOYEE_ID):
    """Applies leaves for the test and deletes them afterwards. Each spec is a dict of apply_leave() arguments plus
    status ('approved' by default, 'pending', 'rejected' or 'cancelled'). Yields the leave ids."""
    ids = []
    try:
        for spec in specs:
            spec = dict(spec)
            status = spec.pop("status", "approved")
            leave_id = apply_leave(admin, user_id=user_id, **spec)
            assert leave_id, f"the leave {spec} could not be applied"
            ids.append(leave_id)
            if status == "cancelled":
                cancel_leave(admin, leave_id)
            elif status != "pending":
                set_leave_status(admin, leave_id, status)
        yield ids
    finally:
        for leave_id in ids:
            delete_leave(admin, leave_id)


def runs_for(hr: Page, year, month):
    runs = props_at(hr, f"{PAY_RUNS_URL}?year={year}")["payRuns"]["data"]
    return [r for r in runs if (r["period_year"], r["period_month"]) == (year, month)]


def create_run(hr: Page, year, month):
    existing = runs_for(hr, year, month)
    assert not existing, (f"{calendar.month_name[month]} {year} already has pay run #{existing[0]['id']} "
                          f"({existing[0]['status']}); delete it if a test left it behind")
    goto(hr, PAY_RUNS_URL)
    response = hr.request.post(PAY_RUNS_URL, data={"period_year": year, "period_month": month, "pay_date": ""},
                               headers=api_headers(hr), max_redirects=0)
    location = response.headers.get("location", "")
    if "/pay-runs/" not in location:
        # Since 2026-11-18 the app sometimes goes back to the pay run list after creating a run, so look it up.
        created = runs_for(hr, year, month)
        assert created, f"creating the {month}/{year} pay run failed: {response.status} {location}"
        return created[0]["id"]
    return int(location.rstrip("/").split("/")[-1])


def delete_run(hr: Page, run_id):
    hr.request.delete(f"{PAY_RUNS_URL}/{run_id}", headers=api_headers(hr), max_redirects=0)


@contextmanager
def pay_run(hr: Page, year, month):
    """A draft pay run for the month, deleted afterwards."""
    run_id = create_run(hr, year, month)
    try:
        yield run_id
    finally:
        delete_run(hr, run_id)


def recalculate(hr: Page, run_id):
    goto(hr, f"{PAY_RUNS_URL}/{run_id}")
    response = hr.request.post(f"{PAY_RUNS_URL}/{run_id}/recalculate", headers=api_headers(hr), max_redirects=0)
    assert response.status in (200, 302, 303), f"recalculating run {run_id} failed: {response.status}"


def run_payslips(hr: Page, run_id, wait=30):
    """The run's payslips once the app has finished calculating them. Since 2026-12-04 a new run is calculated in the
    background: it starts as 'queued' with no payslips, and they appear a few seconds later."""
    deadline = time.time() + wait
    while True:
        props = props_at(hr, f"{PAY_RUNS_URL}/{run_id}")
        busy = (props.get("payRun") or {}).get("processing_status") in ("queued", "processing")
        if (not busy and props["payslips"]) or time.time() > deadline:
            return props["payslips"]
        hr.wait_for_timeout(2000)



def payslip_row(hr: Page, run_id, user_id=QA_EMPLOYEE_ID):
    """The employee's payslip in the run, or None when the run left them out."""
    return next((p for p in run_payslips(hr, run_id) if p["user"]["id"] == user_id), None)


def payslip_detail(hr: Page, payslip_id):
    return props_at(hr, f"{BASE_URL}/payroll/payslips/{payslip_id}")["payslip"]


def add_adjustment(hr: Page, run_id, kind, employee=QA_EMPLOYEE, days=None, amount=None, reason=QA_REASON):
    """Adds a run adjustment through the dialog. kind: one_time_earning, one_time_deduction or lop_override.
    Returns True when the dialog accepted it."""
    goto(hr, f"{PAY_RUNS_URL}/{run_id}")
    before = len(page_props(hr)["adjustments"])
    hr.locator("main").get_by_role("button", name="Add adjustment").first.click()
    picker = hr.get_by_placeholder("Choose an employee")
    picker.fill(employee)
    hr.wait_for_timeout(800)
    # with a single employee in the run the picker has already chosen them and lists no options
    option = hr.get_by_role("option", name=employee)
    if option.count():
        option.first.click()
    hr.locator("label").filter(has=hr.locator(f"input[type=radio][value={kind}]")).first.click()
    if days is not None:
        hr.locator("#a-days").fill(str(days))
    if amount is not None:
        hr.locator("#a-amount").fill(str(amount))
        if hr.locator("#a-label").is_visible():
            hr.locator("#a-label").fill(reason)
    hr.locator("#a-reason").fill(reason)
    hr.get_by_role("button", name="Add adjustment").last.click()
    hr.wait_for_timeout(2000)
    return len(props_at(hr, f"{PAY_RUNS_URL}/{run_id}")["adjustments"]) > before


def rupees(value):
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def salary_components(hr: Page, user_id=QA_EMPLOYEE_ID):
    """The employee's live salary components by code, plus the statutory rules the expected pay is worked out from:
    PF rates and wage ceiling and the flat LWF amount from Payroll Settings, and the salary's monthly PF wages."""
    salary = props_at(hr, f"{BASE_URL}/payroll/salaries/{user_id}")["currentSalary"]
    assert salary, f"QA employee {user_id} has no active salary - assign one (Standard, 12 L gross from 2024-01-01)"
    settings = props_at(hr, f"{BASE_URL}/payroll/settings")["statutoryRules"]
    components = {c["code"]: c for c in salary["components"]}
    components["_rules"] = {
        "pf_wages": salary["slab"]["pf_wages"],
        "pf_employee_rate": settings["pf_employee_rate"],
        "pf_employer_rate": settings["pf_employer_rate"],
        "pf_ceiling": settings["pf_wage_ceiling"] if settings["pf_restrict_to_ceiling"] else None,
        "lwf": settings["lwf_employee_amount"] if "LWF_EMP" in components else 0,
    }
    return components


def expected_pay(components, paid, total):
    """What the employee should earn for `paid` of `total` days: each earning prorated and rounded on its own; PF
    (employee and employer) is its rate of the prorated PF wages, capped at the PF wage ceiling; LWF is a flat
    monthly amount that LOP doesn't reduce."""
    rules = components["_rules"]
    ratio = Decimal(str(paid)) / Decimal(str(total))
    earned = {code: rupees(Decimal(str(c["monthly_amount"])) * ratio)
              for code, c in components.items() if code != "_rules" and c["type"] == "earning"}
    pf_wages = Decimal(str(rules["pf_wages"] or 0)) * ratio
    if rules["pf_ceiling"] is not None:
        pf_wages = min(pf_wages, Decimal(str(rules["pf_ceiling"])))

    def pf(rate):
        return rupees(Decimal(str(rate)) / 100 * pf_wages) if "PF_EMP" in components else 0

    total_earned = sum(earned.values())
    return {"earned": total_earned, "pf": pf(rules["pf_employee_rate"]), "pf_er": pf(rules["pf_employer_rate"]),
            "lwf": rules["lwf"] if total_earned else 0}



def item_amount(items, code):
    return sum(i["amount"] for i in items if i["code"] == code)


def check_payslip(hr: Page, run_id, components, total, paid, lop, user_id=QA_EMPLOYEE_ID, extra_earning=0,
                  paid_for=None):
    """Problems with the employee's payslip, compared with the expected days and pay (empty list when it's right).
    The app keeps gross at the employed-days figure and takes LOP off as a 'Loss of Pay' line, so the amount
    actually earned is gross minus that line. ESI must stay off (eligibility is decided on the full monthly wage);
    the half-yearly professional tax has its own cases, so whatever PT the run deducted is taken as given.
    paid_for: (paid, out of) working days when the run uses the working-days basis - the pay is prorated on those
    and only the LOP days are compared."""
    row = payslip_row(hr, run_id, user_id)
    if row is None:
        return ["the employee is missing from the pay run"]
    items = payslip_detail(hr, row["id"])["items"]
    want = expected_pay(components, *(paid_for or (paid, total)))
    pt = item_amount(items, "PT")
    problems = []

    def compare(name, got, expected, tolerance=0):
        if abs(Decimal(str(got)) - Decimal(str(expected))) > tolerance:
            problems.append(f"{name}: got {got}, expected {expected}")

    if paid_for is None:
        compare("days in month", row["total_days"], total)
        compare("paid days", row["paid_days"], paid)
    compare("LOP days", row["lop_days"], lop)
    compare("earned gross (gross - Loss of Pay)", row["gross_earnings"] - item_amount(items, LOP_LINE),
            want["earned"] + extra_earning, TOLERANCE)
    compare("PF (employee)", item_amount(items, "PF_EMP"), want["pf"], TOLERANCE)
    compare("PF (employer)", item_amount(items, "PF_ER"), want["pf_er"], TOLERANCE)
    compare("LWF (employee)", item_amount(items, "LWF_EMP"), want["lwf"])
    compare("ESI (employee)", item_amount(items, "ESI_EMP"), 0)
    compare("ESI (employer)", item_amount(items, "ESI_ER"), 0)
    compare("net pay", row["net_pay"], want["earned"] + extra_earning - want["pf"] - want["lwf"] - pt, TOLERANCE)
    compare("net = gross - deductions", row["net_pay"], row["gross_earnings"] - row["total_deductions"])
    if want["earned"] == 0 and pt:
        problems.append(f"professional tax {pt} deducted from a month with no pay")
    if row["net_pay"] < 0:
        problems.append(f"net pay is negative: {row['net_pay']}")
    return problems


def assert_payslip(hr: Page, run_id, components, total, paid, lop, **kwargs):
    problems = check_payslip(hr, run_id, components, total, paid, lop, **kwargs)
    assert not problems, "payslip is wrong:\n  " + "\n  ".join(problems)


def test_override_replaces_leave_lop():
    """PR-416: an LOP Days Override of 5 replaces the 2 LOP days from leave (12-13 November 2025) instead of being
    added to them: 5 LOP days, 25 paid."""
    with sync_playwright() as p:
        browser, hr, admin = open_browser(p)
        components = salary_components(hr)

        with employee_dates(admin, "2024-01-01"), \
                leaves(admin, {"start": "2025-11-12", "end": "2025-11-13", "tag": "PR-416"}), \
                pay_run(hr, 2025, 11) as run_id:
            assert add_adjustment(hr, run_id, "lop_override", days=5), "the LOP override was not saved"
            recalculate(hr, run_id)
            assert_payslip(hr, run_id, components, total=30, paid=25, lop=5)

        browser.close()


# ====================================================================================================
# TEST CASES
#
# Test Case: test_override_replaces_leave_lop
# Test Description:
#   PR-416: an LOP Days Override of 5 replaces the 2 LOP days from leave (12-13 November 2025) instead of being added
#   to them: 5 LOP days, 25 paid.
# Test Steps:
#   1. Open a browser and sign in as HR (Payroll unlocked) and as admin (Development Quick Login) in separate
#      sessions.
#   2. As HR, read the QA employee's current salary (components and PF wages) and the Payroll Settings (PF rates,
#      PF wage ceiling, LWF amount); the expected pay is worked out from them.
#   3. As admin, open Users, edit the QA employee (AutoUser_tNuUc, zoBUb@testmail.com), set the hire date to 1 Jan
#      2024 and the relieving date to 31 Dec 2099 (meaning "not relieved"), and save.
#   4. As admin, apply Loss of Pay leave on behalf of the QA employee for 12-13 Nov 2025, and approve it.
#   5. As HR, create a draft pay run for November 2025 and wait for its payslips (they are calculated in the background).
#   6. As HR, open the pay run, click Add adjustment, choose the QA employee, select "LOP Days Override", enter 5 days
#      and a reason, and save. Confirm the adjustment is added.
#   7. As HR, open the pay run and click Recalculate.
#   8. Open the payslip in the run and verify: 30 days in the month, 25 paid days, 5 LOP days; earned gross (gross
#      minus the Loss of Pay line) matches each earning prorated and rounded on its own; employee and employer PF are
#      their rates (12%) of the prorated PF wages, capped at the PF wage ceiling (25,000); LWF is the flat 100;
#      ESI is 0; net pay = earned - PF - LWF - professional tax (within 2 rupees); net = gross - total deductions; net is not negative.
#   9. Clean up (runs even if the test fails): delete the draft pay run, delete the leave, restore the QA employee's
#      dates to the baseline (hire = relieving = 1 Jan 2024).
