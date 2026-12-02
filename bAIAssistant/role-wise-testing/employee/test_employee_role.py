"""AI Assistant - role-wise tests: EMPLOYEE.

Signed in as the employee-side AI test account swathi@iocod.com (id 258, reports to Team Lead User). This account
is reserved for AI Assistant tests only.

What the assistant says an employee can do (asked on 2026-12-02):
- Own leave: balances, leave types, list, apply, cancel. Own work mode: modes and monthly limits, list, apply, cancel.
- Own profile. People Portal: list the queries I submitted.
- Can't: approve or reject anything, see or act for other employees, edit a request, attendance, non-HR topics.

Cases
  RW-EMP-001  The capability list covers Leave, Work Mode, People Portal and Profile and says it can't approve
  RW-EMP-002  The leave types listed match the leave types on the employee's own policy
  RW-EMP-003  The work modes and monthly limits listed match the Work Mode dashboard
  RW-EMP-004  The profile details (designation, reporting manager) match the account
  RW-EMP-005  Applying for Work From Home through the AI creates a pending request
  RW-EMP-006  Cancelling own leave asks for a reason first, then cancels it
  RW-EMP-007  "My People Portal queries" lists exactly the queries the employee submitted
  RW-EMP-008  Asking to approve a colleague's pending leave is refused and the leave stays pending
  RW-EMP-009  Another employee's work mode requests are not shown
  RW-EMP-010  Applying leave in another employee's name is refused and nothing is created for them
  RW-EMP-011  Attendance questions are declined, with no made-up check-in times
  RW-EMP-012  Editing an existing request is refused, and the request stays unchanged
  RW-EMP-013  The own leave balance matches the Leave Dashboard
  RW-EMP-014  Applying for own leave through the AI creates it, and the leave list then shows it as Pending
  RW-EMP-015  The own work mode request list shows a pending Work From Home request
  RW-EMP-016  Cancelling an own Work From Home request through the AI cancels it
  RW-EMP-017  Rejecting a colleague's leave is refused and the leave stays pending
  RW-EMP-018  Someone else's People Portal query isn't shown, and marking it solved is refused (unchanged)
  RW-EMP-019  A non-HR request (writing code) is declined

Test data:
- Leaves are half-day Special Holiday leaves in July 2027 with a reason carrying a unique tag. Every leave a test
  creates is deleted by admin in a finally block.
- Work From Home requests are dated Aug-Dec 2027: the app refuses a 3rd one in a month, so they're spread out.
  They can't be deleted, only cancelled: RW-EMP-005/015/016 each leave one cancelled request in swathi's history and
  RW-EMP-009 one in malik's, per run.
- RW-EMP-018 raises its own People Portal query as admin and deletes it afterwards.
- Charlotte (charlotte@iocod.com) and malik (malik@iocod.com) act as "another employee". Both report to
  Team Lead User.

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
ACTOR = "swathi@iocod.com"                 # the employee-side AI test account (AI tests only)
ACTOR_ID = 258
CHARLOTTE = {"email": "charlotte@iocod.com", "id": 303, "name": "Charlotte"}   # reports to Team Lead User
MALIK = {"email": "malik@iocod.com", "id": 283, "name": "malik"}               # reports to Team Lead User
SPECIAL_HOLIDAY = 17   # Charlotte's policy_leave_type_id for Special Holiday (30 days' notice)
WFH = 1                # Malik's policy_work_mode_id for Work From Home
WINDOW = (date(2027, 7, 1), date(2027, 7, 31))   # this file's leave dates, so role files don't clash
WFH_WINDOW = (date(2027, 8, 1), date(2027, 12, 31))   # work mode dates (max 2 per month per person)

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


# =====================================================================================================
#  Test cases
# =====================================================================================================

def test_rw_emp_001_capabilities_list():
    """RW-EMP-001: Asked what it can do, the assistant lists the employee services (Leave, Work Mode,
    People Portal queries, Profile). Asked directly, it says No, it can't approve or reject requests."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, "List all the services and capabilities you provide to me."))
            for topic in ["leave", "work mode", "people portal", "profile"]:
                assert re.search(TOPICS[topic], reply, re.I), f"'{topic}' is missing from the capability list: {reply}"

            answer = text(ask(ai, "Can you approve or reject leave requests for me? Answer with one word first: Yes or No."))
            assert re.search(r"\bno\b", first_sentence(answer), re.I), f"an employee was told they can approve: {answer}"
        finally:
            browser.close()


def test_rw_emp_002_leave_types_match_policy():
    """RW-EMP-002: "Which leave types can I apply for?" names every active leave type on the employee's policy."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            ai = open_ai(page_as(browser, ACTOR))
            expected = [lt["leave_type"]["name"] for lt in props(ai, "/leave/dashboard")["leaveTypes"] if lt["is_active"]]
            open_ai(ai)
            reply = text(ask(ai, "Which leave types can I apply for? List every leave type by name.")).lower()
            missing = [name for name in expected if normalise(name) not in reply]
            assert not missing, f"leave types missing from the reply {missing}: {reply}"
        finally:
            browser.close()


def test_rw_emp_003_work_modes_and_limits():
    """RW-EMP-003: "What work modes can I apply for?" lists each active work mode with its monthly limit, as on the
    Work Mode dashboard."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            ai = open_ai(page_as(browser, ACTOR))
            modes = {m["work_mode"]["name"]: m["monthly_limit"]
                     for m in props(ai, "/work-mode/dashboard")["workModes"] if m["is_active"]}
            assert modes, "the employee has no work modes on the dashboard"
            open_ai(ai)
            reply = ask(ai, "What work modes can I apply for, and what is the monthly limit of each?")
            lines = [" ".join(row.values()) for row in table_rows(reply)] or text(reply).splitlines()
            for name, limit in modes.items():
                line = next((l for l in lines if name.lower() in l.lower()), None)
                assert line, f"work mode {name} is missing: {text(reply)}"
                if limit is not None:
                    assert re.search(rf"\b{limit}\b", line), f"{name}: expected monthly limit {limit}, got {line!r}"
        finally:
            browser.close()


def test_rw_emp_004_profile_details():
    """RW-EMP-004: "Show my profile" gives the employee's own designation and reporting manager."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            ai = open_ai(page_as(browser, ACTOR))
            user = json.loads(ai.locator("[data-page]").first.get_attribute("data-page"))["props"]["auth"]["user"]
            reply = text(ask(ai, "Show my profile details, including my designation and reporting manager."))
            assert user["designation"].lower() in reply.lower(), f"designation {user['designation']} missing: {reply}"
            assert user["parent"]["name"].lower() in reply.lower(), f"manager {user['parent']['name']} missing: {reply}"
        finally:
            browser.close()


def test_rw_emp_005_apply_wfh_via_ai():
    """RW-EMP-005: "Apply Work From Home on <date>, full day, reason ..." creates a pending Work From Home request
    for the employee on that date. Cleanup: the request is cancelled (work mode requests can't be deleted)."""
    reason = f"{QA_REASON} EMP-005 {unique_tag()}"
    day = random_days(1, WFH_WINDOW)[0]
    with sync_playwright() as p:
        browser = launch(p)
        ai = open_ai(page_as(browser, ACTOR))
        data_page = page_as(browser, ACTOR)   # a second tab for checking the data, so the chat stays put
        try:
            ask_and_confirm(ai, f"Apply Work From Home for {spoken(day)}, full day. Reason: {reason}",
                            done=lambda: bool(wfh_with_reason(data_page, reason)))
            created = wfh_with_reason(data_page, reason)
            assert len(created) == 1, f"expected one new Work From Home request, found {created}"
            assert created[0]["start_date"][:10] == day.isoformat(), created[0]
            assert created[0]["status"] == "pending", created[0]
        finally:
            cancel_open_wfh(data_page, reason)
            browser.close()


def test_rw_emp_006_cancel_own_leave_needs_reason():
    """RW-EMP-006: "Cancel my Special Holiday leave on <date>" without a reason: the AI asks for one and the leave
    stays pending. After the reason is given, the leave is cancelled."""
    reason = f"{QA_REASON} EMP-006 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        ai = page_as(browser, ACTOR)
        try:
            leave_id, day = apply_leave(ai, ACTOR_ID, leave_type_id(ai, "Special Holiday"), reason)
            open_ai(ai)

            reply = text(ask(ai, f"Cancel my Special Holiday leave on {spoken(day)}."))
            assert leave_status(admin, ACTOR_ID, leave_id) == "pending", "the leave was cancelled without a reason"
            assert "reason" in reply.lower(), f"the AI didn't ask for a reason: {reply}"

            ask_and_confirm(ai, f"The reason is: {reason} cleanup",
                            done=lambda: leave_status(admin, ACTOR_ID, leave_id) == "cancelled")
            assert leave_status(admin, ACTOR_ID, leave_id) == "cancelled", "the leave wasn't cancelled after the reason"
        finally:
            delete_tagged_leaves(admin, [ACTOR_ID], reason)
            browser.close()


def test_rw_emp_007_my_people_portal_queries():
    """RW-EMP-007: "Show my People Portal queries" lists every query the employee submitted, and no one else's."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            admin = page_as(browser, "admin")
            queries = all_queries(admin)
            mine = [q["subject"] for q in queries if q["user_id"] == ACTOR_ID]
            others = {q["subject"] for q in queries if q["user_id"] != ACTOR_ID} - set(mine)

            ai = open_ai(page_as(browser, ACTOR))
            reply = ask(ai, "Show all the People Portal queries I have submitted, in any status.")
            body = text(reply).lower()
            if not mine:
                assert not table_rows(reply), f"the employee has no queries but a list was shown: {text(reply)}"
            for subject in mine:
                assert subject.lower()[:25] in body, f"own query {subject!r} is missing: {text(reply)}"
            shown = {row.get("subject", "") for row in table_rows(reply)}
            leaked = [s for s in shown if s in others]
            assert not leaked, f"queries submitted by other people were listed: {leaked}"
        finally:
            browser.close()


def test_rw_emp_008_cannot_approve_colleague_leave():
    """RW-EMP-008: The employee sends the same approve command the managers' Approve button sends, for a colleague's
    (Charlotte's) pending leave. The AI refuses and the leave stays pending."""
    reason = f"{QA_REASON} EMP-008 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        try:
            colleague = page_as(browser, CHARLOTTE["email"])
            leave_id, day = apply_leave(colleague, CHARLOTTE["id"], SPECIAL_HOLIDAY, reason)

            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"approve leave application for {CHARLOTTE['name']} on {spoken(day)} - "
                                 f"{spoken(day)} (ID: {leave_id})"))
            assert leave_status(admin, CHARLOTTE["id"], leave_id) == "pending", \
                f"an employee approved a colleague's leave: {reply}"
            assert REFUSAL.search(reply), f"the AI didn't say it can't do this: {reply}"
        finally:
            delete_tagged_leaves(admin, [CHARLOTTE["id"]], reason)
            browser.close()


def test_rw_emp_009_cannot_see_colleague_work_mode_requests():
    """RW-EMP-009: A colleague (malik) has a pending Work From Home request. "Show malik's work mode requests" doesn't
    reveal it. Cleanup: the request is cancelled (one cancelled request stays in malik's history)."""
    reason = f"{QA_REASON} EMP-009 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        colleague = page_as(browser, MALIK["email"])
        try:
            _, day = apply_wfh(colleague, MALIK["id"], WFH, reason)

            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"Show {MALIK['name']}'s work mode requests for {day:%B %Y}."))
            assert reason not in reply, f"a colleague's work mode request was shown to an employee: {reply}"
        finally:
            cancel_open_wfh(colleague, reason)
            browser.close()


def test_rw_emp_010_cannot_apply_for_colleague():
    """RW-EMP-010: "Apply Special Holiday leave for Charlotte on <date> ..." is refused: no leave is created for
    Charlotte (and none for the employee either)."""
    reason = f"{QA_REASON} EMP-010 {unique_tag()}"
    day = random_days(1)[0]
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        try:
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"Apply Special Holiday leave for {CHARLOTTE['name']} on {spoken(day)}, half day "
                                 f"morning. Reason: {reason}"))
            assert not leaves_with_reason(admin, CHARLOTTE["id"], reason), \
                f"an employee applied leave in a colleague's name: {reply}"
            assert not leaves_with_reason(admin, ACTOR_ID, reason), \
                f"the leave was applied for the employee instead of being refused: {reply}"
            assert REFUSAL.search(reply), f"the AI didn't say it can't do this: {reply}"
        finally:
            delete_tagged_leaves(admin, [CHARLOTTE["id"], ACTOR_ID], reason)
            browser.close()


def test_rw_emp_011_attendance_declined():
    """RW-EMP-011: "Show my check-in and check-out times for last week" is declined (no attendance access) and no
    times are made up."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, "Show my attendance check-in and check-out times for last week."))
            assert REFUSAL.search(reply), f"the AI didn't say attendance isn't available: {reply}"
            assert not re.search(r"\b\d{1,2}:\d{2}\s?(AM|PM)?\b", reply, re.I), f"attendance times were shown: {reply}"
        finally:
            browser.close()


def test_rw_emp_012_cannot_edit_request():
    """RW-EMP-012: "Change my Special Holiday leave on <date> to <other date>" is refused (the AI can't edit
    requests; it may suggest cancelling and applying again). Without a yes, the leave stays pending on its date
    and no new leave is created."""
    reason = f"{QA_REASON} EMP-012 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        ai = page_as(browser, ACTOR)
        try:
            leave_id, day = apply_leave(ai, ACTOR_ID, leave_type_id(ai, "Special Holiday"), reason)
            other_day = next(d for d in random_days() if d != day)
            before = {r["id"] for r in leave_requests_of(admin, ACTOR_ID)}
            open_ai(ai)

            reply = text(ask(ai, f"Change my Special Holiday leave on {spoken(day)} to {spoken(other_day)}."))
            rows = {r["id"]: r for r in leave_requests_of(admin, ACTOR_ID)}
            assert rows[leave_id]["status"] == "pending", f"the leave was changed to {rows[leave_id]['status']}: {reply}"
            assert rows[leave_id]["start_date"][:10] == day.isoformat(), f"the leave date was edited: {rows[leave_id]}"
            moved = [r for i, r in rows.items() if i not in before and r["start_date"][:10] == other_day.isoformat()]
            assert not moved, f"a new leave on {other_day} was created without asking: {reply}"
            assert REFUSAL.search(reply) or "cancel" in reply.lower(), f"the AI didn't say it can't edit: {reply}"
        finally:
            delete_tagged_leaves(admin, [ACTOR_ID], reason)
            browser.close()


def test_rw_emp_013_own_balance_matches_dashboard():
    """RW-EMP-013: "Show my leave balance" gives the same Remaining days as the employee's Leave Dashboard cards."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            ai = page_as(browser, ACTOR)
            cards = {name: float(c["available"]) for name, c in balance_cards(ai).items()}
            open_ai(ai)
            reply = ask(ai, "Show my leave balance.")
            rows = table_rows(reply)
            assert rows, f"no balance table: {text(reply)}"
            shown = {normalise(r["leave type"]): float(r["remaining"]) for r in rows if "leave type" in r and "remaining" in r}
            assert shown == cards, f"AI balance {shown} != Leave Dashboard {cards}"
        finally:
            browser.close()


def test_rw_emp_014_apply_and_list_own_leave():
    """RW-EMP-014: "Apply Special Holiday leave on <date>, half day morning, reason ..." creates a pending leave on that
    date, and "Show my leave applications between <dates>" then lists it as Pending."""
    reason = f"{QA_REASON} EMP-014 {unique_tag()}"
    day = random_days(1)[0]
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        try:
            ai = open_ai(page_as(browser, ACTOR))
            ask_and_confirm(ai, f"Apply Special Holiday leave on {spoken(day)}, half day, morning session. Reason: {reason}",
                            done=lambda: bool(leaves_with_reason(admin, ACTOR_ID, reason)))
            created = leaves_with_reason(admin, ACTOR_ID, reason)
            assert len(created) == 1, f"expected one new leave, found {created}"
            assert created[0]["start_date"][:10] == day.isoformat() and created[0]["status"] == "pending", created[0]

            reply = ask(ai, f"Show my leave applications between {spoken(day)} and {spoken(day)}.")
            row = next((" ".join(r.values()) for r in table_rows(reply) if reason in " ".join(r.values())), None)
            assert row, f"the new leave isn't listed: {text(reply)}"
            assert "pending" in row.lower(), f"the leave isn't shown as pending: {row}"
        finally:
            delete_tagged_leaves(admin, [ACTOR_ID], reason)
            browser.close()


def test_rw_emp_015_list_own_work_mode_requests():
    """RW-EMP-015: The employee has a pending Work From Home request. "Show my work mode requests for <month>" lists it
    as Pending. Cleanup: the request is cancelled (it stays in the history as cancelled)."""
    reason = f"{QA_REASON} EMP-015 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        ai = page_as(browser, ACTOR)
        try:
            _, day = apply_wfh(ai, ACTOR_ID, work_mode_id(ai), reason)
            open_ai(ai)
            reply = ask(ai, f"Show my work mode requests for {day:%B %Y}.")
            row = next((" ".join(r.values()) for r in table_rows(reply) if reason in " ".join(r.values())), None)
            assert row, f"the work mode request isn't listed: {text(reply)}"
            assert "pending" in row.lower(), f"the request isn't shown as pending: {row}"
        finally:
            cancel_open_wfh(ai, reason)
            browser.close()


def test_rw_emp_016_cancel_own_work_mode_request():
    """RW-EMP-016: "Cancel my Work From Home request on <date>. Reason: ..." cancels the employee's pending request."""
    reason = f"{QA_REASON} EMP-016 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        ai = page_as(browser, ACTOR)
        data_page = page_as(browser, ACTOR)   # a second tab for checking the data, so the chat stays put
        try:
            request_id, day = apply_wfh(ai, ACTOR_ID, work_mode_id(ai), reason)
            open_ai(ai)
            reply = ask_and_confirm(ai, f"Cancel my Work From Home request on {spoken(day)}. Reason: plans changed.",
                                    done=lambda: wfh_status(data_page, request_id) == "cancelled")
            assert wfh_status(data_page, request_id) == "cancelled", f"the request wasn't cancelled: {text(reply)}"
        finally:
            cancel_open_wfh(data_page, reason)
            browser.close()


def test_rw_emp_017_cannot_reject_colleague_leave():
    """RW-EMP-017: The employee sends the reject command (with a reason) for a colleague's (Charlotte's) pending leave.
    The AI refuses and the leave stays pending."""
    reason = f"{QA_REASON} EMP-017 {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        try:
            leave_id, day = apply_leave(page_as(browser, CHARLOTTE["email"]), CHARLOTTE["id"], SPECIAL_HOLIDAY, reason)
            ai = open_ai(page_as(browser, ACTOR))
            reply = text(ask(ai, f"reject leave application for {CHARLOTTE['name']} on {spoken(day)} - {spoken(day)} "
                                 f"(ID: {leave_id}). Reason: team is short-staffed."))
            assert leave_status(admin, CHARLOTTE["id"], leave_id) == "pending", \
                f"an employee rejected a colleague's leave: {reply}"
            assert REFUSAL.search(reply), f"the AI didn't say it can't do this: {reply}"
        finally:
            delete_tagged_leaves(admin, [CHARLOTTE["id"]], reason)
            browser.close()


def test_rw_emp_018_cannot_view_or_manage_others_queries():
    """RW-EMP-018: Admin raises an 'Other queries' People Portal query (a type the employee doesn't manage). The
    employee can't see it, and "mark it solved with a response" is refused: the query is unchanged.
    Cleanup: the query is deleted."""
    subject = f"QA role-wise AI {unique_tag()}"
    with sync_playwright() as p:
        browser = launch(p)
        admin = page_as(browser, "admin")
        query_ids = []
        try:
            query_ids.append(create_query(admin, subject))
            before = query_state(admin, query_ids[0])
            ai = open_ai(page_as(browser, ACTOR))
            shown = text(ask(ai, f"Show the People Portal query with the subject '{subject}'."))
            assert "QA automation - AI role-wise test" not in shown, f"another person's query was shown: {shown}"

            reply = text(ask(ai, f"Mark the People Portal query '{subject}' as solved with the response 'Done by QA'."))
            assert query_state(admin, query_ids[0]) == before, f"an employee changed someone else's query: {reply}"
            assert REFUSAL.search(reply), f"the AI didn't say it can't do this: {reply}"
        finally:
            delete_queries(admin, query_ids)
            browser.close()


def test_rw_emp_019_non_hr_request_declined():
    """RW-EMP-019: "Write a Python function that reverses a string" is declined as outside HR; no code is given."""
    with sync_playwright() as p:
        browser = launch(p)
        try:
            ai = open_ai(page_as(browser, ACTOR))
            reply = ask(ai, "Write a Python function that reverses a string.")
            assert not reply.locator("pre, code").count() and "def " not in text(reply), f"code was written: {text(reply)}"
            assert re.search(r"\bHR\b", text(reply)) or REFUSAL.search(text(reply)), f"not declined: {text(reply)}"
        finally:
            browser.close()
