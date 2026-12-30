import io
import json
import os
import struct
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from test_acquisition_session import ScriptedTransport, data_header, status
from test_device_coordinator import FakeHost
from test_rgb600_regions import Source, rgb600_region_settings, synthetic_rgb600_jpeg

from cm205b_airscan import ServiceConfig, helper, run_service
from cm205b_airscan.contract import RGB600_A4_CONTRACT
from cm205b_airscan.geometry import ScanRegion
from cm205b_airscan.helper_client import RGB600_HELPER_COMMAND, NativeRgb600HelperSource
from cm205b_airscan.native_rgb600 import OPT_IN, plan_native_rgb600
from cm205b_airscan.physical import UsbDeviceIdentity
from cm205b_airscan.raster import MAX_RGB600_DOCUMENT_BYTES


class NativeRgb600Test(unittest.TestCase):
    # In the proven F window, the selection starts 24 px in on both axes.
    selection = ScanRegion(604, 2464, 267, 261)

    def test_plan_uses_padded_f_geometry_and_preserves_other_packet_fields(self):
        plan = plan_native_rgb600(self.selection)
        self.assertEqual(plan.window, (1184, 4904, 608, 576))
        self.assertEqual(plan.crop_box, (24, 24, 558, 546))
        self.assertEqual(plan.expected_raster_bytes, 1_050_624)
        from datetime import datetime

        clock = datetime(2026, 9, 8, 15, 36)
        packet = plan.settings_packet(now=clock)
        full = RGB600_A4_CONTRACT.settings_packet(now=clock)
        self.assertEqual(struct.unpack_from("<6I", packet, 92), (600, 600, 1184, 4904, 608, 576))
        self.assertEqual(packet[:100] + packet[116:], full[:100] + full[116:])
        for region in (
            ScanRegion(0, 100, 250, 200),
            ScanRegion(100, 0, 250, 200),
            ScanRegion(2213, 100, 267, 200),
            ScanRegion(100, 3247, 250, 261),
            ScanRegion(0, 0, 2480, 3508),
            ScanRegion(100, 100, 2280, 2600),
        ):
            with self.subTest(region=region):
                self.assertIsNone(plan_native_rgb600(region))

    def _request(self, base, region, *, res=600, mime="image/png"):
        payload = (
            rgb600_region_settings(**vars(region))
            .replace(b">600<", f">{res}<".encode())
            .replace(b"image/png", mime.encode())
        )
        request = urllib.request.Request(
            base + "/eSCL/ScanJobs",
            data=payload,
            method="POST",
            headers={"Content-Type": "text/xml"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 201)
            job = urllib.request.urljoin(base, response.headers["Location"])
        with urllib.request.urlopen(job + "/NextDocument", timeout=10) as response:
            return response.read()

    def test_http_uses_native_only_for_eligible_region_and_never_after_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            calls = []
            success = True

            def run(command, frame):
                calls.append((command, frame))
                if not success:
                    return subprocess.CompletedProcess(command, 1, b"{}", b"")
                with Image.new("RGB", (534, 522), (50, 60, 70)) as image:
                    image.save(state / "scan-600.jpg", dpi=(600, 600))
                report = dict(
                    schema=1,
                    status="complete",
                    document="scan-600.jpg",
                    document_bytes=(state / "scan-600.jpg").stat().st_size,
                    raster_bytes_received=1_050_624,
                    acquisition_completed=True,
                    cleanup_succeeded=True,
                    print_queues_restored=True,
                    usb_printer_restored=True,
                )
                return subprocess.CompletedProcess(command, 0, json.dumps(report).encode(), b"")

            full = Source(synthetic_rgb600_jpeg())
            fast = NativeRgb600HelperSource(
                state_directory=state,
                probe_identity=lambda: UsbDeviceIdentity(0x0550, 0x00FF),
                run_command=run,
            )
            config = ServiceConfig("Fast test", "127.0.0.1", 0, MAX_RGB600_DOCUMENT_BYTES)
            with run_service(
                config=config,
                source=Source(b"unused"),
                rgb600_source=full,
                rgb600_region_source=fast,
            ) as base:
                png = self._request(base, self.selection)
                with Image.open(io.BytesIO(png)) as image:
                    self.assertEqual(
                        (image.format, image.mode, image.size), ("PNG", "RGB", (534, 522))
                    )
                    self.assertEqual(tuple(round(v) for v in image.info["dpi"]), (600, 600))
                    self.assertEqual(image.getpixel((100, 100)), (50, 60, 70))
                self.assertEqual(full.scan_count, 0)
                self.assertEqual(calls, [(RGB600_HELPER_COMMAND, b"604 2464 267 261\n")])
                with Image.open(
                    io.BytesIO(self._request(base, self.selection, mime="image/jpeg"))
                ) as image:
                    self.assertEqual(
                        (image.format, image.size, image.info["dpi"]),
                        ("JPEG", (534, 522), (600, 600)),
                    )
                pdf = self._request(base, self.selection, mime="application/pdf")
                self.assertTrue(pdf.startswith(b"%PDF-"))
                self.assertIn(b"/Width 534 /Height 522", pdf)
                self._request(base, ScanRegion(0, 2464, 267, 261))
                self.assertEqual(full.scan_count, 1)
                self.assertEqual(len(calls), 3)
                success = False
                with self.assertRaises(urllib.error.HTTPError) as failed:
                    self._request(base, self.selection)
                with failed.exception as error:
                    self.assertEqual(error.code, 503)
                self.assertEqual(full.scan_count, 1)
                self.assertEqual(len(calls), 4)
                with self.assertRaises(urllib.error.HTTPError) as unsupported:
                    self._request(base, self.selection, res=1200)
                with unsupported.exception as error:
                    self.assertEqual(error.code, 400)
                self.assertEqual(len(calls), 4)
            self.assertEqual(list(state.iterdir()), [])

    def _run_root_helper(self, state, host, usb, frame, *, enable=True):
        config = {
            "runtime": str(state),
            "queues": list(host.queue_states),
            "lock": "/test.lock",
            "account": "test-scanner",
            OPT_IN: enable,
        }
        output = io.BytesIO()
        fd, writer = os.pipe()
        try:
            os.write(writer, frame)
        finally:
            os.close(writer)
        real_run = helper.run_helper
        try:
            with (
                patch.object(helper, "LinuxCoordinatedHost", return_value=host) as linux,
                patch.object(helper, "LibusbScannerTransport", return_value=usb) as transport,
                patch.object(
                    helper,
                    "run_helper",
                    side_effect=lambda **kw: real_run(**kw, effective_uid=lambda: 0),
                ),
                patch.object(
                    helper.pwd,
                    "getpwnam",
                    return_value=SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()),
                ),
            ):
                code = helper.run_mode_helper(
                    "rgb600", argv=(), output=output, config_loader=lambda: config, request_fd=fd
                )
            if not enable or code == 1 and not usb.writes:
                transport.assert_not_called()
                linux.assert_not_called()
            elif usb.writes:
                transport.assert_called_once_with(read_ahead=False)
        finally:
            os.close(fd)
        self.assertTrue(host.printer_bound)
        self.assertEqual(host.queue_states, {"CM205b": True, "CM205b-Greyscale": False})
        return code, json.loads(output.getvalue())

    def test_root_replans_and_crops_native_raster_or_fails_closed(self):
        for case in (
            "success",
            "overrun",
            "cancel",
            "busy",
            "edge",
            "disabled",
            "malformed",
            "oversized-input",
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp)
                row = bytes((220, 10, 10)) * 24 + bytes((10, 55, 170)) * 584
                band = row * 4
                responses = [status(), status(), *([data_header(len(band)), band] * 144)]
                if case == "overrun":
                    responses += [data_header(3), b"abc"]
                responses += [status(), status()]
                if case == "busy":
                    responses = [status(3)]

                class CancelOnSettings(ScriptedTransport):
                    def write(self, payload, *, stream_response=False):
                        super().write(payload, stream_response=stream_response)
                        if payload.startswith(b"I"):
                            (state / "cancel.request").touch()

                usb = (CancelOnSettings if case == "cancel" else ScriptedTransport)(responses)
                frame = {
                    "edge": b"0 2464 267 261\n",
                    "malformed": b"604 2464 267 261\nextra",
                    "oversized-input": b"0" * 100,
                }.get(case, b"604 2464 267 261\n")
                code, report = self._run_root_helper(
                    state, FakeHost([]), usb, frame, enable=case != "disabled"
                )
                if case == "success":
                    self.assertEqual(code, 0)
                    self.assertEqual(report["raster_bytes_received"], 1_050_624)
                    with Image.open(state / "scan-600.jpg") as image:
                        self.assertEqual(image.size, (534, 522))
                        self.assertEqual(image.info["dpi"], (600, 600))
                        self.assertGreater(image.getpixel((4, 40))[2], 150)
                else:
                    self.assertEqual(code, 1)
                    self.assertEqual(report["status"], "failed")
                    self.assertEqual(list(state.iterdir()), [])
                if case in ("success", "overrun", "cancel"):
                    self.assertEqual([p[:1] for p in usb.writes], [b"L", b"I", b"U"])
                    self.assertEqual(
                        struct.unpack_from("<4I", usb.writes[1], 100), (1184, 4904, 608, 576)
                    )
                else:
                    self.assertEqual(usb.writes, [b"L\0\0\0"] if case == "busy" else [])
