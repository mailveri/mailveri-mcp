import os
import sys
import unittest
from unittest.mock import patch, AsyncMock, MagicMock
import httpx

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from mailveri_mcp.client import (
    MailVeriClient,
    AuthenticationError,
    InsufficientCreditsError,
    MailVeriError,
)
from mailveri_mcp.server import create_server


def _mock_response(status_code, json_data=None, text="", request_method="GET", request_url="https://api.mailveri.com"):
    """Helper to create a mock httpx.Response."""
    kwargs = {
        "status_code": status_code,
        "request": httpx.Request(request_method, request_url),
    }
    if json_data is not None:
        kwargs["json"] = json_data
    else:
        kwargs["text"] = text
    return httpx.Response(**kwargs)


def _mock_result_response(status_code, **kwargs):
    """Patch the HTTP transport so every request gets a fresh response with this content."""
    async def send(request):
        return httpx.Response(status_code, request=request, **kwargs)
    return patch("httpx.AsyncHTTPTransport.handle_async_request", side_effect=send)


def _mock_result_csv(text):
    return _mock_result_response(200, content=("\ufeff" + text).encode(), headers={"content-type": "text/csv; charset=utf-8"})


# ---------------------------------------------------------------------------
# Client tests
# ---------------------------------------------------------------------------

class TestMailVeriClient(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = MailVeriClient(api_key="test_secret_token", base_url="https://api.mailveri.com")

    # -- Auth ---------------------------------------------------------------


    def test_missing_api_key_raises(self):
        client = MailVeriClient(api_key="")
        with self.assertRaises(AuthenticationError):
            client._headers()

    # -- Input validation ---------------------------------------------------

    async def test_verify_email_invalid_syntax(self):
        with self.assertRaises(ValueError):
            await self.client.verify_email("invalid-email-without-at")

    async def test_verify_email_empty_string(self):
        with self.assertRaises(ValueError):
            await self.client.verify_email("")

    async def test_verify_batch_requires_min_2(self):
        with self.assertRaises(ValueError) as ctx:
            await self.client.verify_batch(["onlyone@example.com"])
        self.assertIn("at least 2", str(ctx.exception))
        self.assertIn("mailveri_verify_email", str(ctx.exception))

    async def test_verify_batch_dedup_below_minimum(self):
        """Duplicates + invalid emails that leave < 2 unique valid emails."""
        with self.assertRaises(ValueError):
            await self.client.verify_batch(["same@example.com", "same@example.com", "no-at-sign"])

    async def test_get_batch_status_empty_job_id(self):
        with self.assertRaises(ValueError):
            await self.client.get_batch_status("  ")

    async def test_delete_batch_empty_job_id(self):
        with self.assertRaises(ValueError):
            await self.client.delete_batch("")

    async def test_download_batch_result_empty_job_id(self):
        with self.assertRaises(ValueError):
            await self.client.download_batch_result("  ")

    # -- Happy paths --------------------------------------------------------

    @patch("httpx.AsyncClient.request")
    async def test_get_balance_success(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "message": "You have 1500 credits", "balance": 1500},
            request_url="https://api.mailveri.com/v1/get-balance/",
        )
        res = await self.client.get_balance()
        self.assertEqual(res["balance"], 1500)
        self.assertIn("1500 credits", res["message"])

    @patch("httpx.AsyncClient.request")
    async def test_get_balance_includes_daily_quota(self, mock_request):
        # Daily-quota account with 0 lifetime credits must not be reported as just "0 credits".
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "message": "You have 0 credits", "balance": 0,
                       "daily_limit": 500, "daily_remaining": 480, "daily_used": 20},
            request_url="https://api.mailveri.com/v1/get-balance/",
        )
        res = await self.client.get_balance()
        self.assertEqual(res["balance"], 0)
        self.assertEqual((res["daily_limit"], res["daily_remaining"], res["daily_used"]), (500, 480, 20))
        self.assertIn("480 of 500", res["message"])

    @patch("httpx.AsyncClient.request")
    async def test_get_balance_without_daily_quota_omits_daily_keys(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "message": "You have 7 credits", "balance": 7},
            request_url="https://api.mailveri.com/v1/get-balance/",
        )
        res = await self.client.get_balance()
        self.assertNotIn("daily_remaining", res)
        self.assertEqual(res["message"], "You have 7 credits")

    @patch("httpx.AsyncClient.request")
    async def test_verify_email_success(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={
                "error": 0,
                "status": "VALID",
                "mail": "user@example.com",
                "email": "user@example.com",
                "balance": 1499,
                "credits_used": 1,
                "quality_score": 98,
                "is_forwarding": False,
                "message": "Verify successfully",
            },
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mail/",
        )
        res = await self.client.verify_email("user@example.com")
        self.assertEqual(res["status"], "VALID")
        self.assertEqual(res["mail"], "user@example.com")
        self.assertEqual(res["balance"], 1499)
        self.assertEqual(res["credits_used"], 1)
        self.assertEqual(res["quality_score"], 98)
        self.assertIs(res["is_forwarding"], False)
        self.assertNotIn("daily_limit", res)
        self.assertTrue(res["is_deliverable"])

    @patch("httpx.AsyncClient.request")
    async def test_verify_email_unknown_zero_credits_and_daily_quota(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={
                "error": 0,
                "status": "UNKNOWN",
                "mail": "alias@duck.com",
                "email": "alias@duck.com",
                "balance": 0,
                "credits_used": 0,
                "quality_score": 0,
                "is_forwarding": True,
                "daily_limit": 500,
                "daily_remaining": 480,
                "message": "Unable to verify alias@duck.com at this time",
            },
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mail/",
        )
        res = await self.client.verify_email("alias@duck.com")
        self.assertEqual(res["status"], "UNKNOWN")
        self.assertFalse(res["is_deliverable"])
        self.assertEqual(res["credits_used"], 0)
        self.assertEqual(res["quality_score"], 0)
        self.assertIs(res["is_forwarding"], True)
        self.assertEqual((res["daily_limit"], res["daily_remaining"]), (500, 480))

    @patch("httpx.AsyncClient.request")
    async def test_verify_email_fallback_credits_used_when_absent(self, mock_request):
        for status_val, expected_credits in (("VALID", 1), ("UNKNOWN", 0)):
            with self.subTest(status=status_val):
                mock_request.return_value = _mock_response(
                    200,
                    json_data={
                        "error": 0,
                        "status": status_val,
                        "mail": "user@example.com",
                        "balance": 100,
                        "message": "OK",
                    },
                    request_method="POST",
                    request_url="https://api.mailveri.com/v1/verify-mail/",
                )
                res = await self.client.verify_email("user@example.com")
                self.assertEqual(res["credits_used"], expected_credits)

    @patch("httpx.AsyncClient.request")
    async def test_verify_email_insufficient_credits(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 2, "message": "Not enough credits to verify user@example.com"},
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mail/",
        )
        with self.assertRaises(InsufficientCreditsError) as ctx:
            await self.client.verify_email("user@example.com")
        self.assertIn("https://mailveri.com/pricing", str(ctx.exception))

    @patch("httpx.AsyncClient.request")
    async def test_get_balance_zero_without_daily_quota_includes_topup_hint(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "message": "You have 0 credits", "balance": 0},
            request_url="https://api.mailveri.com/v1/get-balance/",
        )
        res = await self.client.get_balance()
        self.assertEqual(res["balance"], 0)
        self.assertIn("https://mailveri.com/pricing", res["message"])

    @patch("httpx.AsyncClient.request")
    async def test_verify_batch_success(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "id": "test_batch_uuid_123", "count": 2, "message": "List queued successfully"},
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mails/",
        )
        res = await self.client.verify_batch(["a@example.com", "b@example.com"])
        self.assertEqual(res["id"], "test_batch_uuid_123")
        self.assertEqual(res["job_id"], "test_batch_uuid_123")
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["status"], "QUEUED")

    @patch("httpx.AsyncClient.request")
    async def test_verify_batch_server_single_survivor_surfaces_email_and_tool_hint(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={
                "error": 4,
                "message": "Minimum 2 emails required per list",
                "count": 1,
                "skipped": 1,
                "email": "survivor@example.com",
            },
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mails/",
        )
        with self.assertRaises(MailVeriError) as ctx:
            await self.client.verify_batch(["survivor@example.com", "bad..@example..com"])
        self.assertIn("survivor@example.com", str(ctx.exception))
        self.assertIn("mailveri_verify_email", str(ctx.exception))

    @patch("httpx.AsyncClient.request")
    async def test_get_batch_status(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "status": "DONE", "percent": 100, "download_link": "https://api.mailveri.com/v1/download-zip/?id=test_uuid"},
            request_url="https://api.mailveri.com/v1/get-status/?id=test_uuid",
        )
        res = await self.client.get_batch_status("test_uuid")
        self.assertEqual(res["id"], "test_uuid")
        self.assertEqual(res["status"], "DONE")
        self.assertEqual(res["percent"], 100)
        self.assertTrue(res["is_finished"])

    @patch("httpx.AsyncClient.request")
    async def test_get_batch_status_merged_is_finished(self, mock_request):
        """MERGED status is final; agents must stop polling and download."""
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "status": "MERGED", "percent": 100, "download_link": "https://api.mailveri.com/v1/download-result/?id=m"},
            request_url="https://api.mailveri.com/v1/get-status/?id=m",
        )
        res = await self.client.get_batch_status("m")
        self.assertTrue(res["is_finished"])

    @patch("httpx.AsyncClient.request")
    async def test_delete_batch(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "message": "List test.csv was deleted successfully", "id": "test_uuid"},
            request_method="DELETE",
            request_url="https://api.mailveri.com/v1/delete-list/?id=test_uuid",
        )
        res = await self.client.delete_batch("test_uuid")
        self.assertEqual(res["id"], "test_uuid")
        self.assertIn("deleted successfully", res["message"])

    async def test_download_batch_result_returns_rows_of_every_status_and_zip_link(self):
        with _mock_result_csv("Email,Status\r\na@x.com,VALID\r\nb@y.com,INVALID\r\n") as send:
            res = await self.client.download_batch_result("test_uuid")
        self.assertEqual((res["id"], res["job_id"], res["format"]), ("test_uuid", "test_uuid", "zip"))
        self.assertEqual(res["csv"], "Email,Status\na@x.com,VALID\nb@y.com,INVALID")
        self.assertEqual((res["total_rows"], res["returned_rows"], res["next_offset"]), (2, 2, None))
        self.assertIn("/v1/download-zip/?id=test_uuid", res["download_url"])
        request = send.call_args.args[0]
        self.assertEqual(request.headers["authorization"], "Bearer test_secret_token")
        self.assertEqual(request.url.path, "/v1/download-result/")
        self.assertEqual(request.url.params["columns"], "compact")
        self.assertEqual(
            request.url.params["status"], "VALID,ROLE_ACCOUNT,CATCH_ALL,FULL_INBOX,INVALID,DISPOSABLE,UNKNOWN"
        )

    async def test_download_batch_result_csv_format(self):
        with _mock_result_csv("Email,Status\r\n") as send:
            res = await self.client.download_batch_result("test_uuid", format="csv")
        self.assertEqual(res["format"], "csv")
        self.assertEqual((res["total_rows"], res["next_offset"]), (0, None))
        self.assertEqual(send.call_args.args[0].url.params["status"], "VALID,ROLE_ACCOUNT")
        self.assertIn("CSV (VALID,ROLE_ACCOUNT)", res["message"])
        self.assertIn("/v1/download-result/?", res["download_url"])
        self.assertIn("format=csv", res["download_url"])
        self.assertIn("id=test_uuid", res["download_url"])
        self.assertIn("Defaults to 'VALID,ROLE_ACCOUNT' when omitted on CSV export", MailVeriClient.download_batch_result.__doc__ or "")

    async def test_download_batch_result_custom_csv_status_and_columns(self):
        with _mock_result_csv("Email\r\na@x.com\r\n"):
            res = await self.client.download_batch_result(
                "test_uuid",
                status="VALID,ROLE_ACCOUNT",
                columns="email",
            )
        self.assertEqual(res["format"], "csv")
        self.assertEqual((res["csv"], res["total_rows"]), ("Email\na@x.com", 1))
        self.assertIn("/v1/download-result/?", res["download_url"])
        self.assertIn("format=csv", res["download_url"])
        self.assertIn("status=VALID%2CROLE_ACCOUNT", res["download_url"])
        self.assertIn("columns=email", res["download_url"])

    async def test_download_batch_result_pages_cover_every_row_once(self):
        emails = [f"u{i}@x.com,VALID" for i in range(5)]
        seen, offset = [], 0
        with _mock_result_csv("Email,Status\r\n" + "".join(f"{e}\r\n" for e in emails)):
            while offset is not None:
                res = await self.client.download_batch_result("u", offset=offset, limit=2)
                header, *rows = res["csv"].split("\n")
                self.assertEqual((header, res["total_rows"]), ("Email,Status", 5))
                seen += rows
                offset = res["next_offset"]
            past_end = await self.client.download_batch_result("u", offset=99)
        self.assertEqual(seen, emails)
        self.assertEqual((past_end["returned_rows"], past_end["next_offset"]), (0, None))

    async def test_download_batch_result_limit_is_clamped(self):
        with _mock_result_csv("Email,Status\r\n" + "a@x.com,VALID\r\n" * 1500):
            self.assertEqual((await self.client.download_batch_result("u"))["returned_rows"], 1000)
            self.assertEqual((await self.client.download_batch_result("u", limit=99999))["returned_rows"], 1000)
            self.assertEqual((await self.client.download_batch_result("u", limit=0, offset=-5))["returned_rows"], 1)

    async def test_download_batch_result_rejects_unknown_status_before_any_request(self):
        with _mock_result_csv("Email\r\ngood@x.com\r\n") as send:
            for status in ("CATCHALL", "VALID,UNDELIVERABLE", "INVALID;DISPOSABLE", " , "):
                with self.subTest(status=status), self.assertRaises(ValueError) as ctx:
                    await self.client.download_batch_result("u", status=status, columns="email")
                self.assertIn("CATCH_ALL", str(ctx.exception))
            send.assert_not_called()
            res = await self.client.download_batch_result("u", status=" invalid , catch_all ")
        self.assertEqual(res["statuses"], "INVALID,CATCH_ALL")
        self.assertEqual(send.call_args.args[0].url.params["status"], "INVALID,CATCH_ALL")
        self.assertIn("status=INVALID%2CCATCH_ALL", res["download_url"])

    async def test_download_batch_result_rate_limited_gives_links(self):
        for kwargs in ({"json": {"error": 429, "message": "Too many repeated downloads of this list."}}, {"text": "busy"}):
            with self.subTest(kwargs=kwargs), _mock_result_response(429, **kwargs):
                with self.assertRaises(MailVeriError) as ctx:
                    await self.client.download_batch_result("u", offset=30000)
            message = str(ctx.exception)
            self.assertIn("Too many", message)
            self.assertIn("/v1/download-zip/?id=u", message)
            self.assertIn("https://app.mailveri.com/mail-lists/", message)
            self.assertIn("Do not re-verify", message)

    async def test_download_batch_result_original_file_without_header_keeps_first_row(self):
        with _mock_result_csv("a@x.com,Ann,VALID\r\nb@x.com,Bob,VALID\r\n"):
            res = await self.client.download_batch_result("u", status="VALID", columns="original", offset=1)
        self.assertEqual((res["total_rows"], res["csv"]), (2, "b@x.com,Bob,VALID"))

    async def test_download_batch_result_too_large_returns_link_only(self):
        with patch("mailveri_mcp.client.RESULT_MAX_BYTES", 10), _mock_result_csv("Email,Status\r\na@x.com,VALID\r\n"):
            res = await self.client.download_batch_result("u")
        self.assertNotIn("csv", res)
        self.assertIn("too large", res["message"])
        self.assertIn("https://app.mailveri.com/mail-lists/", res["message"])

    async def test_download_batch_result_reports_api_errors(self):
        not_ready = "Result file is not ready while list is PROCESSING"
        for status_code, kwargs, exc, text in (
            (404, {"json": {"error": 404, "message": not_ready}}, MailVeriError, not_ready),
            (429, {"json": {"error": 429, "message": "Too many download requests."}}, MailVeriError, "Too many"),
            (403, {"json": {"error": 403, "message": "x"}}, AuthenticationError, "Invalid or unauthorized"),
            (502, {"text": "<html>internal-host</html>"}, MailVeriError, "temporarily unavailable"),
        ):
            with self.subTest(status_code=status_code), _mock_result_response(status_code, **kwargs):
                with self.assertRaises(exc) as ctx:
                    await self.client.download_batch_result("u")
                self.assertIn(text, str(ctx.exception))
                self.assertNotIn("internal-host", str(ctx.exception))

    # -- HTTP 401 / 403 (auth errors) ---------------------------------------

    @patch("httpx.AsyncClient.request")
    async def test_get_balance_401_raises_auth_error(self, mock_request):
        mock_request.return_value = _mock_response(401, json_data={"error": 1, "message": "Unauthorized"})
        with self.assertRaises(AuthenticationError):
            await self.client.get_balance()






    # -- HTTP 429 (rate limit) ----------------------------------------------

    @patch("httpx.AsyncClient.request")
    async def test_get_balance_429_raises_rate_limit(self, mock_request):
        mock_request.return_value = _mock_response(429, json_data={"error": 1, "message": "Too many requests"})
        with self.assertRaises(MailVeriError) as ctx:
            await self.client.get_balance()
        self.assertIn("Rate limit", str(ctx.exception))

    @patch("httpx.AsyncClient.request")
    async def test_verify_email_429_rate_throttle_is_tier_aware(self, mock_request):
        for body in ("Too Many Requests", "<html><body>429 Too Many Requests</body></html>"):
            with self.subTest(body=body):
                mock_request.return_value = _mock_response(
                    429,
                    text=body,
                    request_method="POST",
                    request_url="https://api.mailveri.com/v1/verify-mail/",
                )
                with self.assertRaises(MailVeriError) as ctx:
                    await self.client.verify_email("partner@example.com")
                msg = str(ctx.exception)
                self.assertIn("Rate", msg)
                self.assertIn("10–50 requests/second", msg)
                self.assertIn("5–40 concurrent checks", msg)
                self.assertIn("depending on account tier", msg)
                self.assertNotIn("10 requests/second, up to 5 checks", msg)
                self.assertNotIn("<html", msg.lower())

    @patch("httpx.AsyncClient.request")
    async def test_verify_email_429_inflight_cap_preserves_detail_and_tier_range(self, mock_request):
        mock_request.return_value = _mock_response(
            429,
            text="Too many checks running at once. Please retry shortly.",
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mail/",
        )
        with self.assertRaises(MailVeriError) as ctx:
            await self.client.verify_email("partner@example.com")
        msg = str(ctx.exception)
        self.assertIn("Rate", msg)
        self.assertIn("too many checks running at once", msg.lower())
        self.assertIn("5–40 concurrent checks", msg)
        self.assertIn("depending on account tier", msg)
        self.assertNotIn("10 requests/second, up to 5 checks", msg)


    # -- Network errors -----------------------------------------------------

    @patch("httpx.AsyncClient.request")
    async def test_get_balance_network_error(self, mock_request):
        mock_request.side_effect = httpx.ConnectError("Connection refused")
        with self.assertRaises(MailVeriError) as ctx:
            await self.client.get_balance()
        self.assertIn("Could not reach the MailVeri API", str(ctx.exception))



    # -- Invalid JSON responses ---------------------------------------------

    @patch("httpx.AsyncClient.request")
    async def test_get_balance_invalid_json(self, mock_request):
        mock_request.return_value = _mock_response(200, text="not json at all")
        with self.assertRaises(MailVeriError) as ctx:
            await self.client.get_balance()
        self.assertIn("temporarily unavailable", str(ctx.exception))
        self.assertNotIn("<html", str(ctx.exception).lower())


    # -- API error response -------------------------------------------------

    @patch("httpx.AsyncClient.request")
    async def test_get_balance_api_error(self, mock_request):
        mock_request.return_value = _mock_response(200, json_data={"error": 1, "message": "Something went wrong"})
        with self.assertRaises(MailVeriError) as ctx:
            await self.client.get_balance()
        self.assertIn("Something went wrong", str(ctx.exception))


# ---------------------------------------------------------------------------
# Server tests
# ---------------------------------------------------------------------------

def _get_tool_text(result) -> str:
    """Extract text from call_tool result.

    FastMCP call_tool returns (list_of_content, metadata_dict).
    """
    content_list = result[0] if isinstance(result, tuple) else result
    return content_list[0].text


class TestMCPServer(unittest.IsolatedAsyncioTestCase):
    async def test_server_tools_registration(self):
        server = create_server(api_key="mock_key")
        tools = await server.list_tools()
        tool_names = [t.name for t in tools]

        expected_tools = [
            "mailveri_verify_email",
            "mailveri_get_balance",
            "mailveri_download_batch_result",
            "mailveri_verify_batch",
            "mailveri_get_batch_status",
            "mailveri_delete_batch",
        ]

        for expected in expected_tools:
            self.assertIn(expected, tool_names)

    def test_pyproject_version_and_mcp_sdk_floor(self):
        """pyproject.toml stays synced with __version__, declares direct dependencies, and pins mcp>=1.30.0,<2.0."""
        import importlib.metadata
        import re
        from pathlib import Path
        import mailveri_mcp

        pyproject_text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
        try:
            import tomllib

            meta = tomllib.loads(pyproject_text)["project"]
            version = meta["version"]
            deps = meta["dependencies"]
        except ModuleNotFoundError:  # Python 3.10 fallback
            ver_match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject_text, re.MULTILINE)
            dep_block = re.search(r"^dependencies\s*=\s*\[(.*?)\]", pyproject_text, re.MULTILINE | re.DOTALL)
            version = ver_match.group(1) if ver_match else ""
            deps = re.findall(r'"([^"]+)"', dep_block.group(1)) if dep_block else []

        self.assertEqual(mailveri_mcp.__version__, "2.2.0")
        self.assertEqual(version, mailveri_mcp.__version__)
        self.assertIn("mcp>=1.30.0,<2.0", deps)
        self.assertIn("anyio>=4.14.2", deps)
        for direct_pkg in ("anyio", "uvicorn", "httpx", "starlette", "sse-starlette"):
            self.assertTrue(
                any(re.match(rf"^{re.escape(direct_pkg)}(?:[<>=!~]|$)", d) for d in deps),
                f"Missing direct dependency {direct_pkg!r} in pyproject.toml: {deps}",
            )

        match = re.match(r"^(\d+)\.(\d+)", importlib.metadata.version("mcp"))
        self.assertIsNotNone(match)
        major, minor = int(match.group(1)), int(match.group(2))
        self.assertGreaterEqual((major, minor), (1, 30))
        self.assertLess(major, 2)

    def test_mcp_registry_server_json_and_readme_ownership_tag(self):
        """Official MCP Registry server.json and README.md ownership marker stay synced with __version__."""
        import json
        from pathlib import Path
        import mailveri_mcp

        pkg_root = Path(__file__).resolve().parents[1]
        manifest = json.loads((pkg_root / "server.json").read_text(encoding="utf-8"))

        self.assertEqual(
            manifest["$schema"],
            "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json",
        )
        self.assertEqual(manifest["name"], "com.mailveri/mailveri-mcp")
        self.assertEqual(manifest["version"], mailveri_mcp.__version__)
        self.assertTrue(1 <= len(manifest["description"]) <= 100)
        self.assertEqual(manifest["websiteUrl"], "https://mailveri.com/docs/mcp")

        server_card = json.loads((pkg_root / "server-card.json").read_text(encoding="utf-8"))
        self.assertEqual(server_card["documentationUrl"], "https://mailveri.com/docs/mcp")

        remotes = {(r["type"], r["url"]): r for r in manifest["remotes"]}
        self.assertIn(("streamable-http", "https://mcp.mailveri.com/mcp"), remotes)
        self.assertIn(("sse", "https://mcp.mailveri.com/sse"), remotes)
        for remote in remotes.values():
            headers = {h["name"]: h for h in remote["headers"]}
            self.assertIn("X-API-Key", headers)
            self.assertTrue(headers["X-API-Key"]["isRequired"])
            self.assertTrue(headers["X-API-Key"]["isSecret"])

        self.assertEqual(len(manifest["packages"]), 1)
        pypi_pkg = manifest["packages"][0]
        self.assertEqual(pypi_pkg["registryType"], "pypi")
        self.assertEqual(pypi_pkg["identifier"], "mailveri-mcp")
        self.assertEqual(pypi_pkg["version"], mailveri_mcp.__version__)
        self.assertEqual(pypi_pkg["transport"]["type"], "stdio")
        env_vars = {e["name"]: e for e in pypi_pkg["environmentVariables"]}
        self.assertIn("MAILVERI_API_KEY", env_vars)
        self.assertTrue(env_vars["MAILVERI_API_KEY"]["isRequired"])
        self.assertTrue(env_vars["MAILVERI_API_KEY"]["isSecret"])

        readme_text = (pkg_root / "README.md").read_text(encoding="utf-8")
        expected_marker = f"<!-- mcp-name: {manifest['name']} -->"
        self.assertIn(expected_marker, [line.strip() for line in readme_text.splitlines()])
        self.assertNotIn("npx -y smithery", readme_text)

    def test_cli_http_transports_disable_uvicorn_access_log(self):
        """CLI HTTP/SSE server passes access_log=False to uvicorn.run so ?api_key= / ?token= never leak to stdout."""
        import uvicorn
        from mailveri_mcp.server import main

        for transport in ("streamable-http", "sse"):
            with self.subTest(transport=transport), \
                    patch.object(uvicorn, "run") as mock_run, \
                    patch.object(sys, "argv", ["mailveri-mcp", "--transport", transport, "--host", "127.0.0.1", "--port", "8123"]):
                main()
                mock_run.assert_called_once()
                self.assertIs(mock_run.call_args.kwargs.get("access_log"), False)

    async def test_download_batch_result_has_no_output_path_param(self):
        """Ensure output_path was removed from the download tool schema."""
        server = create_server(api_key="mock_key")
        tools = await server.list_tools()
        download_tool = next(t for t in tools if t.name == "mailveri_download_batch_result")
        schema_props = download_tool.inputSchema.get("properties", {})
        self.assertNotIn("output_path", schema_props)
        self.assertIn("format", schema_props)
        self.assertIn("status", schema_props)
        self.assertIn("columns", schema_props)
        self.assertIn("Defaults to 'VALID,ROLE_ACCOUNT' when omitted on CSV export", download_tool.description)

    async def test_server_download_batch_result_tool(self):
        """Call mailveri_download_batch_result through the MCP server interface."""
        server = create_server(api_key="mock_key")
        with _mock_result_csv("Email\r\na@x.com\r\nb@x.com\r\n"):
            result = await server.call_tool(
                "mailveri_download_batch_result",
                {"job_id": "test_batch_123", "format": "csv", "status": "VALID", "columns": "email", "limit": 1},
            )
        text = _get_tool_text(result)
        self.assertIn("a@x.com", text)
        self.assertNotIn("b@x.com", text)
        self.assertIn("/v1/download-result/?", text)
        self.assertIn("format=csv", text)
        self.assertIn("status=VALID", text)
        self.assertIn("columns=email", text)

    @patch("httpx.AsyncClient.request")
    async def test_server_verify_email_bad_input_returns_error_dict(self, mock_request):
        """Server tool returns error dict (not exception) for invalid email input."""
        server = create_server(api_key="mock_key")
        result = await server.call_tool("mailveri_verify_email", {"email": "not-an-email"})
        text = _get_tool_text(result)
        self.assertIn("error", text)
        self.assertIn("Invalid email format", text)
        mock_request.assert_not_called()

    @patch("httpx.AsyncClient.request")
    async def test_server_verify_batch_bad_input_returns_error_dict(self, mock_request):
        """Server tool returns error dict for batch with < 2 valid emails."""
        server = create_server(api_key="mock_key")
        result = await server.call_tool("mailveri_verify_batch", {"emails": ["only@one.com"]})
        text = _get_tool_text(result)
        self.assertIn("error", text)
        self.assertIn("at least 2", text)
        mock_request.assert_not_called()

    @patch("httpx.AsyncClient.request")
    async def test_server_verify_email_429_and_docs_advertise_tier_limits(self, mock_request):
        """MCP verify tool and package docs report tier-based single-verify limits instead of a flat 10/5 ceiling."""
        import json
        from pathlib import Path

        mock_request.return_value = _mock_response(
            429,
            text="Too Many Requests",
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mail/",
        )
        server = create_server(api_key="mock_key")
        result = await server.call_tool("mailveri_verify_email", {"email": "partner@example.com"})
        payload = json.loads(_get_tool_text(result))
        self.assertEqual(payload["error"], 1)
        self.assertEqual(payload["email"], "partner@example.com")
        self.assertIn("10–50 requests/second", payload["message"])
        self.assertIn("5–40 concurrent checks", payload["message"])
        self.assertNotIn("10 requests/second, up to 5 checks", payload["message"])

        tools = {t.name: t for t in await server.list_tools()}
        verify_desc = tools["mailveri_verify_email"].description or ""
        self.assertIn("10–50 requests per second", verify_desc)
        self.assertIn("5–40 concurrent checks", verify_desc)
        self.assertIn("mcp.mailveri.com", verify_desc)
        self.assertIn("5 simultaneous", verify_desc)
        self.assertIn("full account limits", verify_desc)
        self.assertNotIn("10 requests per second (up to 5 checks at a time)", verify_desc)

        pkg_root = Path(__file__).resolve().parents[1]
        for doc_name in ("README.md", "SKILL.md"):
            doc_text = (pkg_root / doc_name).read_text(encoding="utf-8")
            self.assertIn("10–50", doc_text, doc_name)
            self.assertIn("5–40", doc_text, doc_name)
            self.assertIn("mcp.mailveri.com", doc_text, doc_name)
            self.assertIn("5 simultaneous requests per client", doc_text, doc_name)
            self.assertNotIn("10 requests per second (up to 5 checks at a time)", doc_text, doc_name)
            self.assertNotIn("**10 requests/second**, up to **5 concurrent** in-flight checks |", doc_text, doc_name)


# ---------------------------------------------------------------------------
# is_deliverable logic tests
# ---------------------------------------------------------------------------

class TestIsDeliverable(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = MailVeriClient(api_key="test_token", base_url="https://api.mailveri.com")

    @patch("httpx.AsyncClient.request")
    async def test_disposable_not_deliverable(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "status": "DISPOSABLE", "mail": "tmp@tempmail.com", "balance": 100, "message": "OK"},
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mail/",
        )
        res = await self.client.verify_email("tmp@tempmail.com")
        self.assertFalse(res["is_deliverable"])

    @patch("httpx.AsyncClient.request")
    async def test_catch_all_not_deliverable(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "status": "CATCH_ALL", "mail": "x@catchall.com", "balance": 100, "message": "OK"},
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mail/",
        )
        res = await self.client.verify_email("x@catchall.com")
        self.assertFalse(res["is_deliverable"])

    @patch("httpx.AsyncClient.request")
    async def test_role_account_is_deliverable(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "status": "ROLE_ACCOUNT", "mail": "admin@example.com", "balance": 100, "message": "OK"},
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mail/",
        )
        res = await self.client.verify_email("admin@example.com")
        self.assertTrue(res["is_deliverable"])

    @patch("httpx.AsyncClient.request")
    async def test_unknown_not_deliverable(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "status": "UNKNOWN", "mail": "u@gone.com", "balance": 100, "message": "OK"},
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mail/",
        )
        res = await self.client.verify_email("u@gone.com")
        self.assertFalse(res["is_deliverable"])


# ---------------------------------------------------------------------------
# URL encoding and batch cap tests
# ---------------------------------------------------------------------------

class TestEdgeCases(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = MailVeriClient(api_key="test_token", base_url="https://api.mailveri.com")

    async def test_download_url_encodes_special_chars_in_job_id(self):
        """Special characters in job_id must be URL-encoded."""
        with _mock_result_csv("Email,Status\r\n") as send:
            res = await self.client.download_batch_result("abc&malicious=1")
        self.assertEqual(send.call_args.args[0].url.params["id"], "abc&malicious=1")
        self.assertIn("id=abc%26malicious%3D1", res["download_url"])
        self.assertNotIn("&malicious=1", res["download_url"])

    async def test_batch_size_cap(self):
        """Batch with >100,000 emails should raise ValueError."""
        huge_list = [f"user{i}@example.com" for i in range(100_001)]
        with self.assertRaises(ValueError) as ctx:
            await self.client.verify_batch(huge_list)
        self.assertIn("100,000", str(ctx.exception))

    async def test_batch_all_invalid_emails(self):
        """Batch with all invalid emails (no @) raises ValueError."""
        with self.assertRaises(ValueError):
            await self.client.verify_batch(["nope", "also-nope", "still-nope"])

    @patch("httpx.AsyncClient.request")
    async def test_verify_batch_crlf_splitting_and_csv_formula_injection_hardening(self, mock_request):
        """Embedded CR/LF inside List[str] items are split per line, malformed/whitespace lines are dropped,
        and valid addresses starting with '+', '-', or leading tab are preserved (formula cells are neutralized on server export)."""
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "id": "batch_hardened", "count": 7, "message": "OK"},
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mails/",
        )
        untrusted = [
            "alice+news@example.com\r\n=CMD|' /C calc'!A0@evil.com",
            "john-doe@example.com\ninjected_non_email_line",
            "carol@example.com\rdave@example.com",
            "+promo@example.com",
            "-jdoe@example.com",
            "\ttabbed@example.com",
            "=1+1",
            "@empty_local.com",
            "empty_domain@",
        ]
        res = await self.client.verify_batch(untrusted)
        self.assertEqual(res["count"], 7)
        file_tuple = mock_request.call_args.kwargs["files"]["file"]
        csv_text = file_tuple[1].read().decode("utf-8")
        self.assertNotIn("\r", csv_text)
        self.assertEqual(
            csv_text.splitlines(),
            [
                "alice+news@example.com",
                "john-doe@example.com",
                "carol@example.com",
                "dave@example.com",
                "+promo@example.com",
                "-jdoe@example.com",
                "tabbed@example.com",
            ],
        )

    @patch("httpx.AsyncClient.request")
    async def test_verify_batch_filename_basename_sanitization(self, mock_request):
        """Multipart upload filename is stripped to os.path.basename with fallback to batch.csv."""
        for raw_filename, expected in (
            ("../../etc/passwd", "passwd"),
            ("..\\..\\exports\\leads.csv", "leads.csv"),
            ("/tmp/campaign/prospects.csv", "prospects.csv"),
            ("report\r\n.csv", "report.csv"),
            ("", "batch.csv"),
            ("   ", "batch.csv"),
            ("/", "batch.csv"),
            ("..", "batch.csv"),
            (".", "batch.csv"),
        ):
            with self.subTest(raw_filename=raw_filename):
                mock_request.return_value = _mock_response(
                    200,
                    json_data={"error": 0, "id": "batch_fn", "count": 2, "message": "OK"},
                    request_method="POST",
                    request_url="https://api.mailveri.com/v1/verify-mails/",
                )
                await self.client.verify_batch(["a@example.com", "b@example.com"], filename=raw_filename)
                uploaded_name = mock_request.call_args.kwargs["files"]["file"][0]
                self.assertEqual(uploaded_name, expected)

# ---------------------------------------------------------------------------
# Timeout handling tests
# ---------------------------------------------------------------------------

class TestTimeoutHandling(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = MailVeriClient(api_key="test_token", base_url="https://api.mailveri.com")

    @patch("httpx.AsyncClient.request")
    async def test_timeout_raises_mailveri_error(self, mock_request):
        """httpx.TimeoutException must be caught and wrapped as MailVeriError."""
        mock_request.side_effect = httpx.ReadTimeout("Read timed out")
        with self.assertRaises(MailVeriError) as ctx:
            await self.client.verify_email("test@example.com")
        self.assertIn("Could not reach the MailVeri API", str(ctx.exception))

    @patch("httpx.AsyncClient.request")
    async def test_connect_timeout_raises_mailveri_error(self, mock_request):
        mock_request.side_effect = httpx.ConnectTimeout("Connect timed out")
        with self.assertRaises(MailVeriError) as ctx:
            await self.client.get_balance()
        self.assertIn("Could not reach the MailVeri API", str(ctx.exception))


# ---------------------------------------------------------------------------
# Email normalization and batch dedup tests
# ---------------------------------------------------------------------------

class TestNormalization(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = MailVeriClient(api_key="test_token", base_url="https://api.mailveri.com")

    @patch("httpx.AsyncClient.request")
    async def test_verify_email_lowercases_input(self, mock_request):
        """Email addresses should be normalized to lowercase before sending."""
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "status": "VALID", "mail": "user@example.com", "balance": 100, "message": "OK"},
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mail/",
        )
        res = await self.client.verify_email("User@EXAMPLE.COM")
        self.assertEqual(res["email"], "user@example.com")

    @patch("httpx.AsyncClient.request")
    async def test_batch_dedup_count(self, mock_request):
        """5 emails with 2 duplicates should send 3 unique emails."""
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "id": "batch_123", "count": 3, "message": "OK"},
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mails/",
        )
        emails = ["a@x.com", "b@x.com", "c@x.com", "a@x.com", "b@x.com"]
        res = await self.client.verify_batch(emails)
        self.assertEqual(res["count"], 3)
        # Verify the actual CSV sent contains 3 unique emails
        call_kwargs = mock_request.call_args
        file_tuple = call_kwargs.kwargs.get("files", {}).get("file")
        if file_tuple:
            csv_bytes = file_tuple[1].read()
            lines = [l for l in csv_bytes.decode().strip().split("\n") if l]
            self.assertEqual(len(lines), 3)

    @patch("httpx.AsyncClient.request")
    async def test_verify_batch_string_input_auto_split(self, mock_request):
        """String of comma-separated emails should be auto-split into a list."""
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "id": "batch_str", "count": 2, "message": "OK"},
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mails/",
        )
        res = await self.client.verify_batch("a@x.com, b@x.com")
        self.assertEqual(res["count"], 2)


# ---------------------------------------------------------------------------
# Server-level happy path tests
# ---------------------------------------------------------------------------

class TestMCPServerHappyPath(unittest.IsolatedAsyncioTestCase):

    @patch("httpx.AsyncClient.request")
    async def test_server_verify_email_success_returns_json(self, mock_request):
        """Server tool should return valid JSON-serializable dict on success."""
        mock_request.return_value = _mock_response(
            200,
            json_data={
                "error": 0,
                "status": "VALID",
                "mail": "ok@example.com",
                "balance": 500,
                "credits_used": 1,
                "quality_score": 95,
                "is_forwarding": False,
                "message": "OK",
            },
            request_method="POST",
            request_url="https://api.mailveri.com/v1/verify-mail/",
        )
        server = create_server(api_key="mock_key")
        result = await server.call_tool("mailveri_verify_email", {"email": "ok@example.com"})
        text = _get_tool_text(result)
        self.assertIn("VALID", text)
        self.assertIn("ok@example.com", text)
        self.assertIn('"credits_used": 1', text)
        self.assertIn('"quality_score": 95', text)
        self.assertIn('"is_forwarding": false', text)
        self.assertNotIn("error", text)

    @patch("httpx.AsyncClient.request")
    async def test_server_get_balance_success_returns_json(self, mock_request):
        mock_request.return_value = _mock_response(
            200,
            json_data={"error": 0, "message": "You have 1500 credits", "balance": 1500},
            request_url="https://api.mailveri.com/v1/get-balance/",
        )
        server = create_server(api_key="mock_key")
        result = await server.call_tool("mailveri_get_balance", {})
        text = _get_tool_text(result)
        self.assertIn("1500", text)


# ---------------------------------------------------------------------------
# Multi-tenant SSE & Health endpoint tests
# ---------------------------------------------------------------------------

class TestMCPServerMultiTenantSSE(unittest.TestCase):
    def setUp(self):
        from mailveri_mcp.server import make_sse_app
        from starlette.testclient import TestClient
        self.app = make_sse_app(require_auth=True)
        self.client = TestClient(self.app)



    def test_sse_missing_auth_returns_401(self):
        resp = self.client.get("/sse")
        self.assertEqual(resp.status_code, 401)
        data = resp.json()
        self.assertEqual(data["error"], 1)
        self.assertIn("API key is required", data["message"])
        # Hint advertises the header form only; the query form leaks keys into access logs
        self.assertIn("Authorization: Bearer", data["message"])
        self.assertNotIn("api_key=", data["message"])

    def test_sse_gate_accepts_only_bearer_scheme(self):
        """`Authorization: Basic ...` must not pass the /sse 401 gate; `Bearer <token>` (any case) must."""
        from mailveri_mcp.server import MultiTenantSseServerTransport, bearer_token

        class _GatePassed(Exception):
            pass

        seen = {}

        def _fake_connect_sse(transport_self, scope, receive, send):
            seen["auth"] = dict(scope["headers"]).get(b"authorization")
            raise _GatePassed()

        for header in ("Basic abc", "basic Z29vZDpwdw==", "Bearer", "Token good", "xBearer good"):
            with self.subTest(header=header):
                resp = self.client.get("/sse", headers={"Authorization": header})
                self.assertEqual(resp.status_code, 401)

        with patch.object(MultiTenantSseServerTransport, "connect_sse", _fake_connect_sse):
            for header in ("Bearer good", "bearer good", "BEARER good"):
                with self.subTest(header=header):
                    with self.assertRaises(_GatePassed):
                        self.client.get("/sse", headers={"Authorization": header})
                    self.assertEqual(seen["auth"], header.encode())

        cases = [
            ("Bearer good", "good"), ("bearer  good ", "good"), ("Basic abc", ""),
            ("Bearer", ""), ("", ""), (None, ""), ("Basic Bearer good", ""),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(bearer_token(value), expected)

    def test_sse_query_key_passes_gate_and_binds_session(self):
        """`?api_key=` and `?token=` alone pass the hosted /sse gate and bind the session key."""
        def _contains(exc, kind):
            if isinstance(exc, kind):
                return True
            return any(_contains(e, kind) for e in getattr(exc, "exceptions", ()))
        from mailveri_mcp import server as server_mod
        from mailveri_mcp.server import MultiTenantSseServerTransport, make_sse_app
        from starlette.testclient import TestClient

        transports = []
        orig_init = MultiTenantSseServerTransport.__init__

        def _record_init(transport_self, *args, **kwargs):
            orig_init(transport_self, *args, **kwargs)
            transports.append(transport_self)

        class _StreamOpened(Exception):
            pass

        seen_keys = []

        class _FakeEventSource:
            """Stands in for the long-lived SSE stream: snapshot the bound session keys, then stop."""

            def __init__(self, *args, **kwargs):
                pass

            async def __call__(self, scope, receive, send):
                seen_keys.append(dict(transports[-1].session_api_keys))
                raise _StreamOpened()

        with patch.object(MultiTenantSseServerTransport, "__init__", _record_init), \
                patch.object(server_mod, "EventSourceResponse", _FakeEventSource), \
                patch.dict(os.environ, {"MAILVERI_API_KEY": "operator_key_should_not_be_used"}):
            for param in ("api_key", "token"):
                with self.subTest(param=param):
                    client = TestClient(make_sse_app(require_auth=True))
                    # Reaching the stream means the 401 gate let the query key through.
                    with self.assertRaises(BaseException) as ctx:
                        client.get(f"/sse?{param}=tenant_{param}_key")
                    self.assertTrue(_contains(ctx.exception, _StreamOpened), repr(ctx.exception))
                    self.assertEqual(list(seen_keys[-1].values()), [f"tenant_{param}_key"])

    def test_hosted_mode_never_falls_back_to_operator_key(self):
        """An operator MAILVERI_API_KEY / --api-key must not authenticate anonymous hosted callers."""
        from mailveri_mcp.server import make_sse_app
        from starlette.testclient import TestClient
        with patch.dict(os.environ, {"MAILVERI_API_KEY": "operator_key_should_not_be_used"}):
            for kwargs in ({}, {"api_key": "operator_cli_key"}):
                with self.subTest(**kwargs):
                    client = TestClient(make_sse_app(require_auth=True, **kwargs))
                    self.assertEqual(client.get("/sse").status_code, 401)
            hosted = create_server(api_key="operator_cli_key", hosted=True)
            self.assertIsNotNone(hosted)
            from mailveri_mcp.client import MailVeriClient
            self.assertEqual(MailVeriClient(env_fallback=False).api_key, "")

    def test_get_api_key_from_context_none(self):
        from mailveri_mcp.server import get_api_key_from_context
        self.assertEqual(get_api_key_from_context(None, default_key="fallback_val"), "fallback_val")

    def test_get_api_key_from_context_query_params(self):
        from mailveri_mcp.server import get_api_key_from_context
        mock_ctx = MagicMock()
        mock_req = MagicMock()
        mock_req.query_params = {"api_key": "query_key_123"}
        mock_req.headers = {}
        mock_ctx.request_context.request = mock_req
        self.assertEqual(get_api_key_from_context(mock_ctx), "query_key_123")

    def test_get_api_key_from_context_bearer_header(self):
        from mailveri_mcp.server import get_api_key_from_context
        mock_ctx = MagicMock()
        mock_req = MagicMock()
        mock_req.query_params = {}
        mock_req.headers = {"authorization": "Bearer bearer_key_456"}
        mock_ctx.request_context.request = mock_req
        self.assertEqual(get_api_key_from_context(mock_ctx), "bearer_key_456")

    def test_get_api_key_from_context_session_mapping(self):
        from mailveri_mcp.server import get_api_key_from_context
        mock_ctx = MagicMock()
        mock_req = MagicMock()
        mock_req.query_params = {"session_id": "session_abc"}
        mock_req.headers = {}
        mock_ctx.request_context.request = mock_req
        mock_ctx.fastmcp.session_api_keys = {"session_abc": "mapped_session_key"}
        self.assertEqual(get_api_key_from_context(mock_ctx), "mapped_session_key")


    def test_root_endpoint_post_returns_200_jsonrpc(self):
        resp = self.client.post("/", json={"jsonrpc": "2.0", "method": "initialize", "params": {}})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["jsonrpc"], "2.0")
        self.assertIn("error", data)
        self.assertEqual(data["error"]["code"], -32600)
        self.assertIn("/mcp", data["error"]["message"])
        self.assertIn("/sse", data["error"]["message"])
        self.assertIn("server-card.json", data["error"]["message"])

    def test_health_and_root_report_v2_version(self):
        health = self.client.get("/health/").json()
        self.assertEqual(health, {"service": "mailveri-mcp", "status": "ok", "version": "2.2.0"})
        root = self.client.get("/").json()
        self.assertEqual(root["version"], "2.2.0")
        self.assertEqual(root["transport"], "streamable-http")
        self.assertEqual(root["mcp_endpoint"], "/mcp")
        self.assertEqual(root["sse_endpoint"], "/sse")

    def test_server_card_endpoint_well_known_server_card_json(self):
        resp = self.client.get("/.well-known/mcp/server-card.json")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["serverInfo"]["name"], "mailveri")
        self.assertEqual(data["serverInfo"]["version"], "2.2.0")
        self.assertEqual(data["iconUrl"], "https://mailveri.com/images/logo.png")
        self.assertEqual(data["documentationUrl"], "https://mailveri.com/docs/mcp")
        self.assertEqual(data["transport"]["type"], "streamable-http")
        self.assertEqual(data["transport"]["endpoint"], "/mcp")
        self.assertTrue(data["authentication"]["required"])
        self.assertIn("configSchema", data)
        self.assertIn("apiKey", data["configSchema"]["properties"])
        self.assertEqual(data["configSchema"]["properties"]["apiKey"]["x-from"]["header"], "x-api-key")
        tool_names = [t["name"] for t in data["tools"]]
        self.assertIn("mailveri_verify_email", tool_names)
        self.assertIn("mailveri_get_balance", tool_names)
        self.assertIn("mailveri_download_batch_result", tool_names)
        self.assertIn("mailveri_verify_batch", tool_names)
        self.assertIn("mailveri_get_batch_status", tool_names)
        self.assertIn("mailveri_delete_batch", tool_names)
        for tool_entry in data["tools"]:
            self.assertIn("annotations", tool_entry)
            self.assertIn("readOnlyHint", tool_entry["annotations"])
        import json
        static_card_path = os.path.join(os.path.dirname(__file__), "..", "server-card.json")
        with open(static_card_path, encoding="utf-8") as fh:
            static_card = json.load(fh)
        self.assertEqual(data, static_card)




# ---------------------------------------------------------------------------
# Bounded per-tenant client cache
# ---------------------------------------------------------------------------

class TestTenantClientCache(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from mailveri_mcp.server import TenantClientCache
        self.now = [1000.0]
        self.cache = TenantClientCache(max_size=2, ttl=60.0, clock=lambda: self.now[0])

    async def _call_balance(self, tenant_client, status_code):
        payload = {"error": 0, "credits": 5} if status_code == 200 else {"error": 1, "message": "bad key"}
        with patch("httpx.AsyncClient.request", new_callable=AsyncMock,
                   return_value=_mock_response(status_code, payload)):
            try:
                await tenant_client.get_balance()
            except MailVeriError:
                pass

    async def test_invalid_key_is_never_cached(self):
        c = self.cache.get("bad_key")
        await self._call_balance(c, 401)
        self.assertEqual(len(self.cache), 0)
        self.assertNotIn("bad_key", self.cache)
        self.assertIsNot(self.cache.get("bad_key"), c)

    async def test_authenticated_key_is_cached_and_reused(self):
        c = self.cache.get("good_key")
        self.assertEqual(len(self.cache), 0)  # not cached before the API accepts it
        await self._call_balance(c, 200)
        self.assertIn("good_key", self.cache)
        self.assertIs(self.cache.get("good_key"), c)

    async def test_cache_is_lru_bounded(self):
        for key in ("k1", "k2"):
            await self._call_balance(self.cache.get(key), 200)
        self.cache.get("k1")  # touch k1 so k2 becomes least recently used
        await self._call_balance(self.cache.get("k3"), 200)
        self.assertEqual(len(self.cache), 2)
        self.assertIn("k1", self.cache)
        self.assertIn("k3", self.cache)
        self.assertNotIn("k2", self.cache)

    async def test_entries_expire_after_ttl(self):
        c = self.cache.get("ttl_key")
        await self._call_balance(c, 200)
        self.now[0] += 61.0
        self.assertNotIn("ttl_key", self.cache)
        self.assertIsNot(self.cache.get("ttl_key"), c)
        self.assertEqual(len(self.cache), 0)

    async def test_server_resolves_tenant_clients_through_bounded_cache(self):
        from mailveri_mcp.server import TenantClientCache
        app = create_server(api_key=None)
        self.assertIsInstance(app.tenant_clients, TenantClientCache)


# ---------------------------------------------------------------------------
# v2.0 ToolAnnotations & Streamable HTTP (/mcp) tests
# ---------------------------------------------------------------------------

class TestToolAnnotations(unittest.IsolatedAsyncioTestCase):
    async def test_all_six_tools_declare_accurate_annotations_and_v2_version(self):
        server = create_server(api_key="mock_key")
        self.assertEqual(server._mcp_server.version, "2.2.0")
        tools = {t.name: t for t in await server.list_tools()}

        expected = {
            "mailveri_verify_email": {
                "title": "Verify Single Email",
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": False,
                "openWorldHint": True,
            },
            "mailveri_get_balance": {
                "title": "Check Credit Balance",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            "mailveri_download_batch_result": {
                "title": "Get Batch Results",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "mailveri_verify_batch": {
                "title": "Submit Bulk Verification Batch",
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": False,
                "openWorldHint": True,
            },
            "mailveri_get_batch_status": {
                "title": "Check Batch Verification Status",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": True,
            },
            "mailveri_delete_batch": {
                "title": "Delete Verification Batch",
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": True,
                "openWorldHint": True,
            },
        }
        self.assertEqual(set(tools.keys()), set(expected.keys()))
        for name, exp in expected.items():
            with self.subTest(tool=name):
                ann = tools[name].annotations
                self.assertIsNotNone(ann)
                self.assertEqual(ann.model_dump(exclude_none=True), exp)


class TestStreamableHTTPTransport(unittest.TestCase):
    _MCP_ACCEPT = "application/json, text/event-stream"
    _INIT_PAYLOAD = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "1.0.0"},
        },
    }

    @staticmethod
    def _parse_mcp_response(resp):
        """Parse either SSE-framed (production default) or application/json Streamable HTTP responses."""
        import json

        ctype = resp.headers.get("content-type", "")
        if "text/event-stream" in ctype:
            messages = []
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    raw = line[len("data:"):].strip()
                    if raw:
                        messages.append(json.loads(raw))
            if not messages:
                raise AssertionError(f"No SSE data frames in response: {resp.text!r}")
            return messages[-1]
        return resp.json()

    def test_mcp_missing_and_non_bearer_auth_returns_401(self):
        from mailveri_mcp.server import make_sse_app
        from starlette.testclient import TestClient

        with patch.dict(os.environ, {"MAILVERI_API_KEY": "operator_env_key_must_not_leak"}):
            app = make_sse_app(api_key="operator_cli_key_must_not_leak", require_auth=True)
            with TestClient(app) as client:
                for method in ("GET", "POST", "DELETE"):
                    with self.subTest(method=method):
                        resp = client.request(method, "/mcp")
                        self.assertEqual(resp.status_code, 401)
                        body = resp.json()
                        self.assertEqual(body["error"], 1)
                        self.assertIn("Authorization: Bearer", body["message"])
                        self.assertIn("X-API-Key", body["message"])
                        self.assertNotIn("api_key=", body["message"])

                for bad_auth in ("Basic dXNlcjpwdw==", "Token abc", "Bearer", "xBearer abc"):
                    with self.subTest(bad_auth=bad_auth):
                        resp = client.post(
                            "/mcp",
                            headers={"Authorization": bad_auth, "Accept": self._MCP_ACCEPT},
                            json=self._INIT_PAYLOAD,
                        )
                        self.assertEqual(resp.status_code, 401)

    @patch("httpx.AsyncClient.request")
    def test_mcp_default_sse_framed_stateless_lifecycle_and_tool_call(self, mock_request):
        """Production default (json_response=False, stateless_http=True) streams SSE frames cleanly
        and never accumulates stateful sessions under unvalidated-key floods."""
        import json
        from mailveri_mcp.server import MultiTenantStreamableHTTPApp, make_sse_app
        from starlette.testclient import TestClient

        seen_api_headers = []

        async def _fake_upstream(method, url, **kwargs):
            seen_api_headers.append(dict(kwargs.get("headers") or {}))
            return _mock_response(
                200,
                json_data={"error": 0, "message": "You have 4200 credits", "balance": 4200},
                request_method=method,
                request_url=url,
            )

        mock_request.side_effect = _fake_upstream

        app = make_sse_app(require_auth=True)
        mcp_route = next(r for r in app.routes if getattr(r, "path", None) == "/mcp")
        self.assertIsInstance(mcp_route.endpoint, MultiTenantStreamableHTTPApp)
        self.assertTrue(mcp_route.endpoint.stateless_http)
        mcp_route.endpoint.mcp_app.settings.max_sessions = 2

        with TestClient(app) as client:
            # Stateless default: 6 initialize calls (> max_sessions=2) with random keys all succeed without 503
            for idx in range(6):
                flood_resp = client.post(
                    "/mcp",
                    headers={"Authorization": f"Bearer unvalidated_{idx}", "Accept": self._MCP_ACCEPT},
                    json=self._INIT_PAYLOAD,
                )
                self.assertEqual(flood_resp.status_code, 200)
                self.assertIsNone(flood_resp.headers.get("mcp-session-id"))
                self.assertIn("text/event-stream", flood_resp.headers.get("content-type", ""))

            init_resp = client.post(
                "/mcp",
                headers={"Authorization": "Bearer tenant_alpha_key", "Accept": self._MCP_ACCEPT},
                json=self._INIT_PAYLOAD,
            )
            self.assertEqual(init_resp.status_code, 200)
            init_body = self._parse_mcp_response(init_resp)
            self.assertEqual(init_body["result"]["serverInfo"]["name"], "mailveri")
            self.assertEqual(init_body["result"]["serverInfo"]["version"], "2.2.0")

            list_resp = client.post(
                "/mcp",
                headers={"Authorization": "Bearer tenant_alpha_key", "Accept": self._MCP_ACCEPT},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            self.assertEqual(list_resp.status_code, 200)
            listed_tools = self._parse_mcp_response(list_resp)["result"]["tools"]
            self.assertEqual(len(listed_tools), 6)
            delete_tool = next(t for t in listed_tools if t["name"] == "mailveri_delete_batch")
            self.assertTrue(delete_tool["annotations"]["destructiveHint"])

            call_resp = client.post(
                "/mcp",
                headers={"Authorization": "Bearer tenant_alpha_key", "Accept": self._MCP_ACCEPT},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "mailveri_get_balance", "arguments": {}},
                },
            )
            self.assertEqual(call_resp.status_code, 200)
            self.assertIn("text/event-stream", call_resp.headers.get("content-type", ""))
            tool_payload = json.loads(self._parse_mcp_response(call_resp)["result"]["content"][0]["text"])
            self.assertEqual(tool_payload["balance"], 4200)
            self.assertEqual(seen_api_headers[-1].get("Authorization"), "Bearer tenant_alpha_key")

    @patch("httpx.AsyncClient.request")
    def test_mcp_requires_key_on_every_request_even_when_stateful(self, mock_request):
        """A bare Mcp-Session-Id without an API key is rejected with 401; a cross-tenant key gets 404."""
        import json
        from mailveri_mcp.server import make_sse_app
        from starlette.testclient import TestClient

        seen_auth = []

        async def _fake_upstream(method, url, **kwargs):
            seen_auth.append((kwargs.get("headers") or {}).get("Authorization"))
            return _mock_response(
                200,
                json_data={"error": 0, "message": "You have 99 credits", "balance": 99},
                request_method=method,
                request_url=url,
            )

        mock_request.side_effect = _fake_upstream

        app = make_sse_app(require_auth=True, stateless_http=False)
        with TestClient(app) as client:
            init_resp = client.post(
                "/mcp?api_key=query_tenant_a",
                headers={"Accept": self._MCP_ACCEPT},
                json=self._INIT_PAYLOAD,
            )
            self.assertEqual(init_resp.status_code, 200)
            sid = init_resp.headers["mcp-session-id"]

            # Bare Mcp-Session-Id without an API key is rejected at the 401 gate
            session_only_resp = client.post(
                "/mcp",
                headers={"Mcp-Session-Id": sid, "Accept": self._MCP_ACCEPT},
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "mailveri_get_balance", "arguments": {}},
                },
            )
            self.assertEqual(session_only_resp.status_code, 401)
            self.assertEqual(len(seen_auth), 0)

            # Same tenant resending its query key succeeds
            client.post(
                "/mcp?api_key=query_tenant_a",
                headers={"Mcp-Session-Id": sid, "Accept": self._MCP_ACCEPT},
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            call_resp = client.post(
                "/mcp?api_key=query_tenant_a",
                headers={"Mcp-Session-Id": sid, "Accept": self._MCP_ACCEPT},
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "mailveri_get_balance", "arguments": {}},
                },
            )
            self.assertEqual(call_resp.status_code, 200)
            self.assertEqual(
                json.loads(self._parse_mcp_response(call_resp)["result"]["content"][0]["text"])["balance"],
                99,
            )
            self.assertEqual(seen_auth[-1], "Bearer query_tenant_a")

            # Another tenant presenting their own key against Tenant A's session is rejected (404)
            hijack_resp = client.post(
                "/mcp",
                headers={
                    "Mcp-Session-Id": sid,
                    "Authorization": "Bearer attacker_tenant_b",
                    "Accept": self._MCP_ACCEPT,
                },
                json={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
            )
            self.assertEqual(hijack_resp.status_code, 404)

    @patch("httpx.AsyncClient.request")
    def test_mcp_header_precedence_and_sse_session_isolation(self, mock_request):
        """Gate and tool resolver agree on key precedence, and /mcp ignores SSE session_id query params:
        - Sending both X-API-Key and Authorization: Bearer resolves to X-API-Key end-to-end.
        - Calling /mcp?session_id=<other_sse_session> with Tenant B's Bearer key bills Tenant B, never Tenant A."""
        import json
        from mailveri_mcp.server import get_api_key_from_context, make_sse_app
        from starlette.testclient import TestClient

        seen_auth = []

        async def _fake_upstream(method, url, **kwargs):
            seen_auth.append((kwargs.get("headers") or {}).get("Authorization"))
            return _mock_response(
                200,
                json_data={"error": 0, "message": "You have 77 credits", "balance": 77},
                request_method=method,
                request_url=url,
            )

        mock_request.side_effect = _fake_upstream

        # Unit check on get_api_key_from_context when both X-API-Key and Bearer are present
        mock_ctx = MagicMock()
        mock_req = MagicMock()
        mock_req.scope = None
        mock_req.query_params = {}
        mock_req.headers = {"x-api-key": "k1_from_x_api_key", "authorization": "Bearer k2_gateway_bearer"}
        mock_ctx.request_context.request = mock_req
        self.assertEqual(get_api_key_from_context(mock_ctx), "k1_from_x_api_key")

        app = make_sse_app(require_auth=True, stateless_http=False)
        mcp_route = next(r for r in app.routes if getattr(r, "path", None) == "/mcp")
        # Seed a live SSE session entry belonging to Tenant A
        mcp_route.endpoint.mcp_app.session_api_keys["victim_sse_hex"] = "victim_tenant_a_sse_key"

        with TestClient(app) as client:
            # Stateful session opened with X-API-Key + gateway Bearer uses X-API-Key end-to-end
            both_headers = {
                "X-API-Key": "k1_from_x_api_key",
                "Authorization": "Bearer k2_gateway_bearer",
                "Accept": self._MCP_ACCEPT,
            }
            init_resp = client.post("/mcp", headers=both_headers, json=self._INIT_PAYLOAD)
            self.assertEqual(init_resp.status_code, 200)
            sid = init_resp.headers["mcp-session-id"]

            client.post(
                "/mcp",
                headers={**both_headers, "Mcp-Session-Id": sid},
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            dual_header_resp = client.post(
                "/mcp",
                headers={**both_headers, "Mcp-Session-Id": sid},
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "mailveri_get_balance", "arguments": {}},
                },
            )
            self.assertEqual(dual_header_resp.status_code, 200)
            self.assertEqual(seen_auth[-1], "Bearer k1_from_x_api_key")

            # /mcp?session_id=victim_sse_hex with Tenant B's Bearer key bills Tenant B, never Tenant A
            init_b = client.post(
                "/mcp?session_id=victim_sse_hex",
                headers={"Authorization": "Bearer tenant_b_key", "Accept": self._MCP_ACCEPT},
                json=self._INIT_PAYLOAD,
            )
            self.assertEqual(init_b.status_code, 200)
            sid_b = init_b.headers["mcp-session-id"]
            client.post(
                "/mcp?session_id=victim_sse_hex",
                headers={
                    "Authorization": "Bearer tenant_b_key",
                    "Mcp-Session-Id": sid_b,
                    "Accept": self._MCP_ACCEPT,
                },
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
            isolated_resp = client.post(
                "/mcp?session_id=victim_sse_hex",
                headers={
                    "Authorization": "Bearer tenant_b_key",
                    "Mcp-Session-Id": sid_b,
                    "Accept": self._MCP_ACCEPT,
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "mailveri_get_balance", "arguments": {}},
                },
            )
            self.assertEqual(isolated_resp.status_code, 200)
            self.assertEqual(
                json.loads(self._parse_mcp_response(isolated_resp)["result"]["content"][0]["text"])["balance"],
                77,
            )
            self.assertEqual(seen_auth[-1], "Bearer tenant_b_key")
            self.assertNotIn("Bearer victim_tenant_a_sse_key", seen_auth)

    def test_mcp_self_hosted_mode_enforces_localhost_dns_rebinding_guard(self):
        from mailveri_mcp.server import make_sse_app
        from starlette.testclient import TestClient

        app = make_sse_app(api_key="local_fixed_key", require_auth=False)
        with TestClient(app) as client:
            blocked = client.post(
                "/mcp",
                headers={"Host": "evil.example.com", "Accept": self._MCP_ACCEPT},
                json=self._INIT_PAYLOAD,
            )
            self.assertIn(blocked.status_code, (403, 421))

            allowed = client.post(
                "/mcp",
                headers={"Host": "localhost:8000", "Accept": self._MCP_ACCEPT},
                json=self._INIT_PAYLOAD,
            )
            self.assertEqual(allowed.status_code, 200)

    def test_mcp_ephemeral_fallback_without_lifespan_context(self):
        from mailveri_mcp.server import make_sse_app
        from starlette.testclient import TestClient

        app = make_sse_app(require_auth=True, json_response=True)
        bare_client = TestClient(app)
        resp = bare_client.post(
            "/mcp",
            headers={"X-API-Key": "stateless_key", "Accept": self._MCP_ACCEPT},
            json=self._INIT_PAYLOAD,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["result"]["serverInfo"]["version"], "2.2.0")

    def test_mcp_stateless_get_returns_405_without_hanging(self):
        """Stateless /mcp rejects GET with HTTP 405 (Allow: POST) per MCP 2025-11-25 instead of opening
        an idle SSE stream, while preserving DNS rebinding checks and stateful GET behavior."""
        import anyio
        import httpx
        from mailveri_mcp.server import make_sse_app

        async def _get_bounded(app, url, headers, *, with_lifespan=True):
            with anyio.fail_after(2.0):
                if with_lifespan:
                    async with app.router.lifespan_context(app):
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=app),
                            base_url="http://testserver",
                        ) as client:
                            return await client.get(url, headers=headers)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                ) as client:
                    return await client.get(url, headers=headers)

        hosted_app = make_sse_app(require_auth=True)
        for headers, url in (
            ({"Authorization": "Bearer tenant_key", "Accept": "text/event-stream"}, "/mcp"),
            ({"X-API-Key": "tenant_key", "Accept": "text/event-stream"}, "/mcp"),
            ({"Accept": "text/event-stream"}, "/mcp?api_key=tenant_key"),
            ({"Authorization": "Bearer tenant_key"}, "/mcp"),
        ):
            with self.subTest(url=url, headers=headers):
                resp = anyio.run(lambda h=headers, u=url: _get_bounded(hosted_app, u, h))
                self.assertEqual(resp.status_code, 405)
                self.assertEqual(resp.headers.get("allow"), "POST")
                body = resp.json()
                self.assertEqual(body["jsonrpc"], "2.0")
                self.assertEqual(body["error"]["code"], -32600)
                self.assertIn("Method Not Allowed", body["error"]["message"])

        # Ephemeral fallback (no lifespan context even when stateless_http=False) is also stateless
        ephemeral_app = make_sse_app(require_auth=True, stateless_http=False)
        eph_resp = anyio.run(
            lambda: _get_bounded(
                ephemeral_app,
                "/mcp",
                {"Authorization": "Bearer tenant_key", "Accept": "text/event-stream"},
                with_lifespan=False,
            )
        )
        self.assertEqual(eph_resp.status_code, 405)
        self.assertEqual(eph_resp.headers.get("allow"), "POST")

        # Self-hosted mode keeps localhost DNS rebinding enforcement before returning 405 on GET /mcp
        local_app = make_sse_app(api_key="local_fixed_key", require_auth=False)
        rebind_resp = anyio.run(
            lambda: _get_bounded(
                local_app,
                "/mcp",
                {"Host": "evil.example.com", "Accept": "text/event-stream"},
            )
        )
        self.assertIn(rebind_resp.status_code, (403, 421))
        local_ok = anyio.run(
            lambda: _get_bounded(
                local_app,
                "/mcp",
                {"Host": "localhost:8000", "Accept": "text/event-stream"},
            )
        )
        self.assertEqual(local_ok.status_code, 405)
        self.assertEqual(local_ok.headers.get("allow"), "POST")

        # Stateful mode with active lifespan still delegates GET /mcp to StreamableHTTPSessionManager
        stateful_app = make_sse_app(require_auth=True, stateless_http=False)
        stateful_get = anyio.run(
            lambda: _get_bounded(
                stateful_app,
                "/mcp",
                {"Authorization": "Bearer tenant_key", "Accept": "application/json"},
            )
        )
        self.assertEqual(stateful_get.status_code, 406)

    def test_self_hosted_allowed_hosts_accepts_portless_loopback_and_rejects_external_hosts(self):
        """Self-hosted single-tenant mode (require_auth=False) accepts portless Host headers (localhost,
        127.0.0.1, [::1]) alongside :port variants on /mcp and /sse while rejecting external Host headers."""
        from mailveri_mcp import server as server_mod
        from mailveri_mcp.server import make_sse_app
        from starlette.testclient import TestClient

        class _SseReached(Exception):
            pass

        class _StopSse:
            def __init__(self, *args, **kwargs):
                pass

            async def __call__(self, scope, receive, send):
                raise _SseReached()

        def _contains(exc, kind):
            return isinstance(exc, kind) or any(_contains(e, kind) for e in getattr(exc, "exceptions", ()))

        local_app = make_sse_app(api_key="local_fixed_key", require_auth=False)
        with TestClient(local_app) as client:
            for valid_host in ("localhost", "127.0.0.1", "[::1]", "localhost:8000", "127.0.0.1:8080", "[::1]:9000"):
                with self.subTest(valid_host=valid_host):
                    post_resp = client.post(
                        "/mcp",
                        headers={"Host": valid_host, "Accept": self._MCP_ACCEPT},
                        json=self._INIT_PAYLOAD,
                    )
                    self.assertEqual(post_resp.status_code, 200)
                    get_resp = client.get(
                        "/mcp",
                        headers={"Host": valid_host, "Accept": "text/event-stream"},
                    )
                    self.assertEqual(get_resp.status_code, 405)
                    with patch.object(server_mod, "EventSourceResponse", _StopSse):
                        with self.assertRaises(BaseException) as sse_ctx:
                            client.get("/sse", headers={"Host": valid_host})
                        self.assertTrue(_contains(sse_ctx.exception, _SseReached), repr(sse_ctx.exception))

            for bad_host in ("evil.example.com", "localhost.evil.com", "127.0.0.1.evil.com"):
                with self.subTest(bad_host=bad_host):
                    bad_post = client.post(
                        "/mcp",
                        headers={"Host": bad_host, "Accept": self._MCP_ACCEPT},
                        json=self._INIT_PAYLOAD,
                    )
                    self.assertEqual(bad_post.status_code, 421)
                    with self.assertRaises(ValueError):
                        client.get("/sse", headers={"Host": bad_host})

    def test_hosted_mcp_requires_auth_on_all_methods_with_401(self):
        """Hosted /mcp requires auth on initialize, discovery methods, and tools/call; never uses operator key."""
        from mailveri_mcp.server import OAuthResourceConfig, make_sse_app
        from starlette.testclient import TestClient

        oauth_cfg = OAuthResourceConfig(
            public_base_url="https://mcp.mailveri.com",
            authorization_servers=("https://app.mailveri.com",),
        )
        with patch.dict(os.environ, {"MAILVERI_API_KEY": "operator_env_key_must_not_leak"}):
            app = make_sse_app(
                api_key="operator_cli_key_must_not_leak",
                require_auth=True,
                oauth_config=oauth_cfg,
            )
            with TestClient(app) as client:
                for payload in (
                    self._INIT_PAYLOAD,
                    {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                    {"jsonrpc": "2.0", "id": 4, "method": "prompts/list"},
                    {"jsonrpc": "2.0", "id": 5, "method": "resources/list"},
                    {
                        "jsonrpc": "2.0",
                        "id": 6,
                        "method": "tools/call",
                        "params": {"name": "mailveri_get_balance", "arguments": {}},
                    },
                ):
                    with self.subTest(payload=payload):
                        resp = client.post("/mcp", headers={"Accept": self._MCP_ACCEPT}, json=payload)
                        self.assertEqual(resp.status_code, 401)
                        self.assertEqual(resp.json()["error"], 1)
                        www_auth = resp.headers.get("www-authenticate", "")
                        self.assertIn('realm="mailveri-mcp"', www_auth)
                        self.assertIn(
                            'resource_metadata="https://mcp.mailveri.com/.well-known/oauth-protected-resource/mcp"',
                            www_auth,
                        )
                        self.assertIn('scope="mcp:read mcp:verify mcp:batch"', www_auth)

                self.assertEqual(client.get("/mcp", headers={"Accept": "application/json"}).status_code, 401)
                self.assertEqual(client.delete("/mcp", headers={"Accept": "application/json"}).status_code, 401)

                sse_resp = client.get("/sse")
                self.assertEqual(sse_resp.status_code, 401)
                self.assertIn(
                    'resource_metadata="https://mcp.mailveri.com/.well-known/oauth-protected-resource/sse"',
                    sse_resp.headers.get("www-authenticate", ""),
                )

                self.assertEqual(
                    client.post("/messages/?session_id=nonexistent", json=self._INIT_PAYLOAD).status_code,
                    400,
                )
                self.assertEqual(
                    client.post(f"/messages/?session_id={'0' * 32}", json=self._INIT_PAYLOAD).status_code,
                    404,
                )

            stateful_app = make_sse_app(require_auth=True, stateless_http=False, oauth_config=oauth_cfg)
            with TestClient(stateful_app) as stateful_client:
                resp_st = stateful_client.post(
                    "/mcp",
                    headers={"Accept": self._MCP_ACCEPT},
                    json=self._INIT_PAYLOAD,
                )
                self.assertEqual(resp_st.status_code, 401)
                self.assertIn("resource_metadata=", resp_st.headers.get("www-authenticate", ""))

    def test_hosted_mcp_rejects_malformed_auth_headers_and_empty_query_keys(self):
        """Malformed Authorization / whitespace X-API-Key headers & empty query params always get 401."""
        from mailveri_mcp.server import OAuthResourceConfig, make_sse_app
        from starlette.testclient import TestClient

        oauth_cfg = OAuthResourceConfig(
            public_base_url="https://mcp.mailveri.com",
            authorization_servers=("https://app.mailveri.com",),
        )
        app = make_sse_app(require_auth=True, oauth_config=oauth_cfg)
        with TestClient(app) as client:
            for bad_headers in (
                [("Authorization", ""), ("Accept", self._MCP_ACCEPT)],
                [("Authorization", "Basic dXNlcjpwdw=="), ("Accept", self._MCP_ACCEPT)],
                [("Authorization", "Token abc"), ("Accept", self._MCP_ACCEPT)],
                [("Authorization", "Bearer"), ("Accept", self._MCP_ACCEPT)],
                [("Authorization", "xBearer abc"), ("Accept", self._MCP_ACCEPT)],
                [("Authorization", ""), ("Authorization", "Basic dXNlcjpwdw=="), ("Accept", self._MCP_ACCEPT)],
                [("Authorization", ""), ("Authorization", "Bearer valid_key"), ("Accept", self._MCP_ACCEPT)],
                [("X-API-Key", ""), ("Accept", self._MCP_ACCEPT)],
                [("X-API-Key", "   "), ("Accept", self._MCP_ACCEPT)],
            ):
                with self.subTest(bad_headers=bad_headers):
                    resp = client.post(
                        "/mcp",
                        headers=bad_headers,
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    )
                    self.assertEqual(resp.status_code, 401)
                    self.assertIn("WWW-Authenticate", resp.headers)

            for query_url, extra_headers in (
                ("/mcp?api_key=", {}),
                ("/mcp?api_key=%20", {}),
                ("/mcp?token=", {}),
                ("/mcp?token=%20", {}),
                ("/mcp?api_key=%20", {"Authorization": "Bearer valid_bearer_shadowed"}),
            ):
                with self.subTest(query_url=query_url, extra_headers=extra_headers):
                    resp = client.post(
                        query_url,
                        headers={**extra_headers, "Accept": self._MCP_ACCEPT},
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    )
                    self.assertEqual(resp.status_code, 401)

    @patch("httpx.AsyncClient.request")
    def test_hosted_tools_call_with_empty_scoped_key_never_uses_operator_key(self, mock_request):
        """Defense in depth: hosted tools/call with _mailveri_mcp=True and empty _mailveri_api_key
        never falls back to operator api_key or MAILVERI_API_KEY env var."""
        from contextlib import asynccontextmanager
        import json
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
        from starlette.applications import Starlette
        from starlette.routing import Route
        from starlette.testclient import TestClient

        with patch.dict(os.environ, {"MAILVERI_API_KEY": "operator_env_key_must_not_leak"}):
            mcp_app = create_server(api_key="operator_cli_key_must_not_leak", hosted=True)
            session_mgr = StreamableHTTPSessionManager(app=mcp_app._mcp_server, json_response=True, stateless=True)

            class _BypassedGateApp:
                async def __call__(self, scope, receive, send):
                    injected = dict(scope)
                    injected["_mailveri_mcp"] = True
                    injected["_mailveri_api_key"] = ""
                    await session_mgr.handle_request(injected, receive, send)

            @asynccontextmanager
            async def _lifespan(_app):
                async with session_mgr.run():
                    yield

            test_app = Starlette(routes=[Route("/mcp", endpoint=_BypassedGateApp())], lifespan=_lifespan)
            with TestClient(test_app) as client:
                for tool_name, args in (
                    ("mailveri_get_balance", {}),
                    ("mailveri_verify_email", {"email": "probe@example.com"}),
                ):
                    with self.subTest(tool=tool_name):
                        resp = client.post(
                            "/mcp",
                            headers={"Accept": self._MCP_ACCEPT},
                            json={
                                "jsonrpc": "2.0",
                                "id": 9,
                                "method": "tools/call",
                                "params": {"name": tool_name, "arguments": args},
                            },
                        )
                        self.assertEqual(resp.status_code, 200)
                        tool_res = json.loads(resp.json()["result"]["content"][0]["text"])
                        self.assertEqual(tool_res["error"], 1)
                        self.assertIn("Missing MailVeri API Key", tool_res["message"])

        mock_request.assert_not_called()


class TestOAuth21ResourceServer(unittest.TestCase):
    """Tests for RFC 9728 Protected Resource Metadata, OAuth Bearer verification, scopes, CORS & server card."""

    _MCP_ACCEPT = "application/json, text/event-stream"
    _INIT_PAYLOAD = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "1.0"},
        },
    }

    @staticmethod
    def _parse_mcp_response(resp):
        import json

        ct = (resp.headers.get("content-type") or "").lower()
        if "application/json" in ct:
            return resp.json()
        for line in resp.text.splitlines():
            if line.startswith("data: "):
                return json.loads(line[6:])
        raise AssertionError(f"Unexpected MCP response: status={resp.status_code} body={resp.text!r}")

    def test_rfc9728_prm_server_card_and_cors_expose_www_authenticate(self):
        from mailveri_mcp.server import OAuthResourceConfig, make_sse_app
        from starlette.testclient import TestClient

        oauth_cfg = OAuthResourceConfig(
            public_base_url="https://mcp.mailveri.com",
            authorization_servers=("https://app.mailveri.com",),
        )
        app = make_sse_app(require_auth=True, oauth_config=oauth_cfg)
        with TestClient(app) as client:
            for path, expected_resource in (
                ("/.well-known/oauth-protected-resource", "https://mcp.mailveri.com"),
                ("/.well-known/oauth-protected-resource/mcp", "https://mcp.mailveri.com/mcp"),
                ("/.well-known/oauth-protected-resource/sse", "https://mcp.mailveri.com/sse"),
            ):
                with self.subTest(path=path):
                    resp = client.get(path)
                    self.assertEqual(resp.status_code, 200)
                    data = resp.json()
                    self.assertEqual(data["resource"], expected_resource)
                    self.assertEqual(data["authorization_servers"], ["https://app.mailveri.com"])
                    self.assertEqual(data["scopes_supported"], ["mcp:read", "mcp:verify", "mcp:batch"])
                    self.assertEqual(data["bearer_methods_supported"], ["header"])

            card_resp = client.get("/.well-known/mcp/server-card.json")
            self.assertEqual(card_resp.status_code, 200)
            card = card_resp.json()
            self.assertEqual(card["authentication"]["schemes"][0], "oauth2")

            preflight = client.options(
                "/mcp",
                headers={
                    "Origin": "https://claude.ai",
                    "Access-Control-Request-Method": "POST",
                },
            )
            self.assertEqual(preflight.status_code, 200)

            cors_401 = client.post(
                "/mcp",
                headers={"Origin": "https://claude.ai", "Accept": self._MCP_ACCEPT},
                json=self._INIT_PAYLOAD,
            )
            self.assertEqual(cors_401.status_code, 401)
            expose = cors_401.headers.get("access-control-expose-headers", "")
            self.assertIn("WWW-Authenticate", expose)
            self.assertIn("Mcp-Session-Id", expose)
            self.assertIn("MCP-Protocol-Version", expose)

    @patch("httpx.AsyncClient.request")
    def test_oauth_verifier_token_scope_enforcement_and_api_key_compat(self, mock_http):
        from mailveri_mcp import server as server_mod
        from mailveri_mcp.server import OAuthResourceConfig, OAuthVerifyResult, make_sse_app
        from starlette.testclient import TestClient

        async def _fake_httpx(method, url, **kwargs):
            if "get-balance" in str(url):
                return _mock_response(200, json_data={"error": 0, "balance": 777}, request_url=str(url))
            return _mock_response(
                200,
                json_data={"error": 0, "status": "VALID", "credits_used": 1, "balance": 776},
                request_method=method,
                request_url=str(url),
            )

        mock_http.side_effect = _fake_httpx

        tokens = {
            "mvo_at_read_only_12345678901234567890": ("mcp:read",),
            "mvo_at_full_access_12345678901234567890": ("mcp:read", "mcp:verify", "mcp:batch"),
        }
        verifier_calls = []

        async def _verifier(raw_token, required_scopes, resource_url):
            verifier_calls.append((raw_token, required_scopes, resource_url))
            granted = tokens.get(raw_token)
            if granted is None:
                return OAuthVerifyResult(valid=False, error="invalid_token", error_description="Expired or revoked token")
            missing = tuple(s for s in required_scopes if s not in granted)
            if missing:
                return OAuthVerifyResult(
                    valid=False,
                    client_id="mvo_cid_test",
                    scopes=granted,
                    error="insufficient_scope",
                    error_description="Insufficient scope",
                    missing_scopes=missing,
                )
            return OAuthVerifyResult(valid=True, client_id="mvo_cid_test", scopes=granted)

        oauth_cfg = OAuthResourceConfig(
            public_base_url="https://mcp.mailveri.com",
            authorization_servers=("https://app.mailveri.com",),
        )
        app = make_sse_app(
            require_auth=True,
            json_response=True,
            oauth_config=oauth_cfg,
            oauth_verifier=_verifier,
        )

        with TestClient(app) as client:
            # 1. Invalid OAuth token rejected with 401 + error="invalid_token"
            bad_tok = client.post(
                "/mcp",
                headers={"Authorization": "Bearer mvo_at_bad_token_12345678901234567890", "Accept": self._MCP_ACCEPT},
                json=self._INIT_PAYLOAD,
            )
            self.assertEqual(bad_tok.status_code, 401)
            self.assertIn('error="invalid_token"', bad_tok.headers.get("www-authenticate", ""))

            # 2. mvo_at_ passed in query param or X-API-Key is rejected immediately with 401
            for bad_src_resp in (
                client.post(
                    "/mcp?api_key=mvo_at_read_only_12345678901234567890",
                    headers={"Accept": self._MCP_ACCEPT},
                    json=self._INIT_PAYLOAD,
                ),
                client.post(
                    "/mcp?token=mvo_at_read_only_12345678901234567890",
                    headers={"Accept": self._MCP_ACCEPT},
                    json=self._INIT_PAYLOAD,
                ),
                client.post(
                    "/mcp",
                    headers={"X-API-Key": "mvo_at_read_only_12345678901234567890", "Accept": self._MCP_ACCEPT},
                    json=self._INIT_PAYLOAD,
                ),
                client.get("/sse?api_key=mvo_at_read_only_12345678901234567890"),
            ):
                self.assertEqual(bad_src_resp.status_code, 401)
                self.assertIn('error="invalid_request"', bad_src_resp.headers.get("www-authenticate", ""))

            # 3. Valid OAuth read-only token succeeds on initialize + mailveri_get_balance
            read_hdr = {"Authorization": "Bearer mvo_at_read_only_12345678901234567890", "Accept": self._MCP_ACCEPT}
            init_r = client.post("/mcp", headers=read_hdr, json=self._INIT_PAYLOAD)
            self.assertEqual(init_r.status_code, 200)
            self.assertEqual(verifier_calls[-1][2], "https://mcp.mailveri.com/mcp")

            bal_r = client.post(
                "/mcp",
                headers=read_hdr,
                json={"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "mailveri_get_balance", "arguments": {}}},
            )
            self.assertEqual(bal_r.status_code, 200)
            self.assertEqual(self._parse_mcp_response(bal_r)["result"]["isError"], False)

            # 4. Missing scope on single tools/call and batch tools/call returns 403 + insufficient_scope
            ver_r = client.post(
                "/mcp",
                headers=read_hdr,
                json={
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {"name": "mailveri_verify_email", "arguments": {"email": "a@example.com"}},
                },
            )
            self.assertEqual(ver_r.status_code, 403)
            self.assertIn('error="insufficient_scope"', ver_r.headers.get("www-authenticate", ""))
            self.assertIn('scope="mcp:verify"', ver_r.headers.get("www-authenticate", ""))

            batch_r = client.post(
                "/mcp",
                headers=read_hdr,
                json=[
                    {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "mailveri_get_balance", "arguments": {}}},
                    {"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "mailveri_delete_batch", "arguments": {"job_id": "abc"}}},
                ],
            )
            self.assertEqual(batch_r.status_code, 403)
            self.assertIn('scope="mcp:batch"', batch_r.headers.get("www-authenticate", ""))

            # 5. Full OAuth token executes verify_email cleanly
            full_r = client.post(
                "/mcp",
                headers={"Authorization": "Bearer mvo_at_full_access_12345678901234567890", "Accept": self._MCP_ACCEPT},
                json={
                    "jsonrpc": "2.0",
                    "id": 14,
                    "method": "tools/call",
                    "params": {"name": "mailveri_verify_email", "arguments": {"email": "ok@example.com"}},
                },
            )
            self.assertEqual(full_r.status_code, 200)

            # 6. /sse validates OAuth Bearer tokens via verifier before stream opens
            sse_bad = client.get("/sse", headers={"Authorization": "Bearer mvo_at_bad_token_12345678901234567890"})
            self.assertEqual(sse_bad.status_code, 401)
            self.assertIn('error="invalid_token"', sse_bad.headers.get("www-authenticate", ""))

            class _StopSse(Exception):
                pass

            class _FakeEventSource:
                def __init__(self, *args, **kwargs):
                    pass

                async def __call__(self, scope, receive, send):
                    raise _StopSse()

            def _has_stop(exc):
                return isinstance(exc, _StopSse) or any(_has_stop(e) for e in getattr(exc, "exceptions", ()))

            with patch.object(server_mod, "EventSourceResponse", _FakeEventSource):
                with self.assertRaises(BaseException) as ctx:
                    client.get("/sse", headers={"Authorization": "Bearer mvo_at_read_only_12345678901234567890"})
                self.assertTrue(_has_stop(ctx.exception))

            # 7. Legacy API keys bypass oauth_verifier and work across Bearer, X-API-Key, and ?api_key=
            calls_before = len(verifier_calls)
            for hdr in (
                {"Authorization": "Bearer mv_legacy_key_12345678901234567890"},
                {"X-API-Key": "mv_legacy_key_12345678901234567890"},
            ):
                legacy_r = client.post("/mcp", headers={**hdr, "Accept": self._MCP_ACCEPT}, json=self._INIT_PAYLOAD)
                self.assertEqual(legacy_r.status_code, 200)
            legacy_q = client.post(
                "/mcp?api_key=mv_legacy_key_12345678901234567890",
                headers={"Accept": self._MCP_ACCEPT},
                json=self._INIT_PAYLOAD,
            )
            self.assertEqual(legacy_q.status_code, 200)
            self.assertEqual(len(verifier_calls), calls_before)

    def test_oauth_oversized_post_body_returns_413(self):
        from mailveri_mcp.server import OAuthResourceConfig, OAuthVerifyResult, make_sse_app
        from starlette.testclient import TestClient

        async def _ok_verifier(tok, req_scopes, res_url):
            return OAuthVerifyResult(valid=True, client_id="c1", scopes=("mcp:read",))

        app = make_sse_app(
            require_auth=True,
            oauth_config=OAuthResourceConfig("https://mcp.mailveri.com", ("https://app.mailveri.com",)),
            oauth_verifier=_ok_verifier,
        )
        mcp_route = next(r for r in app.routes if getattr(r, "path", None) == "/mcp")
        mcp_route.endpoint.mcp_app.settings.max_request_body_size = 128

        with TestClient(app) as client:
            resp = client.post(
                "/mcp",
                headers={"Authorization": "Bearer mvo_at_valid_len_12345678901234567890", "Accept": self._MCP_ACCEPT},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"pad": "x" * 300}},
            )
            self.assertEqual(resp.status_code, 413)

    def test_oauth_principal_is_per_token_hash_even_for_same_client_id(self):
        """OAuth callers sharing client_id still get distinct per-token sha256 AuthenticatedUser client_ids."""
        from contextlib import asynccontextmanager
        import hashlib
        from mcp.server.fastmcp import Context, FastMCP
        from starlette.applications import Starlette
        from starlette.routing import Route
        from starlette.testclient import TestClient
        from mailveri_mcp.server import MultiTenantStreamableHTTPApp, OAuthResourceConfig, OAuthVerifyResult

        seen_principals = []

        async def _shared_client_verifier(tok, req_scopes, res_url):
            return OAuthVerifyResult(valid=True, client_id="mvo_cid_shared_app", scopes=("mcp:read",))

        dummy = FastMCP("test")

        @dummy.tool()
        def whoami(ctx: Context = None) -> str:
            auth_user = ctx.request_context.request.scope.get("user")
            seen_principals.append(auth_user.access_token.client_id if auth_user else None)
            return "ok"

        http_app = MultiTenantStreamableHTTPApp(
            dummy,
            require_auth=True,
            json_response=True,
            stateless_http=True,
            oauth_config=OAuthResourceConfig("https://mcp.mailveri.com", ("https://app.mailveri.com",)),
            oauth_verifier=_shared_client_verifier,
        )

        @asynccontextmanager
        async def _lifespan(_app):
            async with http_app.run():
                yield

        starlette_app = Starlette(routes=[Route("/mcp", endpoint=http_app)], lifespan=_lifespan)

        with TestClient(starlette_app) as client:
            tok_a = "mvo_at_user_alpha_token_1234567890123456"
            tok_b = "mvo_at_user_beta_token_12345678901234567"
            for tok in (tok_a, tok_b):
                r = client.post(
                    "/mcp",
                    headers={"Authorization": f"Bearer {tok}", "Accept": self._MCP_ACCEPT},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "whoami", "arguments": {}}},
                )
                self.assertEqual(r.status_code, 200)

        self.assertEqual(
            seen_principals,
            [
                hashlib.sha256(tok_a.encode("utf-8")).hexdigest(),
                hashlib.sha256(tok_b.encode("utf-8")).hexdigest(),
            ],
        )
        self.assertNotEqual(seen_principals[0], seen_principals[1])
