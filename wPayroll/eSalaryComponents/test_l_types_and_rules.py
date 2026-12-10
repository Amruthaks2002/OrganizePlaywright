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


COMPONENTS_URL = f"{BASE_URL}/payroll/components"
QA_PREFIX = "QA Payroll"


def components(hr: Page):
    return props_at(hr, COMPONENTS_URL)["components"]


def component_by_code(hr: Page, code):
    return next((c for c in components(hr) if c["code"] == code), None)


def component_data(**fields):
    data = {"name": "", "code": "", "type": "earning", "calculation_type": "fixed", "value": 0, "is_taxable": True,
            "is_prorated": True, "display_order": 90, "description": ""}
    data.update(fields)
    return data


def create_component(hr: Page, **fields):
    """Creates a component through the API and returns (status, body)."""
    goto(hr, COMPONENTS_URL)
    return api(hr, "POST", "/payroll/components", component_data(**fields))


def delete_component_by_code(hr: Page, code):
    found = component_by_code(hr, code)
    if found:
        api(hr, "DELETE", f"/payroll/components/{found['id']}")


@contextmanager
def qa_component(hr: Page, **fields):
    """A QA component for the test (unique name / code), deleted afterwards. Yields the component."""
    from utils.onboarding_helper import unique_tag
    tag = unique_tag().upper()
    fields = {"name": f"{QA_PREFIX} {tag}", "code": f"QA{tag}"[:10], **fields}
    status, body = create_component(hr, **fields)
    assert status in (200, 302, 303), f"creating component failed: {status} {errors_of(body)}"
    try:
        yield component_by_code(hr, fields["code"])
    finally:
        delete_component_by_code(hr, fields["code"])
        # a component that was ever on a salary (even a cancelled one) can't be deleted, so switch it off instead
        left = component_by_code(hr, fields["code"])
        if left and left["is_active"]:
            api(hr, "PATCH", f"/payroll/components/{left['id']}/toggle")


LABELS = {"fixed": "Fixed amount (monthly)", "percent_of_basic": "% of Basic", "percent_of_ctc": "% of CTC",
          "percent_of_gross": "% of Gross"}


def test_types_and_rules():
    """PR-051: every classification (earning, deduction, reimbursement, employer contribution) saves with every rule
    (fixed, % of Basic, % of CTC, % of Gross), and the list shows the right rule label - except an earning as a % of
    Gross, which the app refuses by design (gross is made of the earnings). Each is deleted afterwards."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=os.environ.get("HEADLESS") == "1")
        hr = open_hr(browser)

        refused = []
        for kind in ("earning", "deduction", "reimbursement", "employer_contribution"):
            for rule, label in LABELS.items():
                if (kind, rule) == ("earning", "percent_of_gross"):
                    status, body = create_component(hr, name="QA earning of gross", code="QAEOG", calculation_type=rule, value=5)
                    delete_component_by_code(hr, "QAEOG")
                    assert status == 422 and "calculation_type" in errors_of(body), status
                    continue
                try:
                    with qa_component(hr, type=kind, calculation_type=rule, value=5) as component:
                        assert (component["type"], component["calculation_type_label"]) == (kind, label)
                except AssertionError as error:
                    refused.append((kind, rule, str(error)[:120]))
        assert not refused, refused

        browser.close()


# ====================================================================================================
# TEST CASES
#
# Test Case: test_types_and_rules
# Test Description:
#   PR-051: every classification (earning, deduction, reimbursement, employer contribution) saves with every rule
#   (fixed, % of Basic, % of CTC, % of Gross), and the list shows the right rule label - except an earning as a % of
#   Gross, which the app refuses by design (gross is made of the earnings). Each is deleted afterwards.
# Test Steps:
#   1. Open a browser and sign in as HR (Payroll unlocked).
#   2. For each classification (earning, deduction, reimbursement, employer contribution) and each rule (fixed, % of
#      Basic, % of CTC, % of Gross), create a QA component with a value of 5.
#   3. Confirm it saved with that classification and that the list shows the right rule label, then delete it. All
#      failures are collected and reported together.
#   4. For the earning as a % of Gross combination, confirm instead that the request returns 422 with a
#      calculation_type error.
#   5. Confirm no other combination was refused or mislabelled.
