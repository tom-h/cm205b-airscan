import http.client
import io
import unittest
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from contextlib import contextmanager

from PIL import Image, ImageDraw

from cm205b_airscan import (
    DiscoveryConfig,
    ServiceConfig,
    SyntheticScanSource,
    run_service,
)


def synthetic_rgb_jpeg() -> bytes:
    with Image.new("RGB", (2480, 3508), "white") as image:
        encoded = io.BytesIO()
        image.save(encoded, format="JPEG", quality=100, subsampling=0, dpi=(300, 300))
        return encoded.getvalue()


def synthetic_greyscale_jpeg() -> bytes:
    with Image.new("L", (2480, 3508), 255) as image:
        draw = ImageDraw.Draw(image)
        for x, value in enumerate((0, 126, 127, 128, 129, 255)):
            draw.rectangle((x * 16, 0, x * 16 + 15, 15), fill=value)
        encoded = io.BytesIO()
        image.save(encoded, format="JPEG", quality=100, dpi=(300, 300))
        return encoded.getvalue()


def text_settings(*, threshold: int | None, document_format: str = "image/png") -> bytes:
    threshold_xml = "" if threshold is None else f"<scan:Threshold>{threshold}</scan:Threshold>"
    return f"""<scan:ScanSettings
        xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
        xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
      <pwg:ScanRegions><pwg:ScanRegion>
        <pwg:ContentRegionUnits>scan:ThreeHundredthsOfInches</pwg:ContentRegionUnits>
        <pwg:XOffset>0</pwg:XOffset><pwg:YOffset>0</pwg:YOffset>
        <pwg:Width>96</pwg:Width><pwg:Height>16</pwg:Height>
      </pwg:ScanRegion></pwg:ScanRegions>
      <pwg:InputSource>Platen</pwg:InputSource>
      <scan:ColorMode>BlackAndWhite1</scan:ColorMode>
      <scan:XResolution>300</scan:XResolution>
      <scan:YResolution>300</scan:YResolution>
      <scan:BinaryRendering>Threshold</scan:BinaryRendering>
      {threshold_xml}
      <pwg:DocumentFormat>{document_format}</pwg:DocumentFormat>
    </scan:ScanSettings>""".encode("ascii")


class CountingSource:
    def __init__(self, document: bytes) -> None:
        self.document = document
        self.scan_count = 0

    def scan(self, *, cancel_requested=lambda: False) -> bytes:
        self.scan_count += 1
        return self.document


class TextTest(unittest.TestCase):
    def test_text_refuses_an_rgb_document_from_the_greyscale_boundary(self) -> None:
        greyscale_source = CountingSource(synthetic_rgb_jpeg())
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(
            config=config,
            source=SyntheticScanSource(jpeg=synthetic_rgb_jpeg()),
            greyscale_source=greyscale_source,
        ) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=text_settings(threshold=127),
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            host, port = base_url.removeprefix("http://").split(":")
            connection = http.client.HTTPConnection(host, int(port), timeout=3)
            try:
                connection.request("GET", f"{job_url.removeprefix(base_url)}/NextDocument")
                response = connection.getresponse()
                document = response.read()
                self.assertEqual(response.status, 503)
                self.assertEqual(document, b"")
            finally:
                connection.close()

        self.assertEqual(greyscale_source.scan_count, 1)

    def test_text_is_not_advertised_or_accepted_without_greyscale_acquisition(
        self,
    ) -> None:
        rgb_source = SyntheticScanSource(jpeg=synthetic_rgb_jpeg())
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=rgb_source) as base_url:
            with urllib.request.urlopen(
                f"{base_url}/eSCL/ScannerCapabilities", timeout=2
            ) as response:
                capabilities = response.read()
            self.assertNotIn(b"BlackAndWhite1", capabilities)
            host, port = base_url.removeprefix("http://").split(":")
            connection = http.client.HTTPConnection(host, int(port), timeout=3)
            try:
                connection.request(
                    "POST",
                    "/eSCL/ScanJobs",
                    body=text_settings(threshold=127),
                    headers={"Content-Type": "text/xml"},
                )
                response = connection.getresponse()
                response.read()
                self.assertEqual(response.status, 400)
            finally:
                connection.close()

        self.assertEqual(rgb_source.scan_count, 0)

    def test_discovery_marks_the_executable_text_mode_as_binary(self) -> None:
        class RecordingPublisher:
            def __init__(self) -> None:
                self.record = None

            @contextmanager
            def publish(self, record):
                self.record = record
                yield

        publisher = RecordingPublisher()
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(
            config=config,
            source=SyntheticScanSource(jpeg=synthetic_rgb_jpeg()),
            greyscale_source=CountingSource(synthetic_greyscale_jpeg()),
            discovery=DiscoveryConfig(uuid="urn:uuid:205b0009-0000-4000-8000-000000000009"),
            publisher=publisher,
        ):
            assert publisher.record is not None
            self.assertEqual(publisher.record.properties["cs"], "color,grayscale,binary")

    def test_minimum_default_and_maximum_thresholds_use_inclusive_boundaries(
        self,
    ) -> None:
        greyscale_jpeg = synthetic_greyscale_jpeg()
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        expected_pixels = {
            0: [0, 255, 255, 255, 255, 255],
            127: [0, 0, 0, 255, 255, 255],
            255: [0, 0, 0, 0, 0, 0],
        }

        with run_service(
            config=config,
            source=SyntheticScanSource(jpeg=synthetic_rgb_jpeg()),
            greyscale_source=CountingSource(greyscale_jpeg),
        ) as base_url:
            for threshold, expected in expected_pixels.items():
                create = urllib.request.Request(
                    f"{base_url}/eSCL/ScanJobs",
                    data=text_settings(threshold=threshold),
                    method="POST",
                    headers={"Content-Type": "text/xml"},
                )
                with urllib.request.urlopen(create, timeout=2) as response:
                    job_url = urllib.request.urljoin(base_url, response.headers["Location"])
                with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                    document = response.read()
                with Image.open(io.BytesIO(document)) as text:
                    text.load()
                    self.assertEqual(
                        [text.getpixel((x, 8)) for x in (8, 24, 40, 56, 72, 88)],
                        expected,
                        threshold,
                    )

    def test_unsupported_text_settings_are_rejected_before_acquisition(self) -> None:
        greyscale_source = CountingSource(synthetic_greyscale_jpeg())
        preview_source = CountingSource(synthetic_rgb_jpeg())
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        settings = text_settings(threshold=127)
        full_bed_75_dpi = (
            settings.replace(b">96<", b">2480<")
            .replace(b">16<", b">3508<")
            .replace(b">300<", b">75<")
        )
        invalid_settings = (
            settings.replace(b">127<", b">-1<"),
            settings.replace(b">127<", b">256<"),
            settings.replace(b"image/png", b"image/jpeg"),
            settings.replace(b">300<", b">75<"),
            full_bed_75_dpi,
            settings.replace(b">300<", b">600<"),
            settings.replace(b">Threshold<", b">Halftone<"),
            settings.replace(b"BlackAndWhite1", b"Grayscale8"),
            settings.replace(
                b"<scan:Threshold>127</scan:Threshold>",
                b"<scan:Threshold>127</scan:Threshold><scan:Threshold>128</scan:Threshold>",
            ),
        )

        with run_service(
            config=config,
            source=SyntheticScanSource(jpeg=synthetic_rgb_jpeg()),
            preview_source=preview_source,
            greyscale_source=greyscale_source,
        ) as base_url:
            host, port = base_url.removeprefix("http://").split(":")
            connection = http.client.HTTPConnection(host, int(port), timeout=3)
            try:
                for request_body in invalid_settings:
                    connection.request(
                        "POST",
                        "/eSCL/ScanJobs",
                        body=request_body,
                        headers={"Content-Type": "text/xml"},
                    )
                    response = connection.getresponse()
                    response.read()
                    self.assertEqual(response.status, 400)
            finally:
                connection.close()

        self.assertEqual(greyscale_source.scan_count, 0)
        self.assertEqual(preview_source.scan_count, 0)

    def test_every_advertised_threshold_value_is_accepted_before_acquisition(
        self,
    ) -> None:
        greyscale_source = CountingSource(synthetic_greyscale_jpeg())
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(
            config=config,
            source=SyntheticScanSource(jpeg=synthetic_rgb_jpeg()),
            greyscale_source=greyscale_source,
        ) as base_url:
            host, port = base_url.removeprefix("http://").split(":")
            connection = http.client.HTTPConnection(host, int(port), timeout=3)
            try:
                for threshold in range(256):
                    settings = text_settings(threshold=threshold)
                    connection.request(
                        "POST",
                        "/eSCL/ScanJobs",
                        body=settings,
                        headers={"Content-Type": "text/xml"},
                    )
                    response = connection.getresponse()
                    response.read()
                    self.assertEqual(response.status, 201, threshold)
                    location = response.getheader("Location")
                    assert location is not None
                    connection.request("DELETE", location)
                    deleted = connection.getresponse()
                    deleted.read()
                    self.assertEqual(deleted.status, 200, threshold)
            finally:
                connection.close()

        self.assertEqual(greyscale_source.scan_count, 0)

    def test_capabilities_separate_text_combinations_and_publish_threshold_range(
        self,
    ) -> None:
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(
            config=config,
            source=SyntheticScanSource(jpeg=synthetic_rgb_jpeg()),
            preview_source=CountingSource(synthetic_rgb_jpeg()),
            greyscale_source=CountingSource(synthetic_greyscale_jpeg()),
        ) as base_url:
            with urllib.request.urlopen(
                f"{base_url}/eSCL/ScannerCapabilities", timeout=2
            ) as response:
                capabilities = ET.fromstring(response.read())

        scan = "{http://schemas.hp.com/imaging/escl/2011/05/03}"
        pwg = "{http://www.pwg.org/schemas/2010/12/sm}"
        profiles = capabilities.findall(f".//{scan}SettingProfile")
        self.assertEqual(len(profiles), 2)
        text_profile = profiles[0]
        self.assertEqual(
            [element.text for element in text_profile.findall(f"{scan}ColorModes/{scan}ColorMode")],
            ["RGB24", "Grayscale8", "BlackAndWhite1"],
        )
        self.assertEqual(
            [
                element.text
                for element in text_profile.findall(f"{scan}DocumentFormats/{pwg}DocumentFormat")
            ],
            ["image/png", "application/pdf"],
        )
        self.assertEqual(
            [
                element.text
                for element in text_profile.findall(f"{scan}BinaryRenderings/{scan}BinaryRendering")
            ],
            ["Threshold"],
        )
        self.assertEqual(
            [
                (
                    element.findtext(f"{scan}XResolution"),
                    element.findtext(f"{scan}YResolution"),
                )
                for element in text_profile.findall(
                    f"{scan}SupportedResolutions/{scan}DiscreteResolutions/{scan}DiscreteResolution"
                )
            ],
            [("300", "300")],
        )
        fallback_profile = profiles[1]
        self.assertEqual(
            [
                element.text
                for element in fallback_profile.findall(f"{scan}ColorModes/{scan}ColorMode")
            ],
            ["RGB24", "Grayscale8"],
        )
        self.assertEqual(
            {
                element.text
                for element in fallback_profile.findall(
                    f"{scan}DocumentFormats/{pwg}DocumentFormat"
                )
            },
            {"image/jpeg", "image/png", "application/pdf"},
        )
        self.assertEqual(
            {
                element.findtext(f"{scan}XResolution")
                for element in fallback_profile.findall(
                    f"{scan}SupportedResolutions/{scan}DiscreteResolutions/{scan}DiscreteResolution"
                )
            },
            {"75", "300"},
        )
        threshold = capabilities.find(f"{scan}ThresholdSupport")
        self.assertIsNotNone(threshold)
        assert threshold is not None
        self.assertEqual(
            [threshold.findtext(f"{scan}{name}") for name in ("Min", "Max", "Normal", "Step")],
            ["0", "255", "127", "1"],
        )

    def test_explicit_threshold_returns_one_bit_png_from_greyscale_acquisition(
        self,
    ) -> None:
        rgb_source = SyntheticScanSource(jpeg=synthetic_rgb_jpeg())
        greyscale_jpeg = synthetic_greyscale_jpeg()
        greyscale_source = CountingSource(greyscale_jpeg)
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(
            config=config,
            source=rgb_source,
            greyscale_source=greyscale_source,
        ) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=text_settings(threshold=127),
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                self.assertEqual(response.headers.get_content_type(), "image/png")
                document = response.read()

        self.assertEqual(document[:16], b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        self.assertEqual(document[24:26], b"\x01\x00")

        with Image.open(io.BytesIO(greyscale_jpeg)) as source:
            source.load()
            expected = source.crop((0, 0, 96, 16)).point(
                lambda value: 0 if value <= 127 else 255,
                mode="1",
            )
        with Image.open(io.BytesIO(document)) as text:
            text.load()
            self.assertEqual(text.mode, "1")
            self.assertEqual(text.size, (96, 16))
            self.assertEqual(tuple(round(value) for value in text.info["dpi"]), (300, 300))
            self.assertEqual(text.tobytes(), expected.tobytes())
        expected.close()
        self.assertEqual(greyscale_source.scan_count, 1)
        self.assertEqual(rgb_source.scan_count, 0)

    def test_omitted_threshold_uses_documented_default_127(self) -> None:
        greyscale_jpeg = synthetic_greyscale_jpeg()
        greyscale_source = CountingSource(greyscale_jpeg)
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(
            config=config,
            source=SyntheticScanSource(jpeg=synthetic_rgb_jpeg()),
            greyscale_source=greyscale_source,
        ) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=text_settings(threshold=None),
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                document = response.read()

        with Image.open(io.BytesIO(greyscale_jpeg)) as source:
            source.load()
            expected = source.crop((0, 0, 96, 16)).point(
                lambda value: 0 if value <= 127 else 255,
                mode="1",
            )
        with Image.open(io.BytesIO(document)) as text:
            text.load()
            self.assertEqual(text.tobytes(), expected.tobytes())
        expected.close()

    def test_pdf_embeds_one_bit_pixels_with_exact_region_and_page_geometry(
        self,
    ) -> None:
        greyscale_jpeg = synthetic_greyscale_jpeg()
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(
            config=config,
            source=SyntheticScanSource(jpeg=synthetic_rgb_jpeg()),
            greyscale_source=CountingSource(greyscale_jpeg),
        ) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=text_settings(
                    threshold=127,
                    document_format="application/pdf",
                ),
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                self.assertEqual(response.headers.get_content_type(), "application/pdf")
                document = response.read()

        self.assertTrue(document.startswith(b"%PDF-1.4\n"))
        self.assertEqual(document.count(b"/Type /Page "), 1)
        self.assertIn(b"/MediaBox [0 0 23.04 3.84]", document)
        self.assertIn(b"/Width 96 /Height 16", document)
        self.assertIn(
            b"/ColorSpace /DeviceGray /BitsPerComponent 1 /Filter /FlateDecode",
            document,
        )
        image_object = document.index(b"/Subtype /Image")
        image_start = document.index(b"stream\n", image_object) + 7
        image_end = document.index(b"\nendstream", image_start)
        embedded_pixels = zlib.decompress(document[image_start:image_end])
        with Image.open(io.BytesIO(greyscale_jpeg)) as source:
            source.load()
            expected = source.crop((0, 0, 96, 16)).point(
                lambda value: 0 if value <= 127 else 255,
                mode="1",
            )
        self.assertEqual(embedded_pixels, expected.tobytes())
        expected.close()


if __name__ == "__main__":
    unittest.main()
