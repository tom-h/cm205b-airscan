"""Generated-only audit of the complete required first-release HTTP output matrix."""

import io
import re
import time
import unittest
import urllib.error
import urllib.request

from PIL import Image

from cm205b_airscan import ServiceConfig, run_service


class _GeneratedSource:
    def __init__(self, document):
        self.document = document
        self.calls = 0

    def scan(self, *, cancel_requested):
        self.calls += 1
        return self.document


def _jpeg(mode, size, dpi):
    with Image.new(mode, size, 255 if mode == "L" else (40, 90, 140)) as image:
        output = io.BytesIO()
        image.save(output, format="JPEG", dpi=(dpi, dpi))
        return output.getvalue()


def _settings(mode, dpi, region, document_format):
    x, y, width, height = region
    threshold = "<scan:Threshold>127</scan:Threshold>" if mode == "BlackAndWhite1" else ""
    return f"""<scan:ScanSettings xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
        xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
      <pwg:ScanRegions><pwg:ScanRegion><pwg:XOffset>{x}</pwg:XOffset>
      <pwg:YOffset>{y}</pwg:YOffset><pwg:Width>{width}</pwg:Width>
      <pwg:Height>{height}</pwg:Height></pwg:ScanRegion></pwg:ScanRegions>
      <pwg:InputSource>Platen</pwg:InputSource><scan:ColorMode>{mode}</scan:ColorMode>
      <scan:XResolution>{dpi}</scan:XResolution><scan:YResolution>{dpi}</scan:YResolution>
      {threshold}<pwg:DocumentFormat>{document_format}</pwg:DocumentFormat>
    </scan:ScanSettings>""".encode("ascii")


def _next_document(url):
    """Respect the service's bounded asynchronous acquisition response."""
    deadline = time.monotonic() + 120
    while True:
        try:
            with urllib.request.urlopen(url, timeout=30) as response:
                return response.status, response.headers["Content-Type"], response.read()
        except urllib.error.HTTPError as error:
            if error.code != 503 or time.monotonic() >= deadline:
                raise
            time.sleep(min(1, max(0, deadline - time.monotonic())))


class FirstReleaseServiceMatrixTest(unittest.TestCase):
    def test_final_profile_rejects_greyscale_preview_before_source_selection(self):
        from cm205b_airscan.escl import _supported_scan_settings

        settings = _settings("Grayscale8", 75, (0, 0, 2480, 3508), "image/png")
        self.assertIsNone(
            _supported_scan_settings(
                settings, preview_enabled=True, text_enabled=True, rgb600_enabled=True
            )
        )
        self.assertIsNotNone(
            _supported_scan_settings(
                _settings("RGB24", 75, (0, 0, 2480, 3508), "image/png"),
                preview_enabled=True,
                text_enabled=True,
                rgb600_enabled=True,
            )
        )

    def test_all_22_required_service_results_have_truthful_metadata(self):
        rgb300 = _GeneratedSource(_jpeg("RGB", (2480, 3508), 300))
        rgb600 = _GeneratedSource(_jpeg("RGB", (4960, 7016), 600))
        gray300 = _GeneratedSource(_jpeg("L", (2480, 3508), 300))
        config = ServiceConfig(
            display_name="Generated matrix",
            listen_host="127.0.0.1",
            listen_port=0,
            max_document_bytes=128 * 1024 * 1024,
            acquisition_response_wait_seconds=2,
            active_acquisition_timeout_seconds=240,
        )
        all_sources = (rgb300, rgb600, gray300)
        cases = 0
        with run_service(
            config=config, source=rgb300, greyscale_source=gray300, rgb600_source=rgb600
        ) as base:
            for mode, dpi, source, formats in (
                ("RGB24", 300, rgb300, ("image/jpeg", "image/png", "application/pdf")),
                ("RGB24", 600, rgb600, ("image/jpeg", "image/png", "application/pdf")),
                ("Grayscale8", 300, gray300, ("image/jpeg", "image/png", "application/pdf")),
                ("BlackAndWhite1", 300, gray300, ("image/png", "application/pdf")),
            ):
                for region in ((0, 0, 2480, 3508), (100, 200, 300, 400)):
                    size = (region[2] * dpi // 300, region[3] * dpi // 300)
                    for document_format in formats:
                        with self.subTest(
                            mode=mode, dpi=dpi, region=region, document_format=document_format
                        ):
                            before = tuple(source.calls for source in all_sources)
                            request = urllib.request.Request(
                                base + "/eSCL/ScanJobs",
                                data=_settings(mode, dpi, region, document_format),
                                method="POST",
                                headers={"Content-Type": "text/xml"},
                            )
                            with urllib.request.urlopen(request, timeout=10) as response:
                                self.assertEqual(response.status, 201)
                                job = urllib.request.urljoin(base, response.headers["Location"])
                            status, served_format, document = _next_document(job + "/NextDocument")
                            self.assertEqual(status, 200)
                            self.assertEqual(served_format, document_format)
                            self.assertEqual(
                                tuple(source.calls for source in all_sources),
                                tuple(
                                    value + (source is selected)
                                    for value, selected in zip(before, all_sources)
                                ),
                            )
                            if document_format == "application/pdf":
                                self.assertEqual(document.count(b"/Type /Page "), 1)
                                width = size[0] * 72 / dpi
                                height = size[1] * 72 / dpi
                                page = re.search(
                                    rb"/MediaBox \[0 0 ([0-9.]+) ([0-9.]+)\]", document
                                )
                                self.assertIsNotNone(page)
                                self.assertAlmostEqual(float(page[1]), width, places=2)
                                self.assertAlmostEqual(float(page[2]), height, places=2)
                                self.assertIn(f"/Width {size[0]} ".encode(), document)
                                self.assertIn(f"/Height {size[1]} ".encode(), document)
                                self.assertIn(
                                    b"/BitsPerComponent 1"
                                    if mode == "BlackAndWhite1"
                                    else b"/BitsPerComponent 8",
                                    document,
                                )
                            else:
                                with Image.open(io.BytesIO(document)) as image:
                                    self.assertEqual(image.size, size)
                                    self.assertEqual(
                                        image.mode,
                                        "1"
                                        if mode == "BlackAndWhite1"
                                        else "L"
                                        if mode == "Grayscale8"
                                        else "RGB",
                                    )
                                    self.assertEqual(
                                        tuple(round(v) for v in image.info["dpi"]), (dpi, dpi)
                                    )
                            cases += 1
        self.assertEqual(cases, 22)
