"""Read-only diagnostic using the same browser setup and landing URL as Production."""
SOURCE = "https://webapp.calcomp.co.th/att/"

def probe_source():
    from playwright.sync_api import sync_playwright
    from fast_collector import BROWSER_MUTEX
    if not BROWSER_MUTEX.acquire(blocking=False):
        return {"source":"busy","safe_to_mark_missing":False,
                "note":"An attendance scan is already using Chromium."}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True,args=[
                "--no-sandbox","--disable-dev-shm-usage","--disable-blink-features=AutomationControlled"
            ])
            try:
                ctx = browser.new_context(
                    ignore_https_errors=True,viewport={"width":1280,"height":900},
                    locale="en-US",timezone_id="Asia/Bangkok",
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
                )
                ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
                ctx.route("**/*",lambda route:route.abort() if route.request.resource_type in ("image","font","media") else route.continue_())
                page=ctx.new_page()
                response=page.goto(SOURCE,wait_until="domcontentloaded",timeout=30000)
                status=response.status if response else None
                title=page.title()[:120]
                # Only allowlisted, non-credential response headers and generic
                # error labels; never store raw page contents or cookies.
                response_headers=response.headers if response else {}
                safe_headers={k:response_headers[k][:160] for k in
                              ("server","retry-after","content-type","date")
                              if k in response_headers}
                error_label=None
                if status in (401,403,429,503):
                    try:
                        body=page.locator("body").inner_text(timeout=2000).lower()[:4096]
                        for label in ("access denied","forbidden","too many requests",
                                      "rate limit","service unavailable","request blocked"):
                            if label in body:
                                error_label=label
                                break
                    except Exception:
                        pass
                    error_label=error_label or "unspecified_source_error"
                has_input=page.locator("input").count()>0
                has_go=page.get_by_role("button",name="GO").count()>0
                # New UI auto-searches after typing complete Employee No.; GO optional.
                ready=status==200 and has_input
                return {"source":"form_ready" if ready else "unavailable",
                        "http_status":status,"page_title":title,
                        "response_headers":safe_headers,"error_label":error_label,
                        "has_input":has_input,"has_go_button":has_go,
                        "safe_to_mark_missing":False,
                        "note":"Read-only form test. No employee queried and no attendance records written."}
            finally:
                browser.close()
    finally:
        BROWSER_MUTEX.release()

def query_employee(employee_no, shift="D", work_date=None):
    """One-employee read-only diagnostic using the SAME current V2 collector path.

    No attendance DB writes or LINE pushes. If the redesigned page has no
    verified matching row, the result is INCOMPLETE (not 'No Scan').
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from playwright.sync_api import sync_playwright
    from fast_collector import _one_query, BROWSER_MUTEX
    now=datetime.now(ZoneInfo("Asia/Bangkok"))
    wd=datetime.strptime(work_date,"%Y-%m-%d").date() if work_date else now.date()
    if not BROWSER_MUTEX.acquire(blocking=False):
        return {"status":"INCOMPLETE","reason":"BROWSER_BUSY",
                "safe_to_mark_missing":False,
                "note":"Another scan is already using the browser; no LINE sent."}
    try:
        with sync_playwright() as p:
            browser=p.chromium.launch(headless=True,args=[
                "--no-sandbox","--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled"])
            try:
                ctx=browser.new_context(ignore_https_errors=True,viewport={
                    "width":1280,"height":900},locale="en-US",timezone_id="Asia/Bangkok",
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/140.0.0.0 Safari/537.36")
                ctx.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")
                page=ctx.new_page()
                # Structural telemetry only. Never return response bodies, employee
                # scan details, names, or the entered Employee No in diagnostics.
                responses=[]
                page_errors=[]
                response_shape=[]
                posted_queries=[]
                def on_response(resp):
                    try:
                        if resp.request.resource_type in ("xhr","fetch","document"):
                            responses.append({
                                "type":resp.request.resource_type,
                                "status":resp.status,
                                "method":resp.request.method,
                                "content_type":(resp.headers.get("content-type") or "").split(";")[0][:50]
                            })
                            # Never call resp.json() from Playwright's synchronous
                            # response callback: the nested protocol call can block
                            # the event pump and starve the live DOM query.
                            if resp.request.resource_type in ("xhr","fetch") and "json" in (resp.headers.get("content-type") or "").lower():
                                response_shape.append(resp)
                    except Exception:
                        pass
                def on_request(req):
                    try:
                        if req.resource_type not in ("xhr","fetch") or req.method!="POST":
                            return
                        raw=(req.post_data or "")
                        # Never retain/return the request body or any ID value.
                        matching=employee_no.upper() in raw.upper()
                        has_partial=any(employee_no[:n].upper() in raw.upper()
                                        for n in range(3,len(employee_no)))
                        posted_queries.append({
                            "body_bytes":len(raw.encode("utf-8")),
                            "contains_full_employee_no":matching,
                            "contains_partial_employee_no":has_partial,
                            "body_format":("json" if raw.lstrip().startswith(("{","["))
                                           else "form" if "=" in raw else "other"),
                            "content_type":req.headers.get("content-type","").split(";")[0][:50]
                        })
                    except Exception:
                        pass
                page.on("request",on_request)
                page.on("response",on_response)
                page.on("pageerror",lambda err:page_errors.append(type(err).__name__))
                try:
                    status,reason=_one_query(page,employee_no,shift,wd,
                                             refresh_page=True,read_timeout=20)
                except Exception as exc:
                    status,reason="QUERY_ERROR",type(exc).__name__
                try:
                    diagnostic=page.evaluate(r"""emp => {
                        const txt=document.body?.innerText||'';
                        const visible=el=>!!(el.getClientRects().length);
                        const ids=Array.from(document.querySelectorAll('input')).filter(visible);
                        const date=txt.match(new RegExp('[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}[^0-9]{0,5}[0-9]{1,2}:[0-9]{2}','g'))||[];
                        return {
                            page_title_present:!!document.title,
                            page_text_length:txt.length,
                            page_contains_employee_id:txt.toUpperCase().includes(emp.toUpperCase()),
                            visible_inputs:ids.map(x=>({
                                type:x.type,placeholder_present:!!x.placeholder,
                                max_length:x.maxLength,
                                matches_entered_employee:x.value.toUpperCase()===emp.toUpperCase(),
                                has_inline_input_handler:!!(x.oninput||x.getAttribute('oninput'))
                            })).slice(0,6),
                            table_rows:document.querySelectorAll('table tbody tr').length,
                            cards:document.querySelectorAll('article,section,[class*=card],[class*=result]').length,
                            iframes:document.querySelectorAll('iframe').length,
                            date_time_occurrences:date.length,
                            loading_indicators:document.querySelectorAll(
                                '[aria-busy=true],[role=progressbar],.spinner,.loading').length,
                            visible_buttons:Array.from(document.querySelectorAll('button,input[type=submit]'))
                                .filter(visible).length
                        };
                    }""",employee_no)
                except Exception as exc:
                    diagnostic={"telemetry_error":type(exc).__name__,
                                "telemetry_error_message":str(exc).splitlines()[0][:180]}
                shapes=[]
                for response in response_shape[-2:]:
                    try:
                        payload=response.json()
                        shape={"root_type":type(payload).__name__}
                        if isinstance(payload,dict):
                            # Keys can themselves be sensitive if dynamic: only
                            # expose structural types/lengths, not key strings.
                            shape["property_count"]=len(payload)
                            shape["property_types"]=[type(v).__name__ for v in list(payload.values())[:18]]
                            shape["array_lengths"]=[len(v) for v in list(payload.values())[:18] if isinstance(v,list)]
                        elif isinstance(payload,list):
                            shape["root_length"]=len(payload)
                            if payload:
                                shape["first_item_type"]=type(payload[0]).__name__
                                if isinstance(payload[0],dict):
                                    shape["first_item_property_count"]=len(payload[0])
                        shapes.append(shape)
                    except Exception as exc:
                        shapes.append({"shape_error":type(exc).__name__})
                diagnostic["network"]=responses[-12:]
                diagnostic["outgoing_queries"]=posted_queries[-8:]
                diagnostic["json_shape"]=shapes
                diagnostic["browser_errors"]=page_errors[-5:]
                return {"status":status,"reason":reason,
                        "diagnostic":diagnostic,
                        "safe_to_mark_missing":False,
                        "note":"Read-only structural diagnostic; no personal scan data or LINE sent."}
            finally:
                browser.close()

    finally:
        BROWSER_MUTEX.release()
