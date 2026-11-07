import json
import socket
import struct
import threading
import time
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from http.client import HTTPResponse, RemoteDisconnected
from pathlib import Path
from urllib.parse import urlsplit

from cm205b_airscan import ServiceConfig, SyntheticScanSource, run_service
from cm205b_airscan.source import (
    ScanSourceBusy,
    ScanSourceCancelled,
    ScanSourceError,
)

SCAN_SETTINGS = b"""<scan:ScanSettings
    xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
    xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
  <pwg:ScanRegions><pwg:ScanRegion>
    <pwg:XOffset>0</pwg:XOffset><pwg:YOffset>0</pwg:YOffset>
    <pwg:Width>2480</pwg:Width><pwg:Height>3508</pwg:Height>
  </pwg:ScanRegion></pwg:ScanRegions>
  <pwg:InputSource>Platen</pwg:InputSource>
  <scan:ColorMode>RGB24</scan:ColorMode>
  <scan:XResolution>300</scan:XResolution>
  <scan:YResolution>300</scan:YResolution>
  <pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>
</scan:ScanSettings>"""
JPEG = (Path(__file__).with_name("fixtures") / "synthetic-a4-300.jpg").read_bytes()


def create_job(base_url: str) -> str:
    request = urllib.request.Request(
        f"{base_url}/eSCL/ScanJobs",
        data=SCAN_SETTINGS,
        method="POST",
        headers={"Content-Type": "text/xml"},
    )
    with urllib.request.urlopen(request, timeout=2) as response:
        return urllib.request.urljoin(base_url, response.headers["Location"])


def create_cancelled_jobs(base_url: str, count: int) -> list[str]:
    jobs = []
    for _ in range(count):
        job = create_job(base_url)
        with urllib.request.urlopen(urllib.request.Request(job, method="DELETE"), timeout=2):
            jobs.append(job)
    return jobs


def listed_jobs(base_url: str) -> dict[str, str]:
    with urllib.request.urlopen(base_url + "/eSCL/ScannerStatus", timeout=2) as response:
        status = ET.fromstring(response.read())
    pwg = "{http://www.pwg.org/schemas/2010/12/sm}"
    scan = "{http://schemas.hp.com/imaging/escl/2011/05/03}"
    return {
        urllib.request.urljoin(base_url, job.findtext(pwg + "JobUri")): job.findtext(
            pwg + "JobState"
        )
        for job in status.iter(scan + "JobInfo")
    }


class JobLifecycleTest(unittest.TestCase):
    def test_terminal_history_is_bounded_and_oldest_metadata_expires_on_admission(self):
        source = SyntheticScanSource(jpeg=JPEG)
        config = ServiceConfig(
            display_name="Bounded history", listen_host="127.0.0.1", listen_port=0
        )
        with run_service(config=config, source=source) as base_url:
            cancelled = create_cancelled_jobs(base_url, 65)
            self.assertEqual(listed_jobs(base_url), {job: "Canceled" for job in cancelled[-32:]})
            with self.assertRaises(urllib.error.HTTPError) as evicted:
                urllib.request.urlopen(cancelled[0], timeout=1)
            self.assertEqual(evicted.exception.code, 404)
            evicted.exception.close()
            current = create_job(base_url)
            expected = {job: "Canceled" for job in cancelled[-31:]}
            expected[current] = "Processing"
            self.assertEqual(listed_jobs(base_url), expected)
            with self.assertRaises(urllib.error.HTTPError) as busy:
                create_job(base_url)
            self.assertEqual(busy.exception.code, 503)
            busy.exception.close()
            self.assertEqual(listed_jobs(base_url), expected)
        self.assertEqual(source.scan_count, 0)

    def test_latest_fault_survives_history_churn_until_explicitly_deleted(self):
        class FaultedSource:
            calls = 0

            def scan(self, *, cancel_requested):
                self.calls += 1
                raise ScanSourceError("simulated source fault")

        source = FaultedSource()
        config = ServiceConfig(display_name="Fault history", listen_host="127.0.0.1", listen_port=0)
        with run_service(config=config, source=source) as base_url:
            faults = []
            for _ in range(2):
                job = create_job(base_url)
                with self.assertRaises(urllib.error.HTTPError) as failed:
                    urllib.request.urlopen(job + "/NextDocument", timeout=1)
                self.assertEqual(failed.exception.code, 503)
                self.assertIsNone(failed.exception.headers.get("Retry-After"))
                failed.exception.close()
                faults.append(job)
            cancelled = create_cancelled_jobs(base_url, 65)
            expected = {job: "Canceled" for job in cancelled[-31:]}
            expected[faults[-1]] = "Aborted"
            self.assertEqual(listed_jobs(base_url), expected)
            with urllib.request.urlopen(base_url + "/diagnostics", timeout=1) as response:
                diagnostics = json.load(response)
            self.assertEqual(diagnostics["health"]["state"], "faulted")
            self.assertEqual(diagnostics["activity"]["faulted_jobs"], 1)
            with urllib.request.urlopen(
                urllib.request.Request(faults[-1], method="DELETE"), timeout=1
            ):
                pass
            with urllib.request.urlopen(base_url + "/diagnostics", timeout=1) as response:
                diagnostics = json.load(response)
            self.assertEqual(diagnostics["health"]["state"], "ready")
            self.assertEqual(diagnostics["activity"]["faulted_jobs"], 0)
        self.assertEqual(source.calls, 2)

    def test_latest_fault_keeps_the_existing_terminal_expiry_deadline(self):
        class FaultedSource:
            def scan(self, *, cancel_requested):
                raise ScanSourceError("simulated source fault")

        config = ServiceConfig(
            display_name="Fault expiry",
            listen_host="127.0.0.1",
            listen_port=0,
            job_lifetime_seconds=0.2,
        )
        with run_service(config=config, source=FaultedSource()) as base_url:
            job = create_job(base_url)
            with self.assertRaises(urllib.error.HTTPError) as failed:
                urllib.request.urlopen(job + "/NextDocument", timeout=1)
            failed.exception.close()
            deadline = time.monotonic() + 1
            while True:
                try:
                    urllib.request.urlopen(job, timeout=1).close()
                except urllib.error.HTTPError as expired:
                    self.assertEqual(expired.code, 404)
                    expired.close()
                    break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            self.assertEqual(listed_jobs(base_url), {})

    def test_removed_jobs_keep_delivery_accounted_for_until_success_or_failure(self):
        for action in ("delete", "expire"):
            for failed_delivery in (False, True):
                with self.subTest(action=action, failed_delivery=failed_delivery):
                    leased, finish_delivery = threading.Event(), threading.Event()

                    def observe(metadata):
                        if metadata.path.endswith("/NextDocument") and metadata.status == 200:
                            leased.set()
                            if not finish_delivery.wait(4):
                                raise AssertionError("test did not release delivery")
                            if failed_delivery:
                                raise ConnectionResetError("simulated delivery failure")

                    source = SyntheticScanSource(jpeg=JPEG)
                    config = ServiceConfig(
                        display_name="Delivery reservation",
                        listen_host="127.0.0.1",
                        listen_port=0,
                        request_observer=observe,
                        job_lifetime_seconds=0.2 if action == "expire" else 120,
                    )
                    with run_service(config=config, source=source) as base_url:
                        create_cancelled_jobs(base_url, 32)
                        job_url = create_job(base_url)
                        self.assertLessEqual(len(listed_jobs(base_url)), 32)
                        address = urlsplit(job_url)
                        client = socket.create_connection(
                            (address.hostname, address.port), timeout=2
                        )
                        try:
                            client.sendall(
                                f"GET {address.path}/NextDocument HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
                            )
                            self.assertTrue(leased.wait(1))
                            if action == "delete":
                                with urllib.request.urlopen(
                                    urllib.request.Request(job_url, method="DELETE"), timeout=1
                                ) as response:
                                    self.assertEqual(response.status, 200)
                            else:
                                deadline = time.monotonic() + 2
                                while True:
                                    try:
                                        urllib.request.urlopen(job_url, timeout=1).close()
                                    except urllib.error.HTTPError as error:
                                        code = error.code
                                        error.close()
                                        self.assertEqual(code, 404)
                                        break
                                    self.assertLess(time.monotonic(), deadline)
                                    time.sleep(0.01)

                            for path in (job_url, job_url + "/NextDocument"):
                                with self.assertRaises(urllib.error.HTTPError) as absent:
                                    urllib.request.urlopen(path, timeout=1)
                                self.assertEqual(absent.exception.code, 404)
                                absent.exception.close()
                            with urllib.request.urlopen(
                                base_url + "/diagnostics", timeout=1
                            ) as response:
                                activity = json.load(response)["activity"]
                            self.assertEqual(activity["active_jobs"], 0)
                            self.assertEqual(activity["retained_results"], 0)
                            with self.assertRaises(urllib.error.HTTPError) as busy:
                                create_job(base_url)
                            self.assertEqual(busy.exception.code, 503)
                            self.assertEqual(busy.exception.headers["Retry-After"], "1")
                            busy.exception.close()
                            self.assertEqual(source.scan_count, 1)
                            finish_delivery.set()
                            with HTTPResponse(client) as response:
                                if failed_delivery:
                                    with self.assertRaises(RemoteDisconnected):
                                        response.begin()
                                else:
                                    response.begin()
                                    self.assertEqual(response.status, 200)
                                    self.assertTrue(response.read())

                            deadline = time.monotonic() + 1
                            while True:
                                try:
                                    replacement = create_job(base_url)
                                    break
                                except urllib.error.HTTPError as error:
                                    code = error.code
                                    error.close()
                                    self.assertEqual(code, 503)
                                    self.assertLess(time.monotonic(), deadline)
                                    time.sleep(0.01)
                            self.assertNotEqual(replacement, job_url)
                            with self.assertRaises(urllib.error.HTTPError) as absent:
                                urllib.request.urlopen(job_url + "/NextDocument", timeout=1)
                            self.assertEqual(absent.exception.code, 404)
                            absent.exception.close()
                            self.assertEqual(source.scan_count, 1)
                        finally:
                            finish_delivery.set()
                            client.close()

    def test_stop_waits_for_background_acquisition_cleanup(self):
        cleaned = threading.Event()

        class Source:
            def scan(self, *, cancel_requested):
                deadline = time.monotonic() + 2
                while not cancel_requested():
                    if time.monotonic() > deadline:
                        raise AssertionError("stop did not cancel acquisition")
                    time.sleep(0.005)
                time.sleep(0.1)
                cleaned.set()
                raise ScanSourceCancelled("cleanup completed")

        config = ServiceConfig(
            display_name="Background stop",
            listen_host="127.0.0.1",
            listen_port=0,
            acquisition_response_wait_seconds=0.02,
        )
        with run_service(config=config, source=Source()) as base_url:
            job = create_job(base_url)
            with self.assertRaises(urllib.error.HTTPError) as pending:
                urllib.request.urlopen(job + "/NextDocument", timeout=1)
            self.assertEqual(pending.exception.code, 503)
            pending.exception.close()
        self.assertTrue(cleaned.is_set())

    def test_short_response_wait_allows_polling_without_restarting_acquisition(self):
        release = threading.Event()

        class Source:
            calls = 0

            def scan(self, *, cancel_requested):
                self.calls += 1
                if not release.wait(2):
                    raise AssertionError("test did not release source")
                return JPEG

        source = Source()
        config = ServiceConfig(
            display_name="Polling test",
            listen_host="127.0.0.1",
            listen_port=0,
            acquisition_response_wait_seconds=0.02,
        )
        with run_service(config=config, source=source) as base_url:
            job_url = create_job(base_url)
            try:
                before = time.monotonic()
                with self.assertRaises(urllib.error.HTTPError) as pending:
                    urllib.request.urlopen(job_url + "/NextDocument", timeout=1)
                self.assertEqual(pending.exception.code, 503)
                self.assertEqual(pending.exception.headers["Retry-After"], "1")
                pending.exception.close()
                self.assertLess(time.monotonic() - before, 0.5)
            finally:
                release.set()
            deadline = time.monotonic() + 2
            while True:
                try:
                    with urllib.request.urlopen(job_url + "/NextDocument", timeout=1) as response:
                        self.assertTrue(response.read())
                    break
                except urllib.error.HTTPError as error:
                    self.assertEqual(error.code, 503)
                    error.close()
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
            self.assertEqual(source.calls, 1)

    def test_failed_delivery_is_removed_on_delete_or_terminal_expiry(self) -> None:
        for action in ("delete", "expire"):
            with self.subTest(action=action):
                started = threading.Event()
                release = threading.Event()

                class Source:
                    def scan(self, *, cancel_requested):
                        started.set()
                        if not release.wait(2):
                            raise AssertionError("source not released")
                        return JPEG

                config = ServiceConfig(
                    display_name="Retained result expiry",
                    listen_host="127.0.0.1",
                    listen_port=0,
                    job_lifetime_seconds=0.5,
                    active_acquisition_timeout_seconds=1,
                )
                with run_service(config=config, source=Source()) as base_url:
                    job_url = create_job(base_url)
                    parsed = urlsplit(job_url)
                    client = socket.create_connection((parsed.hostname, parsed.port), timeout=1)
                    client.sendall(
                        (
                            f"GET {parsed.path}/NextDocument HTTP/1.1\r\nHost: localhost\r\n\r\n"
                        ).encode("ascii")
                    )
                    try:
                        self.assertTrue(started.wait(1))
                    finally:
                        client.setsockopt(
                            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                        )
                        client.close()
                        release.set()
                    deadline = time.monotonic() + 1
                    while True:
                        with urllib.request.urlopen(
                            base_url + "/diagnostics", timeout=1
                        ) as response:
                            retained = json.load(response)["activity"]["retained_results"]
                        if retained == 1:
                            break
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.01)
                    with self.assertRaises(urllib.error.HTTPError) as busy:
                        create_job(base_url)
                    self.assertEqual(busy.exception.code, 503)
                    busy.exception.close()
                    if action == "delete":
                        with urllib.request.urlopen(
                            urllib.request.Request(job_url, method="DELETE"), timeout=1
                        ) as response:
                            self.assertEqual(response.status, 200)
                    else:
                        time.sleep(0.8)
                    with urllib.request.urlopen(base_url + "/diagnostics", timeout=1) as response:
                        self.assertEqual(json.load(response)["activity"]["retained_results"], 0)
                    with self.assertRaises(urllib.error.HTTPError) as absent:
                        urllib.request.urlopen(job_url + "/NextDocument", timeout=1)
                    self.assertEqual(absent.exception.code, 404)
                    absent.exception.close()
                    self.assertTrue(create_job(base_url))

    def test_abandoned_result_expires_within_advertised_lifetime(self) -> None:
        class Source:
            def scan(self, *, cancel_requested):
                time.sleep(0.3)
                return JPEG

        lifetime = 2
        config = ServiceConfig(
            display_name="Bounded result expiry",
            listen_host="127.0.0.1",
            listen_port=0,
            job_lifetime_seconds=lifetime,
            active_acquisition_timeout_seconds=5,
            acquisition_response_wait_seconds=0.05,
        )
        with run_service(config=config, source=Source()) as base_url:
            job_url = create_job(base_url)
            parsed = urlsplit(job_url)
            client = socket.create_connection((parsed.hostname, parsed.port), timeout=1)
            client.sendall(
                (f"GET {parsed.path}/NextDocument HTTP/1.1\r\nHost: localhost\r\n\r\n").encode(
                    "ascii"
                )
            )
            try:
                deadline = time.monotonic() + 1
                while time.monotonic() < deadline:
                    with urllib.request.urlopen(base_url + "/diagnostics", timeout=1) as response:
                        scanning = json.load(response)["health"]["state"] == "scanning"
                    if scanning:
                        break
                    time.sleep(0.01)
                else:
                    self.fail("generated scan never started")
            finally:
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                client.close()

            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with urllib.request.urlopen(base_url + "/diagnostics", timeout=1) as response:
                    retained = json.load(response)["activity"]["retained_results"]
                if retained == 1:
                    retained_at = time.monotonic()
                    break
                time.sleep(0.01)
            else:
                self.fail("generated result was never retained")

            while time.monotonic() - retained_at <= lifetime:
                with urllib.request.urlopen(base_url + "/diagnostics", timeout=1) as response:
                    retained = json.load(response)["activity"]["retained_results"]
                if retained == 0:
                    break
                time.sleep(0.01)
            else:
                self.fail("abandoned result exceeded advertised lifetime")
            with self.assertRaises(urllib.error.HTTPError) as absent:
                urllib.request.urlopen(job_url + "/NextDocument", timeout=1)
            self.assertEqual(absent.exception.code, 404)
            absent.exception.close()

    def test_disconnected_delivery_can_retry_without_reacquiring(self) -> None:
        started = threading.Event()
        release = threading.Event()

        class Source:
            calls = 0

            def scan(self, *, cancel_requested):
                self.calls += 1
                started.set()
                if not release.wait(2):
                    raise AssertionError("source not released")
                return JPEG

        source = Source()
        config = ServiceConfig(
            display_name="Retry delivery", listen_host="127.0.0.1", listen_port=0
        )
        with run_service(config=config, source=source) as base_url:
            create_cancelled_jobs(base_url, 32)
            job_url = create_job(base_url)
            self.assertEqual(len(listed_jobs(base_url)), 32)
            parsed = urlsplit(job_url)
            client = socket.create_connection((parsed.hostname, parsed.port), timeout=1)
            client.sendall(
                (f"GET {parsed.path}/NextDocument HTTP/1.1\r\nHost: localhost\r\n\r\n").encode(
                    "ascii"
                )
            )
            try:
                self.assertTrue(started.wait(1))
            finally:
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                client.close()
                release.set()
            deadline = time.monotonic() + 2
            while True:
                try:
                    with urllib.request.urlopen(job_url + "/NextDocument", timeout=1) as response:
                        self.assertEqual(response.status, 200)
                        self.assertTrue(response.read())
                    break
                except urllib.error.HTTPError as error:
                    code = error.code
                    error.close()
                    self.assertEqual(code, 503)
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
            self.assertEqual(source.calls, 1)
            with self.assertRaises(urllib.error.HTTPError) as exhausted:
                urllib.request.urlopen(job_url + "/NextDocument", timeout=1)
            self.assertEqual(exhausted.exception.code, 404)
            exhausted.exception.close()

    def test_active_scan_can_outlive_idle_expiry_but_terminal_job_expires(self) -> None:
        class SlowSource:
            def scan(self, *, cancel_requested):
                time.sleep(0.15)
                if cancel_requested():
                    raise ScanSourceCancelled("active acquisition expired early")
                return JPEG

        config = ServiceConfig(
            display_name="Active timeout test",
            listen_host="127.0.0.1",
            listen_port=0,
            job_lifetime_seconds=0.05,
            active_acquisition_timeout_seconds=1,
        )
        with run_service(config=config, source=SlowSource()) as base_url:
            job_url = create_job(base_url)
            with urllib.request.urlopen(job_url + "/NextDocument", timeout=2) as response:
                self.assertEqual(response.status, 200)
                self.assertTrue(response.read())
            time.sleep(0.15)
            with self.assertRaises(urllib.error.HTTPError) as expired:
                urllib.request.urlopen(job_url, timeout=1)
            self.assertEqual(expired.exception.code, 404)
            expired.exception.close()

    def test_overlapping_retrieval_reports_retryable_busy_until_first_completes(self) -> None:
        started = threading.Event()
        finish = threading.Event()
        results = []

        class SlowSource:
            calls = 0

            def scan(self, *, cancel_requested):
                self.calls += 1
                started.set()
                if not finish.wait(2):
                    raise AssertionError("test did not release acquisition")
                return JPEG

        source = SlowSource()
        config = ServiceConfig(display_name="Overlap test", listen_host="127.0.0.1", listen_port=0)
        with run_service(config=config, source=source) as base_url:
            job_url = create_job(base_url)

            def retrieve():
                with urllib.request.urlopen(job_url + "/NextDocument", timeout=3) as response:
                    results.append(response.read())

            worker = threading.Thread(target=retrieve)
            worker.start()
            try:
                self.assertTrue(started.wait(1))
                with self.assertRaises(urllib.error.HTTPError) as pending:
                    urllib.request.urlopen(job_url + "/NextDocument", timeout=1)
                try:
                    self.assertEqual(pending.exception.code, 503)
                    self.assertEqual(pending.exception.headers["Retry-After"], "1")
                finally:
                    pending.exception.close()
            finally:
                finish.set()
                worker.join(3)
            self.assertEqual(source.calls, 1)
            self.assertEqual(len(results), 1)

    def test_lost_client_cancels_expired_acquisition_and_next_scan_can_start(self) -> None:
        started = threading.Event()
        cancellation_seen = threading.Event()

        class LostClientSource:
            def scan(self, *, cancel_requested) -> bytes:
                started.set()
                deadline = time.monotonic() + 2
                while not cancel_requested():
                    if time.monotonic() >= deadline:
                        raise AssertionError("lost client did not trigger cancellation")
                    time.sleep(0.005)
                cancellation_seen.set()
                raise ScanSourceCancelled("lost client cleanup completed")

        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
            job_lifetime_seconds=0.1,
        )

        with run_service(config=config, source=LostClientSource()) as base_url:
            job_url = create_job(base_url)
            parsed = urlsplit(job_url)
            client = socket.create_connection((parsed.hostname, parsed.port), timeout=1)
            client.sendall(
                (
                    f"GET {parsed.path}/NextDocument HTTP/1.1\r\n"
                    f"Host: {parsed.hostname}:{parsed.port}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
            )
            self.assertTrue(started.wait(1))
            client.close()

            self.assertTrue(cancellation_seen.wait(1))
            deadline = time.monotonic() + 1
            while True:
                try:
                    replacement_job = create_job(base_url)
                    break
                except urllib.error.HTTPError as busy:
                    busy.close()
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            with urllib.request.urlopen(replacement_job, timeout=2) as response:
                self.assertEqual(response.status, 200)

    def test_scanner_status_reports_processing_while_job_owns_device(self) -> None:
        source = SyntheticScanSource(jpeg=JPEG)
        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            create_job(base_url)
            with urllib.request.urlopen(f"{base_url}/eSCL/ScannerStatus", timeout=2) as response:
                status = ET.fromstring(response.read())

        pwg = "{http://www.pwg.org/schemas/2010/12/sm}"
        self.assertEqual(status.findtext(f"{pwg}State"), "Processing")

    def test_cancellation_wins_race_with_source_busy_outcome(self) -> None:
        started = threading.Event()
        finish_as_busy = threading.Event()
        retrieval_status: list[int] = []

        class RacingSource:
            def scan(self, *, cancel_requested) -> bytes:
                started.set()
                if not finish_as_busy.wait(2):
                    raise AssertionError("test did not release busy outcome")
                raise ScanSourceBusy("late busy outcome")

        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=RacingSource()) as base_url:
            job_url = create_job(base_url)

            def retrieve() -> None:
                try:
                    urllib.request.urlopen(f"{job_url}/NextDocument", timeout=3).close()
                    retrieval_status.append(200)
                except urllib.error.HTTPError as error:
                    retrieval_status.append(error.code)
                    error.close()

            worker = threading.Thread(target=retrieve)
            worker.start()
            self.assertTrue(started.wait(1))
            cancellation = urllib.request.Request(job_url, method="DELETE")
            with urllib.request.urlopen(cancellation, timeout=1):
                pass
            finish_as_busy.set()
            worker.join(timeout=2)

            self.assertEqual(retrieval_status, [409])
            replacement_job = create_job(base_url)
            with urllib.request.urlopen(replacement_job, timeout=2) as response:
                self.assertEqual(response.status, 200)

    def test_repeated_cancellation_cannot_release_ownership_during_cleanup(self) -> None:
        started = threading.Event()
        cleanup_allowed = threading.Event()

        class BlockingSource:
            def scan(self, *, cancel_requested) -> bytes:
                started.set()
                if not cleanup_allowed.wait(2):
                    raise AssertionError("test did not permit source cleanup")
                raise ScanSourceCancelled("canceled after cleanup")

        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=BlockingSource()) as base_url:
            create_cancelled_jobs(base_url, 32)
            job_url = create_job(base_url)
            self.assertEqual(len(listed_jobs(base_url)), 32)
            worker = threading.Thread(target=lambda: self._consume_error(f"{job_url}/NextDocument"))
            worker.start()
            self.assertTrue(started.wait(1))

            for _ in range(2):
                cancellation = urllib.request.Request(job_url, method="DELETE")
                with urllib.request.urlopen(cancellation, timeout=1) as response:
                    self.assertEqual(response.status, 200)

            with self.assertRaises(urllib.error.HTTPError) as busy:
                create_job(base_url)
            try:
                self.assertEqual(busy.exception.code, 503)
            finally:
                busy.exception.close()

            cleanup_allowed.set()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())

    @staticmethod
    def _consume_error(url: str) -> None:
        try:
            urllib.request.urlopen(url, timeout=3).close()
        except urllib.error.HTTPError as error:
            error.close()

    def test_cancellation_intent_reaches_source_and_result_waits_for_cleanup(self) -> None:
        started = threading.Event()
        cancellation_seen = threading.Event()
        cleanup_complete = threading.Event()
        retrieval_status: list[int] = []

        class CooperativeSource:
            def scan(self, *, cancel_requested) -> bytes:
                started.set()
                if not cancellation_seen.wait(0.01):
                    while not cancel_requested():
                        time.sleep(0.005)
                cancellation_seen.set()
                cleanup_complete.set()
                raise ScanSourceCancelled("canceled after cleanup")

        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=CooperativeSource()) as base_url:
            job_url = create_job(base_url)

            def retrieve() -> None:
                try:
                    urllib.request.urlopen(f"{job_url}/NextDocument", timeout=3).close()
                    retrieval_status.append(200)
                except urllib.error.HTTPError as error:
                    retrieval_status.append(error.code)
                    error.close()

            worker = threading.Thread(target=retrieve)
            worker.start()
            self.assertTrue(started.wait(1))

            cancellation = urllib.request.Request(job_url, method="DELETE")
            with urllib.request.urlopen(cancellation, timeout=1) as response:
                self.assertEqual(response.status, 200)

            self.assertTrue(cancellation_seen.wait(1))
            self.assertTrue(cleanup_complete.is_set())
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(retrieval_status, [409])

    def test_abandoned_job_expires_and_cannot_wedge_subsequent_scanning(self) -> None:
        source = SyntheticScanSource(jpeg=JPEG)
        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
            job_lifetime_seconds=0.1,
        )

        with run_service(config=config, source=source) as base_url:
            abandoned_job = create_job(base_url)
            time.sleep(0.2)

            replacement_job = create_job(base_url)
            with urllib.request.urlopen(replacement_job, timeout=2) as response:
                self.assertEqual(response.status, 200)

            with self.assertRaises(urllib.error.HTTPError) as expired:
                urllib.request.urlopen(abandoned_job, timeout=2)
            try:
                self.assertEqual(expired.exception.code, 404)
            finally:
                expired.exception.close()

        self.assertEqual(source.scan_count, 0)

    def test_active_print_conflict_is_busy_and_same_job_can_retry(self) -> None:
        class PrintBusyOnceSource:
            def __init__(self) -> None:
                self.calls = 0

            def scan(self, *, cancel_requested) -> bytes:
                self.calls += 1
                if self.calls == 1:
                    raise ScanSourceBusy("printing is active or queued")
                raise ScanSourceError("injected failure after retry")

        source = PrintBusyOnceSource()
        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            job_url = create_job(base_url)

            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2)
            try:
                self.assertEqual(raised.exception.code, 503)
                self.assertEqual(raised.exception.headers["Retry-After"], "1")
                self.assertEqual(raised.exception.read(), b"")
            finally:
                raised.exception.close()

            with self.assertRaises(urllib.error.HTTPError) as retried:
                urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2)
            try:
                self.assertEqual(retried.exception.code, 503)
                self.assertIsNone(retried.exception.headers["Retry-After"])
            finally:
                retried.exception.close()

        self.assertEqual(source.calls, 2)

    def test_cancellation_is_prompt_but_ownership_waits_for_cleanup(self) -> None:
        started = threading.Event()
        cleanup_allowed = threading.Event()
        retrieval_finished = threading.Event()
        retrieval_status: list[int] = []

        class BlockingSource:
            def scan(self, *, cancel_requested) -> bytes:
                started.set()
                if not cleanup_allowed.wait(2):
                    raise AssertionError("test did not permit source cleanup")
                return JPEG

        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=BlockingSource()) as base_url:
            first_job = create_job(base_url)

            def retrieve() -> None:
                try:
                    urllib.request.urlopen(f"{first_job}/NextDocument", timeout=3).close()
                    retrieval_status.append(200)
                except urllib.error.HTTPError as error:
                    retrieval_status.append(error.code)
                    error.close()
                finally:
                    retrieval_finished.set()

            worker = threading.Thread(target=retrieve)
            worker.start()
            self.assertTrue(started.wait(1))

            cancellation = urllib.request.Request(first_job, method="DELETE")
            before = time.monotonic()
            with urllib.request.urlopen(cancellation, timeout=1) as response:
                self.assertEqual(response.status, 200)
            self.assertLess(time.monotonic() - before, 1)

            with self.assertRaises(urllib.error.HTTPError) as busy:
                create_job(base_url)
            try:
                self.assertEqual(busy.exception.code, 503)
                self.assertEqual(busy.exception.headers["Retry-After"], "1")
            finally:
                busy.exception.close()

            cleanup_allowed.set()
            self.assertTrue(retrieval_finished.wait(2))
            worker.join(timeout=1)
            self.assertEqual(retrieval_status, [409])

            replacement_job = create_job(base_url)
            with urllib.request.urlopen(replacement_job, timeout=2) as response:
                self.assertEqual(response.status, 200)

    def test_competing_scan_job_receives_bounded_busy_response(self) -> None:
        source = SyntheticScanSource(jpeg=b"unused")
        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            first_job = create_job(base_url)

            with self.assertRaises(urllib.error.HTTPError) as raised:
                create_job(base_url)
            try:
                self.assertEqual(raised.exception.code, 503)
                self.assertEqual(raised.exception.headers["Retry-After"], "1")
                self.assertEqual(raised.exception.read(), b"")
            finally:
                raised.exception.close()

            with urllib.request.urlopen(first_job, timeout=2) as response:
                self.assertEqual(response.status, 200)

        self.assertEqual(source.scan_count, 0)


if __name__ == "__main__":
    unittest.main()
