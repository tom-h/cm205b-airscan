import io
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from PIL import Image, ImageChops, ImageDraw, ImageStat

from cm205b_airscan import ServiceConfig, SyntheticScanSource, run_service
from cm205b_airscan.physical import PhysicalRgb300A4Source


def calibration_jpeg() -> bytes:
    with Image.new("RGB", (2480, 3508), "white") as image:
        draw = ImageDraw.Draw(image)
        for x in range(0, 2480, 31):
            draw.line((x, 0, x, 3507), fill=(x % 251, 17, 83), width=3)
        for y in range(0, 3508, 37):
            draw.line((0, y, 2479, y), fill=(29, y % 251, 197), width=3)
        encoded = io.BytesIO()
        image.save(
            encoded,
            format="JPEG",
            quality=100,
            subsampling=0,
            dpi=(300, 300),
        )
        return encoded.getvalue()


def region_settings(
    *, x: int, y: int, width: int, height: int, document_format: str = "image/png"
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
      <scan:ColorMode>RGB24</scan:ColorMode>
      <scan:XResolution>300</scan:XResolution>
      <scan:YResolution>300</scan:YResolution>
      <pwg:DocumentFormat>{document_format}</pwg:DocumentFormat>
    </scan:ScanSettings>""".encode("ascii")


class RegionTest(unittest.TestCase):
    def test_capabilities_advertise_the_selectable_region_range(self) -> None:
        source = SyntheticScanSource(jpeg=calibration_jpeg())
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

        values = {element.tag.rsplit("}", 1)[-1]: element.text for element in capabilities.iter()}
        self.assertEqual(values["MinWidth"], "1")
        self.assertEqual(values["MaxWidth"], "2480")
        self.assertEqual(values["MinHeight"], "1")
        self.assertEqual(values["MaxHeight"], "3508")
        self.assertEqual(values["MaxScanRegions"], "1")

    def test_300_dpi_job_returns_pixels_from_the_requested_physical_region(self) -> None:
        source_jpeg = calibration_jpeg()
        source = SyntheticScanSource(jpeg=source_jpeg)
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=region_settings(x=137, y=211, width=320, height=240),
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                self.assertEqual(response.headers.get_content_type(), "image/png")
                document = response.read()

        with Image.open(io.BytesIO(source_jpeg)) as full_page:
            full_page.load()
            expected = full_page.crop((137, 211, 457, 451)).tobytes()
        with Image.open(io.BytesIO(document)) as region:
            region.load()
            self.assertEqual(region.size, (320, 240))
            self.assertEqual(region.mode, "RGB")
            self.assertEqual(tuple(round(v) for v in region.info["dpi"]), (300, 300))
            self.assertEqual(region.tobytes(), expected)
        self.assertEqual(source.scan_count, 1)

    def test_invalid_or_unsafe_regions_are_rejected_before_scanning(self) -> None:
        boundary_calls = []

        class NeverTouchedBoundary:
            def probe_identity(self):
                boundary_calls.append("probe")
                raise AssertionError("invalid geometry reached the USB boundary")

            def acquire_rgb300_a4_jpeg(self, *, cancel_requested):
                boundary_calls.append("acquire")
                raise AssertionError("invalid geometry reached acquisition")

        source = PhysicalRgb300A4Source(boundary=NeverTouchedBoundary())
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        invalid_regions = (
            (-1, 0, 100, 100),
            (0, -1, 100, 100),
            (0, 0, 0, 100),
            (0, 0, 100, 0),
            (2480, 0, 1, 1),
            (0, 3508, 1, 1),
            (2400, 3400, 81, 108),
            (2400, 3400, 80, 109),
        )

        with run_service(config=config, source=source) as base_url:
            for x, y, width, height in invalid_regions:
                with self.subTest(region=(x, y, width, height)):
                    create = urllib.request.Request(
                        f"{base_url}/eSCL/ScanJobs",
                        data=region_settings(x=x, y=y, width=width, height=height),
                        method="POST",
                        headers={"Content-Type": "text/xml"},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as failure:
                        urllib.request.urlopen(create, timeout=2)
                    try:
                        self.assertEqual(failure.exception.code, 400)
                    finally:
                        failure.exception.close()

        self.assertEqual(boundary_calls, [])

    def test_non_300th_inch_region_units_are_rejected_before_scanning(self) -> None:
        source = SyntheticScanSource(jpeg=calibration_jpeg())
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )
        settings = region_settings(x=100, y=100, width=200, height=200).replace(
            b"scan:ThreeHundredthsOfInches", b"scan:Pixels"
        )

        with run_service(config=config, source=source) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=settings,
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with self.assertRaises(urllib.error.HTTPError) as failure:
                urllib.request.urlopen(create, timeout=2)
            try:
                self.assertEqual(failure.exception.code, 400)
            finally:
                failure.exception.close()

        self.assertEqual(source.scan_count, 0)

    def test_right_bottom_edge_region_is_returned_as_a_bounded_jpeg(self) -> None:
        source_jpeg = calibration_jpeg()
        source = SyntheticScanSource(jpeg=source_jpeg)
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=region_settings(
                    x=2160,
                    y=3268,
                    width=320,
                    height=240,
                    document_format="image/jpeg",
                ),
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=2) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=2) as response:
                self.assertEqual(response.headers.get_content_type(), "image/jpeg")
                document = response.read()

        with Image.open(io.BytesIO(source_jpeg)) as full_page:
            full_page.load()
            expected = full_page.crop((2160, 3268, 2480, 3508))
        with Image.open(io.BytesIO(document)) as region:
            region.load()
            self.assertEqual(region.size, (320, 240))
            self.assertEqual(region.mode, "RGB")
            self.assertEqual(tuple(round(v) for v in region.info["dpi"]), (300, 300))
            difference = ImageChops.difference(region, expected)
            self.assertLess(max(ImageStat.Stat(difference).mean), 8)
        expected.close()

    def test_arbitrary_region_pdf_has_requested_image_and_physical_page_size(self) -> None:
        source = SyntheticScanSource(jpeg=calibration_jpeg())
        config = ServiceConfig(
            display_name="CM205b Test Scanner",
            listen_host="127.0.0.1",
            listen_port=0,
        )

        with run_service(config=config, source=source) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=region_settings(
                    x=701,
                    y=1103,
                    width=625,
                    height=875,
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
        self.assertIn(b"/MediaBox [0 0 150 210]", document)
        self.assertIn(b"/Width 625 /Height 875", document)
        image_start = document.index(b"stream\n", document.index(b"/DCTDecode")) + 7
        image_end = document.index(b"\nendstream", image_start)
        with Image.open(io.BytesIO(document[image_start:image_end])) as embedded:
            embedded.load()
            self.assertEqual(embedded.size, (625, 875))
            self.assertEqual(embedded.mode, "RGB")


if __name__ == "__main__":
    unittest.main()
