"""One shared local server: an owner-only Unix socket with a forked child per client (DR-026).

The parent loads Gizmo once and only accepts connections. Each accepted connection gets its own
child process, which runs the ordinary stdio MCP server with the connection as stdin and stdout.
Sessions therefore stay as isolated as separate stdio processes, a slow call in one app never
holds up another, and no TCP port is opened. Peers must run as the server's own uid.
"""
import ctypes
import ctypes.util
import os
import signal
import socket
import stat
import struct
import sys
import threading
import traceback
from pathlib import Path

import snapshot_cache


def peer_uid(conn):
    """The connecting process's uid: getpeereid on macOS/BSD, SO_PEERCRED on Linux."""
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    try:
        getpeereid = libc.getpeereid
    except AttributeError:
        size = struct.calcsize("3i")
        return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))[1]
    uid, gid = ctypes.c_uint32(), ctypes.c_uint32()
    if getpeereid(conn.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
        raise OSError(ctypes.get_errno(), "getpeereid failed")
    return uid.value


def bind(path):
    """Bind a listening socket at path inside an owner-only folder; refuse a live or foreign file."""
    path = Path(path)
    folder = path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise PermissionError(f"{folder} must be a folder owned by this user with mode 0700.")
    if path.is_symlink() or path.exists():
        if not stat.S_ISSOCK(path.lstat().st_mode):
            raise FileExistsError(f"{path} exists and is not a socket.")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(str(path))
        except (ConnectionRefusedError, FileNotFoundError):
            path.unlink()  # stale socket from a previous run
        else:
            raise RuntimeError(f"Another server is already listening on {path}.")
        finally:
            probe.close()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    previous = os.umask(0o177)
    try:
        listener.bind(str(path))
    finally:
        os.umask(previous)
    os.chmod(path, 0o600)
    listener.listen(16)
    return listener


def serve(path, run_child, log=lambda event: None):
    """Accept connections until SIGTERM/SIGINT; run_child() serves one connection on fds 0 and 1."""
    # Keeping a loaded state starts a thread, and this process must fork from a single one: only children keep any.
    snapshot_cache.CACHE.suspend()
    listener = bind(path)
    identity = os.stat(path).st_ino
    children = set()

    def reap(*_):
        while children:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                children.clear()
                return
            if pid == 0:
                return
            children.discard(pid)

    def stop(signum, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGCHLD, reap)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log({"event": "listening", "socket": str(path)})
    try:
        while True:
            conn, _ = listener.accept()
            try:
                uid = peer_uid(conn)
            except OSError:
                uid = None
            if uid != os.getuid():
                log({"event": "refused", "reason": "peer uid"})
                conn.close()
                continue
            if threading.active_count() != 1:
                # Forking a multi-threaded process can deadlock the child; refuse rather than hang.
                raise RuntimeError("serve-socket must fork from a single-threaded parent")
            pid = os.fork()
            if pid == 0:
                code = 0
                try:
                    snapshot_cache.CACHE.resume()
                    listener.close()
                    for number in (signal.SIGCHLD, signal.SIGTERM, signal.SIGINT):
                        signal.signal(number, signal.SIG_DFL)
                    os.dup2(conn.fileno(), 0)
                    os.dup2(conn.fileno(), 1)
                    conn.close()
                    # The inherited sys.stdin/sys.stdout were built for the parent's descriptors
                    # (often /dev/null, which is seekable); rebuild them for the socket.
                    sys.stdin = open(0, "r", encoding="utf-8", closefd=False)
                    sys.stdout = open(1, "w", encoding="utf-8", closefd=False)
                    run_child()
                except BaseException:  # never return into the parent's accept loop
                    traceback.print_exc()
                    code = 1
                finally:
                    os._exit(code)
            children.add(pid)
            conn.close()
    finally:
        listener.close()
        for pid in list(children):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        try:
            if os.stat(path).st_ino == identity:
                os.unlink(path)
        except FileNotFoundError:
            pass
        log({"event": "stopped"})
