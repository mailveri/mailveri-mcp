import io
import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlencode
import httpx

try:
    from mailveri_mcp import __version__
except ImportError:
    __version__ = "1.0.0"


DEFAULT_BASE_URL = "https://api.mailveri.com"
TOPUP_HINT = (
    "Top up non-expiring pay-as-you-go credits at "
    "https://mailveri.com/pricing ($9/10K, $39/60K, $59/100K, $299/1M)."
)


ALL_STATUSES = "VALID,ROLE_ACCOUNT,CATCH_ALL,FULL_INBOX,INVALID,DISPOSABLE,UNKNOWN"
RESULT_ROWS_MAX = 1000  # also the default: every page uses one of the API's 30 downloads per list per hour
RESULT_MAX_BYTES = 5 * 1024 * 1024  # about 150,000 "email,status" rows
MAIL_LISTS_URL = "https://app.mailveri.com/mail-lists/"


logger = logging.getLogger("mailveri_mcp.client")


def _upstream_error(resp) -> str:
    """Customer-safe message for a non-JSON upstream reply; the raw body (proxy/HTML error pages,
    internal hosts) is logged server-side only."""
    logger.warning("MailVeri API returned non-JSON (HTTP %s): %s", resp.status_code, resp.text[:500])
    return f"MailVeri API is temporarily unavailable (HTTP {resp.status_code}). Please try again shortly."


class MailVeriError(Exception):
    """Base exception for MailVeri API errors."""
    pass


class AuthenticationError(MailVeriError):
    """Raised when API Key is invalid or missing."""
    pass


class InsufficientCreditsError(MailVeriError):
    """Raised when the account runs out of credits."""
    pass


class RateLimitError(MailVeriError):
    """Raised when the API refuses a result download because of its rate limits."""
    pass


class MailVeriClient:
    """Asynchronous client for the MailVeri REST API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 30.0,
        env_fallback: bool = True,
    ):
        self.api_key = (api_key or (os.environ.get("MAILVERI_API_KEY", "") if env_fallback else "")).strip()
        self.base_url = (base_url or os.environ.get("MAILVERI_BASE_URL", DEFAULT_BASE_URL)).rstrip("/")
        self.timeout = timeout
        # Optional hook fired once the API accepts this key (any response other than 401/403)
        self.on_authenticated: Optional[Callable[["MailVeriClient"], None]] = None

    def _headers(self) -> Dict[str, str]:
        if not self.api_key:
            raise AuthenticationError(
                "Missing MailVeri API Key. Please provide it via argument or set MAILVERI_API_KEY environment variable. "
                "Get your key at: https://app.mailveri.com/api-keys/"
            )
        return {
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": f"mailveri-mcp/{__version__}",
        }

    async def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        """Send an HTTP request using a per-call client (no connection leak)."""
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            try:
                resp = await http.request(method, url, headers=self._headers(), **kwargs)
            except (httpx.RequestError, httpx.TimeoutException) as e:
                logger.warning("MailVeri API network error for %s: %s", url, e)
                raise MailVeriError("Could not reach the MailVeri API. Please try again shortly.")
        self._mark_authenticated(resp)
        return resp

    def _mark_authenticated(self, resp: httpx.Response) -> None:
        if self.on_authenticated is not None and resp.status_code not in (401, 403):
            hook, self.on_authenticated = self.on_authenticated, None
            hook(self)

    async def _fetch_result_csv(self, params: Dict[str, str]) -> Optional[str]:
        """Read a result CSV, or return None when it is larger than RESULT_MAX_BYTES."""
        url = f"{self.base_url}/v1/download-result/"
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            try:
                async with http.stream("GET", url, headers=self._headers(), params=params) as resp:
                    self._mark_authenticated(resp)
                    is_csv = resp.status_code == 200 and "json" not in resp.headers.get("content-type", "")
                    if is_csv:
                        body = bytearray()
                        async for chunk in resp.aiter_bytes():
                            body += chunk
                            if len(body) > RESULT_MAX_BYTES:
                                return None
                        return body.decode("utf-8-sig", errors="replace")
                    await resp.aread()
            except (httpx.RequestError, httpx.TimeoutException) as e:
                logger.warning("MailVeri API network error for %s: %s", url, e)
                raise MailVeriError("Could not reach the MailVeri API. Please try again shortly.")

        if resp.status_code in (401, 403):
            raise AuthenticationError("Invalid or unauthorized API key. Check your MAILVERI_API_KEY.")
        try:
            message = resp.json().get("message")
        except Exception:
            message = None if resp.status_code == 429 else _upstream_error(resp)
        if resp.status_code == 429:
            raise RateLimitError(message or "Too many download requests. Please retry shortly.")
        raise MailVeriError(message or "Failed to read batch results")

    async def get_balance(self) -> Dict[str, Any]:
        """Check credit balance for the authenticated account."""
        url = f"{self.base_url}/v1/get-balance/"
        resp = await self._request("GET", url)

        if resp.status_code in (401, 403):
            raise AuthenticationError("Invalid or unauthorized API key. Check your MAILVERI_API_KEY.")
        if resp.status_code == 429:
            raise MailVeriError("Rate limit exceeded. Please wait a moment before trying again.")

        try:
            data = resp.json()
        except Exception:
            raise MailVeriError(_upstream_error(resp))

        if data.get("error") != 0:
            raise MailVeriError(data.get("message", "Failed to retrieve balance"))

        result = {
            "balance": data.get("balance", 0),
            "message": data.get("message", ""),
        }
        # Daily-quota accounts (e.g. lifetime deals) can verify via their daily allowance even at 0 credits.
        if data.get("daily_limit"):
            for key in ("daily_limit", "daily_remaining", "daily_used"):
                result[key] = data.get(key, 0)
            result["message"] = (
                f"{result['message']}. Daily quota: {result['daily_remaining']} of "
                f"{result['daily_limit']} verifications remaining today"
            ).lstrip(". ")
        elif (result["balance"] or 0) <= 0 and "pricing" not in str(result["message"]).lower():
            result["message"] = f"{result['message']}. {TOPUP_HINT}".lstrip(". ")
        return result

    async def verify_email(self, email: str) -> Dict[str, Any]:
        """Verify a single email address."""
        email = (email or "").strip().lower()
        if not email or "@" not in email:
            raise ValueError(f"Invalid email format: '{email}'")

        url = f"{self.base_url}/v1/verify-mail/"
        resp = await self._request("POST", url, data={"mail": email})

        if resp.status_code in (401, 403):
            raise AuthenticationError("Invalid or unauthorized API key. Check your MAILVERI_API_KEY.")
        if resp.status_code == 429:
            if "too many checks running at once" in (resp.text or "").lower():
                raise MailVeriError(
                    "Rate or concurrency limit exceeded: too many checks running at once for single email verification "
                    "(up to 5–40 concurrent checks depending on account tier). Please retry shortly."
                )
            raise MailVeriError(
                "Rate or concurrency limit exceeded for single email verification "
                "(10–50 requests/second and up to 5–40 concurrent checks depending on account tier). Please retry shortly."
            )

        try:
            data = resp.json()
        except Exception:
            raise MailVeriError(_upstream_error(resp))

        error_code = data.get("error", 0)
        if error_code == 2:
            raw_msg = data.get("message", "Not enough credits to verify email")
            if "pricing" not in str(raw_msg).lower():
                raw_msg = f"{raw_msg}. {TOPUP_HINT}"
            raise InsufficientCreditsError(raw_msg)
        elif error_code != 0:
            raise MailVeriError(data.get("message", "Failed to verify email"))

        status = data.get("status", "UNKNOWN")
        is_deliverable = status in ["VALID", "ROLE_ACCOUNT"]
        credits_used = data.get("credits_used")
        if credits_used is None:
            credits_used = 0 if status == "UNKNOWN" else 1

        result = {
            "mail": data.get("mail", email),
            "email": email,
            "status": status,
            "is_deliverable": is_deliverable,
            "balance": data.get("balance"),
            "credits_used": credits_used,
            "quality_score": data.get("quality_score"),
            "is_forwarding": data.get("is_forwarding"),
            "message": data.get("message", ""),
        }
        if data.get("daily_limit"):
            result["daily_limit"] = data.get("daily_limit", 0)
            result["daily_remaining"] = data.get("daily_remaining", 0)
        return result

    async def verify_batch(self, emails: List[str], filename: str = "batch.csv") -> Dict[str, Any]:
        """Submit a batch list of emails for verification (minimum 2 emails)."""
        if isinstance(emails, str):
            raw_candidates = re.split(r"[\r\n,]+", emails)
        else:
            raw_candidates = []
            for entry in emails:
                if isinstance(entry, str):
                    raw_candidates.extend(re.split(r"[\r\n]+", entry))

        # Preserve valid '+'/'-'-prefixed emails; spreadsheet formula neutralization happens on server CSV export.
        clean_emails: List[str] = []
        for raw in raw_candidates:
            if not raw:
                continue
            candidate = raw.strip().lower()
            if not candidate:
                continue
            local, sep, domain = candidate.partition("@")
            if not (local and sep and domain) or any(ch.isspace() for ch in candidate):
                continue
            clean_emails.append(candidate)

        unique_emails = list(dict.fromkeys(clean_emails))

        if len(unique_emails) < 2:
            raise ValueError("Batch verification requires at least 2 valid unique email addresses; use mailveri_verify_email for a single address.")

        if len(unique_emails) > 100_000:
            raise ValueError("Batch size exceeds maximum of 100,000 emails.")

        raw_name = (filename or "").replace("\\", "/").replace("\r", "").replace("\n", "").replace("\x00", "").strip()
        safe_filename = os.path.basename(raw_name).strip()
        if safe_filename in ("", ".", ".."):
            safe_filename = "batch.csv"

        csv_content = "\n".join(unique_emails) + "\n"
        file_obj = io.BytesIO(csv_content.encode("utf-8"))

        url = f"{self.base_url}/v1/verify-mails/"
        files = {"file": (safe_filename, file_obj, "text/csv")}
        resp = await self._request("POST", url, files=files)

        if resp.status_code in (401, 403):
            raise AuthenticationError("Invalid or unauthorized API key. Check your MAILVERI_API_KEY.")

        try:
            data = resp.json()
        except Exception:
            raise MailVeriError(_upstream_error(resp))

        if data.get("error") != 0:
            raw_msg = data.get("message", "Failed to submit batch")
            if data.get("error") == 4 and data.get("email"):
                raw_msg = f"{raw_msg} (1 valid email remained: {data['email']}; use mailveri_verify_email instead)."
            elif "credit" in str(raw_msg).lower() and "pricing" not in str(raw_msg).lower():
                raw_msg = f"{raw_msg}. {TOPUP_HINT}"
            raise MailVeriError(raw_msg)

        return {
            "id": data.get("id"),
            "job_id": data.get("id"),
            "count": data.get("count", len(unique_emails)),
            "message": data.get("message", "Batch submitted successfully"),
            "status": "QUEUED",
        }

    async def get_batch_status(self, job_id: str) -> Dict[str, Any]:
        """Check progress and status of a batch verification job."""
        job_id = job_id.strip()
        if not job_id:
            raise ValueError("Missing job_id")

        url = f"{self.base_url}/v1/get-status/"
        resp = await self._request("GET", url, params={"id": job_id})

        if resp.status_code in (401, 403):
            raise AuthenticationError("Invalid or unauthorized API key. Check your MAILVERI_API_KEY.")

        try:
            data = resp.json()
        except Exception:
            raise MailVeriError(_upstream_error(resp))

        if data.get("error") != 0:
            raise MailVeriError(data.get("message", f"Job {job_id} not found or inaccessible"))

        return {
            "id": job_id,
            "job_id": job_id,
            "status": data.get("status", ""),
            "percent": data.get("percent", 0),
            "download_link": data.get("download_link", ""),
            "is_finished": data.get("status") in ["DONE", "CANCELED", "MERGED"],
        }

    async def delete_batch(self, job_id: str) -> Dict[str, Any]:
        """Delete a finished or canceled batch verification list (running lists are rejected)."""
        job_id = job_id.strip()
        if not job_id:
            raise ValueError("Missing job_id")

        url = f"{self.base_url}/v1/delete-list/"
        resp = await self._request("DELETE", url, params={"id": job_id})

        if resp.status_code in (401, 403):
            raise AuthenticationError("Invalid or unauthorized API key.")

        try:
            data = resp.json()
        except Exception:
            raise MailVeriError(_upstream_error(resp))

        if data.get("error") != 0:
            raise MailVeriError(data.get("message", f"Failed to delete job {job_id}"))

        return {
            "id": data.get("id", job_id),
            "job_id": job_id,
            "message": data.get("message", "List deleted successfully"),
        }

    async def download_batch_result(
        self,
        job_id: str,
        format: Optional[str] = None,
        status: Optional[str] = None,
        columns: Optional[str] = None,
        offset: int = 0,
        limit: int = RESULT_ROWS_MAX,
    ) -> Dict[str, Any]:
        """Read completed batch verification results, one page of CSV rows at a time.

        Args:
            job_id: The completed batch ID (required).
            format: Result file format ('zip' or 'csv'). Default: 'zip'.
            status: Optional comma-separated deliverability statuses for CSV export
                    (e.g. 'VALID,ROLE_ACCOUNT', 'VALID', 'INVALID', 'DISPOSABLE').
                    Defaults to 'VALID,ROLE_ACCOUNT' when omitted on CSV export
                    (use format='zip' or pass desired statuses explicitly to include other rows).
            columns: Optional column structure for CSV export:
                     - 'original': Original file with MailVeri status column (default)
                     - 'compact': Email and Status columns
                     - 'email': Email address only
                     Rows in 'csv' use 'compact' when omitted.
            offset: Number of result rows to skip.
            limit: Result rows to return in 'csv' (1 to 1000).
        """
        job_id = job_id.strip()
        if not job_id:
            raise ValueError("Missing job_id")
        offset = max(0, offset)
        limit = min(max(1, limit), RESULT_ROWS_MAX)
        if status:
            # The API silently replaces an unknown filter with VALID,ROLE_ACCOUNT, which would mislabel the rows
            parts = [part.strip().upper() for part in status.split(",") if part.strip()]
            unknown = [part for part in parts if part not in ALL_STATUSES.split(",")]
            if unknown or not parts:
                raise ValueError(
                    f"Unknown status filter: {', '.join(unknown) or status!r}. "
                    f"Use a comma-separated list of: {ALL_STATUSES}"
                )
            status = ",".join(parts)

        fmt = (format or "").strip().lower()
        if fmt == "csv" or status or columns:
            query_params: Dict[str, str] = {"id": job_id, "format": "csv"}
            if status:
                query_params["status"] = status
            if columns:
                query_params["columns"] = columns.strip().lower()
            download_url = f"{self.base_url}/v1/download-result/?{urlencode(query_params)}"
            desc = f"CSV ({query_params.get('status', 'VALID,ROLE_ACCOUNT')})"
            file_format = "csv"
            statuses = query_params.get("status") or "VALID,ROLE_ACCOUNT"
        else:
            download_url = f"{self.base_url}/v1/download-zip/?{urlencode({'id': job_id})}"
            desc = "ZIP archive"
            file_format = "zip"
            statuses = ALL_STATUSES

        result = {
            "id": job_id,
            "job_id": job_id,
            "format": file_format,
            "statuses": statuses,
            "download_url": download_url,
        }
        link_hint = f"Full {desc}: {download_url} (requires API key header) or sign in at {MAIL_LISTS_URL}"

        # OAuth clients hold no API key, so the link alone would leave them without the results.
        try:
            text = await self._fetch_result_csv(
                {"id": job_id, "format": "csv", "status": statuses, "columns": (columns or "compact").strip().lower()}
            )
        except RateLimitError as e:
            raise RateLimitError(f"{e} {link_hint}. Do not re-verify the emails one by one.") from None
        if text is None:
            result["message"] = (
                "These results are too large to read here. Ask for fewer statuses or columns='email', "
                f"or download the file. {link_hint}"
            )
            return result

        # The API ends every row with CRLF and keeps each original line intact
        rows = [row for row in text.split("\r\n") if row]
        has_header = bool(rows) and (rows[0] in ("Email", "Email,Status") or rows[0].endswith(",MailVeri Status"))
        header = rows[:1] if has_header else []
        rows = rows[len(header):]
        page = rows[offset:offset + limit]
        end = offset + len(page)
        result.update({
            "total_rows": len(rows),
            "offset": offset,
            "returned_rows": len(page),
            "next_offset": end if page and end < len(rows) else None,
            "csv": "\n".join(header + page),
            "message": f"Returned {len(page)} of {len(rows)} rows with status {statuses}. {link_hint}",
        })
        return result
