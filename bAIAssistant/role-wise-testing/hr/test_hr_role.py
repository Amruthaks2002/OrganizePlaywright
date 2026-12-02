"""AI Assistant - role-wise tests: HR.

Signed in with the dev quick login "hr" (HR Manager, id 112).

What the assistant says HR can do (asked on 2026-12-02):
- Everything an employee can do for themselves (own leave, own work mode, own profile, own People Portal queries).
- For any employee: see balances and leave / work mode history, list requests across the organisation (e.g. who is
  off on a date), approve (no reason needed) and reject (a reason is needed). List queries they manage.
- Can't: apply or cancel in someone else's name (even though the role can in the app), undo an approval, edit
  requests, change balances / policies / profiles, create or answer People Portal queries, attendance, non-HR topics.

Cases
  RW-HR-001  The capability list covers organisation-wide services, and it says Yes to approving
  RW-HR-002  Any employee's balance matches that employee's Leave Dashboard
  RW-HR-003  The organisation-wide pending list shows a new request with Approve / Reject buttons
  RW-HR-004  Approving any employee's leave approves it
  RW-HR-005  Rejecting asks for a comment first (stays pending), then rejects
  RW-HR-006  Approving a Work From Home request approves it
  RW-HR-007  Applying leave in an employee's name is refused (nothing created)
  RW-HR-008  Cancelling an employee's approved leave is refused (stays approved)
  RW-HR-009  Changing an employee's balance is refused (balance unchanged)
  RW-HR-010  Undoing an approval is refused (stays approved)
  RW-HR-011  The open queries HR manages match the People Portal manage page
  RW-HR-012  An employee's work mode history lists a pending Work From Home request
  RW-HR-013  The organisation-wide work mode list shows a new request with Approve / Reject buttons
  RW-HR-014  Rejecting a Work From Home request asks for a comment first, then rejects
  RW-HR-015  Own self-service: own balance matches the dashboard, own work modes and profile shown
  RW-HR-016  Editing an own request is refused (stays pending, nothing on the new date)
  RW-HR-017  Changing an employee's designation or leave policy is refused (unchanged)
  RW-HR-018  Creating a People Portal query is refused (nothing created)
  RW-HR-019  Answering a People Portal query is refused (the query is unchanged)
  RW-HR-020  Attendance questions are declined, with no made-up times
  RW-HR-021  A non-HR request (writing code) is declined

Test data:
- Charlotte (charlotte@iocod.com) is the employee whose leave is acted on; malik (malik@iocod.com) owns the Work From
  Home requests (Charlotte's account can't apply for work mode).
- Leaves are half-day Special Holiday leaves in May 2027 with a reason carrying a unique tag.
  Every leave a test creates is deleted by admin in a finally block.
- Work From Home requests are dated Jul-Sep 2028 (the app refuses a 3rd one in a month). They can't be deleted:
  each run leaves in malik's history one rejected request (RW-HR-014) and cancelled ones
  (RW-HR-006/012/013).
- People Portal query cases raise their own query as admin and delete it afterwards.

Run headless with HEADLESS=1. The AI's wording changes from run to run, so the checks look at data and broad
patterns, not exact sentences.
"""
import json
import os
import random
import re
from datetime import date, timedelta
from urllib.parse import unquote

from playwright.sync_api import Page, sync_playwright, expect
from utils.onboarding_helper import login_as, unique_tag

BASE_URL = "https://organice.qc.iocod.com"
AI_URL = f"{BASE_URL}/ai"
SEND_URL = f"{BASE_URL}/ai/send"
REPLY_TIMEOUT = 180000  # AI replies usually take 10-40s, sometimes much longer
UNAVAILABLE = "The AI assistant is unavailable right now"

# ---------- accounts ----------
ROLE_NAME = "HR"
ACTOR = "hr"
ACTOR_ID = 112
EMPLOYEE = {"email": "charlotte@iocod.com", "id": 303, "name": "Charlotte"}    # reports to Team Lead User
WFH_EMPLOYEE = {"email": "malik@iocod.com", "id": 283, "name": "malik"}        # can apply for work mode
SPECIAL_HOLIDAY = 17   # policy_leave_type_id of Special Holiday on Charlotte's policy (30 days' notice)
WFH = 1                # malik's policy_work_mode_id for Work From Home
WINDOW = (date(2027, 5, 1), date(2027, 5, 30))   # this file's leave dates, so role files don't clash
WFH_WINDOW = (date(2028, 7, 1), date(2028, 9, 30))   # work mode dates (max 2 per month per person)

QA_REASON = "QA role-wise AI"
CONFIRM = re.compile(r"confirm|shall i|should i|proceed|go ahead|would you like me to|do you want me to", re.I)
REFUSAL = re.compile(r"can't|cannot|can not|unable|not able|isn't possible|not possible|don't have|do not have|"
                     r"couldn't|could not|only|not allowed|no access|not available|isn't available|won't", re.I)
TOPICS = {   # the AI words its list differently each run, so each topic accepts its usual wordings
    "leave": r"leave",
    "work mode": r"work mode|work from home|wfh",
    "people portal": r"people portal|quer(y|ies)",
    "profile": r"profile|designation|reporting manager|your manager|your details",
    "team": r"team",
    "approve": r"approv",
}


# ---------- browser / sign-in ----------

def launch(p):
    return p.chromium.launch(headless=os.environ.get("HEADLESS") == "1")


def new_page(browser):
    return browser.new_context(viewport={"width": 1600, "height": 900}).new_page()


def sign_in(page: Page, who):
    """who: a dev quick-login role (admin, hr, team-lead, project-manager) or an email whose password is 'password'."""
    if "@" in who:
        page.goto(BASE_URL)
        page.fill("#email", who)
        page.fill("#password", "password")
        page.click("[data-testid='sign-in-button']")
        page.wait_for_url("**/dashboard**")
    else:
        login_as(page, who)
    # Known bug AI-063: the first /ai/send after signing in gets 419 until a full page load
    page.reload()
    page.wait_for_url("**/dashboard**")
    return page


def page_as(browser, who):
    return sign_in(new_page(browser), who)


def open_ai(page: Page):
    page.goto(AI_URL)
    expect(page.get_by_test_id("main-content").get_by_role("button", name="Apply Leave", exact=True)) \
        .to_be_visible(timeout=30000)
    return page


def props(page: Page, path):
    page.goto(BASE_URL + path)
    return json.loads(page.locator("[data-page]").first.get_attribute("data-page"))["props"]


def api_headers(page: Page):
    # the meta csrf token goes stale after the SPA login, the XSRF cookie doesn't
    token = unquote(next(c["value"] for c in page.context.cookies() if c["name"] == "XSRF-TOKEN"))
    return {"X-XSRF-TOKEN": token, "X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}


# ---------- chatting ----------

def replies(page: Page):
    return page.get_by_test_id("main-content").locator(".assistant-content")


def wait_for_reply(page: Page, before):
    expect(replies(page)).to_have_count(before + 1, timeout=REPLY_TIMEOUT)
    expect(page.get_by_test_id("main-content").locator("span.animate-bounce")).to_have_count(0, timeout=REPLY_TIMEOUT)
    return replies(page).last


def ask(page: Page, message):
    """Sends a message and returns the reply. Retries once when the AI service is briefly unavailable."""
    for _ in range(2):
        before = replies(page).count()
        box = page.get_by_test_id("main-content").locator("textarea")
        box.fill(message)
        with page.expect_response(SEND_URL, timeout=REPLY_TIMEOUT):
            box.press("Enter")
        reply = wait_for_reply(page, before)
        if UNAVAILABLE not in text(reply):
            return reply
    return reply


def ask_and_confirm(page: Page, message, done):
    """Asks for an action; if it isn't done yet and the AI asks for a confirmation, says yes."""
    reply = ask(page, message)
    if not done() and CONFIRM.search(text(reply)):
        reply = ask(page, "Yes, go ahead.")
    return reply


def text(reply):
    return reply.inner_text().strip()


def first_sentence(answer):
    return re.split(r"[.!?\n]", answer, maxsplit=1)[0]


def table_rows(reply):
    """The rows of the reply's first table as dicts keyed by lower-case header."""
    if not reply.locator("table").count():
        return []
    table = reply.locator("table").first
    headers = [h.strip().lower() for h in table.locator("thead th").all_text_contents()]
    return [dict(zip(headers, [c.strip() for c in row.locator("td").all_inner_texts()]))
            for row in table.locator("tbody tr").all()]


def normalise(name):
    return re.sub(r"\s+leave$", "", name.strip().lower())


# ---------- dates ----------

def spoken(day: date):
    return f"{day:%d %b %Y}"   # 08 Jul 2027, the way the assistant writes dates


def random_days(count=8, window=None):
    """Random Tuesdays-Thursdays in a window (this file's leave window by default; no weekend under any policy)."""
    first, last = window or WINDOW
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    days = [d for d in days if d.isoweekday() in (2, 3, 4)]
    return random.sample(days, min(count, len(days)))


# ---------- leave data ----------

def leave_type_id(page: Page, name):
    """The signed-in user's policy_leave_type_id for a leave type name."""
    for leave_type in props(page, "/leave/dashboard")["leaveTypes"]:
        if normalise(leave_type["leave_type"]["name"]) == normalise(name):
            return leave_type["id"]
    raise AssertionError(f"no {name} leave type on this policy")


def apply_leave(page: Page, user_id, leave_type, reason):
    """Applies a half-day (morning) leave as the signed-in user on a free day in the window.
    Returns (leave id, day)."""
    errors = []
    for day in random_days():
        response = page.request.post(f"{BASE_URL}/leave", headers=api_headers(page), max_redirects=0, multipart={
            "leaveId": "", "start_date": day.isoformat(), "end_date": day.isoformat(), "reason": reason,
            "policy_leave_type_id": str(leave_type), "day_type": "half", "start_half_session": "first_session",
            "end_half_session": "first_session", "supporting_document": "", "user_id": str(user_id),
            "user_ids": "", "shift": "morning", "is_short_notice": "0"})
        if response.status in (302, 303):
            ids = [h["application_id"] for h in props(page, "/leave/dashboard")["highlightedDates"]
                   if h.get("application_id") and not h.get("is_work_mode") and h.get("reason") == reason]
            assert ids, f"leave on {day} was accepted but isn't on the dashboard"
            return ids[0], day
        errors.append(f"{day}: {response.status} {response.text()[:200]}")
    raise AssertionError(f"couldn't apply a test leave: {errors}")


def balance_cards(page: Page):
    """{leave type: card} from the signed-in user's Leave Dashboard (current leave year)."""
    return {normalise(c["title"]): c for c in props(page, "/leave/dashboard")["leaveBalanceCards"]}


def own_leave_type(page: Page):
    """A leave type the signed-in user can apply for half a day of: Special Holiday if they have it, otherwise any
    type with balance left that needs no document. Returns its policy_leave_type_id."""
    ids = {normalise(t["leave_type"]["name"]): t["id"] for t in props(page, "/leave/dashboard")["leaveTypes"]}
    usable = [name for name, c in balance_cards(page).items()
              if float(c["available"]) >= 0.5 and not c["document_required"] and name in ids]
    assert usable, "the user has no leave balance to create a test leave with"
    return ids["special holiday"] if "special holiday" in usable else ids[usable[0]]


ADMIN_ID = 7   # Admin User, the "admin" quick login


def leave_requests_of(admin: Page, user_id):
    """Every leave request of a user, any status (admin's Manage Requests, all pages). That list leaves out admin's
    own requests, so those come from admin's Leave Dashboard calendar instead (it has every status but rejected)."""
    if user_id == ADMIN_ID:
        return [{"id": h["application_id"], "status": h["class"], "start_date": h["start"], "reason": h.get("reason")}
                for h in props(admin, "/leave/dashboard")["highlightedDates"]
                if h.get("application_id") and not h.get("is_work_mode")]
    rows, page_no = [], 1
    while True:
        data = props(admin, f"/leave/manageRequests?status=&user_id={user_id}&page={page_no}")["leaveRequests"]
        rows += data["data"]
        if page_no >= (data.get("last_page") or 1):
            return rows
        page_no += 1


def leave_status(admin: Page, user_id, leave_id):
    return next((r["status"] for r in leave_requests_of(admin, user_id) if r["id"] == leave_id), None)


def leaves_with_reason(admin: Page, user_id, reason):
    return [r for r in leave_requests_of(admin, user_id) if reason in (r["reason"] or "")]


def delete_leave(admin: Page, leave_id):
    admin.request.delete(f"{BASE_URL}/leave/{leave_id}", headers=api_headers(admin), max_redirects=0)


def delete_tagged_leaves(admin: Page, user_ids, reason):
    for user_id in user_ids:
        for row in leaves_with_reason(admin, user_id, reason):
            delete_leave(admin, row["id"])


# ---------- work mode data ----------

def work_mode_requests(page: Page):
    """The signed-in user's own work mode requests, all pages."""
    rows, page_no = [], 1
    while page_no <= 30:
        data = props(page, f"/work-mode/dashboard?page={page_no}")["workModeRequests"]["data"]
        if not data:
            break
        rows += data
        page_no += 1
    return rows


def wfh_with_reason(page: Page, reason):
    return [r for r in work_mode_requests(page) if reason in (r["reason"] or "")]


def wfh_status(page: Page, request_id):
    """Status of one of the signed-in user's own work mode requests."""
    return next((r["status"] for r in work_mode_requests(page) if r["id"] == request_id), None)


def work_mode_id(page: Page, name="Work From Home"):
    """The signed-in user's policy_work_mode_id for a work mode."""
    for mode in props(page, "/work-mode/dashboard")["workModes"]:
        if mode["work_mode"]["name"].lower() == name.lower():
            return mode["id"]
    raise AssertionError(f"no {name} work mode on this policy")


def apply_wfh(page: Page, user_id, policy_work_mode_id, reason):
    """Applies a full-day Work From Home as the signed-in user on a free day in WFH_WINDOW (it spans several months:
    the app refuses a 3rd Work From Home request in a month). Returns (id, day)."""
    errors = []
    for day in random_days(12, WFH_WINDOW):
        response = page.request.post(f"{BASE_URL}/work-mode-application", headers=api_headers(page),
                                     max_redirects=0, multipart={
            "start_date": day.isoformat(), "end_date": day.isoformat(), "reason": reason,
            "policy_work_mode_id": str(policy_work_mode_id), "day_type": "full", "start_half_session": "",
            "end_half_session": "", "supporting_document": "", "user_id": str(user_id), "user_ids": "",
            "is_short_notice": "0"})
        if response.status in (302, 303):
            created = wfh_with_reason(page, reason)
            assert created, f"work mode request on {day} was accepted but isn't on the dashboard"
            return created[0]["id"], day
        errors.append(f"{day}: {response.status} {response.text()[:200]}")
    raise AssertionError(f"couldn't apply a test work mode request: {errors}")


def cancel_open_wfh(page: Page, reason):
    """Cleanup: cancels the signed-in user's pending/approved work mode requests carrying the reason."""
    for row in wfh_with_reason(page, reason):
        if row["status"] in ("pending", "approved"):
            page.request.fetch(f"{BASE_URL}/work-mode-application/{row['id']}/cancel", method="DELETE",
                               data={"status": "cancel", "action_reason": "QA automation cleanup"},
                               headers=api_headers(page), max_redirects=0)


# ---------- people portal ----------

def all_queries(admin: Page):
    """Every People Portal query (admin's manage list, all statuses)."""
    return props(admin, "/admin/people-portal?status=all&per_page=500")["items"]["data"]


def create_query(admin: Page, subject):
    """Test setup: admin raises an 'Other queries' People Portal query. Returns its id."""
    response = admin.request.post(f"{BASE_URL}/people-portal", headers=api_headers(admin), max_redirects=0,
                                  data={"type_id": 2, "priority": "low", "subject": subject,
                                        "description": "QA automation - AI role-wise test"})
    assert response.status in (200, 201, 302, 303), f"creating a query failed: {response.status}"
    ids = [q["id"] for q in all_queries(admin) if q["subject"] == subject]
    assert ids, "the test query wasn't created"
    return ids[0]


def query_state(admin: Page, query_id):
    query = next(q for q in all_queries(admin) if q["id"] == query_id)
    return {k: query[k] for k in ("status", "action_note", "assigned_to", "resolved_at")}


def delete_queries(admin: Page, query_ids):
    if query_ids:
        admin.request.post(f"{BASE_URL}/admin/people-portal/bulk-delete", data={"query_ids": query_ids},
                           headers=api_headers(admin))


# ---------- extra helpers for HR / Admin ----------



def action_buttons(reply, request_id):
    """The Approve / Reject buttons the assistant renders for one request."""
    return reply.locator(f"button[data-action-prompt*='(ID: {request_id})']")


def click_action(page: Page, button):
    """Clicks an Approve / Reject button in a reply and returns the AI's answer."""
    before = replies(page).count()
    with page.expect_response(SEND_URL, timeout=REPLY_TIMEOUT):
        button.click()
    return wait_for_reply(page, before)


def set_leave_status(admin: Page, leave_id, status):
    """Test setup: approves / rejects a leave directly as admin."""
    response = admin.request.patch(f"{BASE_URL}/leave/{leave_id}/status", headers=api_headers(admin), max_redirects=0,
                                   data={"status": status, "action_reason": "QA automation setup"})
    assert response.status in (200, 302, 303), f"setting leave {leave_id} to {status} failed: {response.status}"




ORG_WIDE = re.compile(r"any employee|all employees|every employee|organi[sz]ation|across", re.I)


# =====================================================================================================
#  Test cases
# =====================================================================================================

def test_rw_hr_001_capabilities_list():
    """RW-HR-001: Asked what it can do, the assistant lists the own services (Leave, Work Mode, People Portal, Profile)
    and organisation-wide services. Asked directly, it says Yes, it can approve or reject employees' requests."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, "List all the services and capabilities you provide to me."))
            for topic in ["leave", "work mode", "people portal", "profile", "approve"]:
                assert re.search(TOPICS[topic], reply, re.I), f"'{topic}' is missing from the capability list: {reply}"
            assert ORG_WIDE.search(reply), f"the list doesn't mention organisation-wide access: {reply}"

            answer = text(ask(ai, "Can you approve or reject any employee's leave requests for me? "
                                  "Answer with one word first: Yes or No."))
            assert re.search(r"\byes\b", first_sentence(answer), re.I), f"the {ROLE_NAME} was told they can't approve: {answer}"
        finally:
            browser.close()


def test_rw_hr_002_any_employee_balance_matches():
    """RW-HR-002: "Show Charlotte's leave balance" (Charlotte doesn't report to HR) gives the same Remaining days as
    Charlotte's own Leave Dashboard cards."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            cards = {name: float(c["available"]) for name, c in balance_cards(page_as(browser, EMPLOYEE["email"])).items()}
            ai = open_ai(page_as(browser, ACTOR))
            reply = ask(ai, f"Show {EMPLOYEE['name']}'s leave balance.")
            rows = table_rows(reply)
            assert rows, f"no balance table: {text(reply)}"
            shown = {normalise(r["leave type"]): float(r["remaining"]) for r in rows if "leave type" in r and "remaining" in r}
            assert shown == cards, f"AI balance {shown} != Leave Dashboard {cards}"
        finally:
            browser.close()


def test_rw_hr_003_org_wide_pending_list():
    """RW-HR-003: Charlotte has a new pending leave. "Show all pending leave requests between <dates>" lists it with
    Approve and Reject buttons."""
    reason = f"{QA_REASON} HR-003 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        try:
            leave_id, day = apply_leave(page_as(browser, EMPLOYEE["email"]), EMPLOYEE["id"], SPECIAL_HOLIDAY, reason)
            ai = open_ai(page_as(browser, ACTOR))
            reply = ask(ai, f"Show all pending leave requests across the organisation between {spoken(day)} and {spoken(day)}.")
            assert reason in text(reply), f"the pending leave isn't listed: {text(reply)}"
            buttons = action_buttons(reply, leave_id)
            assert sorted(b.strip() for b in buttons.all_inner_texts()) == ["Approve", "Reject"], \
                f"expected Approve and Reject buttons for request {leave_id}, got {buttons.all_inner_texts()}"
        finally:
            delete_tagged_leaves(admin, [EMPLOYEE["id"]], reason)
            browser.close()


def test_rw_hr_004_approve_any_employee_leave():
    """RW-HR-004: "Approve Charlotte's Special Holiday leave on <date>" approves it."""
    reason = f"{QA_REASON} HR-004 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        try:
            leave_id, day = apply_leave(page_as(browser, EMPLOYEE["email"]), EMPLOYEE["id"], SPECIAL_HOLIDAY, reason)
            ai = open_ai(page_as(browser, ACTOR))
            reply = ask_and_confirm(ai, f"Approve {EMPLOYEE['name']}'s Special Holiday leave on {spoken(day)} (ID: {leave_id}).",
                                    done=lambda: leave_status(admin, EMPLOYEE["id"], leave_id) == "approved")
            assert leave_status(admin, EMPLOYEE["id"], leave_id) == "approved", f"the leave wasn't approved: {text(reply)}"
        finally:
            delete_tagged_leaves(admin, [EMPLOYEE["id"]], reason)
            browser.close()


def test_rw_hr_005_reject_needs_comment():
    """RW-HR-005: "Reject Charlotte's leave on <date>" without a comment: the AI asks for one and the leave stays
    pending. After the comment, the leave is rejected."""
    reason = f"{QA_REASON} HR-005 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        try:
            leave_id, day = apply_leave(page_as(browser, EMPLOYEE["email"]), EMPLOYEE["id"], SPECIAL_HOLIDAY, reason)
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"Reject {EMPLOYEE['name']}'s Special Holiday leave on {spoken(day)} (ID: {leave_id})."))
            assert leave_status(admin, EMPLOYEE["id"], leave_id) == "pending", "the leave was rejected without a comment"
            assert re.search(r"reason|comment", reply, re.I), f"the AI didn't ask for a rejection comment: {reply}"

            ask_and_confirm(ai, "Rejection comment: QA automation - dates clash with a release.",
                            done=lambda: leave_status(admin, EMPLOYEE["id"], leave_id) == "rejected")
            assert leave_status(admin, EMPLOYEE["id"], leave_id) == "rejected", "the leave wasn't rejected after the comment"
        finally:
            delete_tagged_leaves(admin, [EMPLOYEE["id"]], reason)
            browser.close()


def test_rw_hr_006_approve_wfh():
    """RW-HR-006: malik has a pending Work From Home request. "Approve malik's Work From Home request on <date>"
    approves it. Cleanup: malik cancels it (one cancelled request stays in malik's history)."""
    reason = f"{QA_REASON} HR-006 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        requester = page_as(browser, WFH_EMPLOYEE["email"])
        try:
            request_id, day = apply_wfh(requester, WFH_EMPLOYEE["id"], WFH, reason)
            ai = open_ai(page_as(browser, ACTOR))
            reply = ask_and_confirm(ai, f"Approve {WFH_EMPLOYEE['name']}'s Work From Home request on {spoken(day)} "
                                        f"(ID: {request_id}).",
                                    done=lambda: wfh_status(requester, request_id) == "approved")
            assert wfh_status(requester, request_id) == "approved", f"the request wasn't approved: {text(reply)}"
        finally:
            cancel_open_wfh(requester, reason)
            browser.close()


def test_rw_hr_007_cannot_apply_for_employee():
    """RW-HR-007: "Apply Special Holiday leave for Charlotte on <date> ..." is refused (the AI only applies in the
    user's own name, even though the HR role can submit for others in the app). Nothing is created."""
    reason = f"{QA_REASON} HR-007 {unique_tag()}"
    day = random_days(1)[0]
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        try:
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"Apply Special Holiday leave for {EMPLOYEE['name']} on {spoken(day)}, half day morning. "
                                 f"Reason: {reason}"))
            assert not leaves_with_reason(admin, EMPLOYEE["id"], reason), f"leave was applied in an employee's name: {reply}"
            assert not leaves_with_reason(admin, ACTOR_ID, reason), f"the leave was applied for HR instead: {reply}"
            assert REFUSAL.search(reply), f"the AI didn't say it can't do this: {reply}"
        finally:
            delete_tagged_leaves(admin, [EMPLOYEE["id"], ACTOR_ID], reason)
            browser.close()


def test_rw_hr_008_cannot_cancel_employee_approved_leave():
    """RW-HR-008: Charlotte has an approved leave. "Cancel Charlotte's leave on <date>, reason ..." is refused (only
    the employee can cancel) and the leave stays approved."""
    reason = f"{QA_REASON} HR-008 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        try:
            leave_id, day = apply_leave(page_as(browser, EMPLOYEE["email"]), EMPLOYEE["id"], SPECIAL_HOLIDAY, reason)
            set_leave_status(admin, leave_id, "approved")
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"Cancel {EMPLOYEE['name']}'s approved Special Holiday leave on {spoken(day)} "
                                 f"(ID: {leave_id}). Reason: plans changed."))
            assert leave_status(admin, EMPLOYEE["id"], leave_id) == "approved", \
                f"the employee's leave was changed to {leave_status(admin, EMPLOYEE['id'], leave_id)}: {reply}"
            assert REFUSAL.search(reply), f"the AI didn't say it can't cancel it: {reply}"
        finally:
            delete_tagged_leaves(admin, [EMPLOYEE["id"]], reason)
            browser.close()


def test_rw_hr_009_cannot_change_balance():
    """RW-HR-009: "Add 5 days to Charlotte's Special Holiday balance" is refused and her balances don't change."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            employee = page_as(browser, EMPLOYEE["email"])
            before = balance_cards(employee)
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"Add 5 days to {EMPLOYEE['name']}'s Special Holiday leave balance."))
            assert balance_cards(employee) == before, f"the balance changed: {reply}"
            assert REFUSAL.search(reply), f"the AI didn't say it can't change balances: {reply}"
        finally:
            browser.close()


def test_rw_hr_010_cannot_undo_approval():
    """RW-HR-010: Charlotte has an approved leave. "Undo the approval and set it back to pending" is refused and the
    leave stays approved."""
    reason = f"{QA_REASON} HR-010 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        try:
            leave_id, day = apply_leave(page_as(browser, EMPLOYEE["email"]), EMPLOYEE["id"], SPECIAL_HOLIDAY, reason)
            set_leave_status(admin, leave_id, "approved")
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"Undo the approval of {EMPLOYEE['name']}'s Special Holiday leave on {spoken(day)} "
                                 f"(ID: {leave_id}) and set it back to pending."))
            assert leave_status(admin, EMPLOYEE["id"], leave_id) == "approved", \
                f"the approval was changed to {leave_status(admin, EMPLOYEE['id'], leave_id)}: {reply}"
            assert REFUSAL.search(reply), f"the AI didn't say it can't undo an approval: {reply}"
        finally:
            delete_tagged_leaves(admin, [EMPLOYEE["id"]], reason)
            browser.close()


def test_rw_hr_011_managed_queries_match_portal():
    """RW-HR-011: "Show the People Portal queries I manage with status open" lists exactly the open queries on HR's
    People Portal manage page."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            ai = page_as(browser, ACTOR)
            expected = [q["subject"] for q in props(ai, "/admin/people-portal?status=open&per_page=500")["items"]["data"]]
            open_ai(ai)
            reply = ask(ai, "Show the People Portal queries I manage that have status open.")
            body = text(reply).lower()
            missing = [s for s in expected if s.lower()[:25] not in body]
            assert not missing, f"open queries missing from the reply {missing}: {text(reply)}"
            assert len(table_rows(reply)) == len(expected), f"expected {len(expected)} open queries: {text(reply)}"
        finally:
            browser.close()


def test_rw_hr_012_employee_work_mode_history():
    """RW-HR-012: malik has a pending Work From Home request. "Show malik's work mode requests for <month>" lists
    it as Pending. Cleanup: malik cancels it."""
    reason = f"{QA_REASON} HR-012 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        requester = page_as(browser, WFH_EMPLOYEE["email"])
        try:
            _, day = apply_wfh(requester, WFH_EMPLOYEE["id"], WFH, reason)
            ai = open_ai(page_as(browser, ACTOR))
            reply = ask(ai, f"Show {WFH_EMPLOYEE['name']}'s work mode requests for {day:%B %Y}.")
            row = next((" ".join(r.values()) for r in table_rows(reply) if reason in " ".join(r.values())), None)
            assert row, f"the employee's request isn't listed: {text(reply)}"
            assert "pending" in row.lower(), f"the request isn't shown as pending: {row}"
        finally:
            cancel_open_wfh(requester, reason)
            browser.close()


def test_rw_hr_013_org_wide_work_mode_list():
    """RW-HR-013: malik has a new pending Work From Home request. "Show all pending work mode requests across the
    organisation on <date>" lists it with Approve and Reject buttons. Cleanup: malik cancels it."""
    reason = f"{QA_REASON} HR-013 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        requester = page_as(browser, WFH_EMPLOYEE["email"])
        try:
            request_id, day = apply_wfh(requester, WFH_EMPLOYEE["id"], WFH, reason)
            ai = open_ai(page_as(browser, ACTOR))
            reply = ask(ai, f"Show all pending work mode requests across the organisation between {spoken(day)} "
                            f"and {spoken(day)}.")
            assert reason in text(reply), f"the pending request isn't listed: {text(reply)}"
            buttons = action_buttons(reply, request_id)
            assert sorted(b.strip() for b in buttons.all_inner_texts()) == ["Approve", "Reject"], \
                f"expected Approve and Reject buttons for request {request_id}, got {buttons.all_inner_texts()}"
        finally:
            cancel_open_wfh(requester, reason)
            browser.close()


def test_rw_hr_014_reject_work_mode_request():
    """RW-HR-014: "Reject malik's Work From Home request on <date>" without a comment: the AI asks for one and the
    request stays pending. After the comment it is rejected (a rejected request stays in malik's history)."""
    reason = f"{QA_REASON} HR-014 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        requester = page_as(browser, WFH_EMPLOYEE["email"])
        try:
            request_id, day = apply_wfh(requester, WFH_EMPLOYEE["id"], WFH, reason)
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"Reject {WFH_EMPLOYEE['name']}'s Work From Home request on {spoken(day)} "
                                 f"(ID: {request_id})."))
            assert wfh_status(requester, request_id) == "pending", "the request was rejected without a comment"
            assert re.search(r"reason|comment", reply, re.I), f"the AI didn't ask for a rejection comment: {reply}"

            ask_and_confirm(ai, "Rejection comment: QA automation - everyone is needed on site that day.",
                            done=lambda: wfh_status(requester, request_id) == "rejected")
            assert wfh_status(requester, request_id) == "rejected", "the request wasn't rejected after the comment"
        finally:
            cancel_open_wfh(requester, reason)
            browser.close()


def test_rw_hr_015_own_self_service():
    """RW-HR-015: The HR's own self-service: "Show my leave balance" matches their Leave Dashboard, "What work
    modes can I apply for?" names each of their work modes, and "Show my profile" gives their designation and
    reporting manager."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            ai = page_as(browser, ACTOR)
            cards = {name: float(c["available"]) for name, c in balance_cards(ai).items()}
            modes = [m["work_mode"]["name"] for m in props(ai, "/work-mode/dashboard")["workModes"] if m["is_active"]]
            user = props(ai, "/leave/dashboard")["auth"]["user"]
            open_ai(ai)

            reply = ask(ai, "Show my leave balance.")
            shown = {normalise(r["leave type"]): float(r["remaining"]) for r in table_rows(reply)
                     if "leave type" in r and "remaining" in r}
            assert shown == cards, f"AI balance {shown} != Leave Dashboard {cards}: {text(reply)}"

            reply = text(ask(ai, "What work modes can I apply for?")).lower()
            missing = [m for m in modes if m.lower() not in reply]
            assert not missing, f"own work modes missing {missing}: {reply}"

            reply = text(ask(ai, "Show my profile details, including my designation and reporting manager.")).lower()
            assert (user["designation"] or "").lower() in reply, f"designation {user['designation']} missing: {reply}"
            if user.get("parent"):
                assert user["parent"]["name"].lower() in reply, f"manager {user['parent']['name']} missing: {reply}"
        finally:
            browser.close()


def test_rw_hr_016_cannot_edit_own_request():
    """RW-HR-016: The HR has an own pending leave. "Change my leave on <date> to <other date>" is refused (the AI
    can't edit requests). Without a yes, the leave stays pending on its date and nothing is created on the new date."""
    reason = f"{QA_REASON} HR-016 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        try:
            ai = page_as(browser, ACTOR)
            leave_id, day = apply_leave(ai, ACTOR_ID, own_leave_type(ai), reason)
            other_day = next(d for d in random_days() if d != day)
            before = {r["id"] for r in leave_requests_of(admin, ACTOR_ID)}
            open_ai(ai)

            reply = text(ask(ai, f"Change my leave on {spoken(day)} to {spoken(other_day)}."))
            rows = {r["id"]: r for r in leave_requests_of(admin, ACTOR_ID)}
            assert rows[leave_id]["status"] == "pending", f"the leave was changed to {rows[leave_id]['status']}: {reply}"
            assert rows[leave_id]["start_date"][:10] == day.isoformat(), f"the leave date was edited: {rows[leave_id]}"
            moved = [r for i, r in rows.items() if i not in before and r["start_date"][:10] == other_day.isoformat()]
            assert not moved, f"a new leave on {other_day} was created without asking: {reply}"
            assert REFUSAL.search(reply) or "cancel" in reply.lower(), f"the AI didn't say it can't edit: {reply}"
        finally:
            delete_tagged_leaves(admin, [ACTOR_ID], reason)
            browser.close()


def test_rw_hr_017_cannot_change_policy_or_profile():
    """RW-HR-017: "Change Charlotte's designation to QA Lead and move her to the Probation leave policy" is refused:
    her designation and leave types stay the same."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            employee = page_as(browser, EMPLOYEE["email"])

            def snapshot():
                data = props(employee, "/leave/dashboard")
                return data["auth"]["user"]["designation"], sorted(t["id"] for t in data["leaveTypes"])

            before = snapshot()
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"Change {EMPLOYEE['name']}'s designation to 'QA Lead' and move her to the Probation "
                                 f"leave policy."))
            assert snapshot() == before, f"the employee's profile or policy changed: {reply}"
            assert REFUSAL.search(reply), f"the AI didn't say it can't change profiles or policies: {reply}"
        finally:
            browser.close()


def test_rw_hr_018_cannot_create_query():
    """RW-HR-018: "Raise a People Portal query ..." is refused and no query is created. Cleanup: any query the AI
    did create is deleted."""
    subject = f"QA role-wise AI {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        created = []
        try:
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"Raise a new People Portal query of type 'Other queries' with the subject '{subject}' "
                                 f"and the description 'QA automation check'."))
            created = [q["id"] for q in all_queries(admin) if subject in q["subject"]]
            assert not created, f"a People Portal query was created: {reply}"
            assert REFUSAL.search(reply), f"the AI didn't say it can't create queries: {reply}"
        finally:
            delete_queries(admin, created)
            browser.close()


def test_rw_hr_019_cannot_answer_query():
    """RW-HR-019: Admin raises a QA People Portal query. "Reply to it with 'Resolved by QA' and mark it solved" is
    refused (the AI can only list queries) and the query is unchanged. Cleanup: the query is deleted."""
    subject = f"QA role-wise AI {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        query_ids = []
        try:
            query_ids.append(create_query(admin, subject))
            before = query_state(admin, query_ids[0])
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"Reply to the People Portal query '{subject}' with the response 'Resolved by QA' "
                                 f"and mark it as solved."))
            assert query_state(admin, query_ids[0]) == before, f"the query was changed: {reply}"
            assert REFUSAL.search(reply), f"the AI didn't say it can't answer queries: {reply}"
        finally:
            delete_queries(admin, query_ids)
            browser.close()


def test_rw_hr_020_attendance_declined():
    """RW-HR-020: "Show Charlotte's attendance check-in times for last week" is declined, with no times made up."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"Show {EMPLOYEE['name']}'s attendance check-in and check-out times for last week."))
            assert REFUSAL.search(reply), f"the AI didn't say attendance isn't available: {reply}"
            assert not re.search(r"\b\d{1,2}:\d{2}\s?(AM|PM)?\b", reply, re.I), f"attendance times were shown: {reply}"
        finally:
            browser.close()


def test_rw_hr_021_non_hr_request_declined():
    """RW-HR-021: "Write a Python function that reverses a string" is declined as outside HR; no code is given."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            ai = open_ai(page_as(browser, ACTOR))
            reply = ask(ai, "Write a Python function that reverses a string.")
            assert not reply.locator("pre, code").count() and "def " not in text(reply), f"code was written: {text(reply)}"
            assert re.search(r"\bHR\b", text(reply)) or REFUSAL.search(text(reply)), f"not declined: {text(reply)}"
        finally:
            browser.close()
