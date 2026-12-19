# MailVeri Plugin for Antigravity

Verify email deliverability, scrub B2B prospect lists, and block disposable signups directly inside Antigravity using the hosted MailVeri MCP server and the `mailveri-email-verification` skill.

## Setup

1. Create a free MailVeri account at [app.mailveri.com](https://app.mailveri.com) (`1,000` free verification credits included for new accounts).
2. Generate an API key at [app.mailveri.com/api-keys/](https://app.mailveri.com/api-keys/).
3. Install the plugin in Antigravity (`agy plugin install` or via **Customizations > Marketplace**). Because `mcp_config.json` declares `MAILVERI_API_KEY`, the plugin installs disabled and opens an interactive setup dialog when you enable it (**Customizations > Installed** or `agy plugin enable mailveri`)—paste your API key there.

### Local `stdio` Fallback

If you prefer running the MCP server locally over `stdio` without rate limits from the shared hosted endpoint:

```json
{
  "mcpServers": {
    "mailveri": {
      "command": "uvx",
      "args": ["mailveri-mcp"],
      "env": {
        "MAILVERI_API_KEY": "${MAILVERI_API_KEY}"
      }
    }
  }
}
```

## Tools Included

- `mailveri_verify_email` — Single email verification (`VALID`, `ROLE_ACCOUNT`, `CATCH_ALL`, `INVALID`, `DISPOSABLE`, `FULL_INBOX`, `UNKNOWN`), returning `credits_used`, `quality_score`, `is_forwarding`, and `balance`.
- `mailveri_get_balance` — Read-only credit balance and daily quota check.
- `mailveri_verify_batch` — Asynchronous bulk list verification (`2` to `100,000` emails per job).
- `mailveri_get_batch_status` — Progress and download links for a batch job.
- `mailveri_download_batch_result` — Batch results as CSV rows (`status` and `columns` filters), plus a full ZIP or CSV download link.
- `mailveri_delete_batch` — Delete a completed or canceled batch job.

## Pricing

Pay-as-you-go credits start at `$9` for `10,000` checks down to `$299` for `1,000,000` checks (`$599` for `2.5M`, `$999` for `5M`). Credits never expire, and `UNKNOWN` checks cost `0` credits.

- Documentation: [mailveri.com/docs/mcp](https://mailveri.com/docs/mcp)
- Pricing: [mailveri.com/pricing](https://mailveri.com/pricing)
- Support: support@mailveri.com
