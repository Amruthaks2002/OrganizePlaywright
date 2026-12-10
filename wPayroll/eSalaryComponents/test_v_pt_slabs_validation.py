import base64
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
    # written to a temporary file and then moved into place, so parallel (xdist) workers never read a half-written
    # session file
    tmp = f"{HR_STATE}.{os.getpid()}.tmp"
    context.storage_state(path=tmp)
    os.replace(tmp, HR_STATE)
    return page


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


COMPONENTS_URL = f"{BASE_URL}/payroll/components"


# Runs on one xdist worker with the rest of its group (pytest -n N --dist loadgroup): it changes the organisation's PT slabs, which u also saves.
@pytest.mark.xdist_group("hc_pt_slabs")
def test_pt_slabs_validation():
    """PR-061: PT slabs that overlap, have a negative amount or don't end open-ended are refused, and the slabs stay as they
    were (put back if one is saved)."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=os.environ.get("HEADLESS") == "1")
        hr = open_hr(browser)

        with changed_settings(hr, pt_state="Kerala", pt_enabled=True, pt_use_slabs=True):
            rows = props_at(hr, COMPONENTS_URL)["ptSlabs"]["rows"]
            bad = {"overlap": [{"up_to": 20000, "tax": 0}, {"up_to": 15000, "tax": 300}, {"up_to": None, "tax": 500}],
                   "negative": [{"up_to": 11999, "tax": -10}, {"up_to": None, "tax": 500}],
                   "not open-ended": [{"up_to": 11999, "tax": 0}, {"up_to": 20000, "tax": 500}]}
            goto(hr, COMPONENTS_URL)
            try:
                accepted = [name for name, slabs in bad.items()
                            if api(hr, "PUT", "/payroll/components/pt-slabs", {"slabs": slabs})[0] != 422]
                assert not accepted, f"invalid slabs accepted: {accepted}"
            finally:
                if props_at(hr, COMPONENTS_URL)["ptSlabs"]["rows"] != rows:
                    api(hr, "PUT", "/payroll/components/pt-slabs", {"slabs": [{"up_to": r["to"], "tax": r["tax"]} for r in rows]})

        browser.close()


# ====================================================================================================
# TEST CASES
#
# Test Case: test_pt_slabs_validation
# Test Description:
#   PR-061: PT slabs that overlap, have a negative amount or don't end open-ended are refused, and the slabs stay as
#   they were (put back if one is saved).
# Test Steps:
#   1. Open a browser and sign in as HR (Payroll unlocked).
#   2. Save the settings with PT enabled, the state Kerala and PT slabs in use.
#   3. Read the current PT slabs.
#   4. Send a save-slabs request with overlapping slabs (up to 20,000, then up to 15,000).
#   5. Send another with a negative tax amount.
#   6. Send another whose last slab isn't open-ended.
#   7. Confirm all three return 422; the failure message names any accepted.
#   8. Clean up (runs even if the test fails): put the original slabs back if they changed, save the original Payroll
#      settings back.
