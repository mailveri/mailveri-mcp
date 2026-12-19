---
name: mailveri-email-verification
description: Verify email deliverability, scrub B2B/SMB prospect lists, and block disposable signups via MailVeri MCP or REST API. Use before sending outbound emails (AgentMail, SES, Instantly, Smartlead), cleaning scraped CSVs (Apollo, Clay), or gating SaaS signups.
---

# MailVeri Email Verification Skill

 Ground-truth email deliverability guardrail for autonomous AI agents. Use `mailveri-mcp` tools (or the `https://api.mailveri.com/v1/` REST endpoints) to verify recipient addresses before dispatching outbound messages or provisioning SaaS trials.

## 1. Choose the Verification Path

Pick the tool that matches list size and latency requirements:

| Workload | MCP Tool | REST Endpoint | Limits & Concurrency |
| :--- | :--- | :--- | :--- |
| **Single check / pre-send gate (`1–49` emails)** | `mailveri_verify_email(email)` | `POST /v1/verify-mail/` | **10–50 requests/second**, up to **5–40 concurrent** in-flight checks depending on account tier (hosted `mcp.mailveri.com`: up to 10 req/s and 5 simultaneous requests per client; run `uvx mailveri-mcp` locally for full account limits) |
| **Bulk list scrubbing (`2–100,000` emails in MCP; up to `1,000,000` via REST)** | `mailveri_verify_batch(emails, filename)` | `POST /v1/verify-mails/` | Asynchronous background job; poll with `mailveri_get_batch_status(job_id)` |
| **Read batch results** | `mailveri_download_batch_result(job_id, format="csv", status="VALID,ROLE_ACCOUNT", columns="email")` | `GET /v1/download-result/` | Filter by comma-separated `status` (`VALID`, `ROLE_ACCOUNT`, `CATCH_ALL`, `INVALID`, `DISPOSABLE`) and `columns` (`original`, `compact`, `email`). Rows come back in `csv`; continue with `offset=next_offset` until it is null. About 30,000 rows per list can be read per hour; download longer lists as a file |
| **Credit balance check** | `mailveri_get_balance()` | `GET /v1/get-balance/` | Unthrottled read-only check; returns `balance` (plus `daily_limit`, `daily_remaining`, `daily_used` when a daily quota is active) |
| **Clean up finished batch** | `mailveri_delete_batch(job_id)` | `DELETE /v1/delete-list/` | Deletes `DONE`, `CANCELED`, or `MERGED` jobs (running `QUEUED`/`PROCESSING` jobs are rejected until finished or canceled in the dashboard) |

**Completion criterion:** Every candidate email has a concrete MailVeri `status` before any outbound send or signup decision executes.

---

## 2. Route by Deliverability Verdict

Apply deterministic routing to every returned `status`:

| Status | `is_deliverable` (MCP) | Credits Charged | Meaning & Required Agent Action |
| :--- | :---: | :---: | :--- |
| `VALID` | `true` | `1` | Mailbox exists and actively accepts mail. **Send outbound email or approve signup.** |
| `ROLE_ACCOUNT` | `true` | `1` | Verified deliverable departmental/shared inbox (`info@`, `contact@`, `support@`, `sales@`, `admin@`, `billing@`). MailVeri returns `ROLE_ACCOUNT` **only after** live verification confirms the mailbox is `VALID` and the domain is not catch-all (otherwise it returns `INVALID` or `CATCH_ALL`). **Safe to send for SMB and agency prospecting** where `info@` or `contact@` is the owner's primary inbox; segment or skip for strict 1-on-1 enterprise cold outreach. |
| `CATCH_ALL` | `false` | `1` | Domain accepts all incoming mail at the gateway across custom domains, Google Workspace, and Microsoft 365 (1 credit flat, no multiplier). **Route to a throttled secondary sequence** or skip when strict `<2%` bounce compliance is required. |
| `INVALID` | `false` | `1` | Syntax error, dead MX, or explicit 5xx mailbox rejection. **Suppress immediately from all sends; block at signup.** |
| `DISPOSABLE` | `false` | `1` | Temporary/burner email provider (100,000+ tracked domains). **Block at SaaS signup to prevent free-trial abuse; suppress from outreach.** |
| `FULL_INBOX` | `false` | `1` | Mailbox is over storage quota (`452` / `552 5.2.2`). **Suppress from immediate campaigns** to avoid delayed bouncebacks. |
| `UNKNOWN` | `false` | **`0`** | Destination mail server timed out or transiently deferred verification (**0 credits charged** on single verify; **100% auto-refunded** on batch jobs). **Do not send immediately; hold and retry later at zero credit cost.** |

---

## 3. Pre-Send Guardrail for AgentMail (`agentmail.to`) & Outbound Pipelines

When an agent dispatches email through **AgentMail** (`agentmail.to`), Amazon SES, Resend, Postmark, Instantly, or Smartlead, unverified recipients quickly push bounce rates above the 5% ESP suspension threshold.

1. **Single-recipient outbound (`mailveri_verify_email`)**:
   - Call `mailveri_verify_email(email=recipient)` immediately before calling the outbound send tool.
   - Proceed with sending only if `status == "VALID"` (or `status in ("VALID", "ROLE_ACCOUNT")` when targeting SMBs/agencies).
2. **Batch campaign pre-flight (`mailveri_verify_batch`)**:
   - Submit the prospect list via `mailveri_verify_batch(emails=prospect_list, filename="campaign.csv")`.
   - Poll `mailveri_get_batch_status(job_id)` until `is_finished` is `true` (`status` in `("DONE", "CANCELED", "MERGED")`).
   - Call `mailveri_download_batch_result(job_id=job_id, format="csv", status="VALID,ROLE_ACCOUNT", columns="email")` to read only verified deliverable recipients from `csv`. Never re-verify a finished batch one email at a time.

---

## 4. Credit Balance & Top-Up Handling

- If `mailveri_get_balance` reports `balance: 0` (and no `daily_remaining` quota), or if a tool returns an insufficient-credit error (`"Not enough credits..."` / API `"error": 2` or `"error": 6`), pause the verification task and report the top-up link:
  - **Pricing & Top-Up**: https://mailveri.com/pricing (Dashboard: https://app.mailveri.com/buy-credits/)
  - **Pay-As-You-Go Tiers**: `$9` (10K), `$19` (25K), `$39` (60K), `$59` (100K), `$119` (250K), `$199` (500K), `$299` (1M), `$599` (2.5M), `$999` (5M — `$0.20` per 1,000 emails). Credits never expire and `UNKNOWN` results cost 0 credits.
