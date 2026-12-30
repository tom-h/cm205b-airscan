"""Unprivileged client for the fixed scanner-only acquisition helper."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

from .contract import RGB300_A4_CONTRACT, RGB600_A4_CONTRACT
from .coordinator import CM205B_IDENTITY
from .geometry import ScanRegion
from .linux import LinuxCoordinatedHost
from .native_rgb600 import native_request, plan_native_rgb600
from .physical import (
    AcquisitionIntegrityError,
    PhysicalAcquisitionResult,
    UnsupportedScannerError,
    UsbDeviceIdentity,
    validated_physical_document,
)
from .raster import MAX_JPEG_BYTES, MAX_RGB600_DOCUMENT_BYTES
from .source import ScanSourceCancelled

HELPER_COMMAND = (
    "/usr/bin/sudo",
    "-n",
    "/usr/local/libexec/cm205b-airscan-acquire",
)
RGB600_HELPER_COMMAND = (
    "/usr/bin/sudo",
    "-n",
    "/usr/local/libexec/cm205b-airscan-rgb600-acquire",
)
MAX_REPORT_BYTES = 8192
_FAILURE_PHASES = frozenset(("preflight", "acquisition", "document-validation", "publication"))


def _not_cancelled() -> bool:
    return False


class HelperExecutionError(AcquisitionIntegrityError):
    def __init__(self, phase: str) -> None:
        self.phase = phase
        super().__init__(f"scanner helper failed during {phase}")


def _run_helper(
    command: tuple[str, ...], request: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    # The privileged child owns its deadline and cleanup. Do not time out sudo
    # and risk abandoning that child while it owns the scanner.
    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL if request is None else None,
        input=request,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        cwd="/",
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
    )


class PrivilegedHelperBoundary:
    def __init__(
        self,
        *,
        state_directory: Path = Path("/run/cm205b-airscan"),
        probe_identity: Callable[[], UsbDeviceIdentity] | None = None,
        run_command: Callable[[tuple[str, ...]], subprocess.CompletedProcess[bytes]] = _run_helper,
        helper_command: tuple[str, ...] = HELPER_COMMAND,
        artifact_name: str = "scan.jpg",
        expected_raster_bytes: int = RGB300_A4_CONTRACT.expected_raster_bytes,
        max_document_bytes: int = MAX_JPEG_BYTES,
    ) -> None:
        self._state_directory = state_directory
        self._probe_identity = probe_identity or LinuxCoordinatedHost().probe_identity
        self._run_command = run_command
        self._helper_command = helper_command
        self._artifact_name = artifact_name
        self._expected_raster_bytes = expected_raster_bytes
        self._max_document_bytes = max_document_bytes

    def probe_identity(self) -> UsbDeviceIdentity:
        return self._probe_identity()

    def acquire_rgb300_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool] = _not_cancelled
    ) -> PhysicalAcquisitionResult:
        return self._acquire(cancel_requested=cancel_requested)

    def acquire_greyscale300_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool] = _not_cancelled
    ) -> PhysicalAcquisitionResult:
        return self._acquire(cancel_requested=cancel_requested)

    def acquire_rgb600_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool] = _not_cancelled
    ) -> PhysicalAcquisitionResult:
        return self._acquire(cancel_requested=cancel_requested)

    def _acquire(
        self, *, cancel_requested: Callable[[], bool] = _not_cancelled
    ) -> PhysicalAcquisitionResult:
        document_path = self._state_directory / self._artifact_name
        cancel_path = self._state_directory / "cancel.request"
        if not self._state_directory.is_dir():
            raise AcquisitionIntegrityError("scanner runtime directory is unavailable")
        if os.path.lexists(document_path) or os.path.lexists(cancel_path):
            raise AcquisitionIntegrityError("stale scanner result requires recovery")

        helper_started = False
        cancellation_observed = False
        cancel_marker_owned = False
        try:
            helper_started = True
            if cancel_requested is _not_cancelled:
                completed = self._run_command(self._helper_command)
            else:
                completed_values: list[subprocess.CompletedProcess[bytes]] = []
                command_errors: list[BaseException] = []
                command_finished = threading.Event()

                def invoke_helper() -> None:
                    try:
                        completed_values.append(self._run_command(self._helper_command))
                    except BaseException as error:
                        command_errors.append(error)
                    finally:
                        command_finished.set()

                command_thread = threading.Thread(target=invoke_helper)
                command_thread.start()
                try:
                    while not command_finished.wait(0.05):
                        if cancel_requested() and not cancellation_observed:
                            cancellation_observed = True
                            descriptor = os.open(
                                cancel_path,
                                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
                                0o600,
                            )
                            cancel_marker_owned = True
                            os.close(descriptor)
                finally:
                    # Cancellation failures cannot abandon privileged cleanup.
                    command_thread.join()
                cancellation_observed = cancellation_observed or cancel_requested()
                if command_errors:
                    raise command_errors[0]
                completed = completed_values[0]

            if cancellation_observed:
                raise ScanSourceCancelled("scanner helper completed cancellation")
            if len(completed.stdout) > MAX_REPORT_BYTES or len(completed.stderr) > MAX_REPORT_BYTES:
                raise AcquisitionIntegrityError("scanner helper failed")
            if completed.returncode != 0:
                raise HelperExecutionError(self._parse_failure_phase(completed.stdout))
            report = self._parse_report(completed.stdout)
            if report["document"] != document_path.name:
                raise AcquisitionIntegrityError("scanner helper reported wrong artifact")
            document = self._read_private_document(document_path, report["document_bytes"])
            if report["raster_bytes_received"] != self._expected_raster_bytes:
                raise AcquisitionIntegrityError("scanner helper reported wrong raster size")
            return PhysicalAcquisitionResult(
                document=document,
                raster_bytes_received=report["raster_bytes_received"],
                expected_raster_bytes=self._expected_raster_bytes,
                acquisition_completed=report["acquisition_completed"],
                cleanup_succeeded=report["cleanup_succeeded"],
                print_queues_restored=report["print_queues_restored"],
                usb_printer_restored=report["usb_printer_restored"],
            )
        finally:
            if helper_started and os.path.lexists(document_path):
                document_path.unlink()
            if cancel_marker_owned and os.path.lexists(cancel_path):
                cancel_path.unlink()

    @staticmethod
    def _parse_failure_phase(payload: bytes) -> str:
        try:
            report = json.loads(payload.decode("ascii"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return "unknown"
        if (
            isinstance(report, dict)
            and set(report) == {"schema", "status", "phase"}
            and report["schema"] == 1
            and report["status"] == "failed"
            and report["phase"] in _FAILURE_PHASES
        ):
            return report["phase"]
        return "unknown"

    @staticmethod
    def _parse_report(payload: bytes) -> dict[str, object]:
        try:
            report = json.loads(payload.decode("ascii"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise AcquisitionIntegrityError("invalid scanner helper report") from error
        expected_keys = {
            "schema",
            "status",
            "document",
            "document_bytes",
            "raster_bytes_received",
            "acquisition_completed",
            "cleanup_succeeded",
            "print_queues_restored",
            "usb_printer_restored",
        }
        if not isinstance(report, dict) or set(report) != expected_keys:
            raise AcquisitionIntegrityError("invalid scanner helper report")
        if report["schema"] != 1 or report["status"] != "complete":
            raise AcquisitionIntegrityError("scanner helper did not complete")
        if not isinstance(report["document"], str):
            raise AcquisitionIntegrityError("invalid scanner helper artifact")
        for key in ("document_bytes", "raster_bytes_received"):
            if type(report[key]) is not int or report[key] <= 0:
                raise AcquisitionIntegrityError("invalid scanner helper byte count")
        for key in (
            "acquisition_completed",
            "cleanup_succeeded",
            "print_queues_restored",
            "usb_printer_restored",
        ):
            if report[key] is not True:
                raise AcquisitionIntegrityError("scanner helper cleanup was not confirmed")
        return report

    def _read_private_document(self, path: Path, expected_size: object) -> bytes:
        if type(expected_size) is not int or not 0 < expected_size <= self._max_document_bytes:
            raise AcquisitionIntegrityError("invalid scanner result size")
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            information = os.fstat(descriptor)
            if not stat.S_ISREG(information.st_mode) or information.st_size != expected_size:
                raise AcquisitionIntegrityError("scanner result metadata mismatch")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                document = stream.read(self._max_document_bytes + 1)
        finally:
            os.close(descriptor)
        if len(document) != expected_size:
            raise AcquisitionIntegrityError("scanner result length mismatch")
        return document


class Rgb600PrivilegedHelperBoundary(PrivilegedHelperBoundary):
    """Unprivileged boundary with no caller-selectable RGB600 contract fields."""

    def __init__(
        self,
        *,
        state_directory: Path = Path("/run/cm205b-airscan"),
        probe_identity: Callable[[], UsbDeviceIdentity] | None = None,
        run_command: Callable[[tuple[str, ...]], subprocess.CompletedProcess[bytes]] = _run_helper,
    ) -> None:
        super().__init__(
            state_directory=state_directory,
            probe_identity=probe_identity,
            run_command=run_command,
            helper_command=RGB600_HELPER_COMMAND,
            artifact_name="scan-600.jpg",
            expected_raster_bytes=RGB600_A4_CONTRACT.expected_raster_bytes,
            max_document_bytes=MAX_RGB600_DOCUMENT_BYTES,
        )


class NativeRgb600HelperSource:
    """Use the existing no-argument helper with a bounded eSCL selection on stdin."""

    def __init__(
        self,
        *,
        state_directory: Path,
        probe_identity: Callable[[], UsbDeviceIdentity] | None = None,
        run_command: Callable[
            [tuple[str, ...], bytes], subprocess.CompletedProcess[bytes]
        ] = _run_helper,
    ) -> None:
        self._directory = state_directory
        self._probe_identity = probe_identity
        self._run_command = run_command

    def scan_region(self, region: ScanRegion, *, cancel_requested: Callable[[], bool]) -> bytes:
        plan = plan_native_rgb600(region)
        if plan is None:
            raise AcquisitionIntegrityError(
                "RGB600 selection is not eligible for native acquisition"
            )
        boundary = PrivilegedHelperBoundary(
            state_directory=self._directory,
            probe_identity=self._probe_identity,
            run_command=lambda command: self._run_command(command, native_request(region)),
            helper_command=RGB600_HELPER_COMMAND,
            artifact_name="scan-600.jpg",
            expected_raster_bytes=plan.expected_raster_bytes,
            max_document_bytes=MAX_RGB600_DOCUMENT_BYTES,
        )
        if boundary.probe_identity() != CM205B_IDENTITY:
            raise UnsupportedScannerError("unsupported scanner; expected USB 0550:00ff")
        result = boundary.acquire_rgb600_a4_jpeg(cancel_requested=cancel_requested)
        return validated_physical_document(result, expected_raster_bytes=plan.expected_raster_bytes)
