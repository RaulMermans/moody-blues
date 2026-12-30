"""Opaque stdio-to-Unix-socket relay for supervisor-hosted MCP proxy sessions (Sprint 29 Section 5).

Allows the trusted parent supervisor to spawn and own ``moody-blues proxy`` directly—keeping
``--ledger``, ``--fault-plan``, ``--replay`` (raw cassettes), and ``--target`` (upstream URLs/cmds)
completely out of the external MCP consumer's environment and ``MOODY_PROXY_CMD`` arguments.

Protocol over the private AF_UNIX socket:
1. Relay connects and sends one line: ``AUTH <one_time_hex_token>\\n``.
2. Supervisor verifies the token (constant-time) and then pipes raw MCP stdio bytes bidirectionally
   between the relay and the trusted ``moody-blues proxy`` child process.
"""

from __future__ import annotations

import argparse
import contextlib
import hmac
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Sequence
from pathlib import Path

# macOS AF_UNIX sun_path is limited to 104 bytes (108 on Linux).
_MAX_UNIX_SOCKET_PATH_BYTES = 96


def _pipe_stream_to_sock(src_fd: int, sock: socket.socket) -> None:
    try:
        while True:
            chunk = os.read(src_fd, 4096)
            if not chunk:
                break
            sock.sendall(chunk)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_WR)


def _pipe_sock_to_stream(sock: socket.socket, dst_fd: int) -> None:
    try:
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            view = memoryview(chunk)
            sent = 0
            while sent < len(view):
                sent += os.write(dst_fd, view[sent:])
    except OSError:
        pass


class SupervisorProxyBridge:
    """Trusted supervisor holding the real MCP proxy process behind an opaque AF_UNIX socket."""

    def __init__(self, proxy_argv: Sequence[str], *, socket_dir: Path) -> None:
        self._proxy_argv = list(proxy_argv)
        self._owned_socket_dir: Path | None = None
        candidate = socket_dir / "relay.sock"
        if len(str(candidate).encode("utf-8")) > _MAX_UNIX_SOCKET_PATH_BYTES:
            # Fallback to a short owner-only (0700) directory when $TMPDIR exceeds macOS sun_path.
            short_root = Path(os.sep) / "tmp"
            short_dir = Path(tempfile.mkdtemp(prefix="mb-", dir=short_root))
            os.chmod(short_dir, 0o700)
            self._owned_socket_dir = short_dir
            self.socket_path = short_dir / "r.sock"
        else:
            self.socket_path = candidate
        self.token = secrets.token_hex(32)
        self._server_sock: socket.socket | None = None
        self._proxy_proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        if self.socket_path.exists():
            self.socket_path.unlink()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        srv.listen(1)
        srv.settimeout(0.25)
        self._server_sock = srv

        # Spawn the real MCP proxy strictly inside the trusted supervisor process.
        self._proxy_proc = subprocess.Popen(  # noqa: S603 - trusted internal moody-blues proxy argv
            self._proxy_argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._thread = threading.Thread(target=self._serve_once, daemon=True)
        self._thread.start()

    def _serve_once(self) -> None:
        srv = self._server_sock
        proc = self._proxy_proc
        if srv is None or proc is None or proc.stdin is None or proc.stdout is None:
            return
        conn: socket.socket | None = None
        while not self._stop.is_set():
            try:
                conn, _ = srv.accept()
                break
            except TimeoutError:
                continue
            except OSError:
                return
        if conn is None:
            return

        try:
            # Read single-use AUTH line before forwarding any MCP bytes.
            buf = bytearray()
            while b"\n" not in buf and len(buf) < 256:
                chunk = conn.recv(256)
                if not chunk:
                    conn.close()
                    return
                buf.extend(chunk)
            line, _, remainder = bytes(buf).partition(b"\n")
            expected = f"AUTH {self.token}".encode("ascii")
            if not hmac.compare_digest(line, expected):
                conn.close()
                return

            if remainder:
                proc.stdin.write(remainder)
                proc.stdin.flush()

            proc_stdin = proc.stdin
            proc_stdout = proc.stdout

            def _sock_to_proxy() -> None:
                try:
                    while not self._stop.is_set():
                        data = conn.recv(4096)
                        if not data:
                            break
                        proc_stdin.write(data)
                        proc_stdin.flush()
                except OSError:
                    pass
                finally:
                    with contextlib.suppress(OSError):
                        proc_stdin.close()

            def _proxy_to_sock() -> None:
                try:
                    while not self._stop.is_set():
                        data = os.read(proc_stdout.fileno(), 4096)
                        if not data:
                            break
                        conn.sendall(data)
                except OSError:
                    pass
                finally:
                    with contextlib.suppress(OSError):
                        conn.shutdown(socket.SHUT_WR)

            t_in = threading.Thread(target=_sock_to_proxy, daemon=True)
            t_out = threading.Thread(target=_proxy_to_sock, daemon=True)
            t_in.start()
            t_out.start()
            t_in.join()
            t_out.join()
        finally:
            with contextlib.suppress(OSError):
                conn.close()

    def close(self) -> None:
        self._stop.set()
        if self._server_sock is not None:
            with contextlib.suppress(OSError):
                self._server_sock.close()
            self._server_sock = None
        if self._proxy_proc is not None:
            if self._proxy_proc.stdin is not None:
                with contextlib.suppress(OSError):
                    self._proxy_proc.stdin.close()
            try:
                self._proxy_proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self._proxy_proc.terminate()
                try:
                    self._proxy_proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self._proxy_proc.kill()
                    self._proxy_proc.wait(timeout=2.0)
            self._proxy_proc = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        if self.socket_path.exists():
            self.socket_path.unlink(missing_ok=True)
        if self._owned_socket_dir is not None:
            shutil.rmtree(self._owned_socket_dir, ignore_errors=True)
            self._owned_socket_dir = None


def run_relay(socket_path: Path, token: str) -> int:
    if not token:
        print("missing relay token", file=sys.stderr)
        return 2
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(str(socket_path))
        sock.sendall(f"AUTH {token}\n".encode("ascii"))
        t_in = threading.Thread(
            target=_pipe_stream_to_sock, args=(sys.stdin.fileno(), sock), daemon=True
        )
        t_out = threading.Thread(
            target=_pipe_sock_to_stream, args=(sock, sys.stdout.fileno()), daemon=True
        )
        t_in.start()
        t_out.start()
        t_in.join()
        t_out.join()
    finally:
        sock.close()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Opaque stdio relay to supervisor MCP proxy")
    parser.add_argument("--sock", type=Path, required=True)
    parser.add_argument("--token", default=os.environ.get("MOODY_PROXY_RELAY_TOKEN", ""))
    args = parser.parse_args(argv)
    return run_relay(args.sock, args.token)


if __name__ == "__main__":
    raise SystemExit(main())
