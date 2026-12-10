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


def delete_run(hr: Page, run_id, wait=60):
    """Deletes a draft run. A run still being calculated in the background isn't deleted, so wait for it to finish
    first, then check it's really gone (a failed delete used to leave the draft behind)."""
    deadline = time.time() + wait
    while time.time() < deadline:
        status = (props_at(hr, f"{PAY_RUNS_URL}/{run_id}").get("payRun") or {}).get("processing_status")
        if status not in ("queued", "processing"):
            break
        hr.wait_for_timeout(2000)
    hr.request.delete(f"{PAY_RUNS_URL}/{run_id}", headers=api_headers(hr), max_redirects=0)
    gone = hr.request.get(f"{PAY_RUNS_URL}/{run_id}", max_redirects=0).status == 404
    assert gone, f"draft pay run #{run_id} could not be deleted - delete it by hand"


@contextmanager
def pay_run(hr: Page, year, month):
    """A draft pay run for the month, deleted afterwards."""
    run_id = create_run(hr, year, month)
    try:
        yield run_id
    finally:
        delete_run(hr, run_id)


def api(page: Page, method, path, data=None):
    """(status, body) of a JSON request; validation errors come back as 422 with an `errors` dict."""
    response = page.request.fetch(f"{BASE_URL}{path}", method=method, data=data, headers=api_headers(page),
                                  max_redirects=0)
    try:
        return response.status, response.json()
    except Exception:
        return response.status, response.text()


def errors_of(body):
    return body.get("errors", {}) if isinstance(body, dict) else {}


SETTINGS_URL = f"{BASE_URL}/payroll/settings"


def payroll_settings(hr: Page):
    return props_at(hr, SETTINGS_URL)["settings"]


def put_settings(hr: Page, values):
    data = {k: v for k, v in values.items() if k not in ("id", "logo_url")}
    status, body = api(hr, "PUT", "/payroll/settings", data)
    assert status in (200, 302, 303), f"saving payroll settings failed: {status} {errors_of(body)}"


@contextmanager
def changed_settings(hr: Page, **changes):
    """Payroll settings with the given changes for the test, restored afterwards."""
    before = payroll_settings(hr)
    put_settings(hr, {**before, **changes})
    try:
        yield
    finally:
        put_settings(hr, before)


def next_free_period(hr: Page, start=(2026, 12)):
    """The first month from `start` on without a pay run - approved runs can't be removed, so each one uses up a
    month for good."""
    year, month = start
    while runs_for(hr, year, month):
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return year, month


def pay_run_props(hr: Page, run_id):
    return props_at(hr, f"{PAY_RUNS_URL}/{run_id}")


def test_pay_day_options():
    """PR-027: the pay day list has "Last working day of the month" plus days 1-28 (no 29-31), and the chosen day
    sets a new run's default pay date (day 5 -> the 5th of the following month). Restored afterwards."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=os.environ.get("HEADLESS") == "1")
        hr = open_hr(browser)

        goto(hr, SETTINGS_URL)
        options = hr.locator("#pay_day option").all_inner_texts()
        assert len(options) == 29 and options[0] == "Last working day of the month"
        assert options[-1] == "Day 28 of the following month"

        with changed_settings(hr, pay_day=5):
            year, month = next_free_period(hr)
            with pay_run(hr, year, month) as run_id:
                ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
                assert pay_run_props(hr, run_id)["payRun"]["pay_date"] == f"{ny}-{nm:02d}-05"

        browser.close()


# ====================================================================================================
# TEST CASES
#
# Test Case: test_pay_day_options
# Test Description:
#   PR-027: the pay day list has "Last working day of the month" plus days 1-28 (no 29-31), and the chosen day sets a
#   new run's default pay date (day 5 -> the 5th of the following month). Restored afterwards.
# Test Steps:
#   1. Open a browser and sign in as HR (Payroll unlocked).
#   2. Open Payroll Settings and read the Pay day list.
#   3. Confirm it has 29 options, the first "Last working day of the month" and the last "Day 28 of the following
#      month".
#   4. Save the pay day setting as day 5.
#   5. Create a draft pay run for the next month that has no run.
#   6. Confirm the run's default pay date is the 5th of the following month.
#   7. Clean up (runs even if the test fails): delete the draft pay run, save the original Payroll settings back.
