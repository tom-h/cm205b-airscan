"""Bounded HTTP input and connection ownership, independent of scan-job lifetime."""

from __future__ import annotations

import io
import ipaddress
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .config import ServiceConfig

_MAX_HEAD_BYTES = 65536
_MAX_BODY_BYTES = 65536


class _HeadersTooLarge(Exception):
    pass


class _DeadlineReader(io.RawIOBase):
    def __init__(self, connection: socket.socket):
        self.connection = connection
        self.deadline: float | None = None

    def readable(self) -> bool:
        return True

    def remaining(self) -> float:
        assert self.deadline is not None
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTP request read deadline expired")
        return remaining

    def readinto(self, buffer) -> int:
        # Recompute for every receive: trickled bytes cannot renew the budget.
        self.connection.settimeout(self.remaining())
        return self.connection.recv_into(buffer)


class _RequestInput(io.BufferedReader):
    def begin(self, timeout: float) -> None:
        self.raw.deadline = time.monotonic() + timeout
        self._head_remaining = _MAX_HEAD_BYTES
        self.headers_complete = False

    def readline(self, size: int = -1) -> bytes:
        self.raw.remaining()
        limit = self._head_remaining + 1
        line = super().readline(min(size, limit) if size >= 0 else limit)
        self.raw.remaining()
        # Count logical header bytes, excluding any body prefetched by buffering.
        self._head_remaining -= len(line)
        if self._head_remaining < 0:
            raise _HeadersTooLarge
        if line in (b"\r\n", b"\n"):
            self.headers_complete = True
        return line

    def read(self, size: int = -1) -> bytes:
        self.raw.remaining()
        body = super().read(size)
        self.raw.remaining()
        return body

    def end(self) -> None:
        self.raw.remaining()
        self.raw.deadline = None
        self.raw.connection.settimeout(10.0)


class BoundedHTTPServer(ThreadingHTTPServer):
    """Admit trusted clients within a fixed connection/worker budget."""

    def __init__(self, address, handler, *, config: ServiceConfig):
        self.config = config
        self.request_queue_size = config.max_http_connections
        self._networks = (
            tuple(ipaddress.IPv4Network(value, strict=True) for value in config.trusted_lans)
            if config.trusted_lans is not None
            else None
        )
        self._connections: dict[socket.socket, bool] = {}
        self._connection_lock = threading.Lock()
        self._closing = False
        super().__init__(address, handler)

    def verify_request(self, request, client_address):
        return self._networks is None or any(
            ipaddress.IPv4Address(client_address[0]) in network for network in self._networks
        )

    def process_request(self, request, client_address):
        with self._connection_lock:
            admitted = (
                not self._closing and len(self._connections) < self.config.max_http_connections
            )
            if admitted:
                self._connections[request] = True
        if not admitted:
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            with self._connection_lock:
                self._connections.pop(request, None)
            self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._connection_lock:
                self._connections.pop(request, None)

    def _begin_request(self, connection: socket.socket) -> bool:
        with self._connection_lock:
            if self._closing:
                return False
            self._connections[connection] = True
            return True

    def _request_ready(self, connection: socket.socket) -> bool:
        with self._connection_lock:
            if self._closing:
                return False
            self._connections[connection] = False
            return True

    def server_close(self):
        with self._connection_lock:
            self._closing = True
            readers = [connection for connection, reading in self._connections.items() if reading]
        for connection in readers:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        # Processing scans finish through the job owner's cancellation/cleanup.
        super().server_close()


class BoundedHTTPRequestHandler(BaseHTTPRequestHandler):
    """Read one unambiguous, size-bounded request before dispatching to routes."""

    def setup(self) -> None:
        super().setup()
        self.rfile.close()
        self.rfile = _RequestInput(_DeadlineReader(self.connection))

    def handle_one_request(self) -> None:
        self.command = self.path = self.requestline = ""
        self.request_version = "HTTP/1.1"
        self._body_length = 0
        if not self.server._begin_request(self.connection):
            self.close_connection = True
            return
        self.rfile.begin(self.server.config.http_read_timeout_seconds)
        try:
            try:
                super().handle_one_request()
            except _HeadersTooLarge:
                self.reject_request(431)
        except OSError:
            self.close_connection = True

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        if self.headers.defects or (
            self.request_version != "HTTP/0.9" and not self.rfile.headers_complete
        ):
            self.reject_request(400)
            return False
        lengths = self.headers.get_all("Content-Length", [])
        value = lengths[0].strip(" \t") if len(lengths) == 1 else "0"
        if (
            self.headers.get_all("Transfer-Encoding")
            or len(lengths) > 1
            or not value.isascii()
            or not value.isdigit()
        ):
            self.reject_request(400)
            return False
        try:
            self._body_length = int(value)
        except ValueError:
            self.reject_request(400)
            return False
        if (self.command == "POST" and not 0 < self._body_length <= _MAX_BODY_BYTES) or (
            self.command != "POST" and self._body_length != 0
        ):
            self.reject_request(400)
            return False
        if self.command != "POST":
            self._finish_read()
        return True

    def _finish_read(self) -> None:
        self.rfile.end()
        if not self.server._request_ready(self.connection):
            raise ConnectionAbortedError("HTTP server is stopping")

    def read_request_body(self) -> bytes | None:
        body = self.rfile.read(self._body_length)
        if len(body) != self._body_length:
            self.reject_request(400)
            return None
        self._finish_read()
        return body

    def reject_request(self, status: int) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
