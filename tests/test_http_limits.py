"""HTTP resource bounds through loopback sockets; no scanner access."""

import socket
import threading
import time
import unittest
from contextlib import closing
from http.client import HTTPConnection
from unittest.mock import patch
from urllib.parse import urlsplit

from test_job_lifecycle import JPEG, SCAN_SETTINGS, create_job

from cm205b_airscan import ServiceConfig, run_service


class NoScanSource:
    calls = 0

    def scan(self, *, cancel_requested):
        self.calls += 1
        raise AssertionError("an incomplete HTTP request reached the scanner")


class HttpLimitsTest(unittest.TestCase):
    def config(self, **changes):
        return ServiceConfig(
            **{
                "display_name": "HTTP resource checks",
                "listen_host": "127.0.0.1",
                "listen_port": 0,
                "http_read_timeout_seconds": 0.12,
                "max_http_connections": 2,
                **changes,
            }
        )

    def test_partial_request_body_is_closed_within_the_read_budget(self):
        source = NoScanSource()
        with run_service(config=self.config(), source=source) as base_url:
            address = urlsplit(base_url)
            with closing(
                socket.create_connection((address.hostname, address.port), timeout=1)
            ) as peer:
                peer.sendall(
                    b"POST /eSCL/ScanJobs HTTP/1.1\r\nHost: localhost\r\n"
                    b"Content-Type: text/xml\r\nContent-Length: 100\r\n\r\n<"
                )
                peer.settimeout(0.6)
                try:
                    response = peer.recv(4096)
                except ConnectionResetError:
                    response = b""
                self.assertEqual(response, b"")
        self.assertEqual(source.calls, 0)

    def connect(self, base_url):
        address = urlsplit(base_url)
        return socket.create_connection((address.hostname, address.port), timeout=1)

    def receive(self, peer):
        peer.settimeout(0.6)
        chunks = []
        while True:
            try:
                chunk = peer.recv(4096)
            except ConnectionResetError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)

    def test_idle_request_line_and_headers_share_the_read_deadline(self):
        with run_service(config=self.config(), source=NoScanSource()) as base_url:
            for partial in (b"", b"GET /hea", b"GET /health HTTP/1.1\r\nHost: local"):
                with self.subTest(partial=partial), closing(self.connect(base_url)) as peer:
                    peer.sendall(partial)
                    self.assertEqual(self.receive(peer), b"")

    def test_trickled_bytes_do_not_renew_the_total_budget(self):
        with run_service(config=self.config(), source=NoScanSource()) as base_url:
            for partial in (
                b"GET /health HTTP/1.1\r\nHost: ",
                b"POST /eSCL/ScanJobs HTTP/1.1\r\nContent-Type: text/xml\r\n"
                b"Content-Length: 100\r\n\r\n",
            ):
                with self.subTest(partial=partial), closing(self.connect(base_url)) as peer:
                    peer.sendall(partial)
                    stop = threading.Event()

                    def trickle():
                        while not stop.wait(0.025):
                            try:
                                peer.sendall(b"x")
                            except OSError:
                                return

                    sender = threading.Thread(target=trickle)
                    sender.start()
                    started = time.monotonic()
                    try:
                        self.assertEqual(self.receive(peer), b"")
                        self.assertLess(time.monotonic() - started, 0.5)
                    finally:
                        stop.set()
                        sender.join(1)

    def test_aggregate_headers_are_bounded_before_job_admission(self):
        source = NoScanSource()
        with run_service(
            config=self.config(http_read_timeout_seconds=1), source=source
        ) as base_url:
            with closing(self.connect(base_url)) as peer:
                peer.sendall(
                    b"GET /health HTTP/1.1\r\n" + (b"X-Pad: " + b"x" * 2000 + b"\r\n") * 33
                )
                response = self.receive(peer)
                self.assertIn(b" 431 ", response.split(b"\r\n")[0])
        self.assertEqual(source.calls, 0)

    def test_ambiguous_or_oversized_framing_closes_without_dispatch(self):
        observed = []
        source = NoScanSource()
        cases = [
            (b"POST /eSCL/ScanJobs", b"Transfer-Encoding: chunked\r\n"),
            (b"POST /eSCL/ScanJobs", b"Content-Length: 1\r\nContent-Length: 1\r\n"),
            (b"POST /eSCL/ScanJobs", b"Content-Length: 1, 1\r\n"),
            (b"POST /eSCL/ScanJobs", b"Content-Length: +1\r\n"),
            (b"POST /eSCL/ScanJobs", b"Content-Length: \xa01\r\n"),
            (b"POST /eSCL/ScanJobs", b"Content-Length: 65537\r\n"),
            (b"POST /eSCL/ScanJobs", b""),
            (b"GET /health", b"Content-Length: 1\r\n"),
            (b"GET /health", b"Content-Length : 1\r\n"),
            (b"GET /health", b"Transfer-Encoding : chunked\r\n"),
            (b"DELETE /eSCL/ScanJobs/unknown", b"Content-Length: 1\r\n"),
        ]
        with run_service(
            config=self.config(request_observer=observed.append), source=source
        ) as url:
            for request, framing in cases:
                with self.subTest(framing=framing), closing(self.connect(url)) as peer:
                    peer.sendall(
                        request
                        + b" HTTP/1.1\r\nContent-Type: text/xml\r\n"
                        + framing
                        + b"\r\nGET /health HTTP/1.1\r\n\r\n"
                    )
                    response = self.receive(peer)
                    self.assertIn(b" 400 ", response.split(b"\r\n")[0])
                    self.assertIn(b"Connection: close", response)
                    self.assertEqual(response.count(b"HTTP/1.1"), 1)
        self.assertEqual(source.calls, 0)
        self.assertEqual([entry.status for entry in observed], [400] * len(cases))

    def test_truncated_headers_are_rejected_before_dispatch(self):
        with run_service(config=self.config(), source=NoScanSource()) as url:
            with closing(self.connect(url)) as peer:
                peer.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\n")
                peer.shutdown(socket.SHUT_WR)
                self.assertIn(b" 400 ", self.receive(peer).split(b"\r\n")[0])

    def test_short_body_and_unread_rejections_close_the_connection(self):
        cases = [
            (b"/eSCL/ScanJobs", b"text/xml", True, 400),
            (b"/unknown", b"text/xml", False, 404),
            (b"/eSCL/ScanJobs", b"image/jpeg", False, 415),
        ]
        with run_service(config=self.config(), source=NoScanSource()) as url:
            for path, content_type, eof, status in cases:
                with self.subTest(status=status), closing(self.connect(url)) as peer:
                    peer.sendall(
                        b"POST "
                        + path
                        + b" HTTP/1.1\r\nContent-Type: "
                        + content_type
                        + b"\r\nContent-Length: 100\r\n\r\n<"
                    )
                    if eof:
                        peer.shutdown(socket.SHUT_WR)
                    self.assertIn(f" {status} ".encode(), self.receive(peer).split(b"\r\n")[0])

    def test_persistent_requests_receive_fresh_read_budgets(self):
        with run_service(
            config=self.config(http_read_timeout_seconds=0.2), source=NoScanSource()
        ) as url:
            address = urlsplit(url)
            with closing(HTTPConnection(address.hostname, address.port, timeout=1)) as client:
                for _ in range(3):
                    client.request("GET", "/health")
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    response.read()
                    time.sleep(0.08)

    def test_body_limit_is_separate_from_the_aggregate_header_limit(self):
        with run_service(config=self.config(), source=NoScanSource()) as url:
            address = urlsplit(url)
            with closing(HTTPConnection(address.hostname, address.port, timeout=1)) as client:
                settings = SCAN_SETTINGS.ljust(65536, b" ")
                client.request("POST", "/eSCL/ScanJobs", settings, {"Content-Type": "text/xml"})
                response = client.getresponse()
                self.assertEqual(response.status, 201)
                response.read()

    def test_scan_processing_is_independent_of_the_request_read_deadline(self):
        class SlowSource:
            def scan(self, *, cancel_requested):
                time.sleep(0.2)
                return JPEG

        with run_service(
            config=self.config(http_read_timeout_seconds=0.05), source=SlowSource()
        ) as url:
            job_url = urlsplit(create_job(url))
            with closing(HTTPConnection(job_url.hostname, job_url.port, timeout=2)) as client:
                client.request("GET", job_url.path + "/NextDocument")
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                self.assertGreater(len(response.read()), 0)

    def test_connections_are_capped_before_starting_workers_and_slots_are_reused(self):
        with run_service(
            config=self.config(http_read_timeout_seconds=5), source=NoScanSource()
        ) as url:
            address = urlsplit(url)
            with closing(HTTPConnection(address.hostname, address.port, timeout=1)) as first:
                # A completed response proves each persistent connection has been admitted.
                first.request("GET", "/health")
                first.getresponse().read()
                with closing(HTTPConnection(address.hostname, address.port, timeout=1)) as second:
                    second.request("GET", "/health")
                    second.getresponse().read()
                    with patch("threading.Thread.start") as start:
                        with closing(self.connect(url)) as excess:
                            self.assertEqual(self.receive(excess), b"")
                        start.assert_not_called()
                self.assert_health_eventually(address)

    def assert_health_eventually(self, address):
        deadline = time.monotonic() + 1
        while True:
            try:
                with closing(HTTPConnection(address.hostname, address.port, timeout=0.2)) as client:
                    client.request("GET", "/health")
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    response.read()
                    return
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.005)

    def test_worker_start_failure_releases_the_connection_slot(self):
        with run_service(
            config=self.config(http_read_timeout_seconds=5), source=NoScanSource()
        ) as url:
            address = urlsplit(url)
            with closing(HTTPConnection(address.hostname, address.port, timeout=1)) as first:
                first.request("GET", "/health")
                first.getresponse().read()
                with patch(
                    "threading.Thread.start", side_effect=RuntimeError("cannot start worker")
                ):
                    with closing(self.connect(url)) as failed:
                        self.assertEqual(self.receive(failed), b"")
                self.assert_health_eventually(address)

    def test_shutdown_closes_idle_and_incomplete_connections(self):
        peers = []
        try:
            with run_service(
                config=self.config(http_read_timeout_seconds=10), source=NoScanSource()
            ) as url:
                for partial in (
                    b"",
                    b"POST /eSCL/ScanJobs HTTP/1.1\r\nContent-Type: text/xml\r\n"
                    b"Content-Length: 100\r\n\r\n<",
                ):
                    peer = self.connect(url)
                    peers.append(peer)
                    peer.sendall(partial)
                started = time.monotonic()
            self.assertLess(time.monotonic() - started, 1.5)
            for peer in peers:
                self.assertEqual(self.receive(peer), b"")
        finally:
            for peer in peers:
                peer.close()

    def test_resource_configuration_cannot_disable_or_exceed_policy(self):
        for value in (0, -1, 11, float("nan"), float("inf"), True, "1"):
            with self.subTest(read_timeout=value), self.assertRaises(ValueError):
                self.config(http_read_timeout_seconds=value)
        for value in (0, 1, 33, 2.5, True, "2"):
            with self.subTest(connections=value), self.assertRaises(ValueError):
                self.config(max_http_connections=value)
