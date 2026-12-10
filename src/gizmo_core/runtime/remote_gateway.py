"""Serve Core to hosted connectors over OAuth-protected MCP Streamable HTTP (serve-http).

The endpoint binds to loopback only; an operator publishes it behind a TLS-terminating tunnel or
proxy. Every MCP request carries a bearer token checked by RFC 7662 introspection at the configured
authorization server. A token's scope selects an existing profile: gizmo.read the read profile,
gizmo.write the --write --apply profile. Operator review, worker, administrative and path-based file
tools are never served. Each request leaves one content-free audit line in the call log.
"""
import asyncio
import collections
import contextlib
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import stat
import time
from urllib.parse import urlsplit

import httpx
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.routes import build_resource_metadata_url, create_protected_resource_routes
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

import calllog
import evolution
import gateway
from core_version import VERSION


MCP_PATH = "/mcp"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8231
MAX_BODY = 256 * 1024
RATE_LIMIT = 60  # requests per token per RATE_WINDOW seconds
RATE_WINDOW = 60.0
CACHE_SECONDS = 60
INTROSPECTION_TIMEOUT = 10.0
READ_SCOPE, WRITE_SCOPE = "gizmo.read", "gizmo.write"
ADMIN_TOOLS = {"get_backend_identity"}
PATH_FILE_TOOLS = {"capture_file"}
KNOWN_METHODS = {"initialize", "notifications/initialized", "ping", "tools/list", "tools/call",
                 "resources/list", "resources/templates/list", "prompts/list", "notifications/cancelled"}


def withheld_tools():
    """Tools no remote scope serves: operator review, workers, administration and path-based files."""
    return (set(evolution.REVIEW_TOOLS) | set(evolution.WORKER_TOOLS) | set(gateway.WORK_TOOLS)
            | ADMIN_TOOLS | PATH_FILE_TOOLS)


def _trim(url):
    return str(url).rstrip("/")


def require_loopback(host):
    """Refuse any bind address that isn't loopback: publication and TLS are the operator's job."""
    if host == "localhost":
        return host
    try:
        if ipaddress.ip_address(host).is_loopback:
            return host
    except ValueError:
        pass
    raise ValueError("serve-http binds to a loopback address only (such as 127.0.0.1); "
                     "publish it through a TLS-terminating tunnel or proxy on this host.")


def load_credentials(path):
    """Introspection client ID and secret from an owner-only JSON file."""
    path = Path(path).expanduser()
    info = os.stat(path)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("The introspection credentials must be a regular file.")
    if info.st_mode & 0o077:
        raise PermissionError("The introspection credentials file must not be readable or writable by group "
                              "or others (chmod 600).")
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        raise ValueError("The introspection credentials file must be JSON with client_id and client_secret.") from None
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) and data[k] for k in ("client_id", "client_secret")):
        raise ValueError("The introspection credentials file must be JSON with client_id and client_secret.")
    return data["client_id"], data["client_secret"]


def _check_url(url, name, *, path=None):
    parts = urlsplit(url)
    loopback = False
    try:
        loopback = parts.hostname == "localhost" or ipaddress.ip_address(parts.hostname or "").is_loopback
    except ValueError:
        pass
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise ValueError(f"{name} must be an https URL.")
    if not parts.hostname or parts.username is not None or parts.query or parts.fragment:
        raise ValueError(f"{name} must be an absolute URL without credentials, query or fragment.")
    if path is not None and parts.path != path:
        raise ValueError(f"{name} must end in {path}.")
    return url


class IntrospectionVerifier:
    """mcp TokenVerifier that accepts only the owner's active tokens from allowed clients (RFC 7662)."""

    def __init__(self, introspection_url, client_id, client_secret, *, issuer, resource_url, owner_subject,
                 allowed_clients, http=None, clock=time.time):
        if not allowed_clients:
            raise ValueError("Name at least one --allowed-client.")
        if not owner_subject:
            raise ValueError("Name the --owner-subject.")
        self.url = introspection_url
        self.auth = (client_id, client_secret)
        self.issuer, self.resource = _trim(issuer), _trim(resource_url)
        self.owner, self.clients = owner_subject, set(allowed_clients)
        self.http = http
        self.clock = clock
        self.cache = {}  # sha256(token) -> (AccessToken, valid until); positive results only

    async def _introspect(self, token):
        client = self.http or httpx.AsyncClient(timeout=INTROSPECTION_TIMEOUT)
        try:
            response = await client.post(self.url, data={"token": token, "token_type_hint": "access_token"},
                                         auth=self.auth, headers={"accept": "application/json"})
        finally:
            if self.http is None:
                await client.aclose()
        if response.status_code != 200:
            return None
        data = response.json()
        return data if isinstance(data, dict) else None

    def _accept(self, token, data, now):
        if data.get("active") is not True or not isinstance(data.get("iss"), str):
            return None
        if _trim(data["iss"]) != self.issuer:
            return None
        audience = data.get("aud")
        audiences = [audience] if isinstance(audience, str) else audience if isinstance(audience, list) else []
        resource = data.get("resource")
        if self.resource not in {_trim(a) for a in audiences if isinstance(a, str)} and not (
                isinstance(resource, str) and _trim(resource) == self.resource):
            return None
        expires = data.get("exp")
        if not isinstance(expires, int) or isinstance(expires, bool) or expires <= now:
            return None
        if data.get("sub") != self.owner or data.get("client_id") not in self.clients:
            return None
        scope = data.get("scope")
        scopes = [s for s in scope.split() if s in {READ_SCOPE, WRITE_SCOPE}] if isinstance(scope, str) else []
        return AccessToken(token=token, client_id=data["client_id"], scopes=scopes, expires_at=expires,
                           resource=self.resource, subject=data["sub"], claims={"iss": self.issuer})

    async def verify_token(self, token):
        key = hashlib.sha256(token.encode()).hexdigest()
        now = self.clock()
        cached = self.cache.get(key)
        if cached is not None:
            if now < cached[1]:
                return cached[0]
            del self.cache[key]
        try:
            data = await self._introspect(token)
        except (httpx.HTTPError, ValueError):
            return None
        accepted = self._accept(token, data, now) if data is not None else None
        if accepted is not None:
            for stale in [k for k, (_, until) in self.cache.items() if until <= now]:
                del self.cache[stale]
            self.cache[key] = (accepted, min(now + CACHE_SECONDS, accepted.expires_at))
        return accepted


class RateLimiter:
    """At most RATE_LIMIT requests per key in any RATE_WINDOW seconds."""

    def __init__(self, limit=RATE_LIMIT, window=RATE_WINDOW, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self.seen = {}

    def allow(self, key):
        now = self.clock()
        if len(self.seen) > 10_000:
            for stale in [k for k, q in self.seen.items() if not q or q[-1] <= now - self.window]:
                del self.seen[stale]
        recent = self.seen.setdefault(key, collections.deque())
        while recent and recent[0] <= now - self.window:
            recent.popleft()
        if len(recent) >= self.limit:
            return False
        recent.append(now)
        return True


def build_servers(root):
    """The read and write profiles keyed by scope, without file roots or withheld tools."""
    servers = {
        READ_SCOPE: gateway.build_server(root, False, False, client_label="remote-http"),
        WRITE_SCOPE: gateway.build_server(root, True, True, client_label="remote-http", can_review=False),
    }
    for server in servers.values():
        for name in withheld_tools() & set(server._tool_manager._tools):
            server.remove_tool(name)
    return servers


def _bearer(scope):
    value = Headers(scope=scope).get("authorization") or ""
    return value[7:] if value[:7].lower() == "bearer " else ""


def _outcome(status):
    return {401: "unauthorized", 403: "forbidden", 413: "too_large", 429: "rate_limited"}.get(
        status, "ok" if status < 400 else "error")


def _called(body, tools):
    """(method, tool) from a JSON-RPC body, limited to known names so no argument text is kept."""
    try:
        message = json.loads(body)
    except ValueError:
        return None, None
    if not isinstance(message, dict):
        return None, None
    method = message.get("method")
    method = method if method in KNOWN_METHODS else None if method is None else "other"
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    name = params.get("name")
    tool = (name if name in tools else "unknown") if method == "tools/call" else None
    return method, tool


class _ASGI:
    """Starlette routes a plain function as a request handler; an instance is served as raw ASGI, all methods."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)


def build_app(root, *, resource_url, issuer, verifier, servers=None, limiter=None, log=None):
    """The Starlette app: metadata, the authenticated /mcp endpoint and 404 for anything else."""
    resource_url = _check_url(resource_url, "--resource-url", path=MCP_PATH)
    servers = servers or build_servers(root)
    limiter = limiter or RateLimiter()
    log = log or calllog.CallLog(root, workspace=gateway.workspace_id(root), profile="remote-http",
                                 core_version=VERSION, client_label="remote-http")
    managers = {scope: StreamableHTTPSessionManager(server._mcp_server, stateless=True, json_response=True,
                                                    max_request_body_size=MAX_BODY)
                for scope, server in servers.items()}
    tools = set().union(*(server._tool_manager._tools for server in servers.values()))
    metadata_url = build_resource_metadata_url(resource_url)

    async def dispatch(scope, receive, send):
        granted = scope["auth"].scopes
        chosen = WRITE_SCOPE if WRITE_SCOPE in granted else READ_SCOPE if READ_SCOPE in granted else None
        if chosen is None:
            challenge = (f'Bearer error="insufficient_scope", scope="{READ_SCOPE} {WRITE_SCOPE}", '
                         f'resource_metadata="{metadata_url}"')
            await JSONResponse({"error": "insufficient_scope"}, status_code=403,
                               headers={"www-authenticate": challenge})(scope, receive, send)
            return
        await managers[chosen].handle_request(scope, receive, send)

    authenticated = AuthenticationMiddleware(RequireAuthMiddleware(dispatch, [], metadata_url),
                                             backend=BearerAuthBackend(verifier))

    async def endpoint(scope, receive, send):
        started = time.monotonic()
        status = {"code": 500}
        body = b""
        audit = {"method": None, "tool": None}

        async def sent(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            declared = Headers(scope=scope).get("content-length")
            too_large = declared is not None and declared.isdigit() and int(declared) > MAX_BODY
            more = not too_large
            while more:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body += message.get("body", b"")
                more = message.get("more_body", False)
                too_large = len(body) > MAX_BODY
                if too_large:
                    break
            if too_large:
                await Response(status_code=413)(scope, receive, sent)
                return
            audit["method"], audit["tool"] = _called(body, tools)
            if not limiter.allow(hashlib.sha256(_bearer(scope).encode()).hexdigest()):
                await Response(status_code=429, headers={"retry-after": str(int(RATE_WINDOW))})(scope, receive, sent)
                return
            replayed = False

            async def replay():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            await authenticated(scope, replay, sent)
        finally:
            user = scope.get("user")
            token = getattr(user, "access_token", None)
            log.write({"event": "remote_request", "client_id": getattr(token, "client_id", None),
                       "subject_hash": (hashlib.sha256(token.subject.encode()).hexdigest()[:16]
                                        if token is not None and token.subject else None),
                       "method": audit["method"], "tool": audit["tool"], "outcome": _outcome(status["code"]),
                       "status": status["code"], "duration_ms": round((time.monotonic() - started) * 1000, 1)})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with contextlib.AsyncExitStack() as stack:
            for manager in managers.values():
                await stack.enter_async_context(manager.run())
            yield

    routes = [*create_protected_resource_routes(resource_url, [issuer], scopes_supported=[READ_SCOPE, WRITE_SCOPE],
                                                resource_name="Gizmo"),
              Route(MCP_PATH, endpoint=_ASGI(endpoint))]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.router.redirect_slashes = False
    return app


def serve(args):
    """Validate the configuration, then serve until interrupted."""
    import uvicorn
    host = require_loopback(args.host)
    _check_url(args.resource_url, "--resource-url", path=MCP_PATH)
    _check_url(args.issuer, "--issuer")
    _check_url(args.introspection_url, "--introspection-url")
    client_id, secret = load_credentials(args.introspection_credentials)
    verifier = IntrospectionVerifier(args.introspection_url, client_id, secret, issuer=args.issuer,
                                     resource_url=args.resource_url, owner_subject=args.owner_subject,
                                     allowed_clients=args.allowed_client)
    app = build_app(args.workspace, resource_url=args.resource_url, issuer=args.issuer, verifier=verifier)
    gateway._emit({"event": "start", "workspace": gateway.workspace_id(args.workspace), "profile": "remote-http",
                   "version": gateway.DESCRIPTION, "mode": "serve-http"})
    asyncio.run(uvicorn.Server(uvicorn.Config(app, host=host, port=args.port, log_level="warning",
                                              access_log=False, server_header=False)).serve())
