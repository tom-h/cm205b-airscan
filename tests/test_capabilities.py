import io
import unittest

from PIL import Image


class FirstReleaseMatrixTest(unittest.TestCase):
    def test_rgb300_a4_jpeg_service_result_has_300_dpi_even_if_helper_metadata_drifts(self):
        from cm205b_airscan.raster import encode_rgb300_a4_document

        with Image.new("RGB", (2480, 3508), "white") as image:
            source = io.BytesIO()
            image.save(source, format="JPEG", dpi=(72, 72))
        result = encode_rgb300_a4_document(source.getvalue(), "image/jpeg")
        with Image.open(io.BytesIO(result)) as image:
            self.assertEqual(image.size, (2480, 3508))
            self.assertEqual(image.mode, "RGB")
            self.assertEqual(image.info["dpi"], (300, 300))

    def test_first_colour_profile_offers_preview_and_both_final_resolutions(self):
        import xml.etree.ElementTree as ET

        from cm205b_airscan import ServiceConfig
        from cm205b_airscan.escl import ESCL_NAMESPACE, PWG_NAMESPACE, _capabilities

        config = ServiceConfig(display_name="First release", listen_host="127.0.0.1", listen_port=0)
        root = ET.fromstring(
            _capabilities(config, preview_enabled=True, text_enabled=True, rgb600_enabled=True)
        )
        scan = "{" + ESCL_NAMESPACE + "}"
        pwg = "{" + PWG_NAMESPACE + "}"
        first = root.find(".//" + scan + "SettingProfile")
        self.assertIsNotNone(first)
        self.assertEqual(
            [mode.text for mode in first.findall("./" + scan + "ColorModes/" + scan + "ColorMode")],
            ["RGB24"],
        )
        self.assertEqual(
            {int(value.text) for value in first.findall(".//" + scan + "XResolution")},
            {75, 300, 600},
        )
        self.assertEqual(
            {
                value.text
                for value in first.findall(
                    "./" + scan + "DocumentFormats/" + pwg + "DocumentFormat"
                )
            },
            {"image/jpeg", "image/png", "application/pdf"},
        )
        for profile in root.findall(".//" + scan + "SettingProfile"):
            modes = {
                value.text
                for value in profile.findall("./" + scan + "ColorModes/" + scan + "ColorMode")
            }
            resolutions = {
                int(value.text) for value in profile.findall(".//" + scan + "XResolution")
            }
            if "Grayscale8" in modes or "BlackAndWhite1" in modes:
                self.assertEqual(resolutions, {300})
        self.assertNotIn(b"<scan:XResolution>150</scan:XResolution>", ET.tostring(root))
        self.assertNotIn(b"<scan:XResolution>1200</scan:XResolution>", ET.tostring(root))

    def test_settings_length_is_bounded_before_reading_or_acquiring(self):
        import http.client
        import urllib.parse

        from cm205b_airscan import ServiceConfig, run_service

        class Source:
            scans = 0

            def scan(self, **kwargs):
                self.scans += 1
                raise AssertionError("invalid request acquired scanner")

        source = Source()
        config = ServiceConfig(
            display_name="Synthetic request bounds", listen_host="127.0.0.1", listen_port=0
        )
        with run_service(config=config, source=source) as url:
            address = urllib.parse.urlsplit(url)
            for length in ("-1", "65537", "invalid"):
                with self.subTest(length=length):
                    connection = http.client.HTTPConnection(
                        address.hostname, address.port, timeout=1
                    )
                    try:
                        connection.putrequest("POST", "/eSCL/ScanJobs")
                        connection.putheader("Content-Type", "text/xml")
                        connection.putheader("Content-Length", length)
                        connection.endheaders()
                        response = connection.getresponse()
                        self.assertEqual(response.status, 400)
                        response.read()
                    finally:
                        connection.close()
        self.assertEqual(source.scans, 0)
