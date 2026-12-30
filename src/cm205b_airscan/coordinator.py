"""Exclusive coordination of scanning with the existing print service."""

from __future__ import annotations

from collections.abc import Callable
from typing import ContextManager, Protocol

from .contract import (
    GREYSCALE300_A4_CONTRACT,
    RGB300_A4_CONTRACT,
    RGB300_PREVIEW_CONTRACT,
    RGB600_A4_CONTRACT,
)
from .native_rgb600 import NativeRgb600Plan
from .physical import (
    AcquiredDocument,
    AcquisitionIntegrityError,
    PhysicalAcquisitionResult,
    PrintingActive,
    UsbDeviceIdentity,
)
from .source import ScanSourceCancelled

PRINT_QUEUES = ("CM205b", "CM205b-Greyscale")
CM205B_IDENTITY = UsbDeviceIdentity(vendor_id=0x0550, product_id=0x00FF)


def _not_cancelled() -> bool:
    return False


class CoordinatedHost(Protocol):
    def probe_identity(self) -> UsbDeviceIdentity: ...

    def exclusive_scan(self) -> ContextManager[None]: ...

    def has_pending_print_jobs(self) -> bool: ...

    def queue_is_enabled(self, queue: str) -> bool: ...

    def disable_queue(self, queue: str) -> None: ...

    def enable_queue(self, queue: str) -> None: ...

    def bound_usb_printer_interface(self, identity: UsbDeviceIdentity) -> str | None: ...

    def unbind_usb_printer(self, interface: str) -> None: ...

    def bind_usb_printer(self, interface: str) -> None: ...

    def usb_printer_is_bound(self, interface: str) -> bool: ...


class AcquisitionOperation(Protocol):
    def acquire_rgb300_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool]
    ) -> AcquiredDocument: ...


class PreviewAcquisitionOperation(Protocol):
    def acquire_rgb300_preview_jpeg(
        self, *, cancel_requested: Callable[[], bool]
    ) -> AcquiredDocument: ...


class GreyscaleAcquisitionOperation(Protocol):
    def acquire_greyscale300_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool]
    ) -> AcquiredDocument: ...


class Rgb600AcquisitionOperation(Protocol):
    def acquire_rgb600_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool]
    ) -> AcquiredDocument: ...


class CoordinatedPhysicalBoundary:
    def __init__(
        self,
        *,
        host: CoordinatedHost,
        acquisition: AcquisitionOperation | None,
        preview_acquisition: PreviewAcquisitionOperation | None = None,
        greyscale_acquisition: GreyscaleAcquisitionOperation | None = None,
        rgb600_acquisition: Rgb600AcquisitionOperation | None = None,
        print_queues: tuple[str, ...] = PRINT_QUEUES,
    ) -> None:
        self._host = host
        self._acquisition = acquisition
        self._preview_acquisition = preview_acquisition
        self._greyscale_acquisition = greyscale_acquisition
        self._rgb600_acquisition = rgb600_acquisition
        self._print_queues = print_queues

    def probe_identity(self) -> UsbDeviceIdentity:
        return self._host.probe_identity()

    def acquire_rgb300_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool] = _not_cancelled
    ) -> PhysicalAcquisitionResult:
        if self._acquisition is None:
            raise AcquisitionIntegrityError("RGB300 acquisition is unavailable")
        return self._acquire(
            operation=self._acquisition.acquire_rgb300_a4_jpeg,
            expected_raster_bytes=RGB300_A4_CONTRACT.expected_raster_bytes,
            cancel_requested=cancel_requested,
        )

    def acquire_greyscale300_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool] = _not_cancelled
    ) -> PhysicalAcquisitionResult:
        if self._greyscale_acquisition is None:
            raise AcquisitionIntegrityError("greyscale acquisition is unavailable")
        return self._acquire(
            operation=self._greyscale_acquisition.acquire_greyscale300_a4_jpeg,
            expected_raster_bytes=GREYSCALE300_A4_CONTRACT.expected_raster_bytes,
            cancel_requested=cancel_requested,
        )

    def acquire_rgb300_preview_jpeg(
        self, *, cancel_requested: Callable[[], bool] = _not_cancelled
    ) -> PhysicalAcquisitionResult:
        if self._preview_acquisition is None:
            raise AcquisitionIntegrityError("preview acquisition is unavailable")
        return self._acquire(
            operation=self._preview_acquisition.acquire_rgb300_preview_jpeg,
            expected_raster_bytes=RGB300_PREVIEW_CONTRACT.expected_raster_bytes,
            cancel_requested=cancel_requested,
        )

    def acquire_rgb600_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool] = _not_cancelled
    ) -> PhysicalAcquisitionResult:
        if self._rgb600_acquisition is None:
            raise AcquisitionIntegrityError("RGB600 acquisition is unavailable")
        return self._acquire(
            operation=self._rgb600_acquisition.acquire_rgb600_a4_jpeg,
            expected_raster_bytes=RGB600_A4_CONTRACT.expected_raster_bytes,
            cancel_requested=cancel_requested,
        )

    def acquire_native_rgb600(
        self,
        plan: NativeRgb600Plan,
        *,
        operation: Callable[..., AcquiredDocument],
        cancel_requested: Callable[[], bool],
    ) -> PhysicalAcquisitionResult:
        return self._acquire(
            operation=operation,
            expected_raster_bytes=plan.expected_raster_bytes,
            cancel_requested=cancel_requested,
        )

    def _acquire(
        self,
        *,
        operation: Callable[..., AcquiredDocument],
        expected_raster_bytes: int,
        cancel_requested: Callable[[], bool],
    ) -> PhysicalAcquisitionResult:
        with self._host.exclusive_scan():
            if self._host.has_pending_print_jobs():
                raise PrintingActive("printing is active or queued")

            queue_states = {
                queue: self._host.queue_is_enabled(queue) for queue in self._print_queues
            }
            printer_interface = self._host.bound_usb_printer_interface(CM205B_IDENTITY)
            if printer_interface is None:
                raise AcquisitionIntegrityError(
                    "expected CM205b USB printer interface is not bound"
                )

            enabled_queues = [queue for queue, enabled in queue_states.items() if enabled]
            acquisition_error: Exception | None = None
            queues_to_restore: list[str] = []
            printer_rebind_needed = False
            cleanup_errors: list[str] = []
            try:
                for queue in enabled_queues:
                    queues_to_restore.append(queue)
                    self._host.disable_queue(queue)
                if self._host.has_pending_print_jobs():
                    raise PrintingActive("a print job arrived while preparing the scan")
                printer_rebind_needed = True
                self._host.unbind_usb_printer(printer_interface)
                if cancel_requested is _not_cancelled:
                    acquired = operation()
                else:
                    acquired = operation(cancel_requested=cancel_requested)
            except Exception as error:
                acquisition_error = error
            finally:
                if printer_rebind_needed:
                    try:
                        self._host.bind_usb_printer(printer_interface)
                    except Exception:
                        cleanup_errors.append("USB printer rebind")
                for queue in queues_to_restore:
                    try:
                        self._host.enable_queue(queue)
                    except Exception:
                        cleanup_errors.append(f"print queue restoration: {queue}")

                for queue, was_enabled in queue_states.items():
                    try:
                        restored = self._host.queue_is_enabled(queue) == was_enabled
                    except Exception:
                        restored = False
                    if not restored:
                        cleanup_errors.append(f"print queue state: {queue}")
                if printer_rebind_needed:
                    try:
                        printer_restored = self._host.usb_printer_is_bound(printer_interface)
                    except Exception:
                        printer_restored = False
                    if not printer_restored:
                        cleanup_errors.append("USB printer state")

            if cleanup_errors:
                raise AcquisitionIntegrityError("host restoration failed")

            if acquisition_error is not None:
                if isinstance(acquisition_error, ScanSourceCancelled):
                    raise acquisition_error
                if isinstance(acquisition_error, AcquisitionIntegrityError):
                    raise acquisition_error
                raise AcquisitionIntegrityError(
                    "physical acquisition failed"
                ) from acquisition_error

            return PhysicalAcquisitionResult(
                document=acquired.document,
                raster_bytes_received=acquired.raster_bytes_received,
                expected_raster_bytes=expected_raster_bytes,
                acquisition_completed=acquired.acquisition_completed,
                cleanup_succeeded=True,
                print_queues_restored=True,
                usb_printer_restored=True,
            )
