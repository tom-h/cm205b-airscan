"""Physical A4 acquisition boundaries for the supported CM205b."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from .contract import (
    GREYSCALE300_A4_CONTRACT,
    RGB300_A4_CONTRACT,
    RGB600_A4_CONTRACT,
)
from .source import ScanSourceBusy, ScanSourceError

CM205B_VENDOR_ID = 0x0550
CM205B_PRODUCT_ID = 0x00FF
RGB300_FULL_RASTER_BYTES = RGB300_A4_CONTRACT.expected_raster_bytes
GREYSCALE300_FULL_RASTER_BYTES = GREYSCALE300_A4_CONTRACT.expected_raster_bytes
RGB600_FULL_RASTER_BYTES = RGB600_A4_CONTRACT.expected_raster_bytes


@dataclass(frozen=True)
class UsbDeviceIdentity:
    vendor_id: int
    product_id: int


@dataclass(frozen=True)
class PhysicalAcquisitionResult:
    document: bytes
    raster_bytes_received: int
    expected_raster_bytes: int
    acquisition_completed: bool
    cleanup_succeeded: bool
    print_queues_restored: bool
    usb_printer_restored: bool


@dataclass(frozen=True)
class AcquiredDocument:
    document: bytes
    raster_bytes_received: int
    acquisition_completed: bool


class UnsupportedScannerError(ScanSourceError):
    pass


class AcquisitionIntegrityError(ScanSourceError):
    pass


class UsbBulkReadError(AcquisitionIntegrityError):
    """A failed synchronous bulk read; retain counts, never the received bytes."""

    TIMEOUT_CODE = -7  # LIBUSB_ERROR_TIMEOUT

    def __init__(self, code: int, received_bytes: int | None) -> None:
        super().__init__(f"USB bulk read failed ({code})")
        self.code = code
        self.received_bytes = received_bytes

    @property
    def timed_out(self) -> bool:
        return self.code == self.TIMEOUT_CODE


class EncodedDocumentLimitError(AcquisitionIntegrityError):
    """A bounded encoder rejected further output; contains no image information."""


class TemporaryScannerBusy(AcquisitionIntegrityError, ScanSourceBusy):
    pass


class ScannerOwnershipBusy(AcquisitionIntegrityError, ScanSourceBusy):
    health_state = "busy"


class PrintingActive(ScannerOwnershipBusy):
    health_state = "printing"


class PhysicalAcquisitionBoundary(Protocol):
    def probe_identity(self) -> UsbDeviceIdentity: ...

    def acquire_rgb300_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool]
    ) -> PhysicalAcquisitionResult: ...


class PhysicalGreyscaleAcquisitionBoundary(Protocol):
    def probe_identity(self) -> UsbDeviceIdentity: ...

    def acquire_greyscale300_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool]
    ) -> PhysicalAcquisitionResult: ...


class PhysicalRgb600AcquisitionBoundary(Protocol):
    def probe_identity(self) -> UsbDeviceIdentity: ...

    def acquire_rgb600_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool]
    ) -> PhysicalAcquisitionResult: ...


def _not_cancelled() -> bool:
    return False


def validated_physical_document(
    result: PhysicalAcquisitionResult, *, expected_raster_bytes: int, preview: bool = False
) -> bytes:
    """Return a document only after restoration and its fixed raster contract pass."""
    if not result.acquisition_completed:
        raise AcquisitionIntegrityError(
            "incomplete physical preview" if preview else "incomplete physical acquisition"
        )
    if not result.cleanup_succeeded:
        raise AcquisitionIntegrityError(
            "physical preview cleanup failed" if preview else "physical acquisition cleanup failed"
        )
    if not result.print_queues_restored:
        raise AcquisitionIntegrityError("print queues were not restored")
    if not result.usb_printer_restored:
        raise AcquisitionIntegrityError("USB printer interface was not restored")
    if (
        result.expected_raster_bytes != expected_raster_bytes
        or result.raster_bytes_received != expected_raster_bytes
    ):
        raise AcquisitionIntegrityError(
            "physical preview raster byte mismatch"
            if preview
            else "physical raster byte count mismatch"
        )
    return result.document


class PhysicalRgb300A4Source:
    def __init__(self, *, boundary: PhysicalAcquisitionBoundary) -> None:
        self._boundary = boundary

    def scan(self, *, cancel_requested: Callable[[], bool] = _not_cancelled) -> bytes:
        identity = self._boundary.probe_identity()
        if identity.vendor_id != CM205B_VENDOR_ID or identity.product_id != CM205B_PRODUCT_ID:
            raise UnsupportedScannerError("unsupported scanner; expected USB 0550:00ff")
        if cancel_requested is _not_cancelled:
            result = self._boundary.acquire_rgb300_a4_jpeg()
        else:
            result = self._boundary.acquire_rgb300_a4_jpeg(cancel_requested=cancel_requested)
        return validated_physical_document(result, expected_raster_bytes=RGB300_FULL_RASTER_BYTES)


class PhysicalGreyscale300A4Source:
    def __init__(self, *, boundary: PhysicalGreyscaleAcquisitionBoundary) -> None:
        self._boundary = boundary

    def scan(self, *, cancel_requested: Callable[[], bool] = _not_cancelled) -> bytes:
        identity = self._boundary.probe_identity()
        if identity.vendor_id != CM205B_VENDOR_ID or identity.product_id != CM205B_PRODUCT_ID:
            raise UnsupportedScannerError("unsupported scanner; expected USB 0550:00ff")
        if cancel_requested is _not_cancelled:
            result = self._boundary.acquire_greyscale300_a4_jpeg()
        else:
            result = self._boundary.acquire_greyscale300_a4_jpeg(cancel_requested=cancel_requested)
        return validated_physical_document(
            result, expected_raster_bytes=GREYSCALE300_FULL_RASTER_BYTES
        )


class PhysicalRgb600A4Source:
    def __init__(self, *, boundary: PhysicalRgb600AcquisitionBoundary) -> None:
        self._boundary = boundary

    def scan(self, *, cancel_requested: Callable[[], bool] = _not_cancelled) -> bytes:
        identity = self._boundary.probe_identity()
        if identity.vendor_id != CM205B_VENDOR_ID or identity.product_id != CM205B_PRODUCT_ID:
            raise UnsupportedScannerError("unsupported scanner; expected USB 0550:00ff")
        if cancel_requested is _not_cancelled:
            result = self._boundary.acquire_rgb600_a4_jpeg()
        else:
            result = self._boundary.acquire_rgb600_a4_jpeg(cancel_requested=cancel_requested)
        return validated_physical_document(result, expected_raster_bytes=RGB600_FULL_RASTER_BYTES)
