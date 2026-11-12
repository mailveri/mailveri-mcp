import argparse
from collections import OrderedDict
from contextlib import asynccontextmanager
import hashlib
import logging
import os
import time
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote
from uuid import uuid4

import anyio
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.sse import (
    AuthenticatedUser,
    SseServerTransport,
    TransportSecuritySettings,
    authorization_context,
)
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecurityMiddleware
from mcp.types import LATEST_PROTOCOL_VERSION, ToolAnnotations
from sse_starlette.sse import EventSourceResponse
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.types import Receive, Scope, Send

from mailveri_mcp import __version__
from mailveri_mcp.client import MailVeriClient, MailVeriError

logger = logging.getLogger("mailveri_mcp.server")


def bearer_token(authorization: Optional[str]) -> str:
    """Token from an `Authorization: Bearer <token>` header (scheme is case-insensitive).

    Any other scheme (e.g. `Basic ...`) or a malformed header yields "" so it never counts as an API key.
    """
    scheme, _, token = (authorization or "").strip().partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def extract_request_api_key(request: Any) -> Optional[str]:
    """Extract MailVeri API key from ?api_key= / ?token= (retained for legacy SSE client configs),
    X-API-Key, or Authorization: Bearer header."""
    qp = getattr(request, "query_params", {}) or {}
    if qp.get("api_key"):
        return qp["api_key"].strip() or None
    if qp.get("token"):
        return qp["token"].strip() or None
    headers = getattr(request, "headers", {}) or {}
    if headers.get("x-api-key"):
        return headers["x-api-key"].strip() or None
    token = bearer_token(headers.get("authorization"))
    return token or None


def get_api_key_from_context(
    ctx: Optional[Context], default_key: Optional[str] = None, env_fallback: bool = True
) -> Optional[str]:
    """Extracts client API key from FastMCP request context, query params, headers, or SSE session mapping."""
    if ctx is not None:
        try:
            req_ctx = ctx.request_context
            req = getattr(req_ctx, "request", None)
            if req is not None:
                # 0. On /mcp, always use the exact key authenticated by the ASGI gate
                scope = getattr(req, "scope", None)
                if isinstance(scope, dict) and scope.get("_mailveri_mcp"):
                    scoped_key = scope.get("_mailveri_api_key")
                    if isinstance(scoped_key, str) and scoped_key:
                        return scoped_key
                    if not env_fallback:
                        return default_key
                    return default_key or os.environ.get("MAILVERI_API_KEY")

                # 1. Unified direct request extraction (?api_key=, ?token=, X-API-Key, Bearer)
                direct_key = extract_request_api_key(req)
                if direct_key:
                    return direct_key

                # 2. Check session_id in query_params against SSE session_api_keys mapping (/messages/ only)
                qp = getattr(req, "query_params", {}) or {}
                session_id = qp.get("session_id")
                if session_id:
                    fastmcp_app = getattr(ctx, "fastmcp", None)
                    if fastmcp_app and hasattr(fastmcp_app, "session_api_keys"):
                        mapped_key = fastmcp_app.session_api_keys.get(session_id)
                        if mapped_key:
                            return mapped_key.strip()
        except (ValueError, LookupError):
            pass

    if not env_fallback:
        return default_key
    return default_key or os.environ.get("MAILVERI_API_KEY")


class TenantClientCache:
    """LRU + TTL cache of per-tenant MailVeriClient instances.

    A key is cached only after the MailVeri API accepted it (first non-401/403 response), so
    random or revoked keys never occupy memory. Entries expire after `ttl` seconds and the
    least recently used entry is evicted beyond `max_size`.
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        max_size: int = 512,
        ttl: float = 900.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.base_url = base_url
        self.max_size = max_size
        self.ttl = ttl
        self._clock = clock
        self._entries: "OrderedDict[str, tuple[MailVeriClient, float]]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, key: str) -> bool:
        entry = self._entries.get(key)
        return entry is not None and entry[1] > self._clock()

    def get(self, key: str) -> MailVeriClient:
        entry = self._entries.get(key)
        if entry is not None:
            cached, expires_at = entry
            if expires_at > self._clock():
                self._entries.move_to_end(key)
                return cached
            del self._entries[key]
        fresh = MailVeriClient(api_key=key, base_url=self.base_url)
        fresh.on_authenticated = lambda c: self._store(key, c)
        return fresh

    def _store(self, key: str, tenant_client: MailVeriClient) -> None:
        self._entries[key] = (tenant_client, self._clock() + self.ttl)
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_size:
            self._entries.popitem(last=False)


class MultiTenantSseServerTransport(SseServerTransport):
    """SseServerTransport that associates client sessions with their MailVeri API key."""

    def __init__(self, *args, require_auth: bool = True, fallback_api_key: Optional[str] = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.require_auth = require_auth
        self.fallback_api_key = fallback_api_key
        self.session_api_keys: dict[str, str] = {}

    @asynccontextmanager
    async def connect_sse(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            logger.error("connect_sse received non-HTTP request")
            raise ValueError("connect_sse can only handle HTTP requests")

        request = Request(scope, receive)
        error_response = await self._security.validate_request(request, is_post=False)
        if error_response:
            await error_response(scope, receive, send)
            raise ValueError("Request validation failed")

        # Resolve key from ?api_key= / ?token= (retained for legacy SSE client compatibility),
        # X-API-Key, or Authorization: Bearer (only Bearer is accepted for Authorization), then single-tenant fallback.
        api_key = (
            extract_request_api_key(request)
            or self.fallback_api_key
            or (None if self.require_auth else os.environ.get("MAILVERI_API_KEY"))
        )

        read_stream_writer, read_stream = anyio.create_memory_object_stream(0)
        write_stream, write_stream_reader = anyio.create_memory_object_stream(0)

        session_id = uuid4()
        user = scope.get("user")
        if isinstance(user, AuthenticatedUser):
            self._session_owners[session_id] = authorization_context(user)
        self._read_stream_writers[session_id] = read_stream_writer

        if api_key:
            self.session_api_keys[session_id.hex] = api_key

        root_path = scope.get("root_path", "")
        full_message_path_for_client = root_path.rstrip("/") + self._endpoint
        client_post_uri_data = f"{quote(full_message_path_for_client)}?session_id={session_id.hex}"

        sse_stream_writer, sse_stream_reader = anyio.create_memory_object_stream[dict[str, Any]](0)

        async def sse_writer():
            async with sse_stream_writer, write_stream_reader:
                await sse_stream_writer.send({"event": "endpoint", "data": client_post_uri_data})
                async for session_message in write_stream_reader:
                    await sse_stream_writer.send(
                        {
                            "event": "message",
                            "data": session_message.message.model_dump_json(by_alias=True, exclude_none=True),
                        }
                    )

        try:
            async with anyio.create_task_group() as tg:
                async def response_wrapper(scope: Scope, receive: Receive, send: Send):
                    await EventSourceResponse(content=sse_stream_reader, data_sender_callable=sse_writer)(
                        scope, receive, send
                    )
                    await read_stream_writer.aclose()
                    await write_stream_reader.aclose()
                    await sse_stream_reader.aclose()

                tg.start_soon(response_wrapper, scope, receive, send)
                yield (read_stream, write_stream)
        finally:
            self._read_stream_writers.pop(session_id, None)
            self._session_owners.pop(session_id, None)
            self.session_api_keys.pop(session_id.hex, None)


class MultiTenantStreamableHTTPApp:
    """Multi-tenant ASGI handler for MCP Streamable HTTP (/mcp).

    Runs stateless by default so unvalidated keys cannot exhaust a stateful session pool,
    requires the caller's API key on every request (never inheriting credentials from
    Mcp-Session-Id alone), and passes the gate-authenticated key directly in the ASGI scope
    so tool execution always bills the exact principal that passed the gate.
    """

    def __init__(
        self,
        mcp_app: FastMCP,
        *,
        require_auth: bool = True,
        fallback_api_key: Optional[str] = None,
        security_settings: Optional[TransportSecuritySettings] = None,
        json_response: bool = False,
        stateless_http: bool = True,
    ):
        self.mcp_app = mcp_app
        self.require_auth = require_auth
        self.fallback_api_key = fallback_api_key
        self.security_settings = security_settings
        self._security = TransportSecurityMiddleware(security_settings)
        self.json_response = json_response
        self.stateless_http = stateless_http
        self._active_manager: Optional[StreamableHTTPSessionManager] = None

    def _new_manager(self, *, stateless: Optional[bool] = None) -> StreamableHTTPSessionManager:
        is_stateless = self.stateless_http if stateless is None else stateless
        return StreamableHTTPSessionManager(
            app=self.mcp_app._mcp_server,
            event_store=self.mcp_app._event_store,
            retry_interval=self.mcp_app._retry_interval,
            json_response=self.json_response,
            stateless=is_stateless,
            security_settings=self.security_settings,
            max_request_body_size=self.mcp_app.settings.max_request_body_size,
            session_idle_timeout=self.mcp_app.settings.session_idle_timeout,
            max_sessions=self.mcp_app.settings.max_sessions,
        )

    @asynccontextmanager
    async def run(self):
        manager = self._new_manager()
        self._active_manager = manager
        try:
            async with manager.run():
                yield
        finally:
            self._active_manager = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return

        request = Request(scope, receive)
        explicit_key = extract_request_api_key(request)
        auth_header = request.headers.get("authorization")
        has_invalid_auth_header = bool(auth_header and not bearer_token(auth_header))

        key = (
            explicit_key
            or self.fallback_api_key
            or (None if self.require_auth else os.environ.get("MAILVERI_API_KEY"))
        )

        if self.require_auth and (not key or (has_invalid_auth_header and not explicit_key)):
            response = JSONResponse(
                {
                    "error": 1,
                    "message": (
                        "MailVeri API key is required. Send Header 'Authorization: Bearer YOUR_API_KEY' "
                        "or 'X-API-Key: YOUR_API_KEY' when connecting to /mcp."
                    ),
                },
                status_code=401,
            )
            await response(scope, receive, send)
            return

        if (self.stateless_http or self._active_manager is None) and request.method == "GET":
            error_response = await self._security.validate_request(request, is_post=False)
            if error_response is not None:
                await error_response(scope, receive, send)
                return
            response = JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": "server-error",
                    "error": {
                        "code": -32600,
                        "message": (
                            "Method Not Allowed: Stateless Streamable HTTP endpoint "
                            "does not offer a standalone GET SSE stream"
                        ),
                    },
                },
                status_code=405,
                headers={"Allow": "POST"},
            )
            await response(scope, receive, send)
            return

        call_scope = dict(scope)
        call_scope["_mailveri_mcp"] = True
        call_scope["_mailveri_api_key"] = key
        if key:
            principal_id = hashlib.sha256(key.encode("utf-8")).hexdigest()
            call_scope["user"] = AuthenticatedUser(
                AccessToken(token="redacted", client_id=principal_id, scopes=[])
            )

        if self._active_manager is not None:
            await self._active_manager.handle_request(call_scope, receive, send)
        else:
            ephemeral = self._new_manager(stateless=True)
            async with ephemeral.run():
                await ephemeral.handle_request(call_scope, receive, send)


def create_server(
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    hosted: bool = False,
) -> FastMCP:
    """Factory function creating the MailVeri MCP Server instance.

    hosted=True (multi-tenant HTTP/SSE with required auth): every call is billed to the caller's own
    key. The operator key / MAILVERI_API_KEY env is never used as a fallback, otherwise anonymous
    callers would spend that account's credits.
    """
    server_kwargs = {
        "name": "mailveri",
        "instructions": (
            "MailVeri Email Verification Server. "
            "Use these tools to verify single email addresses, check credit balance, "
            "and manage bulk email verification jobs."
        ),
    }

    app = FastMCP(**server_kwargs)
    app._mcp_server.version = __version__
    if hosted:
        api_key = None
    client = MailVeriClient(api_key=api_key, base_url=base_url, env_fallback=not hosted)

    # Bounded per-tenant client cache; only keys the API accepted are kept
    tenant_clients = TenantClientCache(base_url=base_url)
    app.tenant_clients = tenant_clients

    def _resolve_client(ctx: Optional[Context]) -> MailVeriClient:
        resolved_key = get_api_key_from_context(ctx, default_key=api_key, env_fallback=not hosted)
        if not resolved_key or resolved_key == client.api_key:
            return client
        return tenant_clients.get(resolved_key)

    @app.tool(
        annotations=ToolAnnotations(
            title="Verify Single Email",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=True,
        )
    )
    async def mailveri_verify_email(email: str, ctx: Context = None) -> Dict[str, Any]:
        """Verify a single email address using MailVeri.

        Returns deliverability status:
        - VALID: Mailbox exists and can receive emails
        - INVALID: Mailbox does not exist, disabled, or syntax error
        - DISPOSABLE: Temporary / throwaway email address
        - ROLE_ACCOUNT: Verified deliverable role address (e.g. admin@, support@, info@, contact@) — only returned after confirming the mailbox is VALID and not catch-all
        - CATCH_ALL: Domain accepts all incoming emails
        - FULL_INBOX: Mailbox is full
        - UNKNOWN: Mail server could not be reached or timed out (0 credits charged)

        Also returns credits_used (1 on conclusive verdicts, 0 on UNKNOWN),
        quality_score (0-100), is_forwarding, and remaining credit balance.
        Daily-quota accounts also get daily_limit and daily_remaining; a billed
        check is taken from the daily quota first, so balance may not change.

        Rate limit: 10 requests per second (up to 5 checks at a time).
        """
        c = _resolve_client(ctx)
        try:
            return await c.verify_email(email)
        except ValueError as e:
            return {"error": 1, "message": str(e), "email": email}
        except MailVeriError as e:
            return {"error": 1, "message": str(e), "email": email}
        except Exception:
            return {"error": 1, "message": "An internal error occurred. Please try again.", "email": email}

    @app.tool(
        annotations=ToolAnnotations(
            title="Check Credit Balance",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        )
    )
    async def mailveri_get_balance(ctx: Context = None) -> Dict[str, Any]:
        """Check your current verification credit balance on MailVeri.

        Returns the number of remaining credits available for verification.
        Accounts with a daily verification quota also get daily_limit,
        daily_remaining and daily_used (verifications left today).
        """
        c = _resolve_client(ctx)
        try:
            return await c.get_balance()
        except MailVeriError as e:
            return {"error": 1, "message": str(e)}
        except Exception:
            return {"error": 1, "message": "An internal error occurred. Please try again."}

    @app.tool(
        annotations=ToolAnnotations(
            title="Get Batch Result Download URL",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        )
    )
    async def mailveri_download_batch_result(
        job_id: str,
        format: Optional[str] = None,
        status: Optional[str] = None,
        columns: Optional[str] = None,
        ctx: Context = None,
    ) -> Dict[str, Any]:
        """Get download URL for completed batch verification results.

        Supports downloading the full ZIP archive or custom filtered CSV files.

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
        """
        c = _resolve_client(ctx)
        try:
            return await c.download_batch_result(
                job_id,
                format=format,
                status=status,
                columns=columns,
            )
        except ValueError as e:
            return {"error": 1, "message": str(e), "job_id": job_id}
        except MailVeriError as e:
            return {"error": 1, "message": str(e), "job_id": job_id}
        except Exception:
            return {"error": 1, "message": "An internal error occurred. Please try again.", "job_id": job_id}

    @app.tool(
        annotations=ToolAnnotations(
            title="Submit Bulk Verification Batch",
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=True,
        )
    )
    async def mailveri_verify_batch(emails: List[str], filename: str = "batch.csv", ctx: Context = None) -> Dict[str, Any]:
        """Submit a list of emails for bulk verification (minimum 2 unique emails).

        The list is queued on MailVeri's backend for asynchronous distributed verification.
        Returns a job ID that can be tracked with mailveri_get_batch_status.
        """
        c = _resolve_client(ctx)
        try:
            return await c.verify_batch(emails, filename=filename)
        except ValueError as e:
            return {"error": 1, "message": str(e)}
        except MailVeriError as e:
            return {"error": 1, "message": str(e)}
        except Exception:
            return {"error": 1, "message": "An internal error occurred. Please try again."}

    @app.tool(
        annotations=ToolAnnotations(
            title="Check Batch Verification Status",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        )
    )
    async def mailveri_get_batch_status(job_id: str, ctx: Context = None) -> Dict[str, Any]:
        """Check progress and status of an ongoing bulk email verification job.

        Returns percent completion (0 - 100%), current status (QUEUED, PROCESSING, DONE, CANCELED, MERGED),
        and a secure download link for results when complete.
        """
        c = _resolve_client(ctx)
        try:
            return await c.get_batch_status(job_id)
        except ValueError as e:
            return {"error": 1, "message": str(e), "job_id": job_id}
        except MailVeriError as e:
            return {"error": 1, "message": str(e), "job_id": job_id}
        except Exception:
            return {"error": 1, "message": "An internal error occurred. Please try again.", "job_id": job_id}

    @app.tool(
        annotations=ToolAnnotations(
            title="Delete Verification Batch",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=True,
            openWorldHint=True,
        )
    )
    async def mailveri_delete_batch(job_id: str, ctx: Context = None) -> Dict[str, Any]:
        """Delete a finished or canceled bulk email verification job from your account.

        A job that is still queued or processing cannot be deleted (the API rejects it):
        wait for it to finish, or cancel it from the MailVeri dashboard first.
        """
        c = _resolve_client(ctx)
        try:
            return await c.delete_batch(job_id)
        except ValueError as e:
            return {"error": 1, "message": str(e), "job_id": job_id}
        except MailVeriError as e:
            return {"error": 1, "message": str(e), "job_id": job_id}
        except Exception:
            return {"error": 1, "message": "An internal error occurred. Please try again.", "job_id": job_id}

    return app


async def generate_server_card(app: FastMCP, base_url: Optional[str] = None) -> Dict[str, Any]:
    """Generates SEP-1649 and Smithery.ai compliant MCP Server Card metadata."""
    tools = await app.list_tools()
    serialized_tools: List[Dict[str, Any]] = []
    for t in tools:
        entry: Dict[str, Any] = {
            "name": t.name,
            "description": t.description,
            "inputSchema": t.inputSchema,
        }
        if t.annotations is not None:
            entry["annotations"] = t.annotations.model_dump(exclude_none=True)
        serialized_tools.append(entry)

    return {
        "$schema": "https://static.modelcontextprotocol.io/schemas/mcp-server-card/v1.json",
        "version": "1.0",
        "protocolVersion": LATEST_PROTOCOL_VERSION,
        "serverInfo": {
            "name": "mailveri",
            "title": "MailVeri Email Verification",
            "version": __version__,
        },
        "description": (
            "MailVeri Email Verification MCP Server. Real-time deliverability checks, "
            "credit balance queries, and bulk email verification."
        ),
        "iconUrl": "https://mailveri.com/images/logo.png",
        "documentationUrl": "https://mailveri.com/docs/mcp/",
        "transport": {
            "type": "streamable-http",
            "endpoint": "/mcp",
        },
        "capabilities": {
            "tools": {"listChanged": False},
            "resources": {"subscribe": False, "listChanged": False},
            "prompts": {"listChanged": False},
        },
        "authentication": {
            "required": True,
            "schemes": ["apiKey", "bearer", "custom"],
        },
        "configSchema": {
            "type": "object",
            "properties": {
                "apiKey": {
                    "type": "string",
                    "title": "API Key",
                    "description": "Your MailVeri API Key from https://app.mailveri.com/api-keys/",
                    "x-from": {
                        "header": "x-api-key"
                    },
                }
            },
            "required": ["apiKey"],
        },
        "tools": serialized_tools,
        "resources": [],
        "prompts": [],
    }


def make_sse_app(
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    require_auth: bool = True,
    mount_path: str = "/",
    sse_path: str = "/sse",
    message_path: str = "/messages/",
    mcp_path: str = "/mcp",
    json_response: bool = False,
    stateless_http: bool = True,
) -> Starlette:
    """Creates a multi-tenant Starlette ASGI application serving Streamable HTTP (/mcp) and SSE (/sse)."""
    if require_auth and api_key:
        logger.warning("Ignoring fallback api_key in hosted require_auth mode: callers must send their own key")
    if require_auth:
        api_key = None
    app = create_server(api_key=api_key, base_url=base_url, hosted=require_auth)

    normalized_message_endpoint = app._normalize_path(mount_path, message_path)
    if require_auth:
        security_settings = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    else:
        security_settings = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[
                "127.0.0.1",
                "127.0.0.1:*",
                "localhost",
                "localhost:*",
                "[::1]",
                "[::1]:*",
                "testserver",
            ],
        )
    transport = MultiTenantSseServerTransport(
        normalized_message_endpoint,
        require_auth=require_auth,
        fallback_api_key=api_key,
        security_settings=security_settings,
        max_request_body_size=app.settings.max_request_body_size,
    )
    streamable_http_app = MultiTenantStreamableHTTPApp(
        app,
        require_auth=require_auth,
        fallback_api_key=api_key,
        security_settings=security_settings,
        json_response=json_response,
        stateless_http=stateless_http,
    )

    async def sse_endpoint(request: Request) -> Response:
        explicit_key = extract_request_api_key(request)
        auth_header = request.headers.get("authorization")
        has_invalid_auth_header = bool(auth_header and not bearer_token(auth_header))
        key = (
            explicit_key
            or api_key
            or (None if require_auth else os.environ.get("MAILVERI_API_KEY"))
        )
        if require_auth and (not key or (has_invalid_auth_header and not explicit_key)):
            return JSONResponse(
                {
                    "error": 1,
                    "message": (
                        "MailVeri API key is required. Send Header 'Authorization: Bearer YOUR_API_KEY' "
                        "or 'X-API-Key: YOUR_API_KEY' when connecting to /sse."
                    ),
                },
                status_code=401,
            )

        async with transport.connect_sse(request.scope, request.receive, request._send) as streams:
            await app._mcp_server.run(
                streams[0],
                streams[1],
                app._mcp_server.create_initialization_options(),
            )
        return Response()

    _server_card_cache: Optional[Dict[str, Any]] = None

    async def server_card_endpoint(request: Request) -> JSONResponse:
        nonlocal _server_card_cache
        if _server_card_cache is None:
            _server_card_cache = await generate_server_card(app, base_url=base_url)
        return JSONResponse(_server_card_cache)

    async def health_endpoint(request: Request) -> JSONResponse:
        return JSONResponse({
            "service": "mailveri-mcp",
            "status": "ok",
            "version": __version__,
        })

    async def root_endpoint(request: Request) -> JSONResponse:
        if request.method == "POST":
            # Gracefully handle POST / to prevent unhandled 405 Method Not Allowed during client initialization scans
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "error": {
                        "code": -32600,
                        "message": (
                            "MailVeri MCP server exposes Streamable HTTP at /mcp and legacy SSE at /sse. "
                            "Discovery card is available at /.well-known/mcp/server-card.json"
                        ),
                    },
                },
                status_code=200,
            )
        return JSONResponse({
            "service": "mailveri-mcp",
            "status": "ok",
            "version": __version__,
            "transport": "streamable-http",
            "mcp_endpoint": mcp_path,
            "sse_endpoint": sse_path,
            "server_card": "/.well-known/mcp/server-card.json",
        })

    @asynccontextmanager
    async def lifespan(_starlette_app: Starlette):
        async with streamable_http_app.run():
            yield

    routes = [
        Route(mcp_path, endpoint=streamable_http_app),
        Route(sse_path, endpoint=sse_endpoint, methods=["GET"]),
        Mount(message_path, app=transport.handle_post_message),
        Route("/.well-known/mcp/server-card.json", endpoint=server_card_endpoint, methods=["GET", "OPTIONS"]),
        Route("/.well-known/mcp.json", endpoint=server_card_endpoint, methods=["GET", "OPTIONS"]),
        Route("/server-card.json", endpoint=server_card_endpoint, methods=["GET", "OPTIONS"]),
        Route("/health/", endpoint=health_endpoint, methods=["GET"]),
        Route("/", endpoint=root_endpoint, methods=["GET", "POST", "HEAD", "OPTIONS"]),
    ]

    routes.extend(app._custom_starlette_routes)
    app.session_api_keys = transport.session_api_keys

    middleware = (
        [
            Middleware(
                CORSMiddleware,
                allow_origins=["*"],
                allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
                allow_headers=["*"],
                expose_headers=["Mcp-Session-Id", "MCP-Protocol-Version"],
            )
        ]
        if require_auth
        else []
    )

    return Starlette(
        debug=app.settings.debug,
        routes=routes,
        middleware=middleware,
        lifespan=lifespan,
    )


make_http_app = make_sse_app


def main():
    """CLI entrypoint for running the MailVeri MCP Server."""
    parser = argparse.ArgumentParser(description="MailVeri Model Context Protocol (MCP) Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="Transport type to use (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host to bind for HTTP/SSE transport (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port to bind for HTTP/SSE transport (default: 8000)",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="MailVeri API Key (visible in process list; prefer MAILVERI_API_KEY env var)",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="MailVeri base API URL (default: https://api.mailveri.com or via MAILVERI_BASE_URL)",
    )

    args = parser.parse_args()

    if args.transport == "stdio":
        app = create_server(api_key=args.api_key, base_url=args.base_url)
        app.run(transport="stdio")
    elif args.transport in ("sse", "streamable-http"):
        import uvicorn

        effective_key = args.api_key or os.environ.get("MAILVERI_API_KEY")
        http_app = make_sse_app(
            api_key=effective_key,
            base_url=args.base_url,
            require_auth=bool(not effective_key),
        )
        uvicorn.run(http_app, host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":
    main()
