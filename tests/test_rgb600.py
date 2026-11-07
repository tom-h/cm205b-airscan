import collections
import io
import json
import resource
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image

from cm205b_airscan import ServiceConfig, run_service
from cm205b_airscan.acquisition import Rgb600A4Acquisition
from cm205b_airscan.contract import RGB600_A4_CONTRACT
from cm205b_airscan.helper_client import (
    RGB600_HELPER_COMMAND,
    Rgb600PrivilegedHelperBoundary,
)
from cm205b_airscan.physical import (
    AcquisitionIntegrityError,
    UsbDeviceIdentity,
)
from cm205b_airscan.raster import (
    PillowRgb600A4Encoder,
    encode_rgb600_a4_document,
)
from cm205b_airscan.source import ScanSourceCancelled


def status(code: int = 0) -> bytes:
    return bytes((ord("S"), code, 0, 0, 0, 0, 0, 0))


def rgb600_settings(document_format: str = "image/png") -> bytes:
    return f"""<scan:ScanSettings
        xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
        xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
      <pwg:ScanRegions><pwg:ScanRegion>
        <pwg:XOffset>0</pwg:XOffset><pwg:YOffset>0</pwg:YOffset>
        <pwg:Width>2480</pwg:Width><pwg:Height>3508</pwg:Height>
      </pwg:ScanRegion></pwg:ScanRegions>
      <pwg:InputSource>Platen</pwg:InputSource>
      <scan:ColorMode>RGB24</scan:ColorMode>
      <scan:XResolution>600</scan:XResolution>
      <scan:YResolution>600</scan:YResolution>
      <pwg:DocumentFormat>{document_format}</pwg:DocumentFormat>
    </scan:ScanSettings>""".encode("ascii")


def synthetic_rgb600_jpeg() -> bytes:
    source = Image.new("RGB", (4960, 7016), (12, 80, 140))
    try:
        encoded = io.BytesIO()
        source.save(encoded, format="JPEG", quality=90, dpi=(600, 600))
        return encoded.getvalue()
    finally:
        source.close()


class ScriptedTransport:
    def __init__(self, responses: list[bytes]) -> None:
        self.responses = collections.deque(responses)
        self.writes: list[bytes] = []
        self.events: list[str] = []

    def open(self) -> None:
        self.events.append("open")

    def write(self, payload: bytes, *, stream_response: bool = False) -> None:
        self.writes.append(payload)

    def read(self, length: int) -> bytes:
        response = self.responses.popleft()
        if len(response) > length:
            self.responses.appendleft(response[length:])
            return response[:length]
        return response

    def close(self) -> None:
        self.events.append("close")

    def stop_read_stream(self) -> None:
        pass


class CompleteRgb600Transport:
    def __init__(self) -> None:
        self.phase = "lock-status"
        self.remaining = RGB600_A4_CONTRACT.expected_raster_bytes
        self.current_band = 0
        self.zero_band = bytes(1024 * 1024)
        self.events: list[str] = []

    def open(self) -> None:
        self.events.append("open")

    def write(self, payload: bytes, *, stream_response: bool = False) -> None:
        if payload == b"U\0\0\0":
            self.phase = "unlock-status"

    def read(self, length: int) -> bytes:
        if self.phase in {"lock-status", "settings-status"}:
            self.phase = "settings-status" if self.phase == "lock-status" else "band-header"
            return status()
        if self.phase == "band-header":
            if self.remaining == 0:
                self.phase = "complete-status"
                return status()
            self.current_band = min(len(self.zero_band), self.remaining)
            self.phase = "band-data"
            return bytes((ord("D"),)) + self.current_band.to_bytes(4, "little") + b"\0\0\0"
        if self.phase == "band-data":
            if length != self.current_band:
                raise AssertionError("unexpected fragmented synthetic read")
            self.remaining -= self.current_band
            self.phase = "band-header"
            return self.zero_band[: self.current_band]
        if self.phase in {"complete-status", "unlock-status"}:
            return status()
        raise AssertionError(f"unexpected transport phase {self.phase}")

    def close(self) -> None:
        self.events.append("close")

    def stop_read_stream(self) -> None:
        pass


class Guard:
    def __init__(self, seconds: int) -> None:
        if seconds != 180:
            raise AssertionError("RGB600 acquisition did not use its deadline")

    def __enter__(self):
        return self

    def protect_cleanup(self) -> None:
        return None

    def __exit__(self, *args) -> None:
        return None


class Rgb600Test(unittest.TestCase):
    def test_rgb600_preserves_text_and_complete_sane_airscan_fallback_order(
        self,
    ) -> None:
        class Source:
            def scan(self, *, cancel_requested=lambda: False) -> bytes:
                raise AssertionError("capability inspection must not acquire")

        config = ServiceConfig(
            display_name="CM205b Complete Profile Order Test",
            listen_host="127.0.0.1",
            listen_port=0,
            max_document_bytes=128 * 1024 * 1024,
        )
        scan = "{http://schemas.hp.com/imaging/escl/2011/05/03}"

        with run_service(
            config=config,
            source=Source(),
            preview_source=Source(),
            greyscale_source=Source(),
            rgb600_source=Source(),
        ) as base_url:
            with urllib.request.urlopen(
                f"{base_url}/eSCL/ScannerCapabilities", timeout=2
            ) as response:
                capabilities = ET.fromstring(response.read())

        profiles = capabilities.findall(f".//{scan}SettingProfile")
        profile_resolutions = [
            [
                resolution.findtext(f"{scan}XResolution")
                for resolution in profile.findall(f".//{scan}DiscreteResolution")
            ]
            for profile in profiles
        ]
        profile_modes = [
            [mode.text for mode in profile.findall(f".//{scan}ColorMode")] for profile in profiles
        ]

        self.assertEqual(profile_resolutions, [["75", "300", "600"], ["300"], ["300"]])
        self.assertEqual(profile_modes[0], ["RGB24"])
        self.assertEqual(profile_modes[1], ["RGB24", "Grayscale8", "BlackAndWhite1"])
        self.assertEqual(profile_modes[2], ["RGB24", "Grayscale8"])

    def test_rgb600_cancellation_is_prompt_and_ownership_waits_for_cleanup(self) -> None:
        entered = threading.Event()
        cancellation_seen = threading.Event()
        cleanup_allowed = threading.Event()

        class Source:
            def scan(self, *, cancel_requested=lambda: False) -> bytes:
                entered.set()
                while not cancel_requested():
                    if cancellation_seen.wait(0.01):
                        break
                cancellation_seen.set()
                if not cleanup_allowed.wait(2):
                    raise AssertionError("test did not permit RGB600 cleanup")
                raise ScanSourceCancelled("RGB600 cancellation cleanup completed")

        config = ServiceConfig(
            display_name="CM205b RGB600 Cancellation Test",
            listen_host="127.0.0.1",
            listen_port=0,
            max_document_bytes=128 * 1024 * 1024,
        )
        retrieval_status: list[int] = []

        with run_service(
            config=config,
            source=Source(),
            rgb600_source=Source(),
        ) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=rgb600_settings("image/jpeg"),
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])

            def retrieve() -> None:
                try:
                    urllib.request.urlopen(f"{job_url}/NextDocument", timeout=3)
                except urllib.error.HTTPError as error:
                    retrieval_status.append(error.code)
                    error.close()

            retrieval = threading.Thread(target=retrieve)
            retrieval.start()
            self.assertTrue(entered.wait(1))

            started = time.monotonic()
            cancellation = urllib.request.Request(job_url, method="DELETE")
            with urllib.request.urlopen(cancellation, timeout=1) as response:
                self.assertEqual(response.status, 200)
            self.assertLess(time.monotonic() - started, 1)
            self.assertTrue(cancellation_seen.wait(1))

            with urllib.request.urlopen(f"{base_url}/eSCL/ScannerStatus", timeout=2) as response:
                cleaning_status = response.read()
            try:
                cleaning = ET.fromstring(cleaning_status)
                pwg = "{http://www.pwg.org/schemas/2010/12/sm}"
                self.assertEqual(cleaning.findtext(f"{pwg}State"), "Processing")
            finally:
                cleanup_allowed.set()
            retrieval.join(timeout=3)
            self.assertFalse(retrieval.is_alive())
            self.assertEqual(retrieval_status, [409])

            with urllib.request.urlopen(f"{base_url}/eSCL/ScannerStatus", timeout=2) as response:
                restored_status = response.read()
            restored = ET.fromstring(restored_status)
            self.assertEqual(restored.findtext(f"{pwg}State"), "Idle")
            self.assertEqual(restored.findtext(f".//{pwg}JobState"), "Canceled")

    def test_unsupported_rgb600_combinations_fail_before_acquisition(self) -> None:
        class Source:
            def __init__(self) -> None:
                self.scan_count = 0

            def scan(self, *, cancel_requested=lambda: False) -> bytes:
                self.scan_count += 1
                raise AssertionError("invalid RGB600 settings reached acquisition")

        rgb600_source = Source()
        valid = rgb600_settings()
        invalid_settings = (
            valid.replace(b"RGB24", b"Grayscale8"),
            valid.replace(b"<pwg:Width>2480", b"<pwg:Width>2481"),
            valid.replace(b"<scan:YResolution>600", b"<scan:YResolution>300"),
            valid.replace(b"image/png", b"image/tiff"),
        )
        config = ServiceConfig(
            display_name="CM205b RGB600 Rejection Test",
            listen_host="127.0.0.1",
            listen_port=0,
            max_document_bytes=128 * 1024 * 1024,
        )

        with run_service(
            config=config,
            source=Source(),
            rgb600_source=rgb600_source,
        ) as base_url:
            for settings in invalid_settings:
                with self.subTest(settings=settings):
                    create = urllib.request.Request(
                        f"{base_url}/eSCL/ScanJobs",
                        data=settings,
                        method="POST",
                        headers={"Content-Type": "text/xml"},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as rejected:
                        urllib.request.urlopen(create, timeout=2)
                    self.assertEqual(rejected.exception.code, 400)
                    rejected.exception.close()

        self.assertEqual(rgb600_source.scan_count, 0)

    def test_rgb600_required_formats_have_exact_image_and_page_metadata(self) -> None:
        source_jpeg = synthetic_rgb600_jpeg()
        documents = {
            document_format: encode_rgb600_a4_document(
                source_jpeg,
                document_format,
                max_document_bytes=128 * 1024 * 1024,
            )
            for document_format in ("image/jpeg", "image/png", "application/pdf")
        }

        for document_format in ("image/jpeg", "image/png"):
            with self.subTest(document_format=document_format):
                with Image.open(io.BytesIO(documents[document_format])) as image:
                    image.load()
                    self.assertEqual(image.size, (4960, 7016))
                    self.assertEqual(image.mode, "RGB")
                    self.assertEqual(
                        tuple(round(value) for value in image.info["dpi"]),
                        (600, 600),
                    )

        pdf = documents["application/pdf"]
        self.assertTrue(pdf.startswith(b"%PDF-1.4\n"))
        self.assertEqual(pdf.count(b"/Type /Page "), 1)
        self.assertIn(b"/MediaBox [0 0 595.2 841.92]", pdf)
        self.assertIn(b"/Width 4960 /Height 7016", pdf)
        self.assertIn(b"/ColorSpace /DeviceRGB /BitsPerComponent 8", pdf)

    def test_rgb600_is_rejected_before_acquisition_when_output_bound_is_inactive(
        self,
    ) -> None:
        class Source:
            scan_count = 0

            def scan(self, *, cancel_requested=lambda: False) -> bytes:
                self.scan_count += 1
                raise AssertionError("inactive RGB600 resources reached acquisition")

        rgb600_source = Source()
        config = ServiceConfig(
            display_name="CM205b Inactive RGB600 Resource Test",
            listen_host="127.0.0.1",
            listen_port=0,
            max_document_bytes=64,
        )

        with run_service(
            config=config,
            source=Source(),
            rgb600_source=rgb600_source,
        ) as base_url:
            with urllib.request.urlopen(
                f"{base_url}/eSCL/ScannerCapabilities", timeout=2
            ) as response:
                capabilities = response.read()
            self.assertNotIn(b"<scan:XResolution>600</scan:XResolution>", capabilities)

            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=rgb600_settings(),
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with self.assertRaises(urllib.error.HTTPError) as rejected:
                urllib.request.urlopen(create, timeout=2)
            self.assertEqual(rejected.exception.code, 400)
            rejected.exception.close()

        self.assertEqual(rgb600_source.scan_count, 0)

    def test_complete_rgb600_acquisition_and_encoding_stay_under_512_mib(self) -> None:
        baseline = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        transport = CompleteRgb600Transport()

        result = Rgb600A4Acquisition(
            transport_factory=lambda: transport,
            encoder=PillowRgb600A4Encoder(),
            guard_factory=Guard,
        ).acquire_rgb600_a4_jpeg()

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        scale = 1 if peak > 10_000_000 else 1024
        incremental_bytes = max(0, peak - baseline) * scale
        self.assertLessEqual(incremental_bytes, 512 * 1024 * 1024)
        self.assertEqual(result.raster_bytes_received, 105_431_040)
        self.assertTrue(result.acquisition_completed)
        self.assertEqual(transport.events, ["open", "close"])

    def test_rgb600_helper_boundary_consumes_one_exact_private_result(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            state_directory = Path(temporary)

            def run_command(
                command: tuple[str, ...],
            ) -> subprocess.CompletedProcess[bytes]:
                self.assertEqual(command, RGB600_HELPER_COMMAND)
                document = b"bounded-rgb600-jpeg"
                (state_directory / "scan-600.jpg").write_bytes(document)
                report = {
                    "schema": 1,
                    "status": "complete",
                    "document": "scan-600.jpg",
                    "document_bytes": len(document),
                    "raster_bytes_received": 105_431_040,
                    "acquisition_completed": True,
                    "cleanup_succeeded": True,
                    "print_queues_restored": True,
                    "usb_printer_restored": True,
                }
                return subprocess.CompletedProcess(
                    command,
                    0,
                    json.dumps(report).encode("ascii"),
                    b"",
                )

            boundary = Rgb600PrivilegedHelperBoundary(
                state_directory=state_directory,
                probe_identity=lambda: UsbDeviceIdentity(0x0550, 0x00FF),
                run_command=run_command,
            )

            result = boundary.acquire_rgb600_a4_jpeg(cancel_requested=lambda: False)

            self.assertEqual(result.document, b"bounded-rgb600-jpeg")
            self.assertEqual(result.raster_bytes_received, 105_431_040)
            self.assertEqual(list(state_directory.iterdir()), [])

    def test_service_accepts_only_the_bounded_rgb600_document_ceiling(self) -> None:
        config = ServiceConfig(
            display_name="CM205b RGB600 Resource Test",
            listen_host="127.0.0.1",
            listen_port=0,
            max_document_bytes=128 * 1024 * 1024,
        )

        self.assertEqual(config.max_document_bytes, 128 * 1024 * 1024)
        with self.assertRaisesRegex(ValueError, "document byte limit"):
            ServiceConfig(
                display_name="CM205b Excess Resource Test",
                listen_host="127.0.0.1",
                listen_port=0,
                max_document_bytes=128 * 1024 * 1024 + 1,
            )

    def test_rgb600_a4_png_uses_only_the_600_source_and_has_truthful_metadata(
        self,
    ) -> None:
        class Source:
            def __init__(self, document: bytes | None) -> None:
                self.document = document
                self.scan_count = 0

            def scan(self, *, cancel_requested=lambda: False) -> bytes:
                self.scan_count += 1
                if self.document is None:
                    raise AssertionError("RGB300 source handled an RGB600 job")
                return self.document

        rgb300_source = Source(None)
        rgb600_source = Source(synthetic_rgb600_jpeg())
        config = ServiceConfig(
            display_name="CM205b RGB600 Delivery Test",
            listen_host="127.0.0.1",
            listen_port=0,
            max_document_bytes=128 * 1024 * 1024,
        )

        with run_service(
            config=config,
            source=rgb300_source,
            rgb600_source=rgb600_source,
        ) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=rgb600_settings(),
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=5) as response:
                self.assertEqual(response.headers.get_content_type(), "image/png")
                document = response.read()

        with Image.open(io.BytesIO(document)) as decoded:
            decoded.load()
            self.assertEqual(decoded.size, (4960, 7016))
            self.assertEqual(decoded.mode, "RGB")
            self.assertEqual(
                tuple(round(value) for value in decoded.info["dpi"]),
                (600, 600),
            )
        self.assertEqual(rgb600_source.scan_count, 1)
        self.assertEqual(rgb300_source.scan_count, 0)

    def test_exact_rgb600_raster_becomes_a_truthful_bounded_a4_jpeg(self) -> None:
        raster = bytes(RGB600_A4_CONTRACT.expected_raster_bytes)

        document = PillowRgb600A4Encoder().encode_rgb600_a4(raster)

        self.assertLessEqual(len(document), 128 * 1024 * 1024)
        with Image.open(io.BytesIO(document)) as decoded:
            decoded.load()
            self.assertEqual(decoded.size, (4960, 7016))
            self.assertEqual(decoded.mode, "RGB")
            self.assertEqual(
                tuple(round(value) for value in decoded.info["dpi"]),
                (600, 600),
            )

    def test_rgb600_is_advertised_only_when_its_exact_source_is_executable(self) -> None:
        class Source:
            def scan(self, *, cancel_requested=lambda: False) -> bytes:
                raise AssertionError("capability inspection must not acquire")

        config = ServiceConfig(
            display_name="CM205b RGB600 Contract Test",
            listen_host="127.0.0.1",
            listen_port=0,
            max_document_bytes=128 * 1024 * 1024,
        )
        scan = "{http://schemas.hp.com/imaging/escl/2011/05/03}"

        with run_service(
            config=config,
            source=Source(),
            rgb600_source=Source(),
        ) as base_url:
            with urllib.request.urlopen(
                f"{base_url}/eSCL/ScannerCapabilities", timeout=2
            ) as response:
                capabilities = ET.fromstring(response.read())

        rgb600_profiles = []
        for profile in capabilities.findall(f".//{scan}SettingProfile"):
            modes = [element.text for element in profile.findall(f".//{scan}ColorMode")]
            resolutions = [
                element.findtext(f"{scan}XResolution")
                for element in profile.findall(f".//{scan}DiscreteResolution")
            ]
            if "600" in resolutions:
                rgb600_profiles.append((modes, resolutions))

        self.assertEqual(rgb600_profiles, [(["RGB24"], ["300", "600"])])

        with run_service(config=config, source=Source()) as base_url:
            with urllib.request.urlopen(
                f"{base_url}/eSCL/ScannerCapabilities", timeout=2
            ) as response:
                without_rgb600 = response.read()
        self.assertNotIn(b"<scan:XResolution>600</scan:XResolution>", without_rgb600)

    def test_completed_short_rgb600_raster_is_rejected_after_usb_cleanup(self) -> None:
        transport = ScriptedTransport([status(), status(), status(), status()])

        class Encoder:
            def encode_rgb600_a4(self, raster: bytes) -> bytes:
                raise AssertionError("incomplete RGB600 raster reached the encoder")

        acquisition = Rgb600A4Acquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
        )

        with self.assertRaisesRegex(AcquisitionIntegrityError, "byte count"):
            acquisition.acquire_rgb600_a4_jpeg()

        self.assertEqual(transport.events, ["open", "close"])
        self.assertEqual(transport.writes[-1], b"U\0\0\0")


if __name__ == "__main__":
    unittest.main()
