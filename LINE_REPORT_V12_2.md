# V12.2.2 LINE report

The regular V12.1.3 attendance query, master database and auto-query workflow remain unchanged. The website preview uses the same existing V12 dashboard read API. No token is requested or exposed in the browser.

## Preview
Open /line-report, select a current/historical shift, confirm authorized internal use, click Preview Report, then Copy LINE Report. Query Error and unverified employees are not marked No Scan. Preview does not trigger scraping or a LINE send.

## Direct LINE delivery (disabled by default)
The new separate Attendance V12 LINE Report workflow uses the existing GitHub secret ATTENDANCE_AUTO_TOKEN to authenticate to the V12 server. The public PWA has no login, so manual delivery uses the repository-authorized GitHub Run workflow page rather than an unauthenticated public send button.

In the existing V12 Render service, configure securely in Environment:
- LINE_CHANNEL_ACCESS_TOKEN: the existing approved OA channel access token.
- LINE_TARGET_ID: the approved recipient user/group/room ID.
- LINE_REPORT_AUTOMATION_ENABLED: 1, only after confirming the destination and disabling any duplicate Make sender.

No secrets are committed. The LINE workflow does not start a query. It checks four Bangkok-time report windows beginning 06:00, 08:15, 18:00 and 20:15; checks approximately every 15 minutes, and sends only once per slot if all employees have valid stored results from that slot. Exact delivery time is not guaranteed; query completion, GitHub scheduling, Render uptime and LINE quota may delay or prevent delivery. Night final uses the previous night work date. If incomplete, the workflow may try in the next tick within 3 hours. Unknown/error is never no-scan. Only one message is sent; oversized reports are blocked.

For manual delivery, open GitHub Actions -> Attendance V12 LINE Report -> Run workflow -> select a slot within its three-hour window. Delivery requires the server credentials and enable switch. A durable slot claim prevents duplicate sends. A rejected or uncertain send is not automatically reopened. Review that state and LINE receipt before any recovery.

Legacy authenticated /api/line-report/preview, /claim and /ack remain available for existing Make integration; do not enable both sending paths. For rollback, prior stable V12.1.3 commit: 52d44fd5e15b70bcee2bbabf73c8a52fda8d24e3.
