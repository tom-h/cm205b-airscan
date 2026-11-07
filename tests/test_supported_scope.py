"""Supported product scope through the same HTTP interface used by clients."""

import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from test_output_matrix import _settings

from cm205b_airscan import ServiceConfig, run_service
from cm205b_airscan.escl import ESCL_NAMESPACE, _supported_scan_settings
from cm205b_airscan.raster import MAX_RGB600_DOCUMENT_BYTES


class SupportedScopeTest(unittest.TestCase):
    def test_only_supported_modes_are_advertised_and_deferred_modes_are_rejected(self):
        class Source:
            def scan(self, **kwargs):
                raise AssertionError("unsupported request must never acquire")

        source = Source()
        config = ServiceConfig("Scope test", "127.0.0.1", 0, MAX_RGB600_DOCUMENT_BYTES)
        with run_service(
            config=config,
            source=source,
            rgb600_source=source,
            greyscale_source=source,
            preview_source=source,
        ) as base:
            with urllib.request.urlopen(base + "/eSCL/ScannerCapabilities", timeout=2) as response:
                caps = ET.fromstring(response.read())
            scan = "{" + ESCL_NAMESPACE + "}"
            self.assertEqual(
                {int(item.text) for item in caps.iter(scan + "XResolution")}, {75, 300, 600}
            )
            for mode, dpi, fmt in (
                ("RGB24", 150, "image/png"),
                ("RGB24", 1200, "image/png"),
                ("RGB24", 200, "image/png"),
                ("Grayscale8", 600, "image/png"),
                ("BlackAndWhite1", 600, "image/png"),
                ("BlackAndWhite1", 300, "image/jpeg"),
                ("RGB24", 300, "image/tiff"),
            ):
                with self.subTest(mode=mode, dpi=dpi, fmt=fmt):
                    request = urllib.request.Request(
                        base + "/eSCL/ScanJobs",
                        data=_settings(mode, dpi, (0, 0, 2480, 3508), fmt),
                        headers={"Content-Type": "text/xml"},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as result:
                        urllib.request.urlopen(request, timeout=2)
                    self.assertEqual(result.exception.code, 400)

    def test_extreme_text_threshold_is_rejected_without_parser_exception(self):
        settings = _settings("BlackAndWhite1", 300, (0, 0, 2480, 3508), "image/png")
        settings = settings.replace(b">127<", b">" + b"9" * 5000 + b"<")
        self.assertIsNone(
            _supported_scan_settings(
                settings, preview_enabled=True, text_enabled=True, rgb600_enabled=True
            )
        )
