"""Protocol-independent scan source boundary."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from .geometry import ScanRegion


class ScanSourceError(RuntimeError):
    """Expected source failure that is safe to expose only as a failed job."""


class ScanSourceBusy(ScanSourceError):
    """Temporary contention after which the same scan job may be retried."""

    health_state = "busy"


class ScanSourceCancelled(ScanSourceError):
    """Cancellation completed without a publishable document."""


class ScanSource(Protocol):
    def scan(self, *, cancel_requested: Callable[[], bool]) -> bytes: ...


class NativeRgb600ScanSource(Protocol):
    def scan_region(self, region: ScanRegion, *, cancel_requested: Callable[[], bool]) -> bytes: ...


class SyntheticScanSource:
    def __init__(self, *, jpeg: bytes) -> None:
        self._jpeg = jpeg
        self.scan_count = 0

    def scan(self, *, cancel_requested: Callable[[], bool] = lambda: False) -> bytes:
        if cancel_requested():
            raise ScanSourceError("scan was canceled")
        self.scan_count += 1
        from .raster import rgb300_a4_jpeg_with_density

        return rgb300_a4_jpeg_with_density(self._jpeg)
