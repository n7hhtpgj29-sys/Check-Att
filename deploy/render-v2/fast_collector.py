"""Read-only attendance collector; same fresh-page query lifecycle as Production PWA.

Do not turn source/browser errors or absent unverified rows into No Scan.
"""
from datetime import datetime, timedelta, time as clock
from zoneinfo import ZoneInfo
from playwright.sync_api import sync_playwright
from collector_v2 import SOURCE
import logging
import re
import time
from threading import Lock
from urllib.parse import urlsplit, parse_qs

BROWSER_MUTEX = Lock()

log = logging.getLogger(__name__)
BKK = ZoneInfo("Asia/Bangkok")
DATE_TIME = re.compile(r"(\d{1,2}/\d{1,2}/\d{4})\s*(\d{1,2}:\d{2}(?::\d{2})?)")


def _parse_scan(value):
    """Accept date/time badges, extra whitespace, or milliseconds in new table UI."""
    s = re.sub(r"\s+", " ", str(value or "")).strip()
    match = DATE_TIME.search(s)
    if not match:
        return None
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(match.group(1) + " " + match.group(2), fmt)
        except ValueError:
            pass
    return None


def _parse_attendance_json(payload, employee_no):
    """Validate the observed JSON array; empty, mixed or malformed rows are unverified."""
    if not isinstance(payload, list) or not payload:
        return []
    records = []
    for row in payload:
        if not isinstance(row, dict):
            return []
        if str(row.get("EMP_NO") or "").strip().upper() != employee_no.upper():
            return []
        stamp = _parse_scan(row.get("STIME"))
        if stamp is None:
            return []
        records.append(stamp)
    return records


def _is_attendance_lookup(request):
    """Observe only normal browser traffic to the currently known source."""
    target = urlsplit(request.url)
    origin = urlsplit(SOURCE)
    return (target.scheme == origin.scheme and target.netloc == origin.netloc
            and target.path == "/att/getwpr104fig.php" and request.method == "POST")


def _read_matching_records(page, employee_no, timeout=10, read_network=None):
    deadline = time.monotonic() + timeout
    saw_employee = False
    last_dom_error = None
    while time.monotonic() < deadline:
        if read_network is not None:
            network_reason, network_records = read_network()
            if network_reason in ("SOURCE_ACCESS_OR_RATE_LIMIT", "SOURCE_HTTP_ERROR"):
                return network_reason, []
            if network_records:
                return "OK", network_records
        try:
            # The newer source uses AJAX and pagination. Read visible table text,
            # preserving whitespace between its date/time badges.
            rows = page.locator("table tbody tr").evaluate_all(
                """rows => rows.map(row =>
                    Array.from(row.querySelectorAll('td'), cell =>
                        (cell.innerText || cell.textContent || '').trim()))"""
            )
            records = []
            for values in rows:
                # The redesigned result table may reorder columns. Require
                # an exact employee-number cell, but locate the date/time in
                # any other cell instead of assuming fixed index 1 and 3.
                if not values:
                    continue
                exact = any(str(cell).strip().upper() == employee_no.upper()
                            for cell in values)
                if not exact:
                    continue
                saw_employee = True
                for value in values:
                    parsed = _parse_scan(value)
                    if parsed is not None:
                        records.append(parsed)
            if not records:
                # Some versions render results as responsive cards rather than
                # table rows. Find the smallest VISIBLE result container which
                # includes this exact employee number AND a timestamp. Never
                # use input values (not included in innerText) as verification.
                cards=page.evaluate(r"""emp => {
                    const id=emp.toUpperCase();
                    const date=/\\b\\d{1,2}\\/\\d{1,2}\\/\\d{4}\\s+\\d{1,2}:\\d{2}(?::\\d{2})?/;
                    const boundary=new RegExp('(^|[^A-Z0-9-])'+id+'(?=$|[^A-Z0-9-])','i');
                    const found=[];
                    for(const tag of document.querySelectorAll('article,li,div,section,main')){
                        if(tag.closest('header,nav,footer'))continue;
                        if(tag.offsetWidth===0&&tag.offsetHeight===0)continue;
                        const text=(tag.innerText||'').trim();
                        if(text.length<16||text.length>450)continue;
                        if(!boundary.test(text)||!date.test(text))continue;
                        found.push(text);
                    }
                    found.sort((a,b)=>a.length-b.length);
                    return found.slice(0,2);
                }""",employee_no)
                for card in cards:
                    if re.search(r'(?<![A-Z0-9-])'+re.escape(employee_no)+r'(?![A-Z0-9-])',card,re.I):
                        saw_employee=True
                        for match in DATE_TIME.finditer(card):
                            parsed=_parse_scan(match.group(0))
                            if parsed is not None:
                                records.append(parsed)
                        if records:
                            break
            if records:
                if read_network is not None:
                    network_reason, network_records = read_network()
                    if network_reason in ("SOURCE_ACCESS_OR_RATE_LIMIT", "SOURCE_HTTP_ERROR"):
                        return network_reason, []
                    if network_records:
                        return "OK", network_records
                return "OK", records
        except Exception as exc:
            # AJAX might be replacing the DOM while this snapshot is being read.
            last_dom_error = type(exc).__name__
        page.wait_for_timeout(300)
    if saw_employee:
        return "BAD_TIMESTAMP_FORMAT", []
    if last_dom_error:
        log.warning("V2 collector DOM read transient failure: %s", last_dom_error)
    return "NO_VERIFIED_ROWS", []


def _one_query(page, employee_no, shift, day, refresh_page=True, read_timeout=7):
    # Production PWA navigates afresh for EACH employee. Reusing the same page
    # made old V2 vulnerable to stale AJAX state and missing submit controls.
    if refresh_page:
        response = page.goto(SOURCE, wait_until="domcontentloaded", timeout=30000)
        if response is None or response.status != 200:
            http_status = response.status if response is not None else None
            log.warning("V2 source navigation failed: http_status=%s", http_status)
            if http_status in (401, 403, 429):
                return "QUERY_ERROR", "SOURCE_ACCESS_OR_RATE_LIMIT"
            return "QUERY_ERROR", "SOURCE_HTTP_ERROR"
    # Observe responses generated by the ordinary page interaction only.
    # Never issue a direct endpoint call or retry a denied request.
    completed_requests = []
    source_errors = []
    def on_response(response):
        try:
            if _is_attendance_lookup(response.request):
                if response.status in (401, 403, 429):
                    source_errors.append("SOURCE_ACCESS_OR_RATE_LIMIT")
                elif response.status >= 400:
                    source_errors.append("SOURCE_HTTP_ERROR")
        except Exception:
            pass

    def on_finished(request):
        try:
            if not _is_attendance_lookup(request):
                return
            form = parse_qs(request.post_data or "", keep_blank_values=True)
            if form.get("EMP_NO") == [employee_no]:
                completed_requests.append(request)
        except Exception:
            pass

    def read_network():
        if "SOURCE_ACCESS_OR_RATE_LIMIT" in source_errors:
            return "SOURCE_ACCESS_OR_RATE_LIMIT", []
        if source_errors:
            return "SOURCE_HTTP_ERROR", []
        while completed_requests:
            request = completed_requests.pop(0)
            try:
                response = request.response()
                if response is None:
                    continue
                if response.status in (401, 403, 429):
                    return "SOURCE_ACCESS_OR_RATE_LIMIT", []
                if response.status != 200:
                    return "SOURCE_HTTP_ERROR", []
                # Body read outside Playwright event callbacks, after requestfinished.
                records = _parse_attendance_json(response.json(), employee_no)
                if records:
                    return "OK", records
            except Exception:
                log.info("V2 attendance JSON response not verified")
        return "NO_VERIFIED_ROWS", []

    page.on("response", on_response)
    page.on("requestfinished", on_finished)
    try:
        return _query_loaded_page(page, employee_no, shift, day, read_timeout, read_network)
    finally:
        page.remove_listener("response", on_response)
        page.remove_listener("requestfinished", on_finished)


def _query_loaded_page(page, employee_no, shift, day, read_timeout, read_network):
    # Current mobile attendance UI auto-submits when Employee No is complete.
    # Trigger keydown/keyup events (fill() alone does not), then read AJAX.
    field = page.locator("input:visible").first
    field.wait_for(state="visible",timeout=7000)
    field.fill("",timeout=4000)
    field.press_sequentially(employee_no,delay=65,timeout=9000)
    auto_wait=min(4.0,max(2.0,read_timeout/4))
    reason,found=_read_matching_records(page,employee_no,timeout=auto_wait,read_network=read_network)
    if not found and reason not in ("SOURCE_ACCESS_OR_RATE_LIMIT", "SOURCE_HTTP_ERROR"):
        # Legacy forms need an explicit GO click. Do not press Enter on
        # a modern auto-submitting form: that can submit twice.
        try:
            go=page.get_by_role("button",name=re.compile(r"^\\s*GO\\s*$",re.I))
            submit=page.locator("input[type=submit]:visible")
            if go.count() and go.first.is_visible():
                go.first.click(timeout=5000,no_wait_after=True)
            elif submit.count():
                submit.first.click(timeout=5000,no_wait_after=True)
        except Exception as exc:
            log.warning("V2 legacy GO fallback failed: %s",type(exc).__name__)
        reason,found=_read_matching_records(page,employee_no,
                                             timeout=max(3.0,read_timeout-auto_wait),read_network=read_network)

    if not found:
        return ("QUERY_ERROR" if reason in ("BAD_TIMESTAMP_FORMAT", "SOURCE_ACCESS_OR_RATE_LIMIT", "SOURCE_HTTP_ERROR") else "INCOMPLETE"), reason

    if shift == "D":
        matched = [x for x in found if x.date() == day and x.time() < clock(12)]
    else:
        begin = datetime.combine(day, clock(16))
        end = datetime.combine(day + timedelta(days=1), clock(12))
        matched = [x for x in found if begin <= x <= end]

    if matched:
        return "SCAN_FOUND", "VERIFIED_SCAN"
    shift_start = datetime.combine(day, clock(8 if shift == "D" else 20), BKK)
    if datetime.now(BKK) >= shift_start:
        return "NO_SCAN_IN_WINDOW", "VERIFIED_HISTORICAL_ROWS_NO_SHIFT_SCAN"
    return "INCOMPLETE", "SHIFT_NOT_STARTED"


def scan_group(ids, shift, work_date, progress_callback=None, result_callback=None, resumed=None):
    """Yield exactly one of the four existing statuses for every employee.

    The job runner persists no-scan reports only when the entire query is
    complete and there are zero QUERY_ERROR/INCOMPLETE results.
    """
    day = datetime.strptime(work_date, "%Y-%m-%d").date()
    # Keep a result slot for every employee until all retry passes complete.
    restored = resumed or {}
    outcomes = [restored.get(emp) if restored.get(emp) in ("SCAN_FOUND","NO_SCAN_IN_WINDOW") else "INCOMPLETE" for emp in ids]
    with BROWSER_MUTEX:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage",
                      "--disable-gpu", "--no-zygote", "--disable-extensions",
                      "--disable-blink-features=AutomationControlled"])
            try:
                context = browser.new_context(
                    ignore_https_errors=True, locale="en-US",
                    timezone_id="Asia/Bangkok",
                    viewport={"width": 1280, "height": 900},
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/140.0.0.0 Safari/537.36")
                context.route("**/*", lambda route: route.abort() if route.request.resource_type in ("image","font","media") else route.continue_())
                context.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
                page = context.new_page()
                page.set_default_timeout(12000)
                # Slow sequential mode: one employee at a time, fresh navigation,
                # no immediate repeat on failure. Respect source rejection/rate limits.
                consecutive_source_failures = 0
                source_stopped = False
                attempted = 0
                pending = []
                log.info("V2 slow sequential mode: 5s between employee queries")
                def query_one(employee_no, timeout):
                    nonlocal page
                    try:
                        return _one_query(page, employee_no, shift, day,
                                          refresh_page=True, read_timeout=timeout)
                    except Exception as exc:
                        try:
                            page.close()
                        except Exception:
                            pass
                        page = context.new_page()
                        return "QUERY_ERROR", type(exc).__name__

                for i, employee_no in enumerate(ids):
                    if restored.get(employee_no) not in ("SCAN_FOUND", "NO_SCAN_IN_WINDOW"):
                        if attempted:
                            time.sleep(5)
                        attempted += 1
                        result, reason = query_one(employee_no, 20)
                        outcomes[i] = result
                        if result_callback:
                            result_callback(employee_no, result, "first_pass")
                        if result in ("QUERY_ERROR", "INCOMPLETE"):
                            pending.append(i)
                            log.warning("V2 slow scan unverified index=%d reason=%s status=%s",
                                        i + 1, reason, result)
                        if reason in ("SOURCE_HTTP_ERROR", "TimeoutError"):
                            consecutive_source_failures += 1
                        else:
                            consecutive_source_failures = 0
                        source_stopped = (reason == "SOURCE_ACCESS_OR_RATE_LIMIT"
                                          or consecutive_source_failures >= 3)
                    if progress_callback:
                        progress_callback(stage="first_pass", checked=i+1, total=len(ids),
                                          retry_pending=len(pending))
                    if source_stopped:
                        log.error("V2 source unavailable; stopping scan without querying remaining employees")
                        break

                if pending and not source_stopped:
                    log.info("V2 slow retry pending=%d", len(pending))
                    if progress_callback:
                        progress_callback(stage="retry_1", checked=len(ids),
                                          total=len(ids), retry_pending=len(pending))
                    for i in pending:
                        time.sleep(5)
                        result, reason = query_one(ids[i], 25)
                        outcomes[i] = result
                        if result_callback:
                            result_callback(ids[i], result, "retry_1")
                        if result in ("QUERY_ERROR", "INCOMPLETE"):
                            log.warning("V2 slow retry index=%d reason=%s status=%s",
                                        i+1, reason, result)
                        if reason in ("SOURCE_HTTP_ERROR", "TimeoutError"):
                            consecutive_source_failures += 1
                        else:
                            consecutive_source_failures = 0
                        if reason == "SOURCE_ACCESS_OR_RATE_LIMIT" or consecutive_source_failures >= 3:
                            log.error("V2 stopping retry: source unavailable")
                            break

                for result in outcomes:
                    yield result
                context.close()
            finally:
                browser.close()
