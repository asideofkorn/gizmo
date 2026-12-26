"""gizmo-core serve-uploads: the small page behind one-time upload links.

It runs on its own, bound to loopback, so the process that answers hosted connectors never handles a file's
bytes or opens the originals folder. The operator publishes it, ideally on a private network. A link's page
shows only the link's title, the last characters of its upload ID and its expiry; it can add files, a note
and a reason to its own upload and nothing else. Responses forbid caching, framing and referrers, and the page
loads no scripts, fonts or anything from another site. Log lines carry outcomes and counts only: never the
secret, a file name, a position or a device.

The page has no sign-in: the link's secret is its only key, so whoever holds a link can use it. What that lets
them do is bounded here. Connections are capped and time out, so idle or slow ones can't hold the server; a
body is read only for a link that can take a submission, one at a time, within a deadline; a submission with
more files than a link takes is refused whole; and a flood of wrong links slows only wrong links. This process
opens the workspace as an unattended connection, so every file it saves is untrusted whatever a link says.
"""
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import re
import socket
import sys
import threading
import time
from urllib.parse import urlsplit

import calllog
from core_version import VERSION
import provenance
import uploads
import upload_tools

DEFAULT_PORT = 8232
MAX_BODY = uploads.MAX_FILES * 20 * 1024 * 1024 + 2 * 1024 * 1024
FAILED_PER_MINUTE = 30
MAX_CONNECTIONS = 16      # open connections at once; more are closed unanswered
HEADER_SECONDS = 20       # a request's line and headers must all arrive within this, and a silent connection is dropped
BODY_SECONDS = 600        # one submission's whole body must arrive within this, however it is paced
PURGE_SECONDS = 3600      # how often the running server deletes link rows past their time
MAX_PARTS = uploads.MAX_FILES + 8  # form parts read from one submission: the files and a few fields
AGENT = "serve-uploads"   # the writer recorded on what this process saves, set by the server itself
LINK_PATH = re.compile(r"/u/([A-Za-z0-9_-]{1,100})\Z")
REFUSED = ("This upload link can't be used: it was already used, has expired or was cancelled, or isn't a link "
           "Gizmo made. Ask for a new link.")
HEADERS = {
    "Cache-Control": "no-store", "Pragma": "no-cache", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff", "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                                "frame-ancestors 'none'; base-uri 'none'"),
}
STYLE = ("body{font-family:system-ui,sans-serif;max-width:32rem;margin:1rem auto;padding:0 1rem;line-height:1.4}"
         "label{display:block;margin:.8rem 0 .2rem}input,textarea,button{font-size:1rem;width:100%}"
         "button{padding:.7rem;margin-top:1rem}.ok{color:#14632b}.bad{color:#9b1c1c}small{color:#555}")
KEEP_LOCATION = ("To keep a photo's date and place, pick it with “Choose photos or PDFs”; on an iPhone, tap "
                 "Options there and turn on Location.")


def require_loopback(host):
    try:
        if host == "localhost" or ipaddress.ip_address(host).is_loopback:
            return host
    except ValueError:
        pass
    raise ValueError("serve-uploads binds to a loopback address only (such as 127.0.0.1); publish it through a "
                     "TLS-terminating proxy or private network on this host.")


def check_public_url(url):
    parts = urlsplit(url or "")
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if parts.scheme not in ("https", "http") or (parts.scheme == "http" and not local) or not parts.hostname \
            or parts.username or parts.query or parts.fragment:
        raise ValueError("--public-url is the https:// address where the upload page is published (http only on "
                         "this host), without credentials, query or fragment.")
    return url.rstrip("/")


class TooManyParts(ValueError):
    """More form parts than one submission may carry."""


def _parts(body, delimiter):
    """Each part between delimiters, sliced out one at a time so the body is never copied whole."""
    start = 0 if body.startswith(delimiter[2:]) else None
    at = len(delimiter) - 2 if start == 0 else body.find(delimiter)
    if start is None:
        if at < 0:
            return
        at += len(delimiter)
    count = 0
    while True:
        if body[at:at + 2] == b"--":
            return
        end = body.find(delimiter, at)
        if end < 0:
            raise ValueError("malformed part")
        count += 1
        if count > MAX_PARTS:
            raise TooManyParts("too many parts")
        yield at, end
        at = end + len(delimiter)


_FORM_DATA = re.compile(r'form-data\s*;\s*name="([^"]*)"(?:\s*;\s*filename="(.*)")?\s*', re.S)
_ESCAPED = re.compile(r'%22|%0D|%0A|\\"', re.I)


def _disposition(value):
    """(field name, file name or None) from a part's Content-Disposition. Browsers write the field name first
    and the file name last, with a double quote in the file name sent as %22 and a line break as %0D or %0A
    (older ones wrote a backslash before the quote), so the file name runs to the last quote of the line, not
    to the first."""
    match = _FORM_DATA.fullmatch(value)
    if match is None:  # another order or other parameters: take each as far as its closing quote
        name = re.search(r'\bname="([^"]*)"', value)
        filename = re.search(r'\bfilename="([^"]*)"', value)
        return (name.group(1) if name else None), (filename.group(1) if filename else None)
    filename = match.group(2)
    if filename is not None:
        plain = {"%22": '"', "%0d": " ", "%0a": " ", '\\"': '"'}
        filename = _ESCAPED.sub(lambda found: plain[found.group(0).lower()], filename)
    return match.group(1), filename


def parse_multipart(content_type, body):
    """(fields, files) from a multipart/form-data body: files as [(file name, declared type, bytes)].
    Raises TooManyParts past MAX_PARTS parts or uploads.MAX_FILES files, before copying their bytes."""
    match = re.search(r'boundary="?([^";]{1,200})"?', content_type or "")
    if not (content_type or "").lower().startswith("multipart/form-data") or not match:
        raise ValueError("expected multipart/form-data")
    delimiter = b"\r\n--" + match.group(1).encode("latin-1")
    fields, files = {}, []
    for start, end in _parts(body, delimiter):
        if body[start:start + 2] != b"\r\n":
            raise ValueError("malformed part")
        split = body.find(b"\r\n\r\n", start + 2, min(end, start + 8192))
        if split < 0:
            raise ValueError("malformed part")
        head = body[start + 2:split]
        headers = {}
        for line in head.decode("utf-8", "replace").split("\r\n"):
            key, _, value = line.partition(":")
            headers[key.strip().lower()] = value.strip()
        disposition = headers.get("content-disposition", "")
        name, filename = _disposition(disposition)
        if name is None:
            continue
        size = end - (split + 4)
        if filename is not None:
            # A browser sends a file input nobody used as a part with no name and no bytes: not a file.
            if filename or size:
                if len(files) >= uploads.MAX_FILES:  # before its bytes are copied
                    raise TooManyParts("too many files")
                files.append((filename, headers.get("content-type"), body[split + 4:end]))
        elif size <= 4096:
            fields[name] = body[split + 4:end].decode("utf-8", "replace")
    return fields, files


def _page(title, body):
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport "
            f"content='width=device-width,initial-scale=1'><meta name=referrer content=no-referrer>"
            f"<title>{escape(title)}</title><style>{STYLE}</style></head><body>{body}</body></html>").encode()


def form_page(link):
    context = link["context"]
    title = context.get("title") or "Upload to Gizmo"
    why = "" if context.get("why") else (
        "<label for=why>What are these for? <small>(optional)</small></label>"
        "<input id=why name=why maxlength=500>")
    body = (f"<h1>{escape(title)}</h1><p><small>Upload …{escape(link['upload_id'][-6:])} · open until "
            f"{escape(uploads.iso(link['expires']))} · up to {uploads.MAX_FILES} photos or PDFs, 20 MB each, "
            f"one submission</small></p>"
            f"<form method=post enctype=multipart/form-data>"
            f"<label for=files>Choose photos or PDFs</label>"
            f"<input id=files name=files type=file multiple accept='image/jpeg,image/png,image/gif,image/heic,image/heif,application/pdf'>"
            f"<label for=camera>Or take a photo</label>"
            f"<input id=camera name=files type=file accept=image/* capture=environment>"
            f"<p><small>{escape(KEEP_LOCATION)}</small></p>{why}"
            f"<label for=note>Note <small>(optional)</small></label><textarea id=note name=note rows=3 maxlength=1000></textarea>"
            f"<button type=submit>Upload</button></form>")
    return _page(title, body)


def result_page(title, result):
    rows = []
    for entry in result["files"]:
        name = escape(entry.get("original_filename") or f"File {entry['position']}")
        if entry["result"] == "saved":
            found = entry.get("date_and_location") or {}
            if entry.get("mime_type", "").startswith("image/"):
                facts = ("with its date and location" if found.get("taken") and found.get("position") else
                         "with its date, without a location" if found.get("taken") else
                         "with a location, without a date" if found.get("position") else
                         "without a date or location")
                rows.append(f"<li class=ok>{name}: saved, {facts}</li>")
            else:
                rows.append(f"<li class=ok>{name}: saved</li>")
        elif entry["result"] == "withdrawn":
            rows.append(f"<li class=bad>{name}: withdrawn since; it is not kept.</li>")
        else:
            rows.append(f"<li class=bad>{name}: not saved. {escape(entry.get('reason', ''))}</li>")
    saved = sum(1 for e in result["files"] if e["result"] == "saved")
    if saved:
        tail = "<p>It is safe to close this page.</p>"
    elif result["files"]:
        tail = "<p>Nothing was saved. You can go back and try again until the link expires.</p>"
    else:
        tail = "<p>No file was chosen. Go back and choose one.</p>"
    return _page(title, f"<h1>{escape(title)}</h1><p>{saved} of {len(result['files'])} saved.</p>"
                        f"<ul>{''.join(rows)}</ul>{tail}")


class Limiter:
    def __init__(self, limit=FAILED_PER_MINUTE, clock=None):
        import time
        self.limit, self.clock, self.seen, self.lock = limit, clock or time.monotonic, [], threading.Lock()

    def failed(self):
        with self.lock:
            now = self.clock()
            self.seen = [t for t in self.seen if t > now - 60]
            self.seen.append(now)

    def blocked(self):
        with self.lock:
            now = self.clock()
            return sum(1 for t in self.seen if t > now - 60) >= self.limit


class Server(ThreadingHTTPServer):
    """At most MAX_CONNECTIONS connections at once. One more is closed unanswered, so connections that say
    nothing or trickle can use up neither threads nor memory."""
    daemon_threads = True
    request_queue_size = MAX_CONNECTIONS

    def __init__(self, *args, connections=MAX_CONNECTIONS, **kwargs):
        super().__init__(*args, **kwargs)
        self.slots = threading.BoundedSemaphore(connections)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    housekeeping = None
    _kept = 0.0

    def service_actions(self):
        """Between requests: delete expired link rows on a schedule, so they go whether or not any tool is called."""
        super().service_actions()
        if self.housekeeping and time.monotonic() - self._kept >= PURGE_SECONDS:
            self._kept = time.monotonic()
            try:
                self.housekeeping()
            except Exception:  # a locked or missing table is tried again next time
                pass


def build_server(core, host="127.0.0.1", port=DEFAULT_PORT, log=None, limiter=None):
    """An HTTP server for the upload page. core is a writable Core for the workspace."""
    require_loopback(host)
    limiter = limiter or Limiter()
    receiving = threading.Lock()
    log = log or (lambda line: None)

    class Handler(BaseHTTPRequestHandler):
        server_version = "gizmo-uploads"
        sys_version = ""
        protocol_version = "HTTP/1.1"
        timeout = HEADER_SECONDS  # socket timeout: a silent connection is dropped

        def setup(self):
            super().setup()
            # One clock for the whole request line and headers, whatever the pacing: a sender who trickles a
            # byte at a time is cut off at the same moment as one who sends nothing.
            self._cut_off = False
            self._headers_timer = threading.Timer(self.timeout, self._cut)
            self._headers_timer.daemon = True
            self._headers_timer.start()

        def _cut(self):
            self._cut_off = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        def parse_request(self):
            parsed = super().parse_request()
            self._headers_timer.cancel()  # the headers arrived; a body has its own deadline
            if self._cut_off:  # what was read is whatever had arrived when the time ran out: not a request
                self.close_connection = True
                return False
            return parsed

        def finish(self):
            self._headers_timer.cancel()
            try:
                super().finish()
            except OSError:
                pass  # the connection was cut

        def log_message(self, *_args):
            pass  # the default line holds the path, which holds the secret

        def _send(self, status, body, content_type="text/html; charset=utf-8", extra=None):
            self.send_response(status)
            for key, value in {**HEADERS, **(extra or {})}.items():
                self.send_header(key, value)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.close_connection = True
            try:
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
            except OSError:
                pass  # the other side has gone; there is nobody to answer

        def _refuse(self, outcome):
            limiter.failed()
            log({"event": "upload_page", "method": self.command, "outcome": outcome})
            self._send(404, _page("Upload link", f"<p>{escape(REFUSED)}</p>"))

        def _secret(self):
            match = LINK_PATH.fullmatch(urlsplit(self.path).path)
            return match.group(1) if match else None

        def _limited(self):
            """Too many wrong links in the last minute. Only another wrong link is turned away: a link that opens
            is still served, so a flood of guesses can't lock the person out of their own link."""
            if not limiter.blocked():
                return False
            log({"event": "upload_page", "method": self.command, "outcome": "rate_limited"})
            self._send(429, _page("Upload link", "<p>Too many attempts. Wait a minute.</p>"),
                       extra={"Retry-After": "60"})
            return True

        def _read_body(self, length):
            """The request body, or None when it doesn't arrive whole within BODY_SECONDS. The deadline is one
            wall-clock time for the whole body: it is checked after every read from the socket, and no read waits
            past it, so neither a stalled nor a trickled body holds the submission lock longer."""
            deadline, chunks, left = time.monotonic() + BODY_SECONDS, [], length
            while left:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    self.connection.settimeout(min(self.timeout, remaining))
                    chunk = self.rfile.read1(min(left, 1024 * 1024))
                except OSError:  # includes the socket timeout
                    return None
                if not chunk:
                    return None
                chunks.append(chunk)
                left -= len(chunk)
            try:
                self.connection.settimeout(self.timeout)
            except OSError:
                return None
            return b"".join(chunks)

        def do_GET(self):
            secret = self._secret()
            link = uploads.Links(core.store).by_secret(secret) if secret else None
            if link is None:
                return None if self._limited() else self._refuse("refused")
            log({"event": "upload_page", "method": "GET", "outcome": "ok"})
            self._send(200, form_page(link))

        do_HEAD = do_GET

        def do_POST(self):
            secret = self._secret()
            length = self.headers.get("Content-Length", "")
            if secret is None or uploads.Links(core.store).by_secret(secret) is None:
                return None if self._limited() else self._refuse("refused")
            if not (length.isascii() and length.isdigit() and len(length) <= 12):
                return self._send(400, _page("Upload link", "<p>Send the form again.</p>"))
            if int(length) > MAX_BODY:
                log({"event": "upload_page", "method": "POST", "outcome": "too_large"})
                return self._send(413, _page("Upload link", f"<p>That is more than {uploads.MAX_FILES} files of "
                                                            "20 MB. Choose fewer files.</p>"))
            # One submission at a time, from its first byte to its last save, so only one is ever in memory.
            if not receiving.acquire(blocking=False):
                log({"event": "upload_page", "method": "POST", "outcome": "busy"})
                return self._send(503, _page("Upload link", "<p>Another upload is arriving. Try again in a "
                                                            "minute.</p>"), extra={"Retry-After": "30"})
            try:
                self._receive(secret, int(length))
            finally:
                receiving.release()

        def _receive(self, secret, length):
            too_many = _page("Upload link", f"<p>A link takes at most {uploads.MAX_FILES} files. Go back and "
                                            "choose fewer; nothing was saved.</p>")
            body = self._read_body(length)
            if body is None:
                log({"event": "upload_page", "method": "POST", "outcome": "incomplete"})
                return self._send(408, _page("Upload link", "<p>The files didn't arrive whole. Try again.</p>"))
            try:
                fields, files = parse_multipart(self.headers.get("Content-Type"), body)
            except TooManyParts:
                log({"event": "upload_page", "method": "POST", "outcome": "too_many_files"})
                return self._send(413, too_many)
            except ValueError:
                log({"event": "upload_page", "method": "POST", "outcome": "bad_request"})
                return self._send(400, _page("Upload link", "<p>The form didn't arrive whole. Try again.</p>"))
            finally:
                del body
            if not files:
                link = uploads.Links(core.store).by_secret(secret)
                return self._send(200, result_page((link["context"].get("title") if link else None) or "Upload",
                                                   {"files": []}))
            # The writer is this process, named by the server itself, never by anything a request says.
            token = provenance.CLIENT.set({provenance.CONFIGURED_AGENT: AGENT})
            try:
                result = core.save_submission(secret, files, note=fields.get("note"), why=fields.get("why"))
            except upload_tools.LinkRefused:
                return self._refuse("refused")
            except upload_tools.TooManyFiles:
                log({"event": "upload_page", "method": "POST", "outcome": "too_many_files"})
                return self._send(413, too_many)
            except Exception as exc:
                log({"event": "upload_page", "method": "POST", "outcome": "error",
                     "error_category": type(exc).__name__})
                return self._send(500, _page("Upload link", "<p>Gizmo couldn't save the files. Try again; "
                                                            "files already saved won't be saved twice.</p>"))
            finally:
                provenance.CLIENT.reset(token)
            saved = sum(1 for e in result["files"] if e["result"] == "saved")
            log({"event": "upload_page", "method": "POST", "outcome": "ok", "files": len(result["files"]),
                 "saved": saved, "status": result["status"]})
            link = uploads.Links(core.store).get(result["upload_id"])
            self._send(200, result_page((link["context"].get("title") if link else None) or "Upload", result))

        def _other(self):
            self._send(405, _page("Upload link", "<p>Not served.</p>"), extra={"Allow": "GET, POST"})

        do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _other

    server = Server((host, port), Handler)
    # Also finishes a withdrawal that stopped before it reached the link table.
    server.housekeeping = lambda: uploads.forget_withdrawn(core.store, core.store.read()[1])
    return server


def serve(args):
    from core import Core
    import gateway
    host = require_loopback(args.host)
    url = check_public_url(args.public_url)
    # Unattended: nobody at this process vouches for what arrives, so Core refuses any level above untrusted.
    core = Core(args.workspace, writable=True, unattended=True)
    uploads.Links(core.store).configure("public_url", url)
    call_log = calllog.CallLog(args.workspace, workspace=gateway.workspace_id(args.workspace),
                               profile="serve-uploads", core_version=VERSION, client_label="serve-uploads")

    def log(line):
        call_log.write(line)
        sys.stderr.write(json.dumps(line) + "\n")

    server = build_server(core, host, args.port, log)
    log({"event": "start", "mode": "serve-uploads"})
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
