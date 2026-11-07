import hashlib
import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from cm205b_airscan import ServiceConfig, SyntheticScanSource, run_service
from cm205b_airscan.physical import PrintingActive
from cm205b_airscan.source import ScanSourceError

JPEG = (Path(__file__).with_name("fixtures") / "synthetic-a4-300.jpg").read_bytes()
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


def create_job(base_url: str) -> str:
    request = urllib.request.Request(
        f"{base_url}/eSCL/ScanJobs",
        data=SCAN_SETTINGS,
        method="POST",
        headers={"Content-Type": "text/xml"},
    )
    with urllib.request.urlopen(request, timeout=2) as response:
        return urllib.request.urljoin(base_url, response.headers["Location"])


def health_state(base_url: str) -> str:
    with urllib.request.urlopen(f"{base_url}/health", timeout=2) as response:
        return json.load(response)["state"]


def diagnostics(base_url: str) -> dict[str, object]:
    with urllib.request.urlopen(f"{base_url}/diagnostics", timeout=2) as response:
        return json.load(response)


class HealthDiagnosticsTest(unittest.TestCase):
    def test_normal_startup_reports_ready_within_ten_seconds(self) -> None:
        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        started_at = time.monotonic()
        with run_service(config=config, source=SyntheticScanSource(jpeg=JPEG)) as base_url:
            with urllib.request.urlopen(f"{base_url}/health", timeout=2) as response:
                health = json.load(response)
                self.assertEqual(response.headers.get_content_type(), "application/json")

        self.assertLess(time.monotonic() - started_at, 10)
        self.assertEqual(health, {"schema_version": 1, "state": "ready"})

    def test_created_job_reports_busy_until_acquisition_starts(self) -> None:
        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=SyntheticScanSource(jpeg=JPEG)) as base_url:
            create_job(base_url)
            self.assertEqual(health_state(base_url), "busy")

    def test_acquisition_and_cancellation_report_scanning_then_cleaning_up(self) -> None:
        started = threading.Event()
        cleanup_allowed = threading.Event()

        class BlockingSource:
            def scan(self, *, cancel_requested) -> bytes:
                started.set()
                if not cleanup_allowed.wait(2):
                    raise AssertionError("test did not permit cleanup")
                return JPEG

        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=BlockingSource()) as base_url:
            job_url = create_job(base_url)

            def retrieve() -> None:
                try:
                    urllib.request.urlopen(f"{job_url}/NextDocument", timeout=3).close()
                except urllib.error.HTTPError as error:
                    error.close()

            worker = threading.Thread(target=retrieve)
            worker.start()
            self.assertTrue(started.wait(1))
            self.assertEqual(health_state(base_url), "scanning")

            cancellation = urllib.request.Request(job_url, method="DELETE")
            with urllib.request.urlopen(cancellation, timeout=1):
                pass
            self.assertEqual(health_state(base_url), "cleaning_up")
            cleanup_report = diagnostics(base_url)
            self.assertEqual(cleanup_report["activity"]["cleanup_pending_jobs"], 1)
            self.assertIs(cleanup_report["activity"]["device_owned"], True)

            cleanup_allowed.set()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(health_state(base_url), "ready")

    def test_print_contention_reports_printing_while_job_can_be_retried(self) -> None:
        class PrintingSource:
            def scan(self, *, cancel_requested) -> bytes:
                raise PrintingActive("private print queue details")

        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=PrintingSource()) as base_url:
            job_url = create_job(base_url)
            with self.assertRaises(urllib.error.HTTPError) as busy:
                urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2)
            busy.exception.close()

            self.assertEqual(health_state(base_url), "printing")

    def test_non_retryable_source_failure_reports_faulted(self) -> None:
        class FaultedSource:
            def scan(self, *, cancel_requested) -> bytes:
                raise ScanSourceError("private hardware fault details")

        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=FaultedSource()) as base_url:
            job_url = create_job(base_url)
            with self.assertRaises(urllib.error.HTTPError) as failure:
                urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2)
            failure.exception.close()

            self.assertEqual(health_state(base_url), "faulted")
            fault_report = diagnostics(base_url)
            self.assertEqual(fault_report["activity"]["faulted_jobs"], 1)
            self.assertIs(fault_report["activity"]["device_owned"], False)

    def test_diagnostics_publish_bounded_metadata_limits_and_fixture_checksum(self) -> None:
        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
            job_lifetime_seconds=37,
        )

        with run_service(config=config, source=SyntheticScanSource(jpeg=JPEG)) as base_url:
            with urllib.request.urlopen(f"{base_url}/diagnostics", timeout=2) as response:
                body = response.read()
                diagnostics = json.loads(body)
                self.assertEqual(response.headers.get_content_type(), "application/json")

        self.assertLess(len(body), 4096)
        self.assertEqual(diagnostics["schema_version"], 1)
        self.assertEqual(
            diagnostics["service"],
            {"name": "cm205b-airscan", "version": "0.9.0"},
        )
        self.assertEqual(
            diagnostics["activity"],
            {
                "active_jobs": 0,
                "cleanup_pending_jobs": 0,
                "device_owned": False,
                "faulted_jobs": 0,
                "retained_results": 0,
            },
        )
        self.assertEqual(
            diagnostics["limits"],
            {
                "abandoned_job_lifetime_seconds": 37,
                "incremental_memory_bytes": 512 * 1024 * 1024,
                "max_document_bytes": config.max_document_bytes,
                "retained_results": 1,
                "temporary_storage_bytes": 512 * 1024 * 1024,
            },
        )
        self.assertEqual(
            diagnostics["fixtures"],
            {
                "synthetic-a4-300.jpg": {
                    "bytes": 51_368,
                    "sha256": "accc502bebafaaf573dcd1eb88ef64728f8885a8367200a9c152f368f45a9305",
                }
            },
        )
        fixture_report = diagnostics["fixtures"]["synthetic-a4-300.jpg"]
        self.assertEqual(fixture_report["bytes"], len(JPEG))
        self.assertEqual(fixture_report["sha256"], hashlib.sha256(JPEG).hexdigest())
        self.assertEqual(diagnostics["health"]["state"], "ready")
        self.assertGreaterEqual(diagnostics["health"]["uptime_ms"], 0)
        self.assertLess(diagnostics["health"]["uptime_ms"], 10_000)

    def test_reports_and_request_logs_exclude_private_or_content_derived_data(self) -> None:
        private_values = (
            "PIXEL-RGB-17-42-99",
            "IMAGE-DERIVED-PREVIEW-TEXT",
            "INCOMING-USB-55AA00FF",
            "credential-hunter2",
            "Users-alice-private-scan-raw",
            "192.0.2.23",
        )
        injected = "|".join(private_values)
        events = []

        class PrivateFailureSource:
            def scan(self, *, cancel_requested) -> bytes:
                raise ScanSourceError(injected)

        config = ServiceConfig(
            display_name=injected,
            listen_host="127.0.0.1",
            listen_port=0,
            request_observer=events.append,
        )

        with run_service(config=config, source=PrivateFailureSource()) as base_url:
            job_url = create_job(base_url)
            with self.assertRaises(urllib.error.HTTPError) as failure:
                urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2)
            failure.exception.close()

            private_query = "&".join(f"value={value}" for value in private_values)
            with self.assertRaises(urllib.error.HTTPError) as not_found:
                urllib.request.urlopen(f"{base_url}/diagnostics?{private_query}", timeout=2)
            not_found.exception.close()

            private_method = urllib.request.Request(f"{base_url}/health", method=private_values[3])
            with self.assertRaises(urllib.error.HTTPError) as unsupported_method:
                urllib.request.urlopen(private_method, timeout=2)
            unsupported_method.exception.close()

            with urllib.request.urlopen(f"{base_url}/diagnostics", timeout=2) as response:
                diagnostic_body = response.read().decode("ascii")

        recorded_metadata = repr(events)
        for private_value in private_values:
            self.assertNotIn(private_value, diagnostic_body)
            self.assertNotIn(private_value, recorded_metadata)


if __name__ == "__main__":
    unittest.main()
