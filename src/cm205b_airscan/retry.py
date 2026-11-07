"""Bounded retry policy for a fully restored temporary scanner-busy result."""

from __future__ import annotations

import time
from collections.abc import Callable

from .physical import (
    PhysicalAcquisitionBoundary,
    PhysicalAcquisitionResult,
    TemporaryScannerBusy,
    UsbDeviceIdentity,
)
from .source import ScanSourceCancelled


def _not_cancelled() -> bool:
    return False


class RetryingPhysicalBoundary:
    def __init__(
        self,
        *,
        boundary: PhysicalAcquisitionBoundary,
        delay: Callable[[float], None] = time.sleep,
    ) -> None:
        self._boundary = boundary
        self._delay = delay

    def probe_identity(self) -> UsbDeviceIdentity:
        return self._boundary.probe_identity()

    def acquire_rgb300_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool] = _not_cancelled
    ) -> PhysicalAcquisitionResult:
        return self._acquire(
            operation=self._boundary.acquire_rgb300_a4_jpeg,
            cancel_requested=cancel_requested,
        )

    def acquire_rgb300_preview_jpeg(
        self, *, cancel_requested: Callable[[], bool] = _not_cancelled
    ) -> PhysicalAcquisitionResult:
        operation = getattr(self._boundary, "acquire_rgb300_preview_jpeg", None)
        if operation is None:
            raise AttributeError("preview acquisition is unavailable")
        return self._acquire(
            operation=operation,
            cancel_requested=cancel_requested,
        )

    def acquire_greyscale300_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool] = _not_cancelled
    ) -> PhysicalAcquisitionResult:
        operation = getattr(self._boundary, "acquire_greyscale300_a4_jpeg", None)
        if operation is None:
            raise AttributeError("greyscale acquisition is unavailable")
        return self._acquire(
            operation=operation,
            cancel_requested=cancel_requested,
        )

    def acquire_rgb600_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool] = _not_cancelled
    ) -> PhysicalAcquisitionResult:
        operation = getattr(self._boundary, "acquire_rgb600_a4_jpeg", None)
        if operation is None:
            raise AttributeError("RGB600 acquisition is unavailable")
        return self._acquire(
            operation=operation,
            cancel_requested=cancel_requested,
        )

    def _acquire(
        self,
        *,
        operation: Callable[..., PhysicalAcquisitionResult],
        cancel_requested: Callable[[], bool],
    ) -> PhysicalAcquisitionResult:
        if cancel_requested():
            raise ScanSourceCancelled("scan cancellation completed")
        try:
            if cancel_requested is _not_cancelled:
                return operation()
            return operation(cancel_requested=cancel_requested)
        except TemporaryScannerBusy:
            self._delay(30)
            if cancel_requested():
                raise ScanSourceCancelled("scan cancellation completed")
            if cancel_requested is _not_cancelled:
                return operation()
            return operation(cancel_requested=cancel_requested)
