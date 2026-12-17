# V12.2.1 — LINE reports from V12 only

The attendance collector, employee master, and scan history are unchanged. The report uses only the current active V12 employee roster and dated saved results in the same database. No V2 database, new collector, or additional hosting is required. Maintain the V12 employee master through the existing UI.

## Preview
Open /line-report. Use the existing Auto Query token for preview, or configure LINE_REPORT_TOKEN (minimum 24 characters) privately in Render. Confirm authorized use of saved attendance data, select D/N, and press Run Once (Preview). Review Total HC, Present, No Scan, Query Error and unknown counts. The report does not issue a source request. No Scan denotes no recorded check-in as of the saved query, not proof of absence.

## Make (existing scenario)
Do not activate until the company approves reporting saved attendance data to the designated LINE OA recipient. Disable the old V2 sending schedule before enabling this path. Configure LINE_REPORT_TOKEN (minimum 24 characters) and LINE_REPORT_AUTOMATION_ENABLED=1 privately in the original Render service. Never include a token in source code or chat. Existing Make LINE credentials and destination remain unchanged.

Use the existing Make schedule, Bangkok time 08:30 D and 20:30 N. The existing authorized scan process must have completed and saved results before claiming; this reporting module does not initiate scans.

1. POST https://cc-attendance-iphone-pwa.onrender.com/api/line-report/claim?shift=D (or N).
2. Headers: X-Line-Report-Token: <configured secret>; X-Report-Approved: yes.
3. Filter: claimed=true AND ready=true.
4. Existing LINE OA module: map line_message from step 1 into the message text. Keep the existing approved destination.
5. After successful LINE API response, POST https://cc-attendance-iphone-pwa.onrender.com/api/line-report/ack with X-Line-Report-Token header, application/json body {"claim_id":"<claim_id from step 1>","line_success":true}.

A claim is unique by date and shift. No automatic reopening on uncertain delivery. An incomplete roster or pre-cutoff saved report is not eligible for automatic sending. Preview remains available for review. If the scheduled run finds data incomplete, review and use a manual Make Run once after the authorized saved results are complete; do not trigger a new source query through this report.

## Rollback
The prior V12.1.3 production commit is 52d44fd5e15b70bcee2bbabf73c8a52fda8d24e3. V12.2.1 does not delete employee data or scan history.
