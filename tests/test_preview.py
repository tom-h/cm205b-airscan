import collections
import contextlib
import datetime
import hashlib
import io
import json
import subprocess
import tempfile
import unittest
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image

from cm205b_airscan import (
    ServiceConfig,
    SyntheticScanSource,
    run_service,
)
from cm205b_airscan.__main__ import demo_options
from cm205b_airscan.acquisition import Rgb300PreviewAcquisition
from cm205b_airscan.contract import RGB300_PREVIEW_CONTRACT
from cm205b_airscan.coordinator import CoordinatedPhysicalBoundary
from cm205b_airscan.physical import (
    AcquiredDocument,
    PhysicalAcquisitionResult,
    TemporaryScannerBusy,
    UsbDeviceIdentity,
)
from cm205b_airscan.preview import (
    PillowRgb300PreviewEncoder,
)
from cm205b_airscan.preview_helper_client import (
    PREVIEW_HELPER_COMMAND,
    PrivilegedPreviewHelperBoundary,
)
from cm205b_airscan.retry import RetryingPhysicalBoundary

PREVIEW_SETTINGS = b"""<scan:ScanSettings
    xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
    xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
  <pwg:ScanRegions><pwg:ScanRegion>
    <pwg:XOffset>0</pwg:XOffset><pwg:YOffset>0</pwg:YOffset>
    <pwg:Width>2480</pwg:Width><pwg:Height>3508</pwg:Height>
  </pwg:ScanRegion></pwg:ScanRegions>
  <pwg:InputSource>Platen</pwg:InputSource>
  <scan:ColorMode>RGB24</scan:ColorMode>
  <scan:XResolution>75</scan:XResolution>
  <scan:YResolution>75</scan:YResolution>
  <pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>
</scan:ScanSettings>"""
FINAL_PNG_SETTINGS = (
    PREVIEW_SETTINGS.replace(
        b"<scan:XResolution>75</scan:XResolution>",
        b"<scan:XResolution>300</scan:XResolution>",
    )
    .replace(
        b"<scan:YResolution>75</scan:YResolution>",
        b"<scan:YResolution>300</scan:YResolution>",
    )
    .replace(b"image/jpeg", b"image/png")
)
PREVIEW_PNG_SETTINGS = PREVIEW_SETTINGS.replace(b"image/jpeg", b"image/png")
PREVIEW_PDF_SETTINGS = PREVIEW_SETTINGS.replace(b"image/jpeg", b"application/pdf")
FINAL_JPEG = (Path(__file__).with_name("fixtures") / "synthetic-a4-300.jpg").read_bytes()


def preview_jpeg() -> bytes:
    with Image.new("RGB", (620, 877), "white") as image:
        image.putpixel((0, 0), (255, 0, 0))
        image.putpixel((619, 0), (0, 255, 0))
        image.putpixel((0, 876), (0, 0, 255))
        encoded = io.BytesIO()
        image.save(
            encoded,
            format="JPEG",
            quality=100,
            subsampling=0,
            dpi=(75, 75),
        )
        return encoded.getvalue()


def usb_status(code: int = 0) -> bytes:
    return bytes((ord("S"), code, 0, 0, 0, 0, 0, 0))


def usb_data_header(length: int) -> bytes:
    return bytes((ord("D"),)) + length.to_bytes(4, "little") + b"\0\0\0"


class PreviewTest(unittest.TestCase):
    def test_demo_delivers_advertised_75_dpi_overviews_through_http(self) -> None:
        scan = "{http://schemas.hp.com/imaging/escl/2011/05/03}"
        pwg = "{http://www.pwg.org/schemas/2010/12/sm}"
        with run_service(**demo_options(0)) as base_url:
            with urllib.request.urlopen(
                f"{base_url}/eSCL/ScannerCapabilities", timeout=2
            ) as response:
                capabilities = ET.fromstring(response.read())
            overview_formats = set()
            for profile in capabilities.iter(f"{scan}SettingProfile"):
                modes = {element.text for element in profile.iter(f"{scan}ColorMode")}
                resolutions = {
                    (
                        element.findtext(f"{scan}XResolution"),
                        element.findtext(f"{scan}YResolution"),
                    )
                    for element in profile.iter(f"{scan}DiscreteResolution")
                }
                if "RGB24" in modes and ("75", "75") in resolutions:
                    overview_formats.update(
                        element.text for element in profile.iter(f"{pwg}DocumentFormat")
                    )
            self.assertEqual(overview_formats, {"image/jpeg", "image/png", "application/pdf"})

            for document_format in sorted(overview_formats):
                with self.subTest(document_format=document_format):
                    request = urllib.request.Request(
                        f"{base_url}/eSCL/ScanJobs",
                        data=PREVIEW_SETTINGS.replace(b"image/jpeg", document_format.encode()),
                        method="POST",
                        headers={"Content-Type": "text/xml"},
                    )
                    with urllib.request.urlopen(request, timeout=2) as response:
                        self.assertEqual(response.status, 201)
                        job_url = urllib.request.urljoin(base_url, response.headers["Location"])
                    with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.headers.get_content_type(), document_format)
                        document = response.read()
                    if document_format == "application/pdf":
                        self.assertTrue(document.startswith(b"%PDF-1.4"))
                        self.assertIn(b"/MediaBox [0 0 595.2 841.92]", document)
                        self.assertIn(b"/Width 620 /Height 877", document)
                    else:
                        with Image.open(io.BytesIO(document)) as image:
                            image.load()
                            self.assertEqual(image.format, document_format.split("/")[1].upper())
                            self.assertEqual(image.size, (620, 877))
                            self.assertEqual(image.mode, "RGB")
                            self.assertEqual(
                                tuple(round(value) for value in image.info["dpi"]), (75, 75)
                            )
                            for actual, expected in zip(image.getpixel((310, 438)), (40, 90, 140)):
                                self.assertLessEqual(abs(actual - expected), 3)
                    with urllib.request.urlopen(f"{base_url}/health", timeout=2) as response:
                        self.assertEqual(json.load(response)["state"], "ready")

    def test_preview_uses_the_recorded_full_platen_rgb300_contract(self) -> None:
        packet = RGB300_PREVIEW_CONTRACT.settings_packet(now=datetime.datetime(2026, 9, 7, 18, 16))

        self.assertEqual(len(packet), 164)
        self.assertEqual(
            hashlib.sha256(packet).hexdigest(),
            "697eac327b0472aef47297e37fb925d6b1eadc95e8d3c0f9313bcb50bdff6900",
        )
        self.assertEqual(RGB300_PREVIEW_CONTRACT.dpi, 300)
        self.assertEqual(RGB300_PREVIEW_CONTRACT.width, 2560)
        self.assertEqual(RGB300_PREVIEW_CONTRACT.height, 3520)
        self.assertEqual(RGB300_PREVIEW_CONTRACT.expected_raster_bytes, 27_033_600)

    def test_full_platen_raster_becomes_oriented_75_dpi_a4_preview(self) -> None:
        with Image.new(
            "RGB",
            (RGB300_PREVIEW_CONTRACT.width, RGB300_PREVIEW_CONTRACT.height),
            "white",
        ) as raster:
            for x in range(160):
                for y in range(160):
                    raster.putpixel((x, y), (255, 0, 0))
                    raster.putpixel((2479 - x, y), (0, 255, 0))
                    raster.putpixel((x, 3507 - y), (0, 0, 255))
                    raster.putpixel((2479 - x, 3507 - y), (255, 255, 0))
            document = PillowRgb300PreviewEncoder().encode_rgb300_preview(raster.tobytes())

        with Image.open(io.BytesIO(document)) as decoded:
            decoded.load()
            self.assertEqual(decoded.size, (620, 877))
            self.assertEqual(decoded.mode, "RGB")
            self.assertEqual(tuple(round(value) for value in decoded.info["dpi"]), (75, 75))
            samples = (
                decoded.getpixel((5, 5)),
                decoded.getpixel((614, 5)),
                decoded.getpixel((5, 871)),
                decoded.getpixel((614, 871)),
            )

        for actual, expected in zip(
            samples,
            ((255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0)),
        ):
            self.assertLessEqual(
                sum(abs(component - target) for component, target in zip(actual, expected)),
                20,
            )

    def test_preview_acquisition_uses_recorded_contract_and_encodes_after_cleanup(
        self,
    ) -> None:
        band_size = 1024 * 1024
        remaining = RGB300_PREVIEW_CONTRACT.expected_raster_bytes
        responses = [usb_status(), usb_status()]
        while remaining:
            length = min(band_size, remaining)
            responses.extend((usb_data_header(length), bytes(length)))
            remaining -= length
        responses.extend((usb_status(), usb_status()))

        class Transport:
            def __init__(self) -> None:
                self.responses = collections.deque(responses)
                self.writes = []
                self.closed = False

            def open(self) -> None:
                pass

            def write(self, payload: bytes, *, stream_response: bool = False) -> None:
                self.writes.append(payload)

            def read(self, length: int) -> bytes:
                response = self.responses.popleft()
                if len(response) > length:
                    self.responses.appendleft(response[length:])
                    return response[:length]
                return response

            def close(self) -> None:
                self.closed = True

            def stop_read_stream(self) -> None:
                pass

        transport = Transport()

        class Guard:
            seconds = None

            def __init__(self, seconds: int) -> None:
                Guard.seconds = seconds

            def __enter__(self):
                return self

            def protect_cleanup(self) -> None:
                pass

            def __exit__(self, *args) -> None:
                pass

        class Encoder:
            def encode_rgb300_preview(self, raster: bytes) -> bytes:
                if not transport.closed:
                    raise AssertionError("preview encoded before USB cleanup")
                if len(raster) != RGB300_PREVIEW_CONTRACT.expected_raster_bytes:
                    raise AssertionError("preview encoder received partial raster")
                return b"preview-jpeg"

        result = Rgb300PreviewAcquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
            guard_factory=Guard,
        ).acquire_rgb300_preview_jpeg()

        self.assertEqual(result.document, b"preview-jpeg")
        self.assertEqual(
            result.raster_bytes_received,
            RGB300_PREVIEW_CONTRACT.expected_raster_bytes,
        )
        self.assertTrue(result.acquisition_completed)
        self.assertEqual(Guard.seconds, 60)
        self.assertEqual(transport.writes[0], b"L\0\0\0")
        self.assertEqual(transport.writes[1][108:116], bytes.fromhex("000a0000c00d0000"))
        self.assertEqual(transport.writes[-1], b"U\0\0\0")

    def test_preview_acquisition_uses_shared_print_and_device_coordination(self) -> None:
        class Host:
            def __init__(self) -> None:
                self.printer_bound = True
                self.exclusive = False

            def probe_identity(self) -> UsbDeviceIdentity:
                return UsbDeviceIdentity(0x0550, 0x00FF)

            @contextlib.contextmanager
            def exclusive_scan(self):
                self.exclusive = True
                try:
                    yield
                finally:
                    self.exclusive = False

            def has_pending_print_jobs(self) -> bool:
                return False

            def queue_is_enabled(self, queue: str) -> bool:
                return False

            def disable_queue(self, queue: str) -> None:
                raise AssertionError("disabled queue must not be changed")

            def enable_queue(self, queue: str) -> None:
                raise AssertionError("disabled queue must not be changed")

            def bound_usb_printer_interface(self, identity) -> str | None:
                return "1-1.2:1.1" if self.printer_bound else None

            def unbind_usb_printer(self, interface: str) -> None:
                self.printer_bound = False

            def bind_usb_printer(self, interface: str) -> None:
                self.printer_bound = True

            def usb_printer_is_bound(self, interface: str) -> bool:
                return self.printer_bound

        class FinalAcquisition:
            def acquire_rgb300_a4_jpeg(self, *, cancel_requested):
                raise AssertionError("preview was routed to final acquisition")

        class PreviewAcquisition:
            def acquire_rgb300_preview_jpeg(self, *, cancel_requested) -> AcquiredDocument:
                if not host.exclusive or host.printer_bound:
                    raise AssertionError("preview bypassed exclusive coordination")
                return AcquiredDocument(
                    document=b"preview-jpeg",
                    raster_bytes_received=(RGB300_PREVIEW_CONTRACT.expected_raster_bytes),
                    acquisition_completed=True,
                )

        host = Host()
        boundary = CoordinatedPhysicalBoundary(
            host=host,
            acquisition=FinalAcquisition(),
            preview_acquisition=PreviewAcquisition(),
        )

        result = boundary.acquire_rgb300_preview_jpeg(cancel_requested=lambda: False)

        self.assertEqual(result.document, b"preview-jpeg")
        self.assertEqual(
            result.expected_raster_bytes,
            RGB300_PREVIEW_CONTRACT.expected_raster_bytes,
        )
        self.assertTrue(host.printer_bound)
        self.assertFalse(host.exclusive)

    def test_preview_helper_client_validates_and_consumes_private_result(self) -> None:
        document = preview_jpeg()
        with tempfile.TemporaryDirectory() as temporary:
            state_directory = Path(temporary)

            def run_command(command: tuple[str, ...]):
                self.assertEqual(command, PREVIEW_HELPER_COMMAND)
                (state_directory / "preview.jpg").write_bytes(document)
                report = {
                    "schema": 1,
                    "status": "complete",
                    "document": "preview.jpg",
                    "document_bytes": len(document),
                    "raster_bytes_received": (RGB300_PREVIEW_CONTRACT.expected_raster_bytes),
                    "acquisition_completed": True,
                    "cleanup_succeeded": True,
                    "print_queues_restored": True,
                    "usb_printer_restored": True,
                }
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout=json.dumps(report).encode("ascii"),
                    stderr=b"",
                )

            boundary = PrivilegedPreviewHelperBoundary(
                state_directory=state_directory,
                probe_identity=lambda: UsbDeviceIdentity(0x0550, 0x00FF),
                run_command=run_command,
            )
            result = boundary.acquire_rgb300_preview_jpeg(cancel_requested=lambda: False)

            self.assertEqual(result.document, document)
            self.assertEqual(
                result.expected_raster_bytes,
                RGB300_PREVIEW_CONTRACT.expected_raster_bytes,
            )
            self.assertFalse((state_directory / "preview.jpg").exists())

    def test_preview_uses_same_bounded_temporary_busy_retry_policy(self) -> None:
        events = []
        completed = PhysicalAcquisitionResult(
            document=b"preview",
            raster_bytes_received=RGB300_PREVIEW_CONTRACT.expected_raster_bytes,
            expected_raster_bytes=RGB300_PREVIEW_CONTRACT.expected_raster_bytes,
            acquisition_completed=True,
            cleanup_succeeded=True,
            print_queues_restored=True,
            usb_printer_restored=True,
        )

        class Boundary:
            def __init__(self) -> None:
                self.attempts = 0

            def probe_identity(self) -> UsbDeviceIdentity:
                return UsbDeviceIdentity(0x0550, 0x00FF)

            def acquire_rgb300_preview_jpeg(self):
                self.attempts += 1
                events.append(f"attempt:{self.attempts}")
                if self.attempts == 1:
                    raise TemporaryScannerBusy("temporary lock status")
                return completed

        retrying = RetryingPhysicalBoundary(
            boundary=Boundary(),
            delay=lambda seconds: events.append(f"delay:{seconds}"),
        )

        result = retrying.acquire_rgb300_preview_jpeg()

        self.assertIs(result, completed)
        self.assertEqual(events, ["attempt:1", "delay:30", "attempt:2"])

    def test_capabilities_advertise_preview_and_final_output_resolutions(self) -> None:
        source = SyntheticScanSource(jpeg=b"unused")
        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source, preview_source=source) as base_url:
            with urllib.request.urlopen(
                f"{base_url}/eSCL/ScannerCapabilities", timeout=2
            ) as response:
                capabilities = ET.fromstring(response.read())

        resolutions = {
            (
                resolution.findtext("{http://schemas.hp.com/imaging/escl/2011/05/03}XResolution"),
                resolution.findtext("{http://schemas.hp.com/imaging/escl/2011/05/03}YResolution"),
            )
            for resolution in capabilities.iter(
                "{http://schemas.hp.com/imaging/escl/2011/05/03}DiscreteResolution"
            )
        }

        self.assertEqual(resolutions, {("75", "75"), ("300", "300")})

    def test_capabilities_use_one_complete_reference_client_profile(self) -> None:
        source = SyntheticScanSource(jpeg=b"unused")
        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source, preview_source=source) as base_url:
            with urllib.request.urlopen(
                f"{base_url}/eSCL/ScannerCapabilities", timeout=2
            ) as response:
                capabilities = ET.fromstring(response.read())

        namespace = "{http://schemas.hp.com/imaging/escl/2011/05/03}"
        pwg_namespace = "{http://www.pwg.org/schemas/2010/12/sm}"
        profiles = []
        for profile in capabilities.iter(f"{namespace}SettingProfile"):
            resolutions = {
                resolution.findtext(f"{namespace}XResolution")
                for resolution in profile.iter(f"{namespace}DiscreteResolution")
            }
            formats = {element.text for element in profile.iter(f"{pwg_namespace}DocumentFormat")}
            profiles.append((resolutions, formats))

        self.assertEqual(
            profiles,
            [
                (
                    {"75", "300"},
                    {"image/jpeg", "image/png", "application/pdf"},
                ),
            ],
        )

    def test_75_dpi_request_uses_preview_source_and_returns_usable_preview(self) -> None:
        class RecordingPreviewSource:
            def __init__(self) -> None:
                self.scan_count = 0

            def scan(self, *, cancel_requested) -> bytes:
                self.scan_count += 1
                return preview_jpeg()

        final_source = SyntheticScanSource(jpeg=b"unused")
        preview_source = RecordingPreviewSource()
        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(
            config=config,
            source=final_source,
            preview_source=preview_source,
        ) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=PREVIEW_SETTINGS,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(request, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                self.assertEqual(response.headers.get_content_type(), "image/jpeg")
                document = response.read()

        with Image.open(io.BytesIO(document)) as decoded:
            decoded.load()
            self.assertEqual(decoded.size, (620, 877))
            self.assertEqual(decoded.mode, "RGB")
            self.assertEqual(tuple(round(value) for value in decoded.info["dpi"]), (75, 75))
        self.assertEqual(preview_source.scan_count, 1)
        self.assertEqual(final_source.scan_count, 0)

    def test_75_dpi_png_is_encoded_from_the_preview_source(self) -> None:
        class RecordingPreviewSource:
            def __init__(self) -> None:
                self.scan_count = 0

            def scan(self, *, cancel_requested) -> bytes:
                self.scan_count += 1
                return preview_jpeg()

        final_source = SyntheticScanSource(jpeg=b"unused")
        preview_source = RecordingPreviewSource()
        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(
            config=config,
            source=final_source,
            preview_source=preview_source,
        ) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=PREVIEW_PNG_SETTINGS,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(request, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                self.assertEqual(response.headers.get_content_type(), "image/png")
                document = response.read()

        with Image.open(io.BytesIO(document)) as decoded:
            decoded.load()
            self.assertEqual(decoded.format, "PNG")
            self.assertEqual(decoded.size, (620, 877))
            self.assertEqual(decoded.mode, "RGB")
            self.assertEqual(tuple(round(value) for value in decoded.info["dpi"]), (75, 75))
        self.assertEqual(preview_source.scan_count, 1)
        self.assertEqual(final_source.scan_count, 0)

    def test_75_dpi_pdf_is_encoded_from_the_preview_source(self) -> None:
        class RecordingPreviewSource:
            def __init__(self) -> None:
                self.scan_count = 0

            def scan(self, *, cancel_requested) -> bytes:
                self.scan_count += 1
                return preview_jpeg()

        final_source = SyntheticScanSource(jpeg=b"unused")
        preview_source = RecordingPreviewSource()
        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(
            config=config,
            source=final_source,
            preview_source=preview_source,
        ) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=PREVIEW_PDF_SETTINGS,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(request, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                self.assertEqual(response.headers.get_content_type(), "application/pdf")
                document = response.read()

        self.assertTrue(document.startswith(b"%PDF-1.4"))
        self.assertIn(b"/MediaBox [0 0 595.2 841.92]", document)
        self.assertIn(b"/Width 620 /Height 877", document)
        self.assertEqual(preview_source.scan_count, 1)
        self.assertEqual(final_source.scan_count, 0)

    def test_invalid_preview_geometry_aborts_without_publishing_document(self) -> None:
        class InvalidPreviewSource:
            def scan(self, *, cancel_requested) -> bytes:
                with Image.new("RGB", (621, 877), "white") as image:
                    encoded = io.BytesIO()
                    image.save(encoded, format="JPEG", dpi=(75, 75))
                    return encoded.getvalue()

        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        with run_service(
            config=config,
            source=SyntheticScanSource(jpeg=b"unused"),
            preview_source=InvalidPreviewSource(),
        ) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=PREVIEW_SETTINGS,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(request, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])

            with self.assertRaises(urllib.error.HTTPError) as failure:
                urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2)
            try:
                self.assertEqual(failure.exception.code, 503)
                self.assertEqual(failure.exception.read(), b"")
            finally:
                failure.exception.close()

            with urllib.request.urlopen(job_url, timeout=2) as response:
                job = ET.fromstring(response.read())
            state = job.findtext("{http://www.pwg.org/schemas/2010/12/sm}JobState")
            self.assertEqual(state, "Aborted")

    def test_preview_then_final_scan_uses_final_source_format_and_geometry(self) -> None:
        class RecordingPreviewSource:
            def __init__(self) -> None:
                self.scan_count = 0

            def scan(self, *, cancel_requested) -> bytes:
                self.scan_count += 1
                return preview_jpeg()

        final_source = SyntheticScanSource(jpeg=FINAL_JPEG)
        preview_source = RecordingPreviewSource()
        config = ServiceConfig(
            display_name="CM205b Test",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        with run_service(
            config=config,
            source=final_source,
            preview_source=preview_source,
        ) as base_url:
            preview_request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=PREVIEW_SETTINGS,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(preview_request, timeout=2) as response:
                preview_job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{preview_job_url}/NextDocument", timeout=2) as response:
                with Image.open(io.BytesIO(response.read())) as decoded:
                    decoded.load()
                    self.assertEqual(decoded.size, (620, 877))
            with self.assertRaises(urllib.error.HTTPError) as exhausted:
                urllib.request.urlopen(f"{preview_job_url}/NextDocument", timeout=2)
            self.assertEqual(exhausted.exception.code, 404)
            exhausted.exception.close()
            delete_preview = urllib.request.Request(preview_job_url, method="DELETE")
            with urllib.request.urlopen(delete_preview, timeout=2) as response:
                self.assertEqual(response.status, 200)

            final_request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=FINAL_PNG_SETTINGS,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(final_request, timeout=2) as response:
                final_job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{final_job_url}/NextDocument", timeout=2) as response:
                self.assertEqual(response.headers.get_content_type(), "image/png")
                final_document = response.read()

        with Image.open(io.BytesIO(final_document)) as decoded:
            decoded.load()
            self.assertEqual(decoded.size, (2480, 3508))
            self.assertEqual(decoded.mode, "RGB")
            self.assertEqual(tuple(round(value) for value in decoded.info["dpi"]), (300, 300))
        self.assertEqual(preview_source.scan_count, 1)
        self.assertEqual(final_source.scan_count, 1)


if __name__ == "__main__":
    unittest.main()
