import base64
import calendar
import hashlib
import hmac
import json
import os
import struct
import time
from contextlib import contextmanager
from urllib.parse import unquote

import pytest
from playwright.sync_api import Page, sync_playwright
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
DAVID_EMAIL = "david@iocod.com"


def page_props(page: Page):
    return json.loads(page.locator("[data-page]").first.get_attribute("data-page"))["props"]


def props_at(page: Page, url):
    goto(page, url)
    return page_props(page)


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


def api_headers(page: Page):
    # the meta csrf token goes stale after the SPA login, the XSRF cookie doesn't
    token = unquote(next(c["value"] for c in page.context.cookies() if c["name"] == "XSRF-TOKEN"))
    return {"X-XSRF-TOKEN": token, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}


def runs_for(hr: Page, year, month):
    runs = props_at(hr, f"{PAY_RUNS_URL}?year={year}")["payRuns"]["data"]
    return [r for r in runs if (r["period_year"], r["period_month"]) == (year, month)]


def run_payslips(hr: Page, run_id, wait=30):
    """The run's payslips once the app has finished calculating them (a new run is calculated in the background)."""
    deadline = time.time() + wait
    while True:
        props = props_at(hr, f"{PAY_RUNS_URL}/{run_id}")
        busy = (props.get("payRun") or {}).get("processing_status") in ("queued", "processing")
        if (not busy and props["payslips"]) or time.time() > deadline:
            return props["payslips"]
        hr.wait_for_timeout(2000)


# A run that always exists for the access checks. QC resets have deleted every run more than once, so a fixed id
# (the old /pay-runs/1) ends up as a 404 for everyone. January 2024 is used because the QA employee's baseline
# (hired and relieved on 1 Jan 2024) puts them in it with a payslip, and no real payroll uses that month.
SPARE_PERIOD = (2024, 1)


@contextmanager
def some_pay_run(hr: Page):
    """The id of the January 2024 pay run: the existing one (read, never changed), or a draft created for the test and
    deleted afterwards."""
    year, month = SPARE_PERIOD
    existing = runs_for(hr, year, month)
    if existing:
        yield existing[0]["id"]
        return
    goto(hr, PAY_RUNS_URL)
    response = hr.request.post(PAY_RUNS_URL, data={"period_year": year, "period_month": month, "pay_date": ""},
                               headers=api_headers(hr), max_redirects=0)
    created = runs_for(hr, year, month)
    assert created, f"creating the {calendar.month_name[month]} {year} pay run failed: {response.status}"
    run_id = created[0]["id"]
    try:
        yield run_id
    finally:
        hr.request.delete(f"{PAY_RUNS_URL}/{run_id}", headers=api_headers(hr), max_redirects=0)


def dev_login(page: Page, role):
    page.goto(BASE_URL)
    page.get_by_test_id(f"dev-login-link-{role}").click()
    page.wait_for_url(lambda url: "/dashboard" in url or "/payroll" in url)
    settle(page)


def open_role(browser, role):
    """A page signed in through the Development Quick Login (admin, hr, project-manager, team-lead, employee)."""
    page = browser.new_context(viewport={"width": 1600, "height": 900}).new_page()
    dev_login(page, role)
    return page


def open_david(browser):
    page = browser.new_context(viewport={"width": 1600, "height": 900}).new_page()
    page.goto(BASE_URL)
    page.fill("#email", DAVID_EMAIL)
    page.fill("#password", "password")
    page.get_by_test_id("sign-in-button").click()
    page.wait_for_url("**/dashboard**")
    settle(page)
    return page


# {run} is filled in with a pay run that exists (see some_pay_run)
ADMIN_PAGES = ["/payroll", "/payroll/pay-runs", "/payroll/pay-runs/{run}", "/payroll/salaries",
               f"/payroll/salaries/{QA_EMPLOYEE_ID}", f"/payroll/salaries/{QA_EMPLOYEE_ID}/assign",
               "/payroll/salary-revisions", "/payroll/components", "/payroll/templates", "/payroll/templates/create",
               "/payroll/templates/1/edit", "/payroll/reports", "/payroll/logs", "/payroll/settings"]


def status_of(page: Page, path):
    return page.request.get(f"{BASE_URL}{path}", max_redirects=0).status


def test_admin_pages_forbidden():
    """PR-005: an employee, the team lead and the project manager get 403 on every admin Payroll page."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=os.environ.get("HEADLESS") == "1")
        hr = open_hr(browser)

        with some_pay_run(hr) as run_id:
            pages = [path.format(run=run_id) for path in ADMIN_PAGES]
            for name, page in (("employee", open_david(browser)), ("team-lead", open_role(browser, "team-lead")),
                               ("project-manager", open_role(browser, "project-manager"))):
                allowed = [(path, status) for path in pages if (status := status_of(page, path)) != 403]
                assert not allowed, f"{name} isn't refused: {allowed}"

        browser.close()


# ====================================================================================================
# TEST CASES
#
# Test Case: test_admin_pages_forbidden
# Test Description:
#   PR-005: an employee, the team lead and the project manager get 403 on every admin Payroll page.
# Test Steps:
#   1. Open a browser and sign in as HR (Payroll unlocked), David (employee), the team lead and the project manager in
#      separate sessions.
#   2. As HR, use the January 2024 pay run if one exists; otherwise create a draft for January 2024 (deleted at the
#      end). A real run is needed because QC resets delete runs, and a missing run is a 404 for everyone.
#   3. As each of David, the team lead and the project manager, request every admin Payroll page: dashboard, pay runs and a pay run's detail, salaries, an
#      employee's salary and assign pages, salary revisions, components, templates (list, create, edit), reports, logs
#      and settings.
#   4. Confirm every request returns 403; the failure message lists any page that wasn't refused, its status, and for whom.
#   5. Delete the January 2024 draft if the test created it.
