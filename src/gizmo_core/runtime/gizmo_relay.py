#!/usr/bin/env python3
"""Stdio relay from one MCP client app to the shared local Gizmo server (DR-026).

Apps launch this instead of `gizmo-core serve`. It forwards newline-delimited JSON-RPC between
the app (stdin/stdout) and the server's Unix socket. When the server restarts, for example after
a deploy, the relay reconnects and replays the app's own `initialize` request and
`notifications/initialized`, swallowing the duplicate initialize response, so the app keeps
working without a restart. A call that was in flight when the connection dropped gets a
retryable JSON-RPC error; Gizmo writes are idempotent by operation ID, so a retry applies once.

A new server may offer other tools than the app listed. After each reconnection the relay lists the tools
itself and, when they differ from what the app last saw, sends the app `notifications/tools/list_changed`,
so an open session can fetch the new list. The server's own list never changes while it runs, so the relay,
not the server, declares `tools.listChanged` in the initialize response.

Standard library only: it lives outside the release folders, and apps keep it running across deploys.

Self-update: when this script's file is replaced (a deploy installs a new relay), the relay restarts
itself in place with exec at the next quiet moment: no call waiting for an answer, no partly read message
from the app, and a live server connection. The process, its pipes to the app and the app's session stay
the same; the new code reconnects and replays the app's initialize, as after a server restart. A new file
that doesn't compile is skipped until it is replaced again. GIZMO_RELAY_SELF_UPDATE=0 turns this off.
"""
import argparse
import base64
import select
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

REINIT_PREFIX = "gizmo-relay-reinit-"
TOOLS_PREFIX = "gizmo-relay-tools-"
RESUME_ENV = "GIZMO_RELAY_RESUME"  # handed to the restarted relay: the app's initialize, tool digest and counters
UNKNOWN_TOOLS = "unknown"  # the app may have listed tools through a relay that kept no digest; equals no digest
TOOLS_CHANGED = json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}).encode()
CHECK_SECONDS = 1.0
SETTLE_SECONDS = 1.0  # a replaced file must stay unchanged this long before the relay restarts into it
LAST_LINES = b'if __name__ == "__main__":\n    main()'  # a complete relay file ends with these lines
INTERRUPTED = ("Gizmo restarted while this call was running. Retry it; "
               "reuse the same operation_id for writes so it applies once.")
UNAVAILABLE = "The local Gizmo server is not running. Try again shortly."
MAX_FILE_BYTES = 20 * 1024 * 1024
PATH_TOOLS = {"capture_image", "capture_file"}
LOOKUP_TOOLS = {"find_input_captures"}
# Request _meta the relay adds when it read a file: facts about the file a chat can't set itself.
META_FILE = "gizmo/file"
META_FILES = "gizmo/files"
# Hidden folders where chat apps keep files the user attached; allowed despite the hidden-folder rule.
UPLOAD_FOLDERS = {(".claude", "uploads"), (".codex", "attachments")}
EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/heic": ".heic", "image/heif": ".heif",
              "application/pdf": ".pdf", "video/mp4": ".mp4", "video/quicktime": ".mov"}
# Files capture_file keeps as original bytes. (Same names as document_capture.EXTENSIONS: the relay is stdlib-only.)
BYTE_FILES = (".pdf", ".mp4", ".mov")


def _roots():
    """Folders a path may come from: the home folder and the system and app temporary folders."""
    roots = {Path.home(), Path("/private/tmp"), Path("/tmp"), Path(tempfile.gettempdir())}
    return {root.resolve() for root in roots if root.exists()}


def read_local(path):
    """Read one file an agent asked to save, on the client side, under Core's path rules."""
    given = Path(str(path)).expanduser()
    if not given.is_absolute():
        raise ValueError("Give the file's absolute path.")
    try:
        resolved = given.resolve(strict=True)
    except OSError:
        raise ValueError("There is no file at that path.") from None
    root = next((r for r in sorted(_roots(), key=lambda r: -len(r.parts)) if resolved.is_relative_to(r)), None)
    if root is None or not resolved.is_file():
        raise ValueError("Save files from your home folder or a temporary folder.")
    inside = resolved.relative_to(root).parts
    at_home = root == Path.home().resolve()
    visible = inside[2:] if at_home and tuple(inside[:2]) in UPLOAD_FOLDERS else inside
    if any(part.startswith(".") for part in visible) or (at_home and inside[:1] == ("Library",)):
        raise ValueError("Gizmo doesn't read hidden folders or application data (chat upload folders are allowed).")
    if resolved.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"Files are limited to {MAX_FILE_BYTES // (1024 * 1024)} MiB.")
    return resolved, resolved.read_bytes()


def origin(resolved, raw):
    """What the file itself says: its name, the folder it sits in (that one folder only, never the
    path) and its SHA-256. The folder is left out when it is a root such as the home folder."""
    found = {"name": resolved.name, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
    parent = resolved.parent
    if parent.name and not parent.name.startswith(".") and parent not in _roots():
        found["folder"] = parent.name
    return found


def resolve_paths(name, arguments, meta=None):
    """Replace a local path with the file's bytes (images, PDFs, videos) or text (other files) before forwarding.
    A name the chat gave is kept; the file's own name, folder and SHA-256 go in meta[META_FILE]."""
    if name in LOOKUP_TOOLS:
        return _resolve_lookup(arguments, meta)
    if name not in PATH_TOOLS or not isinstance(arguments, dict) or not arguments.get("path"):
        return arguments
    resolved, raw = read_local(arguments["path"])
    arguments = {k: v for k, v in arguments.items() if k != "path"}
    # A PDF or video travels as bytes; Core checks it.
    if name == "capture_image" or resolved.name.casefold().endswith(BYTE_FILES) or raw[:5] == b"%PDF-":
        arguments["data_base64"] = base64.b64encode(raw).decode("ascii")
    else:
        try:
            arguments["content"] = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("capture_file keeps text files, PDFs and MP4 or MOV videos; save images with "
                             "capture_image.") from None
    arguments.setdefault("filename", resolved.name)
    if meta is not None:
        meta[META_FILE] = origin(resolved, raw)
    return arguments


def _resolve_lookup(arguments, meta):
    """find_input_captures(paths=[...]): send each file's SHA-256 instead of reading it on the server."""
    if not isinstance(arguments, dict) or not arguments.get("paths"):
        return arguments
    paths = arguments["paths"]
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        raise ValueError("paths is a list of absolute file paths.")
    files = [origin(*read_local(p)) for p in paths]
    arguments = {k: v for k, v in arguments.items() if k != "paths"}
    arguments["content_sha256"] = [*(arguments.get("content_sha256") or []), *(f["sha256"] for f in files)]
    if meta is not None:
        meta[META_FILES] = [{k: f[k] for k in ("name", "folder", "sha256") if k in f} for f in files]
    return arguments


def save_image_locally(result):
    """Write a returned original to a private local file and return its path instead of base64."""
    structured = result.get("structuredContent")
    holder = structured.get("result") if isinstance(structured, dict) and isinstance(structured.get("result"), dict) else structured
    if not isinstance(holder, dict) or not isinstance(holder.get("data_base64"), str):
        return result
    raw = base64.b64decode(holder["data_base64"])
    original = holder.get("original_image") or holder.get("original_file") or {}
    folder = Path(tempfile.gettempdir()) / "gizmo-images"
    folder.mkdir(mode=0o700, exist_ok=True)
    extension = EXTENSIONS.get(original.get("mime_type"), ".bin")
    target = folder / f"{holder.get('source_id', 'image')}{extension}"
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as handle:
        handle.write(raw)
    os.replace(handle.name, target)
    del holder["data_base64"]
    holder["saved_to"] = str(target)
    sips = shutil.which("sips") or ("/usr/bin/sips" if os.path.exists("/usr/bin/sips") else None)
    if extension in (".heic", ".heif") and sips:
        preview = target.with_suffix(".preview.jpg")
        done = subprocess.run([sips, "-s", "format", "jpeg", str(target), "--out", str(preview)],
                              capture_output=True, timeout=60)
        if done.returncode == 0 and preview.exists():
            holder["preview_jpeg"] = str(preview)
    holder["delivery"] = "The local relay wrote the original to saved_to; open that file to view it."
    result = dict(result)
    result["content"] = [{"type": "text", "text": json.dumps(structured)}]
    return result


def tool_error(ident, text):
    return json.dumps({"jsonrpc": "2.0", "id": ident,
                       "result": {"content": [{"type": "text", "text": text}], "isError": True}}).encode()


def _parse(line):
    try:
        message = json.loads(line)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


def tools_digest(reply):
    """Digest of a tools/list reply, whatever the order of its tools and keys; None if it isn't a list of tools."""
    result = reply.get("result")
    tools = result.get("tools") if isinstance(result, dict) else None
    if not isinstance(tools, list):
        return None
    rows = sorted(json.dumps(tool, sort_keys=True) for tool in tools)
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()


def _signature(path):
    """Identity of the file at path (inode, size, modification time), or None if it can't be read."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


class Relay:
    def __init__(self, path, stdin, stdout, wait_seconds=30.0, log=None, meta=None, script=None, command=None,
                 resume=None, check_seconds=CHECK_SECONDS, settle_seconds=SETTLE_SECONDS):
        self.path = path
        # App label and session ID the server records with each save (initialize _meta).
        self.meta = {k: v for k, v in (meta or {}).items() if v}
        self.stdin = stdin
        self.stdout = stdout
        self.wait_seconds = wait_seconds
        self.log = log or (lambda text: None)
        self.state = threading.Condition()
        self.out = threading.Lock()
        self.sock = None
        self.reader = None
        self.init_line = None
        self.initialized_line = None
        self.pending = set()
        self.calls = {}  # request key -> tool or method name, for results the relay reads or rewrites
        self.tools = None  # digest of the tool list the app last fetched or was told about; None before the first
        self.reinits = 0
        self.closed = False
        # Self-update: the file this relay runs from, and the command line that started it.
        self.script, self.command, self.check_seconds = script, command, check_seconds
        self.signature = _signature(script) if script else None
        self.settle_seconds = settle_seconds
        self.seen = (self.signature, time.monotonic())  # last signature seen and when it first appeared
        self.resumed = bool(resume)
        if resume:
            self.init_line = resume["init"].encode() if resume.get("init") else None
            self.initialized_line = resume["initialized"].encode() if resume.get("initialized") else None
            self.reinits = int(resume.get("reinits") or 0)
            # An older relay hands over no digest: treat the app's list as out of date, once.
            self.tools = resume.get("tools", UNKNOWN_TOOLS if self.initialized_line else None)

    # -- output to the app -------------------------------------------------
    def emit(self, line):
        with self.out:
            self.stdout.write(line if line.endswith(b"\n") else line + b"\n")
            self.stdout.flush()

    def error(self, ident, text):
        self.emit(json.dumps({"jsonrpc": "2.0", "id": ident,
                              "error": {"code": -32000, "message": text}}).encode())

    # -- connection management ---------------------------------------------
    def _connect_once(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(self.path)
        except OSError:
            sock.close()
            return None
        return sock

    def _handshake(self, sock):
        """Replay the app's initialize on a fresh connection; return a reader positioned after it."""
        reader = sock.makefile("rb")
        if self.init_line is None:
            return reader
        self.reinits += 1
        ident = f"{REINIT_PREFIX}{self.reinits}"
        message = json.loads(self.init_line)
        message["id"] = ident
        sock.sendall(json.dumps(message).encode() + b"\n")
        while True:
            line = reader.readline()
            if not line:
                raise ConnectionError("server closed during re-initialization")
            reply = _parse(line)
            if reply is not None and reply.get("id") == ident and "method" not in reply:
                break
            self.emit(line)  # e.g. a log notification sent during startup
        if self.initialized_line is not None:
            sock.sendall(self.initialized_line)
            if self.tools is not None:  # pump_server reads the reply, so the app's calls don't wait for it
                sock.sendall(json.dumps({"jsonrpc": "2.0", "id": f"{TOOLS_PREFIX}{self.reinits}",
                                         "method": "tools/list", "params": {}}).encode() + b"\n")
        return reader

    def _tools_listed(self, reply, asked_by_app):
        """Remember the tool list the app now has, or tell the app when the relay's own look found another one."""
        digest = tools_digest(reply)
        with self.state:
            changed = digest is not None and digest != self.tools
            if changed:
                self.tools = digest
        if changed and not asked_by_app:
            self.log("the server's tools changed; telling the app")
            self.emit(TOOLS_CHANGED)

    def connect(self, deadline=None):
        """Connect (and re-initialize if needed), retrying until deadline; None means forever."""
        delay = 0.05
        while not self.closed:
            sock = self._connect_once()
            if sock is not None:
                try:
                    reader = self._handshake(sock)
                except (OSError, ConnectionError, ValueError):
                    sock.close()
                else:
                    with self.state:
                        self.sock, self.reader = sock, reader
                        self.state.notify_all()
                    self.log("connected")
                    return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(delay)
            delay = min(delay * 2, 1.0)
        return False

    def _drop(self, sock):
        """Forget a dead connection and fail the calls that were waiting on it."""
        with self.state:
            if self.sock is sock:
                self.sock, self.reader = None, None
            failed, self.pending = self.pending, set()
            for key in failed:
                self.calls.pop(key, None)  # never answered now; a leftover would block self-update
        try:
            sock.close()
        except OSError:
            pass
        for key in failed:
            self.error(json.loads(key), INTERRUPTED)

    # -- server to app -----------------------------------------------------
    def pump_server(self):
        while not self.closed:
            with self.state:
                while self.sock is None and not self.closed:
                    self.state.wait()
                sock, reader = self.sock, self.reader
            if sock is None:
                return
            try:
                for line in iter(reader.readline, b""):
                    reply = _parse(line)
                    if reply is not None and "id" in reply and "method" not in reply:
                        if str(reply["id"]).startswith(TOOLS_PREFIX):
                            self._tools_listed(reply, asked_by_app=False)
                            continue
                        key = json.dumps(reply["id"])
                        with self.state:
                            self.pending.discard(key)
                            tool = self.calls.pop(key, None)
                        if tool == "tools/list":
                            self._tools_listed(reply, asked_by_app=True)
                        elif tool == "initialize":
                            result = reply.get("result")
                            offered = result.get("capabilities") if isinstance(result, dict) else None
                            if isinstance(offered, dict) and isinstance(offered.get("tools"), dict):
                                offered["tools"]["listChanged"] = True
                                line = json.dumps(reply).encode() + b"\n"
                        elif tool == "get_image_original" and isinstance(reply.get("result"), dict):
                            try:
                                reply["result"] = save_image_locally(reply["result"])
                                line = json.dumps(reply).encode() + b"\n"
                            except (OSError, ValueError, subprocess.SubprocessError):
                                pass  # deliver the original reply unchanged
                    self.emit(line)
            except OSError:
                pass
            self._drop(sock)
            if not self.closed:
                self.log("server disconnected; reconnecting")
                self.connect()

    # -- app to server -----------------------------------------------------
    def send(self, line, message):
        request = message is not None and "method" in message and "id" in message
        deadline = time.monotonic() + self.wait_seconds
        with self.state:
            while self.sock is None and not self.closed:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.state.wait(left)
            sock = self.sock
            if sock is not None and request:
                self.pending.add(json.dumps(message["id"]))
        if sock is None:
            if request:
                with self.state:
                    self.calls.pop(json.dumps(message["id"]), None)
                self.error(message["id"], UNAVAILABLE)
            return
        try:
            sock.sendall(line)
        except OSError:
            pass  # the server pump notices the drop and fails the pending call

    def _lines(self):
        """The app's lines, read straight from its pipe so that no unread input sits in a buffer this
        process would lose on exec. Between lines, and while idle, check for a new relay file."""
        fd = self.stdin.fileno()
        buffered = b""
        while True:
            while b"\n" in buffered:
                line, buffered = buffered.split(b"\n", 1)
                yield line + b"\n"
            if not buffered:
                self.maybe_restart()
            ready, _, _ = select.select([fd], [], [], self.check_seconds)
            if not ready:
                continue
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                if buffered.strip():
                    yield buffered + b"\n"
                return
            buffered += chunk

    def maybe_restart(self):
        """exec the replaced relay file when nothing is in flight. Called only from the app-reading thread,
        which is the only one that sends requests, with no partly read app input."""
        if not self.script or not self.command:
            return
        signature = _signature(self.script)
        if signature is None or signature == self.signature:
            return
        if signature != self.seen[0]:
            self.seen = (signature, time.monotonic())  # still being written, perhaps: wait until it settles
            return
        if time.monotonic() - self.seen[1] < self.settle_seconds:
            return
        try:
            source = Path(self.script).read_bytes()
            if not source.rstrip().endswith(LAST_LINES):
                raise ValueError("incomplete file")
            compile(source, str(self.script), "exec")
        except (OSError, SyntaxError, ValueError) as exc:
            self.signature = signature  # skip this version; a later replacement is checked again
            self.log(f"not restarting: the new relay file doesn't compile ({exc.__class__.__name__})")
            return
        with self.state:
            if self.pending or self.calls or self.sock is None or self.closed:
                return  # try again at the next quiet moment
            resume = {"init": self.init_line.decode() if self.init_line else None,
                      "initialized": self.initialized_line.decode() if self.initialized_line else None,
                      "reinits": self.reinits, "tools": self.tools}
            env = {**os.environ, RESUME_ENV: base64.b64encode(json.dumps(resume).encode()).decode("ascii")}
            self.log("relay file changed; restarting in place")
            with self.out:  # never cut a line to the app in half
                try:
                    self.stdout.flush()
                    sys.stderr.flush()
                    os.execve(self.command[0], self.command, env)
                except OSError as exc:
                    self.signature = signature
                    self.log(f"restart failed ({exc.__class__.__name__}); keeping the running relay")

    def pump_app(self):
        for line in self._lines():
            if not line.strip():
                continue
            message = _parse(line)
            if message is not None:
                if message.get("method") == "initialize" and "id" in message:
                    if self.meta and isinstance(message.get("params"), dict):
                        params = message["params"]
                        params["_meta"] = {**(params.get("_meta") or {}), **self.meta}
                        line = json.dumps(message).encode() + b"\n"
                    self.init_line = line
                    with self.state:
                        self.calls[json.dumps(message["id"])] = "initialize"
                elif message.get("method") == "tools/list" and "id" in message:
                    # The server sends its tools in one page; a later page alone would say nothing about the list.
                    if not (isinstance(message.get("params"), dict) and message["params"].get("cursor")):
                        with self.state:
                            self.calls[json.dumps(message["id"])] = "tools/list"
                elif message.get("method") == "notifications/initialized":
                    self.initialized_line = line
                elif message.get("method") == "tools/call" and "id" in message:
                    params = message.get("params") if isinstance(message.get("params"), dict) else {}
                    name = params.get("name")
                    arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                    if (name in PATH_TOOLS and arguments.get("path")) or (name in LOOKUP_TOOLS and arguments.get("paths")):
                        meta = dict(params.get("_meta") or {})
                        try:
                            params["arguments"] = resolve_paths(name, arguments, meta)
                        except (OSError, ValueError) as exc:
                            self.emit(tool_error(message["id"], str(exc)))
                            continue
                        params["_meta"] = meta
                        line = json.dumps(message).encode() + b"\n"
                    elif name == "get_image_original":
                        with self.state:
                            self.calls[json.dumps(message["id"])] = name
            self.send(line if line.endswith(b"\n") else line + b"\n", message)

    def run(self):
        # A relay restarted in place waits for the server as long as it takes, as a running relay does.
        if not self.connect(deadline=None if self.resumed else time.monotonic() + self.wait_seconds):
            self.log(f"no Gizmo server at {self.path}")
            return 1
        threading.Thread(target=self.pump_server, daemon=True).start()
        try:
            self.pump_app()
        finally:
            with self.state:
                self.closed = True
                sock = self.sock
                self.state.notify_all()
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--socket", default=os.environ.get("GIZMO_SOCKET"), help="Shared server socket path.")
    parser.add_argument("--wait", type=float, default=30.0, help="Seconds to wait for the server (default 30).")
    parser.add_argument("--app", default=os.environ.get("GIZMO_APP"),
                        help="Label recorded with each save, for example claude-desktop, claude-code or codex.")
    parser.add_argument("--session-env", default="CLAUDE_CODE_SESSION_ID",
                        help="Environment variable holding this client's session or thread ID, if it sets one.")
    args = parser.parse_args()
    if not args.socket:
        parser.error("give --socket or set GIZMO_SOCKET")

    def log(text):
        sys.stderr.write(json.dumps({"event": "relay", "detail": text}) + "\n")
        sys.stderr.flush()

    meta = {"gizmo/app": args.app, "gizmo/session": os.environ.get(args.session_env) if args.session_env else None}
    resume = None
    encoded = os.environ.pop(RESUME_ENV, None)
    if encoded:
        try:
            resume = json.loads(base64.b64decode(encoded))
        except ValueError:
            resume = None
        log("restarted with the updated relay file")
    script, command = None, None
    if os.environ.get("GIZMO_RELAY_SELF_UPDATE", "1") != "0":
        script = os.path.abspath(__file__)
        original = list(getattr(sys, "orig_argv", None) or [sys.executable, *sys.argv])
        command = [sys.executable, *original[1:]]
    check = float(os.environ.get("GIZMO_RELAY_CHECK_SECONDS") or CHECK_SECONDS)
    settle = float(os.environ.get("GIZMO_RELAY_SETTLE_SECONDS") or SETTLE_SECONDS)
    relay = Relay(os.path.expanduser(args.socket), sys.stdin.buffer, sys.stdout.buffer, args.wait, log, meta,
                  script=script, command=command, resume=resume, check_seconds=check, settle_seconds=settle)
    raise SystemExit(relay.run())


if __name__ == "__main__":
    main()
