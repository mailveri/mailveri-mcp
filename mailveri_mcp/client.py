import os
import io
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode
import httpx

try:
    from mailveri_mcp import __version__
except ImportError:
    __version__ = "1.0.0"


DEFAULT_BASE_URL = "https://api.mailveri.com"


class MailVeriError(Exception):
    """Base exception for MailVeri API errors."""
    pass


class AuthenticationError(MailVeriError):
    """Raised when API Key is invalid or missing."""
    pass


class InsufficientCreditsError(MailVeriError):
    """Raised when the account runs out of credits."""
    pass


class MailVeriClient:
    """Asynchronous client for the MailVeri REST API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 30.0,
    ):
        self.api_key = api_key or os.environ.get("MAILVERI_API_KEY", "").strip()
        self.base_url = (base_url or os.environ.get("MAILVERI_BASE_URL", DEFAULT_BASE_URL)).rstrip("/")
        self.timeout = timeout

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
                return await http.request(method, url, headers=self._headers(), **kwargs)
            except (httpx.RequestError, httpx.TimeoutException) as e:
                raise MailVeriError(f"Network error connecting to {url}: {e}")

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
            raise MailVeriError(f"Server returned invalid JSON (HTTP {resp.status_code}): {resp.text[:200]}")

        if data.get("error") != 0:
            raise MailVeriError(data.get("message", "Failed to retrieve balance"))

        return {
            "balance": data.get("balance", 0),
            "message": data.get("message", ""),
        }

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
            raise MailVeriError("Rate limit exceeded (1 request/second for single verify). Please wait a moment.")

        try:
            data = resp.json()
        except Exception:
            raise MailVeriError(f"Server returned invalid JSON (HTTP {resp.status_code}): {resp.text[:200]}")

        error_code = data.get("error", 0)
        if error_code == 2:
            raise InsufficientCreditsError(data.get("message", "Not enough credits to verify email"))
        elif error_code != 0:
            raise MailVeriError(data.get("message", "Failed to verify email"))

        status = data.get("status", "UNKNOWN")
        is_deliverable = status in ["VALID", "ROLE_ACCOUNT"]

        return {
            "mail": data.get("mail", email),
            "email": email,
            "status": status,
            "is_deliverable": is_deliverable,
            "balance": data.get("balance"),
            "message": data.get("message", ""),
        }

    async def verify_batch(self, emails: List[str], filename: str = "batch.csv") -> Dict[str, Any]:
        """Submit a batch list of emails for verification (minimum 2 emails)."""
        if isinstance(emails, str):
            emails = [e.strip() for e in emails.replace("\n", ",").split(",") if e.strip()]
        clean_emails = [e.strip().lower() for e in emails if e and "@" in e.strip()]
        unique_emails = list(dict.fromkeys(clean_emails))

        if len(unique_emails) < 2:
            raise ValueError("Batch verification requires at least 2 valid unique email addresses.")

        if len(unique_emails) > 100_000:
            raise ValueError("Batch size exceeds maximum of 100,000 emails.")

        csv_content = "\n".join(unique_emails) + "\n"
        file_obj = io.BytesIO(csv_content.encode("utf-8"))

        url = f"{self.base_url}/v1/verify-mails/"
        files = {"file": (filename, file_obj, "text/csv")}
        resp = await self._request("POST", url, files=files)

        if resp.status_code in (401, 403):
            raise AuthenticationError("Invalid or unauthorized API key. Check your MAILVERI_API_KEY.")

        try:
            data = resp.json()
        except Exception:
            raise MailVeriError(f"Server returned invalid JSON (HTTP {resp.status_code}): {resp.text[:200]}")

        if data.get("error") != 0:
            raise MailVeriError(data.get("message", "Failed to submit batch"))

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
            raise MailVeriError(f"Server returned invalid JSON (HTTP {resp.status_code}): {resp.text[:200]}")

        if data.get("error") != 0:
            raise MailVeriError(data.get("message", f"Job {job_id} not found or inaccessible"))

        return {
            "id": job_id,
            "job_id": job_id,
            "status": data.get("status", ""),
            "percent": data.get("percent", 0),
            "download_link": data.get("download_link", ""),
            "is_finished": data.get("status") in ["DONE", "CANCELED"],
        }

    async def delete_batch(self, job_id: str) -> Dict[str, Any]:
        """Delete/cancel a batch verification list."""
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
            raise MailVeriError(f"Server returned invalid JSON (HTTP {resp.status_code}): {resp.text[:200]}")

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
    ) -> Dict[str, Any]:
        """Get download URL for completed batch verification results.

        Args:
            job_id: The completed batch ID (required).
            format: Result file format ('zip' or 'csv'). Default: 'zip'.
            status: Optional comma-separated deliverability statuses for CSV export
                    (e.g. 'VALID,ROLE_ACCOUNT', 'VALID', 'INVALID', 'DISPOSABLE').
            columns: Optional column structure for CSV export:
                     - 'original': Original file with MailVeri status column (default)
                     - 'compact': Email and Status columns
                     - 'email': Email address only
        """
        job_id = job_id.strip()
        if not job_id:
            raise ValueError("Missing job_id")

        fmt = (format or "").strip().lower()
        if fmt == "csv" or status or columns:
            query_params: Dict[str, str] = {"id": job_id, "format": "csv"}
            if status:
                query_params["status"] = status.strip()
            if columns:
                query_params["columns"] = columns.strip().lower()
            download_url = f"{self.base_url}/v1/download-result/?{urlencode(query_params)}"
            desc = f"CSV ({query_params.get('status', 'VALID,ROLE_ACCOUNT')})"
            file_format = "csv"
        else:
            download_url = f"{self.base_url}/v1/download-zip/?{urlencode({'id': job_id})}"
            desc = "ZIP archive"
            file_format = "zip"

        return {
            "id": job_id,
            "job_id": job_id,
            "format": file_format,
            "download_url": download_url,
            "message": f"Download result {desc} at: {download_url} (requires API key header)",
        }
