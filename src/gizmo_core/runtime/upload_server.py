"""gizmo-core serve-uploads: the small page behind one-time upload links.

It runs on its own, bound to loopback, so the process that answers hosted connectors never handles a file's
bytes or opens the originals folder. The operator publishes it, ideally on a private network. A link's page
shows only the link's title, the last characters of its upload ID and its expiry; it can add files, a note
and a reason to its own upload and nothing else. Responses forbid caching, framing and referrers, and the page
loads no scripts, fonts or anything from another site. Log lines carry outcomes and counts only: never the
secret, a file name, a position or a device.
"""
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import re
import sys
import threading
from urllib.parse import urlsplit

import calllog
from core_version import VERSION
import provenance
import uploads
import upload_tools

DEFAULT_PORT = 8232
MAX_BODY = uploads.MAX_FILES * 20 * 1024 * 1024 + 2 * 1024 * 1024
FAILED_PER_MINUTE = 30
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


def parse_multipart(content_type, body):
    """(fields, files) from a multipart/form-data body: files as [(file name, declared type, bytes)]."""
    match = re.search(r'boundary="?([^";]{1,200})"?', content_type or "")
    if not (content_type or "").lower().startswith("multipart/form-data") or not match:
        raise ValueError("expected multipart/form-data")
    delimiter = b"\r\n--" + match.group(1).encode("latin-1")
    fields, files = {}, []
    for part in (b"\r\n" + body).split(delimiter)[1:]:
        if part.startswith(b"--"):
            break
        head, separator, content = part[2:].partition(b"\r\n\r\n")
        if not separator:
            raise ValueError("malformed part")
        headers = {}
        for line in head.decode("utf-8", "replace").split("\r\n"):
            key, _, value = line.partition(":")
            headers[key.strip().lower()] = value.strip()
        disposition = headers.get("content-disposition", "")
        name = re.search(r'\bname="([^"]*)"', disposition)
        filename = re.search(r'\bfilename="([^"]*)"', disposition)
        if name is None:
            continue
        if filename is not None:
            if filename.group(1) or content:
                files.append((filename.group(1), headers.get("content-type"), content))
        elif len(content) <= 4096:
            fields[name.group(1)] = content.decode("utf-8", "replace")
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
            f"<input id=files name=files type=file multiple accept='image/jpeg,image/png,image/heic,image/heif,application/pdf'>"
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


def build_server(core, host="127.0.0.1", port=DEFAULT_PORT, log=None, limiter=None):
    """An HTTP server for the upload page. core is a writable Core for the workspace."""
    require_loopback(host)
    limiter = limiter or Limiter()
    saving = threading.Lock()
    log = log or (lambda line: None)

    class Handler(BaseHTTPRequestHandler):
        server_version = "gizmo-uploads"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass  # the default line holds the path, which holds the secret

        def _send(self, status, body, content_type="text/html; charset=utf-8", extra=None):
            self.send_response(status)
            for key, value in {**HEADERS, **(extra or {})}.items():
                self.send_header(key, value)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            self.close_connection = True

        def _refuse(self, outcome):
            limiter.failed()
            log({"event": "upload_page", "method": self.command, "outcome": outcome})
            self._send(404, _page("Upload link", f"<p>{escape(REFUSED)}</p>"))

        def _secret(self):
            match = LINK_PATH.fullmatch(urlsplit(self.path).path)
            return match.group(1) if match else None

        def do_GET(self):
            if limiter.blocked():
                log({"event": "upload_page", "method": "GET", "outcome": "rate_limited"})
                return self._send(429, _page("Upload link", "<p>Too many attempts. Wait a minute.</p>"),
                                  extra={"Retry-After": "60"})
            secret = self._secret()
            link = uploads.Links(core.store).by_secret(secret) if secret else None
            if link is None:
                return self._refuse("refused")
            log({"event": "upload_page", "method": "GET", "outcome": "ok"})
            self._send(200, form_page(link))

        do_HEAD = do_GET

        def do_POST(self):
            if limiter.blocked():
                log({"event": "upload_page", "method": "POST", "outcome": "rate_limited"})
                return self._send(429, _page("Upload link", "<p>Too many attempts. Wait a minute.</p>"),
                                  extra={"Retry-After": "60"})
            secret = self._secret()
            length = self.headers.get("Content-Length", "")
            if secret is None or uploads.Links(core.store).by_secret(secret) is None:
                return self._refuse("refused")
            if not length.isdigit():
                return self._send(411, _page("Upload link", "<p>Send the form again.</p>"))
            if int(length) > MAX_BODY:
                log({"event": "upload_page", "method": "POST", "outcome": "too_large"})
                return self._send(413, _page("Upload link", f"<p>That is more than {uploads.MAX_FILES} files of "
                                                            "20 MB. Choose fewer files.</p>"))
            body = self.rfile.read(int(length))
            try:
                fields, files = parse_multipart(self.headers.get("Content-Type"), body)
            except ValueError:
                log({"event": "upload_page", "method": "POST", "outcome": "bad_request"})
                return self._send(400, _page("Upload link", "<p>The form didn't arrive whole. Try again.</p>"))
            if not files:
                link = uploads.Links(core.store).by_secret(secret)
                return self._send(200, result_page((link["context"].get("title") if link else None) or "Upload",
                                                   {"files": []}))
            with saving:
                token = provenance.CLIENT.set({"saved_by": "upload link"})
                try:
                    result = core.save_submission(secret, files, note=fields.get("note"), why=fields.get("why"))
                except upload_tools.LinkRefused:
                    return self._refuse("refused")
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

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def serve(args):
    from core import Core
    import gateway
    host = require_loopback(args.host)
    url = check_public_url(args.public_url)
    core = Core(args.workspace, writable=True)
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
