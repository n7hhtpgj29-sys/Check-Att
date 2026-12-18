# Attendance V12.2.3 — Make LINE report

Use V12's saved results, its maintainable employee master and original V12 query workflow unchanged. Browser preview requires no token. The separate GitHub LINE schedule is removed; Make is the LINE scheduler and sender. No LINE channel credentials are needed on V12.

## Secure setup (one time)
In the existing V12 Render service, set LINE_REPORT_TOKEN to a unique private value of at least 24 characters and LINE_REPORT_MAKE_ENABLED=1 only when the Make scenario and approved existing LINE OA destination are ready. Keep LINE_REPORT_AUTOMATION_ENABLED disabled to avoid duplicate delivery from legacy/direct paths. Keep original AUTO_QUERY_TOKEN unchanged.

## Clone and configure one Make scenario
Clone the existing V2 scenario, keep its approved LINE OA connection and target, then replace V2 scanning and report modules with the sequence below. Use only the V12 report API; do not start or repeat scraping. Set HTTP credentials privately and reuse the same token in both API calls. Never put credentials in a blueprint or source code.

1. HTTP POST https://cc-attendance-iphone-pwa.onrender.com/api/line-report/make/claim
   Headers: X-Line-Report-Token: <private report token>, Content-Type: application/json
   Body: {"slot":"auto"}
   Parse response as JSON.
2. Filter: ok=true AND claimed=true AND ready=true. If false, end this run without sending.
3. Existing LINE OA Send/Push module: map the HTTP response line_message into the single text message. Retain the existing approved destination.
4. HTTP POST https://cc-attendance-iphone-pwa.onrender.com/api/line-report/make/ack
   Headers: X-Line-Report-Token: <same token>, Content-Type: application/json
   Body: {"claim_id":"<claim_id from module 1>","line_success":true}
   Run only after successful LINE response; do not acknowledge failed/uncertain delivery.

## Daily schedule (Bangkok timezone)
The report slots begin 06:00 (previous work date Night Final), 08:15 (Day), 18:00 (Day Final), 20:15 (Night). A Make run checks complete stored results at or after each slot and stops without sending if incomplete. Add spare schedule times +15/+30/+60/+120 minutes to allow V12 queries to finish. The slot claim permits at most one message per slot; if time windows overlap, Make claims the oldest complete, unsent report first. Each slot expires after 3 hours. Run once uses the same logic, never bypasses freshness, completeness or deduplication. Exact send time depends on database readiness and Make/LINE availability.

## Operational checks
Check the Make HTTP response and LINE successful response; if claimed but LINE fails, the claim is held and needs review rather than automatically resending. Disable any previous V2 LINE schedule before activating V12 Make, after confirming workflow and destination. Preview remains available on /line-report. Do not change the V12 employee master or query logic in this rollout.
