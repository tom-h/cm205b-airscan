import collections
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

from PIL import Image, ImageDraw

from cm205b_airscan import ServiceConfig, SyntheticScanSource, run_service
from cm205b_airscan.acquisition import Greyscale300A4Acquisition
from cm205b_airscan.contract import GREYSCALE300_A4_CONTRACT
from cm205b_airscan.greyscale_helper import GREYSCALE_HELPER_COMMAND
from cm205b_airscan.helper_client import PrivilegedHelperBoundary
from cm205b_airscan.physical import (
    PhysicalGreyscale300A4Source,
    UsbDeviceIdentity,
)
from cm205b_airscan.raster import PillowGreyscale300A4Encoder


def synthetic_rgb_jpeg() -> bytes:
    with Image.new("RGB", (2480, 3508), (240, 240, 240)) as image:
        draw = ImageDraw.Draw(image)
        draw.rectangle((137, 211, 456, 450), fill=(220, 40, 10))
        encoded = io.BytesIO()
        image.save(
            encoded,
            format="JPEG",
            quality=100,
            subsampling=0,
            dpi=(300, 300),
        )
        return encoded.getvalue()


def synthetic_greyscale_jpeg() -> bytes:
    with Image.new("L", (2480, 3508), 180) as image:
        draw = ImageDraw.Draw(image)
        draw.rectangle((137, 211, 456, 450), fill=55)
        encoded = io.BytesIO()
        image.save(encoded, format="JPEG", quality=100, dpi=(300, 300))
        return encoded.getvalue()


def synthetic_preview_jpeg() -> bytes:
    with Image.new("RGB", (620, 877), (240, 240, 240)) as image:
        draw = ImageDraw.Draw(image)
        draw.rectangle((34, 53, 114, 113), fill=(220, 40, 10))
        encoded = io.BytesIO()
        image.save(encoded, format="JPEG", quality=100, dpi=(75, 75))
        return encoded.getvalue()


def greyscale_settings(
    *,
    x: int = 0,
    y: int = 0,
    width: int = 2480,
    height: int = 3508,
    document_format: str = "image/png",
) -> bytes:
    return f"""<scan:ScanSettings
        xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
        xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
      <pwg:ScanRegions><pwg:ScanRegion>
        <pwg:ContentRegionUnits>scan:ThreeHundredthsOfInches</pwg:ContentRegionUnits>
        <pwg:XOffset>{x}</pwg:XOffset><pwg:YOffset>{y}</pwg:YOffset>
        <pwg:Width>{width}</pwg:Width><pwg:Height>{height}</pwg:Height>
      </pwg:ScanRegion></pwg:ScanRegions>
      <pwg:InputSource>Platen</pwg:InputSource>
      <scan:ColorMode>Grayscale8</scan:ColorMode>
      <scan:XResolution>300</scan:XResolution>
      <scan:YResolution>300</scan:YResolution>
      <pwg:DocumentFormat>{document_format}</pwg:DocumentFormat>
    </scan:ScanSettings>""".encode("ascii")


def status(code: int = 0) -> bytes:
    return bytes((ord("S"), code, 0, 0, 0, 0, 0, 0))


def data_header(length: int) -> bytes:
    return bytes((ord("D"),)) + length.to_bytes(4, "little") + b"\0\0\0"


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


class GreyscaleTest(unittest.TestCase):
    def test_native_greyscale_candidate_is_the_exact_recorded_contract(self) -> None:
        packet = GREYSCALE300_A4_CONTRACT.settings_packet(now=datetime.datetime(2026, 9, 7, 22, 2))

        self.assertEqual(len(packet), 164)
        self.assertEqual(
            hashlib.sha256(packet).hexdigest(),
            "7a27c9e5c3545dfe7582b2fad88fa3c13bbc3ca705debdd72753df3ee16688a4",
        )
        self.assertEqual(int.from_bytes(packet[76:80], "little"), 2)
        self.assertEqual(int.from_bytes(packet[80:84], "little"), 8)
        self.assertEqual(GREYSCALE300_A4_CONTRACT.expected_raster_bytes, 8_785_920)

    def test_native_candidate_acquires_exact_8_bit_raster_before_encoding(
        self,
    ) -> None:
        raster = bytes(
            index % 251 for index in range(GREYSCALE300_A4_CONTRACT.expected_raster_bytes)
        )
        responses = [status(), status()]
        position = 0
        while position < len(raster):
            band = raster[position : position + 1024 * 1024]
            responses.extend((data_header(len(band)), band))
            position += len(band)
        responses.extend((status(), status()))
        transport = ScriptedTransport(responses)

        result = Greyscale300A4Acquisition(
            transport_factory=lambda: transport,
            encoder=PillowGreyscale300A4Encoder(),
        ).acquire_greyscale300_a4_jpeg()

        self.assertEqual(result.raster_bytes_received, 8_785_920)
        self.assertTrue(result.acquisition_completed)
        self.assertEqual(transport.events, ["open", "close"])
        self.assertEqual(transport.writes[0], b"L\0\0\0")
        self.assertEqual(transport.writes[1][76:84], b"\x02\0\0\0\x08\0\0\0")
        self.assertEqual(transport.writes[-1], b"U\0\0\0")
        with Image.open(io.BytesIO(result.document)) as image:
            image.load()
            self.assertEqual(image.size, (2480, 3508))
            self.assertEqual(image.mode, "L")
            self.assertEqual(tuple(round(value) for value in image.info["dpi"]), (300, 300))

    def test_selected_native_source_is_used_only_for_greyscale_jobs(self) -> None:
        class CountingSource:
            def __init__(self, document: bytes) -> None:
                self.document = document
                self.scan_count = 0

            def scan(self, *, cancel_requested=lambda: False) -> bytes:
                self.scan_count += 1
                return self.document

        rgb_source = CountingSource(synthetic_rgb_jpeg())
        native_greyscale_source = CountingSource(synthetic_greyscale_jpeg())
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(
            config=config,
            source=rgb_source,
            greyscale_source=native_greyscale_source,
        ) as base_url:
            for color_mode, expected_mode in (
                ("Grayscale8", "L"),
                ("RGB24", "RGB"),
            ):
                settings = greyscale_settings(x=137, y=211, width=320, height=240).replace(
                    b"Grayscale8", color_mode.encode("ascii")
                )
                create = urllib.request.Request(
                    f"{base_url}/eSCL/ScanJobs",
                    data=settings,
                    method="POST",
                    headers={"Content-Type": "text/xml"},
                )
                with urllib.request.urlopen(create, timeout=2) as response:
                    job_url = urllib.request.urljoin(base_url, response.headers["Location"])
                with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                    document = response.read()
                with Image.open(io.BytesIO(document)) as image:
                    image.load()
                    self.assertEqual(image.mode, expected_mode)

        self.assertEqual(native_greyscale_source.scan_count, 1)
        self.assertEqual(rgb_source.scan_count, 1)

    def test_native_helper_result_is_private_bounded_and_consumed_once(self) -> None:
        document = b"\xff\xd8private-greyscale-jpeg\xff\xd9"
        calls: list[tuple[str, ...]] = []

        with tempfile.TemporaryDirectory() as temporary:
            state_directory = Path(temporary)

            def run(command: tuple[str, ...]):
                calls.append(command)
                (state_directory / "scan-gray.jpg").write_bytes(document)
                report = {
                    "schema": 1,
                    "status": "complete",
                    "document": "scan-gray.jpg",
                    "document_bytes": len(document),
                    "raster_bytes_received": 8_785_920,
                    "acquisition_completed": True,
                    "cleanup_succeeded": True,
                    "print_queues_restored": True,
                    "usb_printer_restored": True,
                }
                return subprocess.CompletedProcess(
                    command, 0, json.dumps(report).encode("ascii") + b"\n", b""
                )

            boundary = PrivilegedHelperBoundary(
                state_directory=state_directory,
                probe_identity=lambda: UsbDeviceIdentity(0x0550, 0x00FF),
                run_command=run,
                helper_command=GREYSCALE_HELPER_COMMAND,
                artifact_name="scan-gray.jpg",
                expected_raster_bytes=8_785_920,
            )

            result = PhysicalGreyscale300A4Source(boundary=boundary).scan()

            self.assertEqual(result, document)
            self.assertEqual(list(state_directory.iterdir()), [])
        self.assertEqual(calls, [GREYSCALE_HELPER_COMMAND])

    def test_advertised_greyscale_a4_png_is_truthful_8_bit_output(self) -> None:
        source_jpeg = synthetic_rgb_jpeg()
        source = SyntheticScanSource(jpeg=source_jpeg)
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            with urllib.request.urlopen(
                f"{base_url}/eSCL/ScannerCapabilities", timeout=2
            ) as response:
                capabilities = ET.fromstring(response.read())
            modes = {
                (element.text or "").strip()
                for element in capabilities.iter()
                if element.tag.rsplit("}", 1)[-1] == "ColorMode"
            }
            self.assertIn("Grayscale8", modes)

            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=greyscale_settings(),
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                self.assertEqual(response.headers.get_content_type(), "image/png")
                document = response.read()

        with Image.open(io.BytesIO(source_jpeg)) as rgb:
            rgb.load()
            expected = rgb.convert("L").tobytes()
        with Image.open(io.BytesIO(document)) as greyscale:
            greyscale.load()
            self.assertEqual(greyscale.size, (2480, 3508))
            self.assertEqual(greyscale.mode, "L")
            self.assertEqual(
                tuple(round(value) for value in greyscale.info["dpi"]),
                (300, 300),
            )
            self.assertEqual(greyscale.tobytes(), expected)
        self.assertEqual(source.scan_count, 1)

    def test_single_reference_client_profile_fulfils_greyscale_preview(self) -> None:
        final_source = SyntheticScanSource(jpeg=synthetic_rgb_jpeg())

        class PreviewSource:
            def __init__(self) -> None:
                self.scan_count = 0

            def scan(self, *, cancel_requested=lambda: False) -> bytes:
                self.scan_count += 1
                return synthetic_preview_jpeg()

        preview_source = PreviewSource()
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        settings = (
            greyscale_settings(document_format="image/png")
            .replace(
                b"<scan:XResolution>300</scan:XResolution>",
                b"<scan:XResolution>75</scan:XResolution>",
            )
            .replace(
                b"<scan:YResolution>300</scan:YResolution>",
                b"<scan:YResolution>75</scan:YResolution>",
            )
        )

        with run_service(
            config=config,
            source=final_source,
            preview_source=preview_source,
        ) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=settings,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                document = response.read()

        with Image.open(io.BytesIO(document)) as image:
            image.load()
            self.assertEqual(image.size, (620, 877))
            self.assertEqual(image.mode, "L")
            self.assertEqual(tuple(round(value) for value in image.info["dpi"]), (75, 75))
        self.assertEqual(preview_source.scan_count, 1)
        self.assertEqual(final_source.scan_count, 0)

    def test_required_formats_preserve_greyscale_region_geometry_and_density(
        self,
    ) -> None:
        source = SyntheticScanSource(jpeg=synthetic_rgb_jpeg())
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            documents: dict[str, bytes] = {}
            for document_format in ("image/jpeg", "image/png", "application/pdf"):
                create = urllib.request.Request(
                    f"{base_url}/eSCL/ScanJobs",
                    data=greyscale_settings(
                        x=137,
                        y=211,
                        width=320,
                        height=240,
                        document_format=document_format,
                    ),
                    method="POST",
                    headers={"Content-Type": "text/xml"},
                )
                with urllib.request.urlopen(create, timeout=2) as response:
                    job_url = urllib.request.urljoin(base_url, response.headers["Location"])
                with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                    self.assertEqual(response.headers.get_content_type(), document_format)
                    documents[document_format] = response.read()

        for document_format in ("image/jpeg", "image/png"):
            with self.subTest(document_format=document_format):
                with Image.open(io.BytesIO(documents[document_format])) as image:
                    image.load()
                    self.assertEqual(image.size, (320, 240))
                    self.assertEqual(image.mode, "L")
                    self.assertEqual(
                        tuple(round(value) for value in image.info["dpi"]),
                        (300, 300),
                    )

        pdf = documents["application/pdf"]
        self.assertTrue(pdf.startswith(b"%PDF-1.4\n"))
        self.assertEqual(pdf.count(b"/Type /Page "), 1)
        self.assertIn(b"/MediaBox [0 0 76.8 57.6]", pdf)
        self.assertIn(b"/Width 320 /Height 240", pdf)
        self.assertIn(b"/ColorSpace /DeviceGray /BitsPerComponent 8", pdf)
        image_start = pdf.index(b"stream\n", pdf.index(b"/DCTDecode")) + 7
        image_end = pdf.index(b"\nendstream", image_start)
        with Image.open(io.BytesIO(pdf[image_start:image_end])) as image:
            image.load()
            self.assertEqual(image.size, (320, 240))
            self.assertEqual(image.mode, "L")
        self.assertEqual(source.scan_count, 3)


if __name__ == "__main__":
    unittest.main()
