import http.client
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from cm205b_airscan import ServiceConfig, run_service
from cm205b_airscan.helper_client import HELPER_COMMAND, PrivilegedHelperBoundary
from cm205b_airscan.physical import PhysicalRgb300A4Source, UsbDeviceIdentity
from cm205b_airscan.source import ScanSourceCancelled


def rgb300_settings() -> bytes:
    return b"""<scan:ScanSettings
        xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
        xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
      <pwg:ScanRegions><pwg:ScanRegion>
        <pwg:ContentRegionUnits>scan:ThreeHundredthsOfInches</pwg:ContentRegionUnits>
        <pwg:XOffset>0</pwg:XOffset><pwg:YOffset>0</pwg:YOffset>
        <pwg:Width>2480</pwg:Width><pwg:Height>3508</pwg:Height>
      </pwg:ScanRegion></pwg:ScanRegions>
      <pwg:InputSource>Platen</pwg:InputSource>
      <scan:ColorMode>RGB24</scan:ColorMode>
      <scan:XResolution>300</scan:XResolution>
      <scan:YResolution>300</scan:YResolution>
      <pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>
    </scan:ScanSettings>"""


class RecoveryTest(unittest.TestCase):
    def test_stop_waits_for_helper_after_cancellation_marker_failure(self):
        started, marker_failed, allow_cleanup, cleaned, stopped = (
            threading.Event() for _ in range(5)
        )
        commands, stop_errors = [], []
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            marker, document = state / "cancel.request", state / "scan.jpg"

            def run(command):
                commands.append(command)
                document.write_bytes(b"unfinished synthetic result")
                started.set()
                if not allow_cleanup.wait(4):
                    raise AssertionError("test did not allow helper cleanup")
                cleaned.set()
                raise RuntimeError("simulated helper failure after cleanup")

            real_open = os.open

            def publish(path, *args, **kwargs):
                if path == marker:
                    marker_failed.set()
                    raise PermissionError("cannot publish cancellation")
                return real_open(path, *args, **kwargs)

            source = PhysicalRgb300A4Source(
                boundary=PrivilegedHelperBoundary(
                    state_directory=state,
                    run_command=run,
                    probe_identity=lambda: UsbDeviceIdentity(0x0550, 0x00FF),
                )
            )
            config = ServiceConfig(
                display_name="Helper cleanup ownership",
                listen_host="127.0.0.1",
                listen_port=0,
                acquisition_response_wait_seconds=0.02,
            )
            service = run_service(config=config, source=source)

            def stop():
                try:
                    service.__exit__(None, None, None)
                except BaseException as error:
                    stop_errors.append(error)
                finally:
                    stopped.set()

            stopping = threading.Thread(target=stop)
            with patch("cm205b_airscan.helper_client.os.open", side_effect=publish):
                base_url = service.__enter__()
                try:
                    create = urllib.request.Request(
                        base_url + "/eSCL/ScanJobs",
                        data=rgb300_settings(),
                        method="POST",
                        headers={"Content-Type": "text/xml"},
                    )
                    with urllib.request.urlopen(create, timeout=2) as response:
                        job_url = urllib.request.urljoin(base_url, response.headers["Location"])
                    with self.assertRaises(urllib.error.HTTPError) as pending:
                        urllib.request.urlopen(job_url + "/NextDocument", timeout=2)
                    self.assertEqual(pending.exception.code, 503)
                    pending.exception.close()
                    self.assertTrue(started.wait(1))
                    stopping.start()
                    self.assertTrue(marker_failed.wait(1))
                    self.assertFalse(stopped.wait(0.8), "stop abandoned privileged cleanup")
                    self.assertFalse(cleaned.is_set())
                    self.assertTrue(document.exists())
                finally:
                    allow_cleanup.set()
                    if stopping.ident is None:
                        service.__exit__(None, None, None)
                    else:
                        stopping.join(3)
            self.assertFalse(stopping.is_alive())
            self.assertTrue(stopped.is_set())
            self.assertTrue(cleaned.is_set())
            self.assertEqual(stop_errors, [])
            self.assertEqual(commands, [HELPER_COMMAND])
            self.assertEqual(list(state.iterdir()), [])

    def test_failed_acquisition_worker_start_reports_fault_without_pending_cleanup(self):
        class Source:
            calls = 0

            def scan(self, *, cancel_requested):
                self.calls += 1
                raise AssertionError("an unstarted worker reached the scanner")

        source = Source()
        config = ServiceConfig(
            display_name="Worker startup failure",
            listen_host="127.0.0.1",
            listen_port=0,
            acquisition_response_wait_seconds=0.02,
        )
        with run_service(config=config, source=source) as base_url:
            address = urlsplit(base_url)
            connection = http.client.HTTPConnection(address.hostname, address.port, timeout=2)
            try:
                # Reuse this request thread while system thread creation is unavailable.
                connection.request("GET", "/health")
                connection.getresponse().read()
                with patch.object(
                    threading.Thread, "start", side_effect=RuntimeError("private failure")
                ):
                    connection.request(
                        "POST",
                        "/eSCL/ScanJobs",
                        body=rgb300_settings(),
                        headers={"Content-Type": "text/xml"},
                    )
                    response = connection.getresponse()
                    self.assertEqual(response.status, 201)
                    job = response.headers["Location"]
                    response.read()
                    connection.request("GET", job + "/NextDocument")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 503)
                    self.assertIsNone(response.headers.get("Retry-After"))
                    self.assertEqual(response.read(), b"")
                    connection.request("GET", "/diagnostics")
                    response = connection.getresponse()
                    report = json.loads(response.read())
                    self.assertEqual(report["health"]["state"], "faulted")
                    self.assertEqual(report["activity"]["active_jobs"], 0)
                    self.assertEqual(report["activity"]["cleanup_pending_jobs"], 0)
                    self.assertEqual(report["activity"]["faulted_jobs"], 1)
                    self.assertEqual(report["activity"]["retained_results"], 0)
            finally:
                connection.close()
        self.assertEqual(source.calls, 0)

    def test_service_stop_waits_for_synchronous_cleanup_before_returning(self):
        started = threading.Event()
        cancellation_seen = threading.Event()
        cleanup_allowed = threading.Event()
        stopped = threading.Event()

        class Source:
            def scan(self, *, cancel_requested):
                started.set()
                while not cancel_requested():
                    if cancellation_seen.wait(0.005):
                        break
                cancellation_seen.set()
                if not cleanup_allowed.wait(3):
                    raise AssertionError("test did not release cleanup")
                raise ScanSourceCancelled("cleanup finished")

        config = ServiceConfig(
            display_name="Synchronous cleanup ownership",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        service = run_service(config=config, source=Source())
        base_url = service.__enter__()
        request = urllib.request.Request(
            base_url + "/eSCL/ScanJobs",
            data=rgb300_settings(),
            method="POST",
            headers={"Content-Type": "text/xml"},
        )
        with urllib.request.urlopen(request, timeout=2) as response:
            job_url = urllib.request.urljoin(base_url, response.headers["Location"])

        address = urlsplit(job_url)
        connection = http.client.HTTPConnection(address.hostname, address.port, timeout=4)
        responses = []

        def retrieve():
            connection.request("GET", address.path + "/NextDocument")
            with connection.getresponse() as response:
                responses.append(response.status)
                response.read()
            # Leave this HTTP/1.1 connection open after scanner cleanup.

        def stop():
            service.__exit__(None, None, None)
            stopped.set()

        retrieval = threading.Thread(target=retrieve)
        stopping = threading.Thread(target=stop)
        retrieval.start()
        try:
            self.assertTrue(started.wait(1))
            stopping.start()
            self.assertTrue(cancellation_seen.wait(1))
            self.assertFalse(stopped.wait(0.8), "service returned while device cleanup was pending")
            cleanup_allowed.set()
            self.assertTrue(stopped.wait(1), "shutdown waited for an idle persistent client")
        finally:
            cleanup_allowed.set()
            retrieval.join(3)
            connection.close()
            if stopping.ident is None:
                service.__exit__(None, None, None)
            else:
                stopping.join(3)
        self.assertTrue(stopped.is_set())
        self.assertFalse(retrieval.is_alive())
        self.assertEqual(responses, [409])

    def test_normal_service_stop_cancels_and_drains_active_acquisition(self) -> None:
        started = threading.Event()
        cleanup_complete = threading.Event()

        class Source:
            def scan(self, *, cancel_requested) -> bytes:
                started.set()
                for _ in range(200):
                    if cancel_requested():
                        cleanup_complete.set()
                        raise ScanSourceCancelled("service-stop cleanup completed")
                    threading.Event().wait(0.01)
                raise AssertionError("service stop did not request cancellation")

        config = ServiceConfig(
            display_name="Stop Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        response_status: list[int] = []

        with run_service(config=config, source=Source()) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=rgb300_settings(),
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=5) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])

            def retrieve() -> None:
                try:
                    urllib.request.urlopen(f"{job_url}/NextDocument", timeout=5).read()
                except urllib.error.HTTPError as error:
                    response_status.append(error.code)
                    error.close()

            worker = threading.Thread(target=retrieve)
            worker.start()
            self.assertTrue(started.wait(1))

        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(cleanup_complete.is_set())
        self.assertEqual(response_status, [409])


if __name__ == "__main__":
    unittest.main()
