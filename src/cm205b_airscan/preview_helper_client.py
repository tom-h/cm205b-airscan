"""Unprivileged client for the fixed physical preview helper."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

from .contract import RGB300_PREVIEW_CONTRACT
from .helper_client import PrivilegedHelperBoundary, _not_cancelled, _run_helper
from .physical import PhysicalAcquisitionResult, UsbDeviceIdentity
from .preview import MAX_PREVIEW_JPEG_BYTES

PREVIEW_HELPER_COMMAND = (
    "/usr/bin/sudo",
    "-n",
    "/usr/local/libexec/cm205b-airscan-preview-acquire",
)


class PrivilegedPreviewHelperBoundary:
    def __init__(
        self,
        *,
        state_directory: Path = Path("/run/cm205b-airscan"),
        probe_identity: Callable[[], UsbDeviceIdentity] | None = None,
        run_command: Callable[[tuple[str, ...]], subprocess.CompletedProcess[bytes]] = _run_helper,
    ) -> None:
        self._boundary = PrivilegedHelperBoundary(
            state_directory=state_directory,
            probe_identity=probe_identity,
            run_command=run_command,
            helper_command=PREVIEW_HELPER_COMMAND,
            artifact_name="preview.jpg",
            expected_raster_bytes=RGB300_PREVIEW_CONTRACT.expected_raster_bytes,
            max_document_bytes=MAX_PREVIEW_JPEG_BYTES,
        )

    def probe_identity(self) -> UsbDeviceIdentity:
        return self._boundary.probe_identity()

    def acquire_rgb300_preview_jpeg(
        self, *, cancel_requested: Callable[[], bool] = _not_cancelled
    ) -> PhysicalAcquisitionResult:
        return self._boundary._acquire(cancel_requested=cancel_requested)
