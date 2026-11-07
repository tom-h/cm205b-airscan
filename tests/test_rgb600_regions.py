import io
import unittest
import urllib.request

from PIL import Image, ImageDraw

from cm205b_airscan import ServiceConfig, run_service
from cm205b_airscan.raster import MAX_RGB600_DOCUMENT_BYTES


def rgb600_region_settings(*, x_offset: int, y_offset: int, width: int, height: int) -> bytes:
    return f"""<scan:ScanSettings
        xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
        xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
      <pwg:ScanRegions><pwg:ScanRegion>
        <pwg:ContentRegionUnits>scan:ThreeHundredthsOfInches</pwg:ContentRegionUnits>
        <pwg:XOffset>{x_offset}</pwg:XOffset>
        <pwg:YOffset>{y_offset}</pwg:YOffset>
        <pwg:Width>{width}</pwg:Width>
        <pwg:Height>{height}</pwg:Height>
      </pwg:ScanRegion></pwg:ScanRegions>
      <pwg:InputSource>Platen</pwg:InputSource>
      <scan:ColorMode>RGB24</scan:ColorMode>
      <scan:XResolution>600</scan:XResolution>
      <scan:YResolution>600</scan:YResolution>
      <pwg:DocumentFormat>image/png</pwg:DocumentFormat>
    </scan:ScanSettings>""".encode("ascii")


def synthetic_rgb600_jpeg() -> bytes:
    source = Image.new("RGB", (4960, 7016), (12, 80, 140))
    try:
        encoded = io.BytesIO()
        source.save(encoded, format="JPEG", quality=90, dpi=(600, 600))
        return encoded.getvalue()
    finally:
        source.close()


class Source:
    def __init__(self, document: bytes) -> None:
        self.document = document
        self.scan_count = 0

    def scan(self, *, cancel_requested=lambda: False) -> bytes:
        if cancel_requested():
            raise AssertionError("unexpected cancellation")
        self.scan_count += 1
        return self.document


class Rgb600RegionTest(unittest.TestCase):
    def test_escl_rgb600_region_uses_300_unit_geometry_and_600_pixel_extent(
        self,
    ) -> None:
        rgb300_source = Source(b"unused-rgb300")
        rgb600_source = Source(synthetic_rgb600_jpeg())
        config = ServiceConfig(
            display_name="RGB600 Region Test",
            listen_host="127.0.0.1",
            listen_port=0,
            max_document_bytes=MAX_RGB600_DOCUMENT_BYTES,
        )

        with run_service(
            config=config,
            source=rgb300_source,
            rgb600_source=rgb600_source,
        ) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=rgb600_region_settings(
                    x_offset=7,
                    y_offset=11,
                    width=40,
                    height=30,
                ),
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=5) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=30) as response:
                document = response.read(MAX_RGB600_DOCUMENT_BYTES + 1)

        with Image.open(io.BytesIO(document)) as result:
            result.load()
            self.assertEqual(result.size, (80, 60))
            self.assertEqual(result.mode, "RGB")
            self.assertEqual(
                tuple(round(value) for value in result.info["dpi"]),
                (600, 600),
            )
        self.assertEqual(rgb600_source.scan_count, 1)
        self.assertEqual(rgb300_source.scan_count, 0)

    def test_escl_rgb600_region_maps_requested_physical_position(self) -> None:
        source_image = Image.new("RGB", (4960, 7016), (0, 0, 0))
        try:
            ImageDraw.Draw(source_image).rectangle(
                (80, 100, 119, 119),
                fill=(240, 20, 10),
            )
            encoded = io.BytesIO()
            source_image.save(
                encoded,
                format="JPEG",
                quality=95,
                dpi=(600, 600),
            )
        finally:
            source_image.close()
        rgb600_source = Source(encoded.getvalue())
        config = ServiceConfig(
            display_name="RGB600 Position Test",
            listen_host="127.0.0.1",
            listen_port=0,
            max_document_bytes=MAX_RGB600_DOCUMENT_BYTES,
        )

        with run_service(
            config=config,
            source=Source(b"unused-rgb300"),
            rgb600_source=rgb600_source,
        ) as base_url:
            create = urllib.request.Request(
                f"{base_url}/eSCL/ScanJobs",
                data=rgb600_region_settings(
                    x_offset=40,
                    y_offset=50,
                    width=20,
                    height=10,
                ),
                method="POST",
                headers={"Content-Type": "text/xml"},
            )
            with urllib.request.urlopen(create, timeout=5) as response:
                job_url = urllib.request.urljoin(base_url, response.headers["Location"])
            with urllib.request.urlopen(f"{job_url}/NextDocument", timeout=30) as response:
                document = response.read(MAX_RGB600_DOCUMENT_BYTES + 1)

        with Image.open(io.BytesIO(document)) as result:
            result.load()
            red, green, blue = result.getpixel((20, 10))
            self.assertGreater(red, 200)
            self.assertLess(green, 50)
            self.assertLess(blue, 50)
        self.assertEqual(rgb600_source.scan_count, 1)


if __name__ == "__main__":
    unittest.main()
