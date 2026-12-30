"""Fixed acquisition setup and private result publication for privileged helpers."""

from __future__ import annotations

import json
import os
import pwd
import stat
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import BinaryIO, Protocol

from .acquisition import (
    Greyscale300A4Acquisition,
    Rgb300A4Acquisition,
    Rgb300PreviewAcquisition,
    Rgb600A4Acquisition,
    _RecordedRasterAcquisition,
)
from .contract import (
    GREYSCALE300_A4_CONTRACT,
    RGB300_A4_CONTRACT,
    RGB300_PREVIEW_CONTRACT,
    RGB600_A4_CONTRACT,
)
from .coordinator import CM205B_IDENTITY, PRINT_QUEUES, CoordinatedPhysicalBoundary
from .linux import LinuxCoordinatedHost, LinuxHostPaths
from .native_rgb600 import OPT_IN, NativeRgb600Plan, plan_native_rgb600, read_native_request
from .physical import (
    AcquisitionIntegrityError,
    PhysicalGreyscale300A4Source,
    PhysicalRgb300A4Source,
    PhysicalRgb600A4Source,
    UnsupportedScannerError,
    validated_physical_document,
)
from .preview import (
    MAX_PREVIEW_JPEG_BYTES,
    PhysicalRgb300PreviewSource,
    PillowRgb300PreviewEncoder,
)
from .raster import (
    MAX_JPEG_BYTES,
    MAX_RGB600_DOCUMENT_BYTES,
    PillowGreyscale300A4Encoder,
    PillowRgb300A4Encoder,
    PillowRgb600A4Encoder,
    encode_native_rgb600_jpeg,
)
from .retry import RetryingPhysicalBoundary
from .source import ScanSourceCancelled
from .usb import LibusbScannerTransport


class DocumentSource(Protocol):
    def scan(self, *, cancel_requested: Callable[[], bool]) -> bytes: ...


_MODES = {
    "rgb300": (RGB300_A4_CONTRACT, "scan.jpg", MAX_JPEG_BYTES, PhysicalRgb300A4Source),
    "preview": (
        RGB300_PREVIEW_CONTRACT,
        "preview.jpg",
        MAX_PREVIEW_JPEG_BYTES,
        PhysicalRgb300PreviewSource,
    ),
    "gray300": (
        GREYSCALE300_A4_CONTRACT,
        "scan-gray.jpg",
        MAX_JPEG_BYTES,
        PhysicalGreyscale300A4Source,
    ),
    "rgb600": (
        RGB600_A4_CONTRACT,
        "scan-600.jpg",
        MAX_RGB600_DOCUMENT_BYTES,
        PhysicalRgb600A4Source,
    ),
}


def _physical_source(
    kind: str = "rgb300",
    *,
    print_queues: tuple[str, ...] = PRINT_QUEUES,
    scanner_lock: Path = LinuxHostPaths().scanner_lock,
) -> DocumentSource:
    boundary = RetryingPhysicalBoundary(
        boundary=CoordinatedPhysicalBoundary(
            host=LinuxCoordinatedHost(
                allowed_queues=print_queues,
                paths=LinuxHostPaths(scanner_lock=scanner_lock),
            ),
            print_queues=print_queues,
            acquisition=Rgb300A4Acquisition(
                transport_factory=LibusbScannerTransport, encoder=PillowRgb300A4Encoder()
            ),
            preview_acquisition=Rgb300PreviewAcquisition(
                transport_factory=LibusbScannerTransport, encoder=PillowRgb300PreviewEncoder()
            ),
            greyscale_acquisition=Greyscale300A4Acquisition(
                transport_factory=LibusbScannerTransport, encoder=PillowGreyscale300A4Encoder()
            ),
            rgb600_acquisition=Rgb600A4Acquisition(
                # Read-ahead leaves the following RGB600 session stale on this device.
                transport_factory=lambda: LibusbScannerTransport(read_ahead=False),
                encoder=PillowRgb600A4Encoder(),
            ),
        )
    )
    return _MODES[kind][3](boundary=boundary)


class _NativeRgb600Source:
    def __init__(
        self, plan: NativeRgb600Plan, *, print_queues: tuple[str, ...], scanner_lock: Path
    ) -> None:
        self._plan = plan
        self._boundary = CoordinatedPhysicalBoundary(
            host=LinuxCoordinatedHost(
                allowed_queues=print_queues, paths=LinuxHostPaths(scanner_lock=scanner_lock)
            ),
            print_queues=print_queues,
            acquisition=None,
        )

    def scan(self, *, cancel_requested: Callable[[], bool]) -> bytes:
        if cancel_requested():
            raise ScanSourceCancelled("scan cancellation completed")
        if self._boundary.probe_identity() != CM205B_IDENTITY:
            raise UnsupportedScannerError("unsupported scanner; expected USB 0550:00ff")

        def observe(event: dict[str, object]) -> None:
            if event["cleanup_recovery"] and event["cleanup_succeeded"]:
                raise AcquisitionIntegrityError("native scan required unlock recovery")

        acquisition = _RecordedRasterAcquisition(
            contract=self._plan,
            transport_factory=lambda: LibusbScannerTransport(read_ahead=False),
            encode=lambda raster: encode_native_rgb600_jpeg(raster, self._plan),
            drain_on_cancel=True,
            overrun_drain_reference=RGB600_A4_CONTRACT,
            diagnostic_observer=observe,
        )
        result = self._boundary.acquire_native_rgb600(
            self._plan, operation=acquisition.acquire, cancel_requested=cancel_requested
        )
        return validated_physical_document(
            result, expected_raster_bytes=self._plan.expected_raster_bytes
        )


def _service_owner() -> tuple[int, int]:
    account = pwd.getpwnam("cm205b-scan")
    return account.pw_uid, account.pw_gid


def _emit(output: BinaryIO, report: dict[str, object]) -> None:
    output.write(json.dumps(report, sort_keys=True).encode("ascii") + b"\n")
    output.flush()


def run_helper(
    *,
    argv: Sequence[str],
    state_directory: Path = Path("/run/cm205b-airscan"),
    output: BinaryIO,
    effective_uid: Callable[[], int] = os.geteuid,
    owner: Callable[[], tuple[int, int]] = _service_owner,
    source_factory: Callable[[], DocumentSource] = _physical_source,
    artifact_name: str = "scan.jpg",
    expected_raster_bytes: int = RGB300_A4_CONTRACT.expected_raster_bytes,
    max_document_bytes: int = MAX_JPEG_BYTES,
) -> int:
    if (
        argv
        or effective_uid() != 0
        or artifact_name not in {"scan.jpg", "scan-gray.jpg", "preview.jpg", "scan-600.jpg"}
        or not 0 < expected_raster_bytes <= 128 * 1024 * 1024
        or not 0 < max_document_bytes <= MAX_RGB600_DOCUMENT_BYTES
    ):
        _emit(output, {"schema": 1, "status": "failed"})
        return 64

    artifact = state_directory / artifact_name
    partial = state_directory / f"{artifact_name}.partial"
    cancel_marker = state_directory / "cancel.request"
    partial_owned = False
    artifact_owned = False
    phase = "preflight"

    def cancel_requested() -> bool:
        try:
            marker = cancel_marker.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(marker.st_mode) or marker.st_size != 0:
            raise RuntimeError("invalid cancellation marker")
        return True

    try:
        directory_info = state_directory.lstat()
        if not stat.S_ISDIR(directory_info.st_mode):
            raise RuntimeError("invalid scanner runtime directory")
        if os.path.lexists(artifact) or os.path.lexists(partial):
            raise RuntimeError("scanner runtime directory requires recovery")

        phase = "acquisition"
        document = source_factory().scan(cancel_requested=cancel_requested)
        phase = "document-validation"
        if (
            not 4 <= len(document) <= max_document_bytes
            or not document.startswith(b"\xff\xd8")
            or not document.endswith(b"\xff\xd9")
        ):
            raise RuntimeError("encoder returned an invalid bounded JPEG")
        phase = "publication"
        descriptor = os.open(
            partial,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o640,
        )
        partial_owned = True
        try:
            with os.fdopen(descriptor, "wb", closefd=False) as stream:
                stream.write(document)
                stream.flush()
                os.fsync(stream.fileno())
            uid, gid = owner()
            os.fchown(descriptor, uid, gid)
            os.fchmod(descriptor, 0o640)
        finally:
            os.close(descriptor)

        os.link(partial, artifact)
        artifact_owned = True
        partial.unlink()
        partial_owned = False
        _emit(
            output,
            {
                "schema": 1,
                "status": "complete",
                "document": artifact.name,
                "document_bytes": len(document),
                "raster_bytes_received": expected_raster_bytes,
                "acquisition_completed": True,
                "cleanup_succeeded": True,
                "print_queues_restored": True,
                "usb_printer_restored": True,
            },
        )
        return 0
    except Exception:
        if artifact_owned and os.path.lexists(artifact):
            artifact.unlink()
        if partial_owned and os.path.lexists(partial):
            partial.unlink()
        _emit(output, {"schema": 1, "status": "failed", "phase": phase})
        return 1
    finally:
        if os.path.lexists(cancel_marker):
            cancel_marker.unlink()


def run_mode_helper(
    kind: str,
    *,
    argv: Sequence[str],
    output: BinaryIO,
    config_loader: Callable[[], dict] | None = None,
    request_fd: int | None = None,
) -> int:
    """Select an approved fixed mode; installed RGB600 may accept a bounded region request."""
    if argv or kind not in _MODES:
        _emit(output, {"schema": 1, "status": "failed"})
        return 64
    try:
        config = config_loader() if config_loader is not None else None
        queues = tuple(config["queues"]) if config is not None else PRINT_QUEUES
        lock = Path(config["lock"]) if config is not None else LinuxHostPaths().scanner_lock
        account = pwd.getpwnam(config["account"]) if config is not None else None

        def owner() -> tuple[int, int]:
            return _service_owner() if account is None else (account.pw_uid, account.pw_gid)

        contract, artifact, ceiling, _ = _MODES[kind]
        region = (
            read_native_request(request_fd) if kind == "rgb600" and request_fd is not None else None
        )
        raster_bytes = contract.expected_raster_bytes
        if region is None:

            def source_factory() -> DocumentSource:
                return _physical_source(kind, print_queues=queues, scanner_lock=lock)
        else:
            if config is None or config.get(OPT_IN) is not True:
                raise ValueError("approximate RGB600 regions are disabled")
            plan = plan_native_rgb600(region)
            if plan is None:
                raise ValueError("RGB600 selection is not eligible for native acquisition")
            raster_bytes = plan.expected_raster_bytes

            def source_factory() -> DocumentSource:
                return _NativeRgb600Source(plan, print_queues=queues, scanner_lock=lock)

        return run_helper(
            argv=(),
            state_directory=Path(
                config["runtime"] if config is not None else "/run/cm205b-airscan"
            ),
            output=output,
            owner=owner,
            source_factory=source_factory,
            artifact_name=artifact,
            expected_raster_bytes=raster_bytes,
            max_document_bytes=ceiling,
        )
    except Exception:
        _emit(output, {"schema": 1, "status": "failed", "phase": "preflight"})
        return 1


def main() -> int:
    return run_mode_helper("rgb300", argv=sys.argv[1:], output=sys.stdout.buffer)


if __name__ == "__main__":
    raise SystemExit(main())
