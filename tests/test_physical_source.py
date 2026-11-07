import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from cm205b_airscan import ServiceConfig, run_service
from cm205b_airscan.physical import (
    AcquisitionIntegrityError,
    PhysicalAcquisitionResult,
    PhysicalGreyscale300A4Source,
    PhysicalRgb300A4Source,
    PhysicalRgb600A4Source,
    UnsupportedScannerError,
    UsbDeviceIdentity,
)
from cm205b_airscan.preview import PhysicalRgb300PreviewSource
from cm205b_airscan.source import ScanSourceCancelled

RGB300_A4_SETTINGS = b"""<scan:ScanSettings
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
A4_JPEG = (Path(__file__).with_name("fixtures") / "synthetic-a4-300.jpg").read_bytes()


# Fixed supported contracts; test through scan(), without calling the validator.
_PHYSICAL_SOURCES = (
    (PhysicalRgb300A4Source, "acquire_rgb300_a4_jpeg", 26_357_760),
    (PhysicalGreyscale300A4Source, "acquire_greyscale300_a4_jpeg", 8_785_920),
    (PhysicalRgb600A4Source, "acquire_rgb600_a4_jpeg", 105_431_040),
    (PhysicalRgb300PreviewSource, "acquire_rgb300_preview_jpeg", 27_033_600),
)


def restored_result(raster_bytes):
    return PhysicalAcquisitionResult(
        document=b"private-document-returned-only-after-validation",
        raster_bytes_received=raster_bytes,
        expected_raster_bytes=raster_bytes,
        acquisition_completed=True,
        cleanup_succeeded=True,
        print_queues_restored=True,
        usb_printer_restored=True,
    )


def physical_source(source_type, operation, acquire, identity=UsbDeviceIdentity(0x0550, 0x00FF)):
    adapter = SimpleNamespace(probe_identity=lambda: identity, **{operation: acquire})
    return source_type(boundary=adapter)


class PhysicalSourceTest(unittest.TestCase):
    def test_each_source_returns_only_its_complete_restored_raster(self):
        for source_type, operation, count in _PHYSICAL_SOURCES:
            with self.subTest(source=source_type.__name__):
                result = restored_result(count)
                source = physical_source(source_type, operation, lambda **_: result)
                self.assertIs(source.scan(cancel_requested=lambda: False), result.document)

    def test_each_source_rejects_failed_integrity_without_exposing_the_document(self):
        for source_type, operation, count in _PHYSICAL_SOURCES:
            overview = source_type is PhysicalRgb300PreviewSource
            failures = (
                (
                    {"acquisition_completed": False},
                    "incomplete physical acquisition",
                    "incomplete physical preview",
                ),
                (
                    {"cleanup_succeeded": False},
                    "physical acquisition cleanup failed",
                    "physical preview cleanup failed",
                ),
                (
                    {"print_queues_restored": False},
                    "print queues were not restored",
                    "print queues were not restored",
                ),
                (
                    {"usb_printer_restored": False},
                    "USB printer interface was not restored",
                    "USB printer interface was not restored",
                ),
                (
                    {"expected_raster_bytes": count - 1},
                    "physical raster byte count mismatch",
                    "physical preview raster byte mismatch",
                ),
                (
                    {"raster_bytes_received": count - 1},
                    "physical raster byte count mismatch",
                    "physical preview raster byte mismatch",
                ),
                (
                    {"raster_bytes_received": count + 1},
                    "physical raster byte count mismatch",
                    "physical preview raster byte mismatch",
                ),
                (
                    {"expected_raster_bytes": 1, "raster_bytes_received": 1},
                    "physical raster byte count mismatch",
                    "physical preview raster byte mismatch",
                ),
                # Completion/cleanup retain priority over later restoration/raster failures.
                (
                    {
                        "acquisition_completed": False,
                        "cleanup_succeeded": False,
                        "raster_bytes_received": 0,
                    },
                    "incomplete physical acquisition",
                    "incomplete physical preview",
                ),
                (
                    {"cleanup_succeeded": False, "print_queues_restored": False},
                    "physical acquisition cleanup failed",
                    "physical preview cleanup failed",
                ),
            )
            for changes, a4_message, overview_message in failures:
                with self.subTest(source=source_type.__name__, changes=changes):
                    result = replace(restored_result(count), **changes)
                    source = physical_source(source_type, operation, lambda **_: result)
                    with self.assertRaises(AcquisitionIntegrityError) as failure:
                        source.scan(cancel_requested=lambda: False)
                    self.assertEqual(
                        str(failure.exception), overview_message if overview else a4_message
                    )
                    self.assertNotIn("private-document", str(failure.exception))

    def test_unsupported_hardware_is_rejected_before_any_mode_is_acquired(self):
        for source_type, operation, _ in _PHYSICAL_SOURCES:
            for identity in (UsbDeviceIdentity(0x1234, 0x00FF), UsbDeviceIdentity(0x0550, 0x5678)):
                with self.subTest(source=source_type.__name__, identity=identity):

                    def acquire(**_):
                        self.fail("unsupported hardware reached acquisition")

                    source = physical_source(source_type, operation, acquire, identity)
                    with self.assertRaisesRegex(UnsupportedScannerError, "expected USB 0550:00ff"):
                        source.scan(cancel_requested=lambda: False)

    def test_all_modes_forward_the_same_cancellation_callback_and_exception(self):
        def cancellation():
            return True

        cancelled = ScanSourceCancelled("canceled after restoration")
        for source_type, operation, _ in _PHYSICAL_SOURCES:
            with self.subTest(source=source_type.__name__):

                def acquire(*, cancel_requested):
                    self.assertIs(cancel_requested, cancellation)
                    raise cancelled

                source = physical_source(source_type, operation, acquire)
                with self.assertRaises(ScanSourceCancelled) as failure:
                    source.scan(cancel_requested=cancellation)
                self.assertIs(failure.exception, cancelled)

    def test_a4_sources_keep_the_no_callback_invocation(self):
        for source_type, operation, count in _PHYSICAL_SOURCES[:3]:
            with self.subTest(source=source_type.__name__):
                result = restored_result(count)
                source = physical_source(source_type, operation, lambda: result)
                self.assertIs(source.scan(), result.document)

    def test_failed_physical_acquisition_becomes_failed_job_without_document(self) -> None:
        class CleanupFailedBoundary:
            def probe_identity(self) -> UsbDeviceIdentity:
                return UsbDeviceIdentity(vendor_id=0x0550, product_id=0x00FF)

            def acquire_rgb300_a4_jpeg(self, *, cancel_requested) -> PhysicalAcquisitionResult:
                return PhysicalAcquisitionResult(
                    document=b"must-not-be-published",
                    raster_bytes_received=26_357_760,
                    expected_raster_bytes=26_357_760,
                    acquisition_completed=True,
                    cleanup_succeeded=False,
                    print_queues_restored=True,
                    usb_printer_restored=True,
                )

        source = PhysicalRgb300A4Source(boundary=CleanupFailedBoundary())
        config = ServiceConfig(
            display_name="CM205b Physical Failure Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=RGB300_A4_SETTINGS,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])

            with self.assertRaises(urllib.error.HTTPError) as failure:
                urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2)
            self.assertEqual(failure.exception.code, 503)
            self.assertEqual(failure.exception.read(), b"")
            failure.exception.close()

            with urllib.request.urlopen(job_url, timeout=2) as response:
                job_status = response.read()

        job_info = ET.fromstring(job_status)
        pwg = "{http://www.pwg.org/schemas/2010/12/sm}"
        self.assertEqual(job_info.findtext(f"{pwg}JobState"), "Aborted")
        self.assertEqual(job_info.findtext(f"{pwg}ImagesCompleted"), "0")
        self.assertNotIn(b"must-not-be-published", job_status)

    def test_validated_physical_result_is_delivered_through_escl(self) -> None:
        class SuccessfulBoundary:
            def probe_identity(self) -> UsbDeviceIdentity:
                return UsbDeviceIdentity(vendor_id=0x0550, product_id=0x00FF)

            def acquire_rgb300_a4_jpeg(self, *, cancel_requested) -> PhysicalAcquisitionResult:
                return PhysicalAcquisitionResult(
                    document=A4_JPEG,
                    raster_bytes_received=26_357_760,
                    expected_raster_bytes=26_357_760,
                    acquisition_completed=True,
                    cleanup_succeeded=True,
                    print_queues_restored=True,
                    usb_printer_restored=True,
                )

        source = PhysicalRgb300A4Source(boundary=SuccessfulBoundary())
        config = ServiceConfig(
            display_name="CM205b Physical Boundary Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=RGB300_A4_SETTINGS,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                document = response.read()

        from cm205b_airscan.raster import rgb300_a4_jpeg_with_density

        self.assertEqual(document, rgb300_a4_jpeg_with_density(A4_JPEG))


if __name__ == "__main__":
    unittest.main()
