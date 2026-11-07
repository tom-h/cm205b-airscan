import io
import struct
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path

from PIL import Image
from zeroconf import IPVersion, Zeroconf

from cm205b_airscan import (
    DiscoveryConfig,
    RequestMetadata,
    ServiceConfig,
    SyntheticScanSource,
    ZeroconfDiscoveryPublisher,
    run_service,
)

SYNTHETIC_JPEG = (Path(__file__).with_name("fixtures") / "synthetic-a4-300.jpg").read_bytes()

SCAN_SETTINGS = b"""<?xml version="1.0" encoding="UTF-8"?>
<scan:ScanSettings
    xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
    xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
  <pwg:Version>2.0</pwg:Version>
  <pwg:ScanRegions>
    <pwg:ScanRegion>
      <pwg:Height>3508</pwg:Height>
      <pwg:Width>2480</pwg:Width>
      <pwg:XOffset>0</pwg:XOffset>
      <pwg:YOffset>0</pwg:YOffset>
    </pwg:ScanRegion>
  </pwg:ScanRegions>
  <scan:InputSource>Platen</scan:InputSource>
  <scan:ColorMode>RGB24</scan:ColorMode>
  <scan:XResolution>300</scan:XResolution>
  <scan:YResolution>300</scan:YResolution>
  <scan:DocumentFormatExt>image/jpeg</scan:DocumentFormatExt>
</scan:ScanSettings>
"""


def xml_values(document: bytes) -> set[tuple[str, str]]:
    root = ET.fromstring(document)
    return {
        (element.tag.rsplit("}", 1)[-1], (element.text or "").strip()) for element in root.iter()
    }


def jpeg_dimensions(document: bytes) -> tuple[int, int]:
    if not document.startswith(b"\xff\xd8"):
        raise ValueError("not a JPEG")
    position = 2
    start_of_frame = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    while position + 4 <= len(document):
        if document[position] != 0xFF:
            position = document.find(b"\xff", position)
            if position < 0:
                break
        while position < len(document) and document[position] == 0xFF:
            position += 1
        marker = document[position]
        position += 1
        if marker in {0xD8, 0xD9}:
            continue
        length = struct.unpack(">H", document[position : position + 2])[0]
        if marker in start_of_frame:
            height, width = struct.unpack(">HH", document[position + 3 : position + 7])
            return width, height
        position += length
    raise ValueError("JPEG dimensions not found")


class SyntheticEsclServiceTest(unittest.TestCase):
    def test_encoding_limit_aborts_job_without_publishing_partial_output(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
            max_document_bytes=64,
        )
        png_settings = SCAN_SETTINGS.replace(b"image/jpeg", b"image/png")

        with run_service(config=config, source=source) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=png_settings,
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
                job = xml_values(response.read())
            self.assertIn(("JobState", "Aborted"), job)
            self.assertIn(("ImagesCompleted", "0"), job)

            with self.assertRaises(urllib.error.HTTPError) as second_attempt:
                urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2)
            try:
                self.assertEqual(second_attempt.exception.code, 404)
                self.assertEqual(second_attempt.exception.read(), b"")
            finally:
                second_attempt.exception.close()

        self.assertEqual(source.scan_count, 1)

    def test_client_receives_single_page_rgb300_a4_pdf(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        pdf_settings = SCAN_SETTINGS.replace(b"image/jpeg", b"application/pdf")

        with run_service(config=config, source=source) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=pdf_settings,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(request, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                self.assertEqual(response.headers.get_content_type(), "application/pdf")
                document = response.read()

        self.assertTrue(document.startswith(b"%PDF-1.4\n"))
        self.assertTrue(document.endswith(b"%%EOF\n"))
        self.assertEqual(document.count(b"/Type /Page "), 1)
        self.assertIn(b"/MediaBox [0 0 595.2 841.92]", document)
        self.assertIn(b"/Width 2480 /Height 3508", document)
        self.assertIn(b"/ColorSpace /DeviceRGB /BitsPerComponent 8", document)
        self.assertIn(b"/Filter /DCTDecode", document)
        image_start = document.index(b"stream\n", document.index(b"/DCTDecode")) + 7
        image_end = document.index(b"\nendstream", image_start)
        embedded_jpeg = document[image_start:image_end]
        with Image.open(io.BytesIO(embedded_jpeg)) as decoded:
            decoded.load()
            self.assertEqual(decoded.size, (2480, 3508))
            self.assertEqual(decoded.mode, "RGB")
        startxref = int(document.rsplit(b"startxref\n", 1)[1].splitlines()[0])
        self.assertEqual(document[startxref : startxref + 4], b"xref")
        self.assertEqual(source.scan_count, 1)

    def test_client_receives_lossless_rgb300_a4_png(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        png_settings = SCAN_SETTINGS.replace(b"image/jpeg", b"image/png")

        with Image.open(io.BytesIO(SYNTHETIC_JPEG)) as expected_image:
            expected_image.load()
            expected_pixels = expected_image.tobytes()

        with run_service(config=config, source=source) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=png_settings,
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
            self.assertEqual(decoded.size, (2480, 3508))
            self.assertEqual(decoded.mode, "RGB")
            self.assertEqual(tuple(round(value) for value in decoded.info["dpi"]), (300, 300))
            self.assertEqual(decoded.tobytes(), expected_pixels)
        self.assertEqual(source.scan_count, 1)

    def test_synthetic_document_pixels_match_advertised_a4_geometry(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=SCAN_SETTINGS,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(request, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                document = response.read()

        self.assertEqual(jpeg_dimensions(document), (2480, 3508))
        self.assertEqual(source.scan_count, 1)

    def test_reference_client_namespace_variant_is_accepted(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        reference_client_settings = SCAN_SETTINGS.replace(
            b"<scan:InputSource>Platen</scan:InputSource>",
            b"<pwg:InputSource>Platen</pwg:InputSource>",
        ).replace(
            b"<scan:DocumentFormatExt>image/jpeg</scan:DocumentFormatExt>",
            b"<pwg:DocumentFormat>image/jpeg</pwg:DocumentFormat>",
        )

        with run_service(config=config, source=source) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=reference_client_settings,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(request, timeout=2) as response:
                self.assertEqual(response.status, 201)
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                self.assertEqual(jpeg_dimensions(response.read()), (2480, 3508))

        self.assertEqual(source.scan_count, 1)

    def test_request_observer_receives_only_safe_metadata(self) -> None:
        events = []
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
            request_observer=events.append,
        )

        with run_service(config=config, source=source) as base_url:
            with urllib.request.urlopen(f"{base_url}/eSCL/ScannerStatus", timeout=2) as response:
                response.read()

        self.assertEqual(
            events,
            [RequestMetadata("GET", "/eSCL/ScannerStatus", 200)],
        )
        self.assertEqual(set(RequestMetadata.__dataclass_fields__), {"method", "path", "status"})
        self.assertEqual(source.scan_count, 0)

    def test_job_transitions_from_processing_to_completed_then_is_cleaned_up(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=SCAN_SETTINGS,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(request, timeout=2) as response:
                job_path = response.headers["Location"]
            job_url = urllib.request.urljoin(base_url, job_path)

            with urllib.request.urlopen(f"{base_url}/eSCL/ScannerStatus", timeout=2) as response:
                status = xml_values(response.read())
            self.assertIn(("JobUri", job_path), status)
            self.assertIn(("ImagesCompleted", "0"), status)
            self.assertIn(("ImagesToTransfer", "0"), status)
            self.assertIn(("JobState", "Processing"), status)
            self.assertIn(("JobStateReason", "JobScanning"), status)
            self.assertEqual(source.scan_count, 0)

            with urllib.request.urlopen(job_url, timeout=2) as response:
                job = xml_values(response.read())
            self.assertIn(("JobUri", job_path), job)
            self.assertIn(("JobState", "Processing"), job)

            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                self.assertEqual(jpeg_dimensions(response.read()), (2480, 3508))

            with urllib.request.urlopen(f"{base_url}/eSCL/ScannerStatus", timeout=2) as response:
                completed = xml_values(response.read())
            self.assertIn(("ImagesCompleted", "1"), completed)
            self.assertIn(("ImagesToTransfer", "0"), completed)
            self.assertIn(("JobState", "Completed"), completed)
            self.assertIn(("JobStateReason", "JobCompletedSuccessfully"), completed)

            delete = urllib.request.Request(job_url, method="DELETE")
            with urllib.request.urlopen(delete, timeout=2) as response:
                self.assertEqual(response.status, 200)

            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(job_url, timeout=2)
            try:
                self.assertEqual(raised.exception.code, 404)
            finally:
                raised.exception.close()

        self.assertEqual(source.scan_count, 1)

    def test_published_service_resolves_over_ipv4_mdns(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        discovery = DiscoveryConfig(uuid="urn:uuid:205b0001-0000-4000-8000-000000000001")

        observer = Zeroconf(interfaces=["127.0.0.1"], ip_version=IPVersion.V4Only)
        try:
            with run_service(
                config=config,
                source=source,
                discovery=discovery,
                publisher=ZeroconfDiscoveryPublisher(),
            ) as base_url:
                service_type = "_uscan._tcp.local."
                service_name = f"{config.display_name}.{service_type}"
                resolved = observer.get_service_info(service_type, service_name, timeout=3000)
                self.assertIsNotNone(resolved)
                assert resolved is not None
                self.assertEqual(resolved.parsed_addresses(), ["127.0.0.1"])
                self.assertEqual(resolved.port, int(base_url.rsplit(":", 1)[1]))
                self.assertEqual(
                    resolved.decoded_properties,
                    {
                        "txtvers": "1",
                        "ty": config.display_name,
                        "pdl": "image/jpeg,image/png,application/pdf",
                        "rs": "eSCL",
                        "cs": "color,grayscale",
                        "is": "platen",
                        "duplex": "F",
                        "vers": "2.0",
                        "UUID": discovery.uuid,
                    },
                )
        finally:
            observer.close()

        self.assertEqual(source.scan_count, 0)

    def test_discovery_exactly_matches_the_active_ipv4_escl_service(self) -> None:
        class RecordingPublisher:
            def __init__(self) -> None:
                self.active = None
                self.withdrawn = False

            @contextmanager
            def publish(self, record):
                self.active = record
                try:
                    yield
                finally:
                    self.active = None
                    self.withdrawn = True

        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        discovery = DiscoveryConfig(uuid="urn:uuid:205b0001-0000-4000-8000-000000000001")
        publisher = RecordingPublisher()

        with run_service(
            config=config,
            source=source,
            discovery=discovery,
            publisher=publisher,
        ) as base_url:
            self.assertIsNotNone(publisher.active)
            record = publisher.active
            self.assertEqual(record.service_type, "_uscan._tcp.local.")
            self.assertEqual(record.instance_name, config.display_name)
            self.assertEqual(record.ipv4_address, "127.0.0.1")
            self.assertEqual(record.port, int(base_url.rsplit(":", 1)[1]))
            self.assertEqual(
                record.properties,
                {
                    "txtvers": "1",
                    "ty": config.display_name,
                    "pdl": "image/jpeg,image/png,application/pdf",
                    "rs": "eSCL",
                    "cs": "color,grayscale",
                    "is": "platen",
                    "duplex": "F",
                    "vers": "2.0",
                    "UUID": discovery.uuid,
                },
            )
            with urllib.request.urlopen(
                f"{base_url}/eSCL/ScannerCapabilities", timeout=2
            ) as response:
                capabilities = ET.fromstring(response.read())
            self.assertEqual(
                capabilities.findtext("{http://schemas.hp.com/imaging/escl/2011/05/03}UUID"),
                discovery.uuid,
            )

        self.assertTrue(publisher.withdrawn)
        self.assertIsNone(publisher.active)
        self.assertEqual(source.scan_count, 0)

    def test_capabilities_use_the_reference_client_escl_hierarchy(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            with urllib.request.urlopen(
                f"{base_url}/eSCL/ScannerCapabilities", timeout=2
            ) as response:
                capabilities = ET.fromstring(response.read())

        scan = "{http://schemas.hp.com/imaging/escl/2011/05/03}"
        pwg = "{http://www.pwg.org/schemas/2010/12/sm}"
        platen_caps = capabilities.find(f"{scan}Platen/{scan}PlatenInputCaps")
        self.assertIsNotNone(platen_caps)
        assert platen_caps is not None
        self.assertEqual(platen_caps.findtext(f"{scan}MinWidth"), "1")
        self.assertEqual(platen_caps.findtext(f"{scan}MaxWidth"), "2480")
        self.assertEqual(platen_caps.findtext(f"{scan}MinHeight"), "1")
        self.assertEqual(platen_caps.findtext(f"{scan}MaxHeight"), "3508")
        profile = platen_caps.find(f"{scan}SettingProfiles/{scan}SettingProfile")
        self.assertIsNotNone(profile)
        assert profile is not None
        self.assertEqual(
            [node.text for node in profile.findall(f"{scan}ColorModes/{scan}ColorMode")],
            ["RGB24", "Grayscale8"],
        )
        self.assertEqual(
            [node.text for node in profile.findall(f"{scan}DocumentFormats/{pwg}DocumentFormat")],
            ["image/jpeg", "image/png", "application/pdf"],
        )
        resolution = profile.find(
            f"{scan}SupportedResolutions/{scan}DiscreteResolutions/{scan}DiscreteResolution"
        )
        self.assertIsNotNone(resolution)
        assert resolution is not None
        self.assertEqual(resolution.findtext(f"{scan}XResolution"), "300")
        self.assertEqual(resolution.findtext(f"{scan}YResolution"), "300")
        self.assertEqual(source.scan_count, 0)

    def test_unsupported_request_media_type_is_rejected_before_scanning(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=SCAN_SETTINGS,
                method="POST",
                headers={"Content-Type": "text/plain"},
            )
            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(request, timeout=2)
            try:
                self.assertEqual(raised.exception.code, 415)
            finally:
                raised.exception.close()

        self.assertEqual(source.scan_count, 0)

    def test_unsupported_document_format_is_rejected_before_scanning(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        unsupported_settings = SCAN_SETTINGS.replace(b"image/jpeg", b"image/tiff")

        with run_service(config=config, source=source) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=unsupported_settings,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(request, timeout=2)
            try:
                self.assertEqual(raised.exception.code, 400)
                self.assertEqual(raised.exception.read(), b"")
            finally:
                raised.exception.close()

        self.assertEqual(source.scan_count, 0)

    def test_synthetic_service_refuses_a_non_loopback_listener(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="192.0.2.1",
            listen_port=0,
        )

        with self.assertRaisesRegex(ValueError, "loopback"):
            with run_service(config=config, source=source):
                self.fail("unsafe synthetic listener started")

        self.assertEqual(source.scan_count, 0)

    def test_non_escl_settings_are_rejected_before_scanning(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        invalid_settings = SCAN_SETTINGS.replace(
            b'xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"',
            b'xmlns:scan="urn:not-escl"',
        )

        with run_service(config=config, source=source) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=invalid_settings,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(request, timeout=2)
            try:
                self.assertEqual(raised.exception.code, 400)
            finally:
                raised.exception.close()

        self.assertEqual(source.scan_count, 0)

    def test_malformed_settings_are_rejected_before_scanning(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=b"<not-closed>",
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(request, timeout=2)
            try:
                self.assertEqual(raised.exception.code, 400)
                self.assertEqual(raised.exception.read(), b"")
            finally:
                raised.exception.close()

        self.assertEqual(source.scan_count, 0)

    def test_status_reports_idle_before_any_scan(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            with urllib.request.urlopen(f"{base_url}/eSCL/ScannerStatus", timeout=2) as response:
                self.assertEqual(response.status, 200)
                status = xml_values(response.read())

        self.assertIn(("State", "Idle"), status)
        self.assertEqual(source.scan_count, 0)

    def test_client_retrieves_rgb300_a4_jpeg_once(self) -> None:
        source = SyntheticScanSource(jpeg=SYNTHETIC_JPEG)
        config = ServiceConfig(
            display_name="CM205b Synthetic Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            with urllib.request.urlopen(
                f"{base_url}/eSCL/ScannerCapabilities", timeout=2
            ) as response:
                self.assertEqual(response.status, 200)
                advertised = xml_values(response.read())

            self.assertIn(("ColorMode", "RGB24"), advertised)
            self.assertIn(("XResolution", "300"), advertised)
            self.assertIn(("YResolution", "300"), advertised)
            self.assertIn(("DocumentFormat", "image/jpeg"), advertised)
            self.assertEqual(
                {value for name, value in advertised if name == "ColorMode"},
                {"RGB24", "Grayscale8"},
            )
            self.assertEqual(
                {value for name, value in advertised if name == "XResolution"},
                {"300"},
            )
            self.assertEqual(
                {value for name, value in advertised if name == "YResolution"},
                {"300"},
            )
            self.assertEqual(
                {
                    value
                    for name, value in advertised
                    if name in {"DocumentFormat", "DocumentFormatExt"}
                },
                {"image/jpeg", "image/png", "application/pdf"},
            )

            request = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=SCAN_SETTINGS,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(request, timeout=2) as response:
                self.assertEqual(response.status, 201)
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])

            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers.get_content_type(), "image/jpeg")
                document = response.read()

            self.assertTrue(document.startswith(b"\xff\xd8"))
            self.assertTrue(document.endswith(b"\xff\xd9"))
            with Image.open(io.BytesIO(SYNTHETIC_JPEG)) as source_image:
                source_image.load()
                source_pixels = source_image.tobytes()
            with Image.open(io.BytesIO(document)) as decoded:
                decoded.load()
                self.assertEqual(decoded.format, "JPEG")
                self.assertEqual(decoded.size, (2480, 3508))
                self.assertEqual(decoded.mode, "RGB")
                self.assertEqual(
                    tuple(round(value) for value in decoded.info["dpi"]),
                    (300, 300),
                )
                self.assertEqual(decoded.tobytes(), source_pixels)

            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2)
            try:
                self.assertEqual(raised.exception.code, 404)
            finally:
                raised.exception.close()

        self.assertEqual(source.scan_count, 1)


if __name__ == "__main__":
    unittest.main()
