import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from cm205b_airscan.greyscale_helper import GREYSCALE_HELPER_COMMAND
from cm205b_airscan.helper_client import (
    HELPER_COMMAND,
    RGB600_HELPER_COMMAND,
    HelperExecutionError,
    PrivilegedHelperBoundary,
    Rgb600PrivilegedHelperBoundary,
)
from cm205b_airscan.physical import PhysicalRgb300A4Source, UsbDeviceIdentity
from cm205b_airscan.preview_helper_client import (
    PREVIEW_HELPER_COMMAND,
    PrivilegedPreviewHelperBoundary,
)
from cm205b_airscan.source import ScanSourceCancelled


class HelperClientTest(unittest.TestCase):
    def test_cancellation_failures_wait_for_helper_cleanup_in_every_mode(self):
        import os

        class InterruptedCancellation(BaseException):
            pass

        modes = (
            (PrivilegedHelperBoundary, {}, "acquire_rgb300_a4_jpeg", HELPER_COMMAND, "scan.jpg"),
            (
                PrivilegedHelperBoundary,
                {"helper_command": GREYSCALE_HELPER_COMMAND, "artifact_name": "scan-gray.jpg"},
                "acquire_greyscale300_a4_jpeg",
                GREYSCALE_HELPER_COMMAND,
                "scan-gray.jpg",
            ),
            (
                PrivilegedPreviewHelperBoundary,
                {},
                "acquire_rgb300_preview_jpeg",
                PREVIEW_HELPER_COMMAND,
                "preview.jpg",
            ),
            (
                Rgb600PrivilegedHelperBoundary,
                {},
                "acquire_rgb600_a4_jpeg",
                RGB600_HELPER_COMMAND,
                "scan-600.jpg",
            ),
        )
        for factory, options, operation, command, artifact in modes:
            for failure in ("open", "close", "callback", "interrupted-callback"):
                with (
                    self.subTest(mode=operation, failure=failure),
                    tempfile.TemporaryDirectory() as tmp,
                ):
                    state = Path(tmp)
                    marker = state / "cancel.request"
                    document = state / artifact
                    started, attempted, allow_cleanup, cleaned, returned = (
                        threading.Event() for _ in range(5)
                    )
                    errors, commands, helpers = [], [], []
                    problem = (
                        InterruptedCancellation("cancel polling interrupted")
                        if failure == "interrupted-callback"
                        else OSError("cancellation failed")
                    )

                    def run(actual_command):
                        helpers.append(threading.current_thread())
                        commands.append(actual_command)
                        document.write_bytes(b"unfinished synthetic result")
                        started.set()
                        if not allow_cleanup.wait(3):
                            raise AssertionError("test did not allow helper cleanup")
                        cleaned.set()
                        # A helper error must not replace the cancellation failure.
                        raise RuntimeError("simulated helper failure after cleanup")

                    def cancelled():
                        if not started.is_set():
                            return False
                        if failure in ("callback", "interrupted-callback"):
                            attempted.set()
                            raise problem
                        return True

                    real_open, real_close = os.open, os.close
                    marker_descriptors = set()

                    def publish(path, *args, **kwargs):
                        if path == marker:
                            if failure == "open":
                                attempted.set()
                                raise problem
                            descriptor = real_open(path, *args, **kwargs)
                            marker_descriptors.add(descriptor)
                            return descriptor
                        return real_open(path, *args, **kwargs)

                    def close(descriptor):
                        real_close(descriptor)
                        if descriptor in marker_descriptors:
                            marker_descriptors.remove(descriptor)
                            if failure == "close":
                                attempted.set()
                                raise problem

                    boundary = factory(state_directory=state, run_command=run, **options)

                    def acquire():
                        try:
                            getattr(boundary, operation)(cancel_requested=cancelled)
                        except BaseException as error:
                            errors.append(error)
                        finally:
                            returned.set()

                    with (
                        patch("cm205b_airscan.helper_client.os.open", side_effect=publish),
                        patch("cm205b_airscan.helper_client.os.close", side_effect=close),
                    ):
                        caller = threading.Thread(target=acquire)
                        caller.start()
                        try:
                            self.assertTrue(attempted.wait(1))
                            self.assertFalse(returned.wait(0.1), "caller abandoned its helper")
                            self.assertFalse(cleaned.is_set())
                            self.assertTrue(document.exists(), "artifact removed before cleanup")
                            if failure == "close":
                                self.assertTrue(marker.exists())
                        finally:
                            allow_cleanup.set()
                            caller.join(2)
                            for helper in helpers:
                                helper.join(2)
                            self.assertTrue(cleaned.wait(1))
                    self.assertFalse(caller.is_alive())
                    self.assertEqual(errors, [problem])
                    self.assertEqual(commands, [command])
                    self.assertEqual(list(state.iterdir()), [])

    def test_cancellation_marker_waits_for_helper_cleanup_then_is_removed(self) -> None:
        helper_started = threading.Event()
        cancellation = threading.Event()

        with tempfile.TemporaryDirectory() as temporary:
            state_directory = Path(temporary)
            cancel_marker = state_directory / "cancel.request"

            def run(command: tuple[str, ...]):
                helper_started.set()
                deadline = time.monotonic() + 2
                while not cancel_marker.exists():
                    if time.monotonic() >= deadline:
                        raise AssertionError("helper never received cancellation")
                    time.sleep(0.005)
                report = {
                    "schema": 1,
                    "status": "failed",
                    "phase": "acquisition",
                }
                return subprocess.CompletedProcess(
                    command,
                    1,
                    json.dumps(report).encode("ascii") + b"\n",
                    b"",
                )

            def request_cancellation() -> None:
                if not helper_started.wait(1):
                    return
                cancellation.set()

            requester = threading.Thread(target=request_cancellation)
            requester.start()
            boundary = PrivilegedHelperBoundary(
                state_directory=state_directory,
                probe_identity=lambda: UsbDeviceIdentity(0x0550, 0x00FF),
                run_command=run,
            )

            with self.assertRaises(ScanSourceCancelled):
                boundary.acquire_rgb300_a4_jpeg(cancel_requested=cancellation.is_set)

            requester.join(timeout=1)
            self.assertFalse(cancel_marker.exists())
            self.assertEqual(list(state_directory.iterdir()), [])

    def test_failed_helper_exposes_only_its_bounded_phase(self) -> None:
        private_detail = b"PRIVATE_FAILURE_DETAIL_MUST_NOT_ESCAPE"

        with tempfile.TemporaryDirectory() as temporary:
            state_directory = Path(temporary)

            def run(command: tuple[str, ...]):
                report = {
                    "schema": 1,
                    "status": "failed",
                    "phase": "acquisition",
                }
                return subprocess.CompletedProcess(
                    command,
                    1,
                    json.dumps(report).encode("ascii") + b"\n",
                    private_detail,
                )

            boundary = PrivilegedHelperBoundary(
                state_directory=state_directory,
                probe_identity=lambda: UsbDeviceIdentity(0x0550, 0x00FF),
                run_command=run,
            )

            with self.assertRaises(HelperExecutionError) as failure:
                boundary.acquire_rgb300_a4_jpeg()

        self.assertEqual(failure.exception.phase, "acquisition")
        self.assertNotIn(private_detail.decode("ascii"), str(failure.exception))

    def test_validated_private_helper_result_is_consumed_once_without_pixel_stdout(self) -> None:
        document = b"\xff\xd8private-jpeg\xff\xd9"
        calls: list[tuple[str, ...]] = []

        with tempfile.TemporaryDirectory() as temporary:
            state_directory = Path(temporary)

            def run(command: tuple[str, ...]):
                calls.append(command)
                (state_directory / "scan.jpg").write_bytes(document)
                report = {
                    "schema": 1,
                    "status": "complete",
                    "document": "scan.jpg",
                    "document_bytes": len(document),
                    "raster_bytes_received": 26_357_760,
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
            )

            result = PhysicalRgb300A4Source(boundary=boundary).scan()

            self.assertEqual(result, document)
            self.assertFalse((state_directory / "scan.jpg").exists())

        self.assertEqual(
            calls,
            [
                (
                    "/usr/bin/sudo",
                    "-n",
                    "/usr/local/libexec/cm205b-airscan-acquire",
                )
            ],
        )


if __name__ == "__main__":
    unittest.main()
