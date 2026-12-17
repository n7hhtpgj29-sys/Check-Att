# V12.2 — saved attendance LINE report

This module does not change the V12.1.3 collector, employee master, query schedules, or scan history. It reads the current active V2 roster for every report; an employee missing from the original roster or with a changed department/shift remains unverified. A roster discrepancy is reported as counts, not silently corrected.

## Deployment prerequisites

- Preserve the deployed V12.1.3 commit 52d44fd5e15b70bcee2bbabf73c8a52fda8d24e3 as rollback target.
- Configure a private LINE_REPORT_TOKEN (minimum 24 characters) in Render. Do not commit or share tokens.
- The old DATABASE_URL must have read access to attendance_v2.employees and attendance_v2.departments. If not, provision an authorized read-only connection using V2_ROSTER_DATABASE_URL. Do not copy database credentials into source code.
- Confirm that the company authorizes reporting previously recorded employee data via the chosen LINE OA. This module must not be used to start a new query to the attendance site.
- Leave LINE_REPORT_AUTOMATION_ENABLED unset/0 during validation.
- Open /line-report with the report token, select D/N, and verify roster_total, roster_matches_original and assignment discrepancy counts via GET /api/line-report/preview?shift=D or N. Send X-Line-Report-Token and X-Report-Approved: yes. A discrepancy means the reporting roster is current V2, but the original master has not been changed.
- Test saved scan classification, date and shift boundaries, and a partial roster before enabling any scheduled delivery.

## Make (existing scenario, not an extra scenario)

Disable the existing V2 sending schedule before enabling this integration, to avoid duplicate reports across versions. After the above validation and approval, set LINE_REPORT_AUTOMATION_ENABLED=1.

- Schedule: Bangkok 08:30 D / 20:30 N only.
- POST /api/line-report/claim?shift=D (or N) with the two headers above.
- Proceed only when claimed=true and ready=true. Send line_message using the existing LINE OA module.
- After LINE returns success, POST /api/line-report/ack with JSON {"claim_id":"<claim id>","line_success":true} and X-Line-Report-Token.
- A claim is never automatically reopened after a network error or uncertain send result. Verify delivery manually before any further action.
- No source scan is triggered. If saved results are incomplete or before cutoff, the claim returns ready=false and does not send a report. The preview remains available for authorized manual review.

No new hosting or database is needed if the original service can access the existing V2 database. Actual connectivity and roster counts have not been verified.
