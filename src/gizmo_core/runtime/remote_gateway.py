"""Serve Core to hosted connectors over OAuth-protected MCP Streamable HTTP (serve-http).

The endpoint binds to loopback only; an operator publishes it behind a TLS-terminating tunnel or
proxy. Every MCP request carries a bearer token, checked one of two ways. Signature mode (the default)
verifies a signed JWT access token locally against the issuer's published keys: no secret and no call
per token. Introspection mode (--introspection-url) asks the authorization server about each token
(RFC 7662), for providers whose access tokens are opaque. A token's scope selects an existing profile: gizmo.read the read profile,
gizmo.write the --write --apply profile. Operator review, worker, administrative and
path-based file tools are never served; of the evolution writes, only update_claim and correct_claim
are. Only POST is accepted.

Abuse limits: in introspection mode, tokens the server has never accepted share one introspection
budget, so made-up tokens can't flood the authorization server; accepted tokens are re-checked once a
minute outside that budget. While someone floods the endpoint, a token's first use can still be refused
with 429 there. Signature mode needs no budget: a made-up token fails locally without a network call,
and an unknown key ID refetches the keys at most once a minute. Every accepted token gets its own
per-token limit.
Each request leaves one content-free audit line in the call log, and lines for requests without a
verified token are capped per minute, with a count of those left out. A genuine token for the wrong
subject or client has its own cap, so a flood of junk can't hide it. A rejection names its reason
from REJECTION_REASONS. Requests to other paths are logged too, under their own cap. With
--audit-log, the same lines, a start, a stop and a heartbeat a minute also go to a group-readable file
that remote_watch reads as another OS user. An unreachable authorization server gives 503, not 401,
so connectors retry instead of signing the owner out.
"""
import asyncio
import collections
import contextlib
import contextvars
from datetime import datetime, timezone
import functools
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
from urllib.parse import urlsplit

import anyio
import httpx
import jwt
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.routes import build_resource_metadata_url, create_protected_resource_routes
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.authentication import AuthenticationError
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

import calllog
import uploads
import evolution
import gateway
import provenance
from backend import is_postgres
from core_version import VERSION


MCP_PATH = "/mcp"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8231
MAX_BODY = 256 * 1024
MAX_ANSWER = 1024 * 1024  # how much of a tools/call answer is read to tell a tool error from success
RATE_LIMIT = 60  # requests per verified token per RATE_WINDOW seconds
RATE_WINDOW = 60.0
INTROSPECTION_LIMIT = 30  # introspection calls per RATE_WINDOW, shared by all unverified tokens
UNVERIFIED_LOG_LIMIT = 60  # audit lines per RATE_WINDOW for requests without a verified token
RETRY_SECONDS = 30  # Retry-After when the authorization server can't answer
CACHE_SECONDS = 60
INTROSPECTION_TIMEOUT = 10.0
SIGNING_ALGORITHMS = ("RS256", "RS384", "RS512", "ES256", "ES384", "PS256")  # never none or HMAC
KEY_REFRESH_SECONDS = 60  # at most one key fetch a minute, whatever tokens arrive
CLOCK_LEEWAY = 30  # seconds of clock skew allowed for exp, nbf and iat
METADATA_PATHS = ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration")
READ_SCOPE, WRITE_SCOPE = "gizmo.read", "gizmo.write"
ADMIN_TOOLS = {"get_backend_identity"}
PATH_FILE_TOOLS = {"capture_file"}
KNOWN_METHODS = {"initialize", "notifications/initialized", "ping", "tools/list", "tools/call",
                 "resources/list", "resources/templates/list", "prompts/list", "notifications/cancelled"}
IDENTITY_LOG_LIMIT = 60  # audit lines per RATE_WINDOW for genuine tokens that belong to someone else
OTHER_PATH_LOG_LIMIT = 60  # audit lines per RATE_WINDOW for requests to paths that aren't served
# Reads running at once, over all tokens; more wait their turn. Each may hold a loaded workspace and they share one
# interpreter lock: with four, reads of a huge workspace ran into the 15-second statement timeout.
READ_THREADS = 2
# These run inside a read-only session (gateway._instrument), which refuses to publish anything.
READ_TOOLS = set(gateway.READS) | set(evolution.READ_TOOLS)
HEARTBEAT_SECONDS = 60  # how often the audit file shows the server is alive
HTTP_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
# Why a request was refused. A watcher alerts on wrong_subject and wrong_client (a correctly signed,
# unexpired token for someone else) but never on expired alone: connectors refresh tokens routinely.
REJECTION_REASONS = ("missing_token", "malformed", "bad_algorithm", "unknown_key", "bad_signature", "expired",
                     "not_yet_valid", "inactive", "wrong_issuer", "wrong_audience", "wrong_subject", "wrong_client",
                     "missing_scope")
IDENTITY_REASONS = {"wrong_subject", "wrong_client"}
_rejection = contextvars.ContextVar("gizmo_rejection", default=None)


def _reject(reason):
    """Note why the request's token was refused, for its audit line; returns None, the verifier's refusal."""
    holder = _rejection.get()
    if holder is not None:
        holder["reason"] = reason
    return None


# Evolution writes the write scope serves: changing a claim's value, with the user's approval when it needs it.
REMOTE_CLAIM_TOOLS = {"update_claim", "correct_claim"}


def withheld_tools():
    """Tools no remote scope serves: operator review, workers, other evolution writes, administration and
    path-based files."""
    return (set(evolution.REVIEW_TOOLS) | set(evolution.WORKER_TOOLS) | set(evolution.WRITE_TOOLS) - REMOTE_CLAIM_TOOLS
            | set(gateway.WORK_TOOLS) | ADMIN_TOOLS | PATH_FILE_TOOLS)


# Local guidance that doesn't hold over HTTP: (text, replacement). Each text must be present, so a
# change to the local wording fails the tests instead of leaving stale advice for hosted assistants.
REMOTE_INSTRUCTIONS = (
    ("For a whole file, such as a contacts export, use capture_file once. ", ""),
    (" capture_claim may nominate a genuine contract gap; promotion is a separate reviewed operation.", ""),
    (" For a predicate the contract marks temporal, capture a later event as a new claim with effective_from "
     "instead: it closes the earlier one.", ""),
)
REMOTE_FILES = (" For a photo too large to send inline, or any PDF, give the user a link with create_upload_link: "
                "they send the file themselves.")
REMOTE_DESCRIPTIONS = {
    "capture_image": (("original bytes up to 20 MiB. Send the original file as uploaded: don't resize, compress or "
                       "convert it first.",
                       "original bytes. A request over this connection carries at most 256 KiB, so only images up to "
                       "about 180 KB fit; for a larger original, give the user a link with create_upload_link "
                       "rather than shrinking it. This tool doesn't take a PDF: use create_upload_link for one."),
                      ("Prefer path (an absolute local path, such as a chat upload): the local relay reads the "
                       "file and sends its bytes, so they never pass through you. Otherwise supply inline "
                       "standard base64.",
                       "Supply the bytes as inline standard base64; this connection can't read local paths."),),
    "find_input_captures": (("Before importing files, pass their absolute paths as paths: the local relay sends "
                             "only each file's SHA-256, and each fingerprint lists the inputs that already hold "
                             "those bytes, so skip those.",
                             "Before importing files, look each one up by content_sha256 and skip those already "
                             "saved; this connection can't read local paths."),),
    "update_claim": (("(capture_claim with effective_from)",
                      "(capture_claim with effective_from, which this connection can't save; ask the user to "
                      "save it through a local Gizmo connection)"),
                     ("When they answer, record it with answer_claim_proposal.",
                      "This connection can't record a no; that needs a local Gizmo connection."),),
    "query_domain": (("Record their answer with answer_claim_proposal.",
                      "Record a yes to an update with update_claim(approval='explicit') and the same values; a new "
                      "claim, or a no, needs a local Gizmo connection."),),
}


def _rewrite(text, changes):
    for old, new in changes:
        if old not in text:
            raise ValueError(f"Remote guidance is out of date: {old[:40]!r} is no longer in the local text.")
        text = text.replace(old, new)
    return text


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
    try:
        info = os.stat(path)
    except OSError:
        raise ValueError("The introspection credentials file can't be read; check "
                         "--introspection-credentials.") from None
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


class AuthorizationUnavailable(AuthenticationError):
    """The authorization server didn't answer usably: an outage or misconfiguration, not a bad token."""


IntrospectionUnavailable = AuthorizationUnavailable  # the name before signature mode existed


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
        self.known = {}  # sha256(token) -> expiry, for tokens accepted before; only the owner's can be here
        self.failed = {}  # sha256(token) -> time a re-check of a known token last hit an outage

    async def _introspect(self, token):
        client = self.http or httpx.AsyncClient(timeout=INTROSPECTION_TIMEOUT)
        try:
            response = await client.post(self.url, data={"token": token, "token_type_hint": "access_token"},
                                         auth=self.auth, headers={"accept": "application/json"})
        finally:
            if self.http is None:
                await client.aclose()
        if response.status_code != 200:
            raise AuthorizationUnavailable("introspection answered with an error status")
        data = response.json()
        if not isinstance(data, dict):
            raise AuthorizationUnavailable("introspection answered with something other than an object")
        return data

    def _accept(self, token, data, now):
        if data.get("active") is not True:
            return _reject("inactive")
        if not isinstance(data.get("iss"), str) or _trim(data["iss"]) != self.issuer:
            return _reject("wrong_issuer")
        audience = data.get("aud")
        audiences = [audience] if isinstance(audience, str) else audience if isinstance(audience, list) else []
        resource = data.get("resource")
        if self.resource not in {_trim(a) for a in audiences if isinstance(a, str)} and not (
                isinstance(resource, str) and _trim(resource) == self.resource):
            return _reject("wrong_audience")
        expires = data.get("exp")
        if not isinstance(expires, int) or isinstance(expires, bool):
            return _reject("malformed")
        if expires <= now:
            return _reject("expired")
        if data.get("sub") != self.owner:
            return _reject("wrong_subject")
        client = data.get("client_id")
        if not isinstance(client, str) or client not in self.clients:
            return _reject("wrong_client")
        scope = data.get("scope")
        scopes = [s for s in scope.split() if s in {READ_SCOPE, WRITE_SCOPE}] if isinstance(scope, str) else []
        return AccessToken(token=token, client_id=data["client_id"], scopes=scopes, expires_at=expires,
                           resource=self.resource, subject=data["sub"], claims={"iss": self.issuer})

    def vouched(self, token):
        """Whether the token was accepted before and hasn't expired. Such a token is re-checked once a
        minute for revocation without drawing on the introspection budget made-up tokens share, so a
        flood of them can't lock out a token the owner is already using."""
        expires = self.known.get(hashlib.sha256(token.encode()).hexdigest())
        return expires is not None and self.clock() < expires

    async def verify_token(self, token):
        """The AccessToken, or None for a rejected token. Raises AuthorizationUnavailable on an outage."""
        key = hashlib.sha256(token.encode()).hexdigest()
        now = self.clock()
        cached = self.cache.get(key)
        if cached is not None:
            if now < cached[1]:
                return cached[0]
            del self.cache[key]
        known = key in self.known and now < self.known[key]
        if known and now - self.failed.get(key, float("-inf")) < CACHE_SECONDS:
            # A known token skips the shared budget, so during an outage it would otherwise cost one
            # introspection call per request: retry it at most once a minute instead.
            raise AuthorizationUnavailable("introspection failed recently")
        try:
            data = await self._introspect(token)
        except (httpx.HTTPError, ValueError, AuthorizationUnavailable):
            if known:
                self.failed[key] = now
            raise AuthorizationUnavailable("introspection failed") from None
        self.failed.pop(key, None)
        accepted = self._accept(token, data, now)
        if accepted is None:
            self.known.pop(key, None)  # revoked or no longer valid: back to the shared budget
            return None
        for stale in [k for k, (_, until) in self.cache.items() if until <= now]:
            del self.cache[stale]
        for stale in [k for k, expires in self.known.items() if expires <= now]:
            del self.known[stale]
        self.cache[key] = (accepted, min(now + CACHE_SECONDS, accepted.expires_at))
        self.known[key] = accepted.expires_at
        return accepted


def _scopes(claims):
    """gizmo scopes from scope (a space-separated string) or scp (Okta and Entra: a list or a string)."""
    found = []
    for value in (claims.get("scope"), claims.get("scp")):
        if isinstance(value, str):
            found += value.split()
        elif isinstance(value, list):
            found += [item for item in value if isinstance(item, str)]
    return sorted({s for s in found if s in {READ_SCOPE, WRITE_SCOPE}})


def _client(claims):
    """The OAuth client: client_id (RFC 9068), else cid (Okta), else azp (Auth0, Entra)."""
    for name in ("client_id", "cid", "azp"):
        if isinstance(claims.get(name), str) and claims[name]:
            return claims[name]
    return None


class JWTVerifier:
    """mcp TokenVerifier for signed JWT access tokens, checked locally against the issuer's keys.

    Keys come from --jwks-url, or from jwks_uri in the issuer's metadata. Only asymmetric algorithms
    are accepted. A token counts only with the right issuer, audience, owner subject and client, and
    an unexpired exp. Revocation takes effect when the token expires, so keep access tokens short."""

    def __init__(self, *, issuer, resource_url, owner_subject, allowed_clients, jwks_url=None, http=None,
                 clock=time.time):
        if not allowed_clients:
            raise ValueError("Name at least one --allowed-client.")
        if not owner_subject:
            raise ValueError("Name the --owner-subject.")
        self.issuer, self.resource = _trim(issuer), _trim(resource_url)
        self.owner, self.clients = owner_subject, set(allowed_clients)
        self.jwks_url = jwks_url
        self.http = http
        self.clock = clock
        self.keys = {}  # kid -> (PyJWK, the alg the key set declares for it, or None)
        self.attempted = None  # when keys were last fetched, successfully or not
        self.failed = False  # whether that fetch failed
        self.fetching = asyncio.Lock()  # requests that need a fetch wait for the one in flight

    def vouched(self, token):
        """Every token is checked locally, so none needs the introspection budget."""
        return True

    async def _get(self, url):
        client = self.http or httpx.AsyncClient(timeout=INTROSPECTION_TIMEOUT)
        try:
            response = await client.get(url, headers={"accept": "application/json"})
        finally:
            if self.http is None:
                await client.aclose()
        if response.status_code != 200:
            raise AuthorizationUnavailable("the authorization server answered with an error status")
        data = response.json()
        if not isinstance(data, dict):
            raise AuthorizationUnavailable("the authorization server answered with something other than an object")
        return data

    async def _discover(self):
        for path in METADATA_PATHS:
            try:
                data = await self._get(self.issuer + path)
            except (AuthorizationUnavailable, httpx.HTTPError, ValueError):
                continue
            uri = data.get("jwks_uri")
            if isinstance(data.get("issuer"), str) and _trim(data["issuer"]) == self.issuer and isinstance(uri, str):
                return _check_url(uri, "jwks_uri")
        raise AuthorizationUnavailable("the issuer's metadata names no jwks_uri")

    async def _refresh(self):
        if self.jwks_url is None:
            self.jwks_url = await self._discover()
        data = await self._get(self.jwks_url)
        keys = {}
        for entry in data.get("keys") if isinstance(data.get("keys"), list) else []:
            if not isinstance(entry, dict) or not isinstance(entry.get("kid"), str) or entry.get("use", "sig") != "sig":
                continue
            try:
                keys[entry["kid"]] = (jwt.PyJWK(entry), entry.get("alg"))
            except (jwt.PyJWKError, jwt.InvalidKeyError, ValueError, TypeError):
                continue
        if not keys:
            # An empty or unusable answer is an outage, not a rotation: keep the keys that work.
            raise AuthorizationUnavailable("the key set has no usable signing keys")
        self.keys = keys

    async def _key(self, kid, now):
        """The key for kid, refetching the key set at most once a minute. None if it isn't published.

        Raises AuthorizationUnavailable when kid is unknown and the last fetch, within the minute, failed:
        the key may well exist, so that is an outage, not a rejection."""
        if kid in self.keys:
            return self.keys[kid]
        async with self.fetching:  # a request arriving mid-fetch waits for that fetch's outcome
            if kid in self.keys:
                return self.keys[kid]
            if self.attempted is None or now - self.attempted >= KEY_REFRESH_SECONDS:
                self.attempted = now
                try:
                    await self._refresh()
                    self.failed = False
                except (httpx.HTTPError, ValueError, AuthorizationUnavailable):
                    self.failed = True
            if self.failed:
                raise AuthorizationUnavailable("the signing keys could not be fetched")
            return self.keys.get(kid)

    async def verify_token(self, token):
        """The AccessToken, or None for a rejected token. Raises AuthorizationUnavailable when the keys
        can't be fetched."""
        now = self.clock()
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            return _reject("malformed")
        algorithm, kid = header.get("alg"), header.get("kid")
        if not isinstance(kid, str):
            return _reject("malformed")
        if algorithm not in SIGNING_ALGORITHMS:
            return _reject("bad_algorithm")
        key = await self._key(kid, now)
        if key is None:
            return _reject("unknown_key")
        if key[1] is not None and key[1] != algorithm:
            return _reject("bad_algorithm")
        try:
            claims = jwt.decode(token, key[0].key, algorithms=[algorithm], leeway=CLOCK_LEEWAY,
                                options={"verify_aud": False, "verify_iss": False,
                                         "require": ["exp", "iss", "sub"]})
        except jwt.InvalidSignatureError:
            return _reject("bad_signature")
        except jwt.ExpiredSignatureError:  # checked after the signature, so the token is genuine
            return _reject("expired")
        except jwt.ImmatureSignatureError:
            return _reject("not_yet_valid")
        except (jwt.PyJWTError, ValueError, TypeError):
            return _reject("malformed")
        if not isinstance(claims.get("iss"), str) or _trim(claims["iss"]) != self.issuer:
            return _reject("wrong_issuer")
        audience = claims.get("aud")
        audiences = [audience] if isinstance(audience, str) else audience if isinstance(audience, list) else []
        if self.resource not in {_trim(a) for a in audiences if isinstance(a, str)}:
            return _reject("wrong_audience")
        expires = claims.get("exp")
        if not isinstance(expires, (int, float)) or isinstance(expires, bool):
            return _reject("malformed")
        if expires <= now - CLOCK_LEEWAY:
            return _reject("expired")
        if claims.get("sub") != self.owner:
            return _reject("wrong_subject")
        client = _client(claims)
        if client not in self.clients:
            return _reject("wrong_client")
        return AccessToken(token=token, client_id=client, scopes=_scopes(claims), expires_at=int(expires),
                           resource=self.resource, subject=claims["sub"], claims={"iss": self.issuer})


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


class AuditFile:
    """Appends the content-free audit lines to a file a watcher reads as another OS user.

    The file is set to 0640 whatever the umask, so a group the watcher belongs to can read it; it is
    never rewritten or rotated, since the watcher treats a shrink or rewrite as tampering. Each line has a
    random line_id, so no two are the same and the watcher, which skips lines it has already copied when a file
    is replaced, can't take a new one for an old one. Writing never fails a request."""

    def __init__(self, path, clock=None):
        self.path = Path(path).expanduser()
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._warned = self._mode_set = False

    def write(self, event):
        line = {"v": 1, "ts": self.clock().strftime("%Y-%m-%dT%H:%M:%SZ"), **event, "line_id": secrets.token_hex(8)}
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o640)
            try:
                # An empty file is a new one: someone may have moved the old one away while the server runs.
                if not self._mode_set or not os.fstat(fd).st_size:
                    self._mode_set = True
                    try:
                        os.fchmod(fd, 0o640)  # the umask may have removed the group's read permission
                    except OSError as exc:  # someone else owns the file: its mode is theirs, the lines still count
                        sys.stderr.write(json.dumps({"event": "audit_log_mode_unchanged",
                                                     "error": type(exc).__name__}) + "\n")
                os.write(fd, (json.dumps(line, ensure_ascii=True) + "\n").encode("ascii"))
            finally:
                os.close(fd)
        except OSError as exc:
            if not self._warned:
                self._warned = True
                sys.stderr.write(json.dumps({"event": "audit_log_unavailable", "error": type(exc).__name__}) + "\n")


HEADER_NAME = re.compile(r"[A-Za-z0-9-]{1,64}")


def check_proxy_header(name):
    """A header name the operator's own proxy sets; never one that carries credentials."""
    if name is None:
        return None
    if not HEADER_NAME.fullmatch(name) or name.lower() in {"authorization", "cookie", "proxy-authorization"}:
        raise ValueError("--trusted-proxy-header must name the header your proxy sets, such as X-Forwarded-For.")
    return name.lower()


def _caller(scope, proxy_header):
    """The caller's address from the trusted proxy header, or None.

    Only the header the operator named counts, and only on a connection from this host (where the proxy
    runs). The proxy appends the address it saw, so the last entry is the one it vouches for."""
    peer = scope.get("client")
    if not proxy_header or not peer:
        return None
    try:
        if not ipaddress.ip_address(peer[0]).is_loopback:
            return None
    except ValueError:
        return None
    values = Headers(scope=scope).getlist(proxy_header)
    if not values:
        return None
    last = values[-1].split(",")[-1].strip()
    try:
        address = ipaddress.ip_address(last)
        # An IPv6 zone ID (fe80::1%zone) may be any text, so it never reaches a log.
        return str(getattr(address, "ipv4_mapped", None) or address).partition("%")[0]
    except ValueError:
        return None


class _NotedVerifier:
    """Notes which tokens the verifier accepted, for the audit line's reason.

    The SDK then refuses an accepted token for one cause only: it expired within CLOCK_LEEWAY."""

    def __init__(self, verifier):
        self.verifier = verifier

    async def verify_token(self, token):
        access = await self.verifier.verify_token(token)
        holder = _rejection.get()
        if access is not None and holder is not None:
            holder["verified"] = True
        return access


class _OtherPaths:
    """ASGI middleware that logs requests to paths the app doesn't serve before they get 404."""

    def __init__(self, app, known, record):
        self.app, self.known, self.record = app, known, record

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] not in self.known:
            self.record(scope)
        await self.app(scope, receive, send)


def build_servers(root, *, label=None, server_name=None):
    """The read and write profiles keyed by scope, without file roots or withheld tools. label and
    server_name are the operator's --label and --server-name, the same for every token."""
    naming = dict(label=label, server_name=server_name)
    servers = {
        READ_SCOPE: gateway.build_server(root, False, False, client_label="remote-http", **naming),
        WRITE_SCOPE: gateway.build_server(root, True, True, client_label="remote-http", can_review=False, **naming),
    }
    for scope, server in servers.items():
        tools = server._tool_manager._tools
        for name in withheld_tools() & set(tools):
            server.remove_tool(name)
        server._mcp_server.instructions = _rewrite(server._mcp_server.instructions, REMOTE_INSTRUCTIONS)
        if scope == WRITE_SCOPE:  # only a connection that can make a link is told to
            server._mcp_server.instructions += REMOTE_FILES
        for name, changes in REMOTE_DESCRIPTIONS.items():
            if name in tools:
                tools[name].description = _rewrite(tools[name].description, changes)
        _drop_problem_messages(server)
    _off_the_loop(servers, root)
    return servers


def _off_the_loop(servers, root):
    """Run tools in worker threads, so a call that takes seconds holds up neither the HTTP server (sign-in
    checks, initialize, ping, new connections) nor every other call.

    Writes keep the order they arrived in, one at a time, as when the loop ran them. Reads run READ_THREADS at
    a time beside them: a PostgreSQL read sees one database snapshot whatever is published meanwhile. A Git
    workspace has no such snapshot and fails a read when a save lands during it, so there reads wait in the
    writes' line. get_upload has its own thread already, since it may wait minutes."""
    writes = anyio.CapacityLimiter(1)
    reads = anyio.CapacityLimiter(READ_THREADS) if is_postgres(root) else writes
    provenance.connection_id()  # made once per process, before any thread asks
    for server in servers.values():
        for name, tool in server._tool_manager._tools.items():
            if not tool.is_async:
                tool.fn = _threaded(tool.fn, reads if name in READ_TOOLS else writes)
                tool.is_async = True


def _threaded(function, line):
    @functools.wraps(function)
    async def call(*args, **kwargs):
        return await anyio.to_thread.run_sync(functools.partial(function, *args, **kwargs), limiter=line)
    return call


def _drop_problem_messages(server):
    """Keep remote failures in the problems log without their message: Core's errors can echo argument
    values, and a remote caller's arguments must never be logged. Category and frames stay for triage."""
    sink = getattr(server, "request_metrics", None)
    if sink is None:
        return
    record = sink.record_problem
    sink.record_problem = lambda row: record({**row, "message": "[omitted: remote call]"})


def _bearer(scope):
    value = Headers(scope=scope).get("authorization") or ""
    return value[7:] if value[:7].lower() == "bearer " else ""


def _tool_failed(body):
    """Whether a tools/call answer (JSON, as json_response gives) reports isError."""
    message = _parse(body)
    result = message.get("result") if isinstance(message, dict) else None
    return isinstance(result, dict) and result.get("isError") is True


def _outcome(status):
    return {400: "bad_request", 401: "unauthorized", 403: "forbidden", 405: "method_not_allowed",
            413: "too_large", 429: "rate_limited", 503: "unavailable"}.get(status, "ok" if status < 400 else "error")


def _parse(body):
    """The JSON-RPC message, or None when the body isn't JSON (including nesting too deep to decode)."""
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        return None


def _strip_relay_meta(message):
    """Drop gizmo/ keys from params._meta: locally the relay vouches for them; a remote client can't."""
    params = message.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    if not isinstance(meta, dict):
        return False
    relay = [key for key in meta if isinstance(key, str) and key.startswith("gizmo/")]
    for key in relay:
        del meta[key]
    return bool(relay)


def _called(message, tools):
    """(method, tool) from a JSON-RPC message, limited to known names so no argument text is kept."""
    if not isinstance(message, dict):
        return None, None
    method = message.get("method")
    method = None if method is None else method if isinstance(method, str) and method in KNOWN_METHODS else "other"
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    name = params.get("name")
    tool = (name if isinstance(name, str) and name in tools else "unknown") if method == "tools/call" else None
    return method, tool


class _ASGI:
    """Starlette routes a plain function as a request handler; an instance is served as raw ASGI, all methods."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)


def _jsonrpc(message_id, **fields):
    return JSONResponse({"jsonrpc": "2.0", "id": message_id, **fields})


def build_app(root, *, resource_url, issuer, verifier, servers=None, limiter=None, introspections=None,
              unverified_log=None, log=None, audit=None, proxy_header=None, other_log=None, identity_log=None,
              heartbeat_seconds=HEARTBEAT_SECONDS, label=None, server_name=None):
    """The Starlette app: metadata, the authenticated /mcp endpoint and 404 for anything else.

    limiter counts requests per verified token; introspections is the budget shared by tokens not
    verified in the last minute; unverified_log caps audit lines for requests without a verified token
    other_log those for other paths, and identity_log those for genuine tokens of someone else. audit, an AuditFile, gets a copy of every audit line;
    proxy_header names the header that carries the caller's address."""
    resource_url = _check_url(resource_url, "--resource-url", path=MCP_PATH)
    proxy_header = check_proxy_header(proxy_header)
    servers = servers or build_servers(root, label=label, server_name=server_name)
    limiter = limiter or RateLimiter()
    introspections = introspections or RateLimiter(limit=INTROSPECTION_LIMIT)
    unverified_log = unverified_log or RateLimiter(limit=UNVERIFIED_LOG_LIMIT)
    other_log = other_log or RateLimiter(limit=OTHER_PATH_LOG_LIMIT)
    identity_log = identity_log or RateLimiter(limit=IDENTITY_LOG_LIMIT)
    log = log or calllog.CallLog(root, workspace=gateway.workspace_id(root), profile="remote-http",
                                 core_version=VERSION, client_label="remote-http")

    def record(line):
        log.write(line)
        if audit is not None:
            audit.write(line)

    managers = {scope: StreamableHTTPSessionManager(server._mcp_server, stateless=True, json_response=True,
                                                    max_request_body_size=MAX_BODY)
                for scope, server in servers.items()}
    served = {scope: set(server._tool_manager._tools) for scope, server in servers.items()}
    tools = set().union(*served.values())
    metadata_url = build_resource_metadata_url(resource_url)
    left_out = {"count": 0, "other": 0}

    async def dispatch(scope, receive, send):
        """Runs only for a verified token: per-token limit, scope, then checks the SDK shouldn't see."""
        token = scope["user"].access_token
        if not limiter.allow(hashlib.sha256(token.token.encode()).hexdigest()):
            await Response(status_code=429, headers={"retry-after": str(int(RATE_WINDOW))})(scope, receive, send)
            return
        granted = scope["auth"].scopes
        chosen = WRITE_SCOPE if WRITE_SCOPE in granted else READ_SCOPE if READ_SCOPE in granted else None
        if chosen is None:
            _reject("missing_scope")
            challenge = (f'Bearer error="insufficient_scope", scope="{READ_SCOPE} {WRITE_SCOPE}", '
                         f'resource_metadata="{metadata_url}"')
            await JSONResponse({"error": "insufficient_scope"}, status_code=403,
                               headers={"www-authenticate": challenge})(scope, receive, send)
            return
        message = scope["gizmo.message"]
        if not isinstance(message, dict):
            # Unparseable or a batch: answer here, so the SDK never decodes a body this module couldn't.
            error = ({"code": -32700, "message": "Parse error"} if message is None
                     else {"code": -32600, "message": "Send one JSON-RPC message per request."})
            await JSONResponse({"jsonrpc": "2.0", "id": None, "error": error}, status_code=400)(scope, receive, send)
            return
        if message.get("method") == "tools/call":
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            name = params.get("name")
            if not isinstance(name, str) or name not in served[chosen]:
                # Answered here so the caller's tool name never reaches the problems log.
                await _jsonrpc(message.get("id"), result={
                    "content": [{"type": "text", "text": "Unknown tool; use tools/list."}],
                    "isError": True})(scope, receive, send)
                return
        await managers[chosen].handle_request(scope, receive, send)

    authenticated = AuthenticationMiddleware(
        RequireAuthMiddleware(dispatch, [], metadata_url), backend=BearerAuthBackend(_NotedVerifier(verifier)),
        on_error=lambda _conn, _exc: JSONResponse({"error": "temporarily_unavailable"}, status_code=503,
                                                  headers={"retry-after": str(RETRY_SECONDS)}))

    async def endpoint(scope, receive, send):
        started = time.monotonic()
        status = {"code": 500}
        body = b""
        answer = bytearray()
        audit = {"method": None, "tool": None}
        rejection = {}
        noted = _rejection.set(rejection)

        async def sent(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            elif message["type"] == "http.response.body" and audit["method"] == "tools/call" and len(answer) < MAX_ANSWER:
                answer.extend(message.get("body", b""))
            await send(message)

        try:
            if scope["method"] != "POST":
                # Stateless JSON mode has no stream to offer, and a GET would otherwise hang open.
                await Response(status_code=405, headers={"allow": "POST"})(scope, receive, sent)
                return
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
                # Says where a large file goes instead. Nothing of the request is read or echoed.
                message = uploads.REQUEST_TOO_LARGE.format(limit=MAX_BODY // 1024)
                await JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": message}},
                                   status_code=413)(scope, receive, sent)
                return
            parsed = _parse(body)
            audit["method"], audit["tool"] = _called(parsed, tools)
            bearer = _bearer(scope)
            if bearer and not verifier.vouched(bearer) and not introspections.allow("introspection"):
                await Response(status_code=429, headers={"retry-after": str(int(RATE_WINDOW))})(scope, receive, sent)
                return
            if isinstance(parsed, dict) and _strip_relay_meta(parsed):
                body = json.dumps(parsed).encode()
            scope["gizmo.message"] = parsed
            replayed = False

            async def replay():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            await authenticated(scope, replay, sent)
        finally:
            _rejection.reset(noted)
            user = scope.get("user")
            token = getattr(user, "access_token", None)
            identity = rejection.get("reason") in IDENTITY_REASONS
            if token is not None or (identity_log if identity else unverified_log).allow("log"):
                outcome = _outcome(status["code"])
                if outcome == "ok" and audit["method"] == "tools/call" and _tool_failed(bytes(answer)):
                    outcome = "tool_error"  # answered with 200, but the tool refused or failed
                line = {"event": "remote_request", "client_id": getattr(token, "client_id", None),
                        "subject_hash": (hashlib.sha256(token.subject.encode()).hexdigest()[:16]
                                         if token is not None and token.subject else None),
                        "method": audit["method"], "tool": audit["tool"], "outcome": outcome,
                        "status": status["code"], "duration_ms": round((time.monotonic() - started) * 1000, 1)}
                if outcome in ("unauthorized", "forbidden"):
                    line["reason"] = rejection.get("reason") or (
                        "expired" if rejection.get("verified") else "malformed" if _bearer(scope) else "missing_token")
                address = _caller(scope, proxy_header)
                if address is not None:
                    line["remote_addr"] = address
                if left_out["count"]:
                    line["unverified_left_out"], left_out["count"] = left_out["count"], 0
                record(line)
            else:
                left_out["count"] += 1

    def other_path(scope):
        if not other_log.allow("other"):
            left_out["other"] += 1
            return
        method = scope.get("method")
        line = {"event": "remote_other_path", "http_method": method if method in HTTP_METHODS else "other"}
        address = _caller(scope, proxy_header)
        if address is not None:
            line["remote_addr"] = address
        if left_out["other"]:
            line["other_left_out"], left_out["other"] = left_out["other"], 0
        record(line)

    async def heartbeat():
        while True:
            await asyncio.sleep(heartbeat_seconds)
            audit.write({"event": "heartbeat"})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with contextlib.AsyncExitStack() as stack:
            for manager in managers.values():
                await stack.enter_async_context(manager.run())
            beating = None
            if audit is not None:
                audit.write({"event": "start", "mode": "serve-http"})
                beating = asyncio.create_task(heartbeat())
            try:
                yield
            finally:
                if beating is not None:
                    beating.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await beating
                    audit.write({"event": "stop"})

    routes = [*create_protected_resource_routes(resource_url, [issuer], scopes_supported=[READ_SCOPE, WRITE_SCOPE],
                                                resource_name="Gizmo"),
              Route(MCP_PATH, endpoint=_ASGI(endpoint))]
    known = {route.path for route in routes}
    app = Starlette(routes=routes, lifespan=lifespan,
                    middleware=[Middleware(_OtherPaths, known=known, record=other_path)])
    app.router.redirect_slashes = False
    app.state.call_log = log
    return app


def build_verifier(args):
    """Introspection when --introspection-url is given, otherwise signature checks."""
    common = dict(issuer=args.issuer, resource_url=args.resource_url, owner_subject=args.owner_subject,
                  allowed_clients=args.allowed_client)
    if args.introspection_url:
        if args.jwks_url:
            raise ValueError("--jwks-url is for signature checks; leave it out with --introspection-url.")
        if not args.introspection_credentials:
            raise ValueError("--introspection-url needs --introspection-credentials.")
        _check_url(args.introspection_url, "--introspection-url")
        client_id, secret = load_credentials(args.introspection_credentials)
        return IntrospectionVerifier(args.introspection_url, client_id, secret, **common)
    if args.introspection_credentials:
        raise ValueError("--introspection-credentials only goes with --introspection-url; signature checks "
                         "need no secret.")
    if args.jwks_url:
        _check_url(args.jwks_url, "--jwks-url")
    return JWTVerifier(jwks_url=args.jwks_url, **common)


def client_names(pairs, allowed):
    """--client-name CLIENT_ID=NAME pairs: the app name an upload link records for a verified OAuth client."""
    names = {}
    for pair in pairs:
        client, separator, name = pair.partition("=")
        if not separator or client not in allowed or not name.strip() or len(name) > 80 \
                or any(ord(c) < 32 for c in name):
            raise ValueError("--client-name takes CLIENT_ID=NAME for one of the --allowed-client IDs.")
        names[client] = name.strip()
    return names


def server_config(app, host, port):
    """How serve runs uvicorn. proxy_headers must stay off: uvicorn would replace the connection's address
    with whatever X-Forwarded-For says, and _caller trusts the header only on a connection from this host."""
    import uvicorn
    return uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False, server_header=False,
                          proxy_headers=False)


def serve(args):
    """Validate the configuration, then serve until interrupted."""
    import uvicorn
    host = require_loopback(args.host)
    _check_url(args.resource_url, "--resource-url", path=MCP_PATH)
    _check_url(args.issuer, "--issuer")
    import upload_tools
    upload_tools.CLIENT_NAMES.update(client_names(getattr(args, "client_name", None) or [], args.allowed_client))
    verifier = build_verifier(args)
    audit_log = getattr(args, "audit_log", None)
    if audit_log and not Path(audit_log).expanduser().parent.is_dir():
        raise ValueError("--audit-log must be a file in an existing folder the watcher's group can read.")
    app = build_app(args.workspace, resource_url=args.resource_url, issuer=args.issuer, verifier=verifier,
                    audit=AuditFile(audit_log) if audit_log else None,
                    proxy_header=getattr(args, "trusted_proxy_header", None),
                    label=getattr(args, "label", None), server_name=getattr(args, "server_name", None))
    app.state.call_log.write({"event": "start", "mode": "serve-http"})
    gateway._emit({"event": "start", "workspace": gateway.workspace_id(args.workspace), "profile": "remote-http",
                   "version": gateway.DESCRIPTION, "mode": "serve-http"})
    asyncio.run(uvicorn.Server(server_config(app, host, args.port)).serve())
