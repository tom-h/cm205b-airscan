"""Bounded USB acquisition for exact recorded CM205b raster contracts."""

from __future__ import annotations

import signal
import time
from collections.abc import Callable
from typing import Protocol

from .contract import (
    GREYSCALE300_A4_CONTRACT,
    RGB300_A4_CONTRACT,
    RGB300_PREVIEW_CONTRACT,
    RGB600_A4_CONTRACT,
    RecordedRasterContract,
)
from .native_rgb600 import NativeRgb600Plan
from .physical import (
    AcquiredDocument,
    AcquisitionIntegrityError,
    TemporaryScannerBusy,
    UsbBulkReadError,
)
from .source import ScanSourceCancelled

MAX_BAND_BYTES = 1024 * 1024


class ScannerTransport(Protocol):
    """Writes quiesce reads; the caller marks and ends streamed responses."""

    def open(self) -> None: ...

    def write(self, payload: bytes, *, stream_response: bool = False) -> None: ...

    def read(self, length: int) -> bytes: ...

    def stop_read_stream(self) -> None: ...

    def close(self) -> None: ...


class Rgb300A4Encoder(Protocol):
    def encode_rgb300_a4(self, raster: bytes | bytearray) -> bytes: ...


class Rgb300PreviewEncoder(Protocol):
    def encode_rgb300_preview(self, raster: bytes | bytearray) -> bytes: ...


class Greyscale300A4Encoder(Protocol):
    def encode_greyscale300_a4(self, raster: bytes | bytearray) -> bytes: ...


class Rgb600A4Encoder(Protocol):
    def encode_rgb600_a4(self, raster: bytes | bytearray) -> bytes: ...


class AcquisitionGuard(Protocol):
    def __enter__(self): ...
    def protect_cleanup(self) -> None: ...
    def __exit__(self, *args) -> None: ...


class SignalAcquisitionGuard:
    max_seconds = 180
    _signals = (signal.SIGALRM, signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

    def __init__(self, seconds: int) -> None:
        if not 0 < seconds <= self.max_seconds:
            raise ValueError("acquisition deadline exceeds policy")
        self._seconds = seconds
        self._previous: dict[signal.Signals, object] = {}

    def __enter__(self):
        if signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0):
            raise AcquisitionIntegrityError("an existing process deadline prevents acquisition")
        self._previous = {signum: signal.getsignal(signum) for signum in self._signals}
        try:
            for signum in self._signals:
                signal.signal(signum, self._interrupted)
            signal.alarm(self._seconds)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    @staticmethod
    def _interrupted(signum, _frame) -> None:
        raise TimeoutError(f"acquisition interrupted by signal {signum}")

    def protect_cleanup(self) -> None:
        signal.alarm(0)
        for signum in self._signals:
            signal.signal(signum, signal.SIG_IGN)

    def __exit__(self, *args) -> None:
        signal.alarm(0)
        for signum, handler in self._previous.items():
            signal.signal(signum, handler)


class _RecordedRasterAcquisition:
    def __init__(
        self,
        *,
        contract: RecordedRasterContract | NativeRgb600Plan,
        transport_factory: Callable[[], ScannerTransport],
        encode: Callable[[bytes | bytearray], bytes],
        guard_factory: Callable[[int], AcquisitionGuard] = SignalAcquisitionGuard,
        diagnostic_observer: Callable[[dict[str, object]], None] | None = None,
        lock_attempts: int = 1,
        lock_retry_seconds: float = 2.0,
        lock_retry_delay: Callable[[float], None] = time.sleep,
        raster_factory: Callable = bytearray,
        drain_on_output_limit: bool = False,
        drain_on_cancel: bool = False,
        overrun_drain_reference: RecordedRasterContract | None = None,
    ) -> None:
        if not 1 <= lock_attempts <= 10 or not 0 < lock_retry_seconds <= 2.0:
            raise ValueError("lock retry policy exceeds recorded bounds")
        self._contract = contract
        self._transport_factory = transport_factory
        self._encode = encode
        self._guard_factory = guard_factory
        self._diagnostic_observer = diagnostic_observer
        self._lock_attempts = lock_attempts
        self._lock_retry_seconds = lock_retry_seconds
        self._lock_retry_delay = lock_retry_delay
        self._raster_factory = raster_factory
        self._drain_on_output_limit = drain_on_output_limit
        self._drain_on_cancel = drain_on_cancel
        if overrun_drain_reference is not None and (
            overrun_drain_reference not in (RGB300_A4_CONTRACT, RGB600_A4_CONTRACT)
            or contract.expected_raster_bytes >= overrun_drain_reference.expected_raster_bytes
            or contract.deadline_seconds != overrun_drain_reference.deadline_seconds
        ):
            raise ValueError("overrun discard requires a larger recorded reference")
        self._overrun_drain_reference = overrun_drain_reference

    def acquire(self, *, cancel_requested: Callable[[], bool] = lambda: False) -> AcquiredDocument:
        settings = self._contract.settings_packet()
        transport = self._transport_factory()
        raster = self._raster_factory()
        band_count = 0
        overrun = False
        locked = False
        scan_started = False
        completed = False
        operation_error: Exception | None = None
        cleanup_errors: list[str] = []
        phase = "preflight"
        lock_status: int | None = None
        settings_status: int | None = None
        terminal_status: int | None = None
        unlock_status: int | None = None
        recovery_abort_status: int | None = None
        recovery_unlock_status: int | None = None
        cleanup_recovery: str | None = None
        unlock_failure: str | None = None
        stream_stage = "header"
        stream_expected = stream_received = 0
        stream_reason: str | None = None
        stream_failure: dict[str, object] | None = None
        guard = self._guard_factory(self._contract.deadline_seconds)

        def check_canceled() -> None:
            nonlocal raster, operation_error
            if cancel_requested():
                if self._drain_on_cancel and scan_started and settings_status == 0:
                    if not isinstance(raster, _DiscardRaster):
                        received = len(raster)
                        if hasattr(raster, "discard"):
                            raster.discard()
                        raster = _DiscardRaster(received)
                    if operation_error is None:
                        operation_error = ScanSourceCancelled("scan cancellation completed")
                    return
                raise ScanSourceCancelled("scan cancellation completed")

        def exact(length: int) -> bytes:
            nonlocal stream_expected, stream_received, stream_reason
            value = bytearray()
            track = self._diagnostic_observer is not None and phase == "raster-stream"
            if track:
                stream_expected, stream_received = length, 0
            while len(value) < length:
                chunk = transport.read(length - len(value))
                if not chunk or len(chunk) > length - len(value):
                    if track:
                        stream_reason = "overlong-read" if chunk else "empty-read"
                    raise AcquisitionIntegrityError("invalid or zero-length USB read")
                value.extend(chunk)
                if track:
                    stream_received = len(value)
            return bytes(value)

        def header() -> bytes:
            nonlocal stream_reason
            value = exact(8)
            if value[0] not in (ord("S"), ord("D")):
                stream_reason = "unexpected-response"
                raise AcquisitionIntegrityError("unexpected USB response type")
            return value

        def status_code() -> int:
            value = header()
            if value[0] != ord("S"):
                raise AcquisitionIntegrityError("expected USB status response")
            return value[1]

        def write(payload: bytes) -> None:
            if payload not in (b"L\0\0\0", b"A\0\0\0", b"U\0\0\0", settings):
                raise AcquisitionIntegrityError("USB command is outside the allowlist")
            transport.write(payload, stream_response=payload == settings)

        guard.__enter__()
        try:
            check_canceled()
            phase = "transport-open"
            transport.open()
            phase = "scanner-lock"
            for attempt in range(self._lock_attempts):
                write(b"L\0\0\0")
                lock_status = status_code()
                if lock_status not in (1, 2, 3):
                    break
                if attempt + 1 == self._lock_attempts:
                    raise TemporaryScannerBusy("scanner is temporarily busy")
                self._lock_retry_delay(self._lock_retry_seconds)
                check_canceled()
            if lock_status != 0:
                raise AcquisitionIntegrityError("scanner lock was not granted")
            locked = True
            check_canceled()

            # A failed write or response can still leave the mechanism moving.
            scan_started = True
            phase = "settings"
            write(settings)
            settings_status = status_code()
            if settings_status != 0:
                raise AcquisitionIntegrityError("scanner rejected recorded settings")
            check_canceled()

            phase = "raster-stream"
            while True:
                check_canceled()
                stream_stage = "header"
                response = header()
                if response[0] == ord("S"):
                    transport.stop_read_stream()
                    terminal_status = response[1]
                    if terminal_status != 0:
                        stream_reason = "device-status"
                        raise AcquisitionIntegrityError("scan ended with a nonzero device status")
                    completed = True
                    break

                band_length = int.from_bytes(response[1:5], "little")
                if not 0 < band_length <= MAX_BAND_BYTES:
                    stream_reason = "invalid-band-length"
                    raise AcquisitionIntegrityError("invalid USB data-band length")
                byte_limit = self._contract.expected_raster_bytes
                band_limit = self._contract.max_bands
                next_bytes = len(raster) + band_length
                reference = self._overrun_drain_reference
                if reference is not None and (overrun or next_bytes > byte_limit):
                    if not overrun:
                        overrun = True
                        received = len(raster)
                        if hasattr(raster, "discard"):
                            raster.discard()
                        raster = _DiscardRaster(received)
                        operation_error = AcquisitionIntegrityError("experimental raster overrun")
                    byte_limit = reference.expected_raster_bytes
                    band_limit = reference.max_bands
                if next_bytes > byte_limit or band_count >= band_limit:
                    stream_reason = "raster-limit"
                    raise AcquisitionIntegrityError(
                        "scan exceeded the recorded raster or band limit"
                    )
                from .physical import EncodedDocumentLimitError

                received_before = len(raster)
                stream_stage = "band"
                band = exact(band_length)
                stream_stage = "raster"
                try:
                    raster.extend(band)
                except EncodedDocumentLimitError as error:
                    if not self._drain_on_output_limit:
                        raise
                    # Retain the failure, discard pixels and consume only the
                    # already requested, exactly bounded raster to terminal status.
                    # No new command or retry is introduced; no document can publish.
                    operation_error = error
                    if hasattr(raster, "discard"):
                        raster.discard()
                    raster = _DiscardRaster(received_before + band_length)
                del band
                band_count += 1
                check_canceled()

            phase = "raster-validation"
            if not overrun and len(raster) != self._contract.expected_raster_bytes:
                raise AcquisitionIntegrityError("physical raster byte count mismatch")
        except Exception as error:
            operation_error = error
            if phase == "raster-stream" and self._diagnostic_observer is not None:
                # Snapshot before any abort/unlock reads overwrite the counters.
                stream_failure = {
                    "stage": stream_stage,
                    "reason": stream_reason
                    or ("interrupted" if isinstance(error, TimeoutError) else "stream-error"),
                    "expected_bytes": stream_expected,
                    "received_bytes": stream_received,
                }
                if isinstance(error, UsbBulkReadError):
                    stream_failure["reason"] = (
                        "usb-timeout" if error.timed_out else "usb-read-error"
                    )
                    stream_failure["usb_code"] = error.code
                    if error.received_bytes is not None:
                        stream_failure["received_bytes"] = stream_received + error.received_bytes
        finally:
            try:
                guard.protect_cleanup()
            except Exception:
                cleanup_errors.append("protect USB cleanup")
            if scan_started and not completed:
                try:
                    write(b"A\0\0\0")
                    if status_code() != 0:
                        raise AcquisitionIntegrityError("scanner abort was not confirmed")
                except Exception:
                    cleanup_errors.append("scanner abort")
            if locked:
                unlock_failed = False
                try:
                    write(b"U\0\0\0")
                except Exception:
                    unlock_failed = True
                    unlock_failure = "command"
                if not unlock_failed:
                    try:
                        unlock_status = status_code()
                    except Exception:
                        unlock_failed = True
                        unlock_failure = "response"
                    else:
                        if unlock_status != 0:
                            unlock_failed = True
                            unlock_failure = "status"
                if unlock_failed and completed:
                    cleanup_recovery = "completed_scan_abort_unlock"
                    try:
                        write(b"A\0\0\0")
                        recovery_abort_status = status_code()
                        if recovery_abort_status != 0:
                            raise AcquisitionIntegrityError(
                                "completed-scan recovery abort was not confirmed"
                            )
                        write(b"U\0\0\0")
                        recovery_unlock_status = status_code()
                        if recovery_unlock_status != 0:
                            raise AcquisitionIntegrityError(
                                "completed-scan recovery unlock was not confirmed"
                            )
                    except Exception:
                        cleanup_errors.append("scanner unlock")
                elif unlock_failed:
                    cleanup_errors.append("scanner unlock")
            try:
                transport.close()
            except Exception:
                cleanup_errors.append("USB transport close")
            try:
                guard.__exit__(None, None, None)
            except Exception:
                cleanup_errors.append("restore process deadline state")

        if self._diagnostic_observer is not None:
            self._diagnostic_observer(
                {
                    "phase": (
                        "cleanup"
                        if cleanup_errors
                        else phase
                        if operation_error is not None
                        else "complete"
                    ),
                    "lock_status": lock_status,
                    "settings_status": settings_status,
                    "terminal_status": terminal_status,
                    "unlock_status": unlock_status,
                    "recovery_abort_status": recovery_abort_status,
                    "recovery_unlock_status": recovery_unlock_status,
                    "cleanup_recovery": cleanup_recovery,
                    "unlock_failure": unlock_failure,
                    **({"oversized_response": overrun} if self._overrun_drain_reference else {}),
                    **({"stream_failure": stream_failure} if stream_failure is not None else {}),
                    "band_count": band_count,
                    "raster_bytes_received": len(raster),
                    "device_completed": completed,
                    "cleanup_succeeded": not cleanup_errors,
                    "error_type": (
                        type(operation_error).__name__ if operation_error is not None else None
                    ),
                }
            )

        if cleanup_errors:
            raise AcquisitionIntegrityError("USB cleanup was not confirmed")
        if operation_error is not None:
            if isinstance(operation_error, ScanSourceCancelled):
                raise operation_error
            if isinstance(operation_error, AcquisitionIntegrityError):
                raise operation_error
            raise AcquisitionIntegrityError("physical acquisition failed") from operation_error

        document = self._encode(raster)
        return AcquiredDocument(
            document=document,
            raster_bytes_received=len(raster),
            acquisition_completed=True,
        )


class _DiscardRaster:
    def __init__(self, received):
        self.received = received

    def __len__(self):
        return self.received

    def extend(self, data):
        self.received += len(data)


class Rgb300A4Acquisition:
    def __init__(
        self,
        *,
        transport_factory: Callable[[], ScannerTransport],
        encoder: Rgb300A4Encoder,
        guard_factory: Callable[[int], AcquisitionGuard] = SignalAcquisitionGuard,
        diagnostic_observer: Callable[[dict[str, object]], None] | None = None,
    ) -> None:
        self._acquisition = _RecordedRasterAcquisition(
            contract=RGB300_A4_CONTRACT,
            transport_factory=transport_factory,
            encode=encoder.encode_rgb300_a4,
            guard_factory=guard_factory,
            diagnostic_observer=diagnostic_observer,
            # An in-stream abort can leave queued data-band responses ahead of
            # its acknowledgement. Discard the bounded raster before unlock.
            drain_on_cancel=True,
        )

    def acquire_rgb300_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool] = lambda: False
    ) -> AcquiredDocument:
        return self._acquisition.acquire(cancel_requested=cancel_requested)


class Rgb300PreviewAcquisition:
    def __init__(
        self,
        *,
        transport_factory: Callable[[], ScannerTransport],
        encoder: Rgb300PreviewEncoder,
        guard_factory: Callable[[int], AcquisitionGuard] = SignalAcquisitionGuard,
        diagnostic_observer: Callable[[dict[str, object]], None] | None = None,
        lock_retry_delay: Callable[[float], None] = time.sleep,
    ) -> None:
        self._acquisition = _RecordedRasterAcquisition(
            contract=RGB300_PREVIEW_CONTRACT,
            transport_factory=transport_factory,
            encode=encoder.encode_rgb300_preview,
            guard_factory=guard_factory,
            diagnostic_observer=diagnostic_observer,
            lock_attempts=10,
            lock_retry_seconds=2.0,
            lock_retry_delay=lock_retry_delay,
            drain_on_cancel=True,
        )

    def acquire_rgb300_preview_jpeg(
        self, *, cancel_requested: Callable[[], bool] = lambda: False
    ) -> AcquiredDocument:
        return self._acquisition.acquire(cancel_requested=cancel_requested)


class Greyscale300A4Acquisition:
    def __init__(
        self,
        *,
        transport_factory: Callable[[], ScannerTransport],
        encoder: Greyscale300A4Encoder,
        guard_factory: Callable[[int], AcquisitionGuard] = SignalAcquisitionGuard,
        diagnostic_observer: Callable[[dict[str, object]], None] | None = None,
        lock_retry_delay: Callable[[float], None] = time.sleep,
    ) -> None:
        self._acquisition = _RecordedRasterAcquisition(
            contract=GREYSCALE300_A4_CONTRACT,
            transport_factory=transport_factory,
            encode=encoder.encode_greyscale300_a4,
            guard_factory=guard_factory,
            diagnostic_observer=diagnostic_observer,
            lock_attempts=10,
            lock_retry_seconds=2.0,
            lock_retry_delay=lock_retry_delay,
            drain_on_cancel=True,
        )

    def acquire_greyscale300_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool] = lambda: False
    ) -> AcquiredDocument:
        return self._acquisition.acquire(cancel_requested=cancel_requested)


class Rgb600A4Acquisition:
    def __init__(
        self,
        *,
        transport_factory: Callable[[], ScannerTransport],
        encoder: Rgb600A4Encoder,
        guard_factory: Callable[[int], AcquisitionGuard] = SignalAcquisitionGuard,
        diagnostic_observer: Callable[[dict[str, object]], None] | None = None,
        lock_retry_delay: Callable[[float], None] = time.sleep,
    ) -> None:
        self._acquisition = _RecordedRasterAcquisition(
            contract=RGB600_A4_CONTRACT,
            transport_factory=transport_factory,
            encode=encoder.encode_rgb600_a4,
            guard_factory=guard_factory,
            diagnostic_observer=diagnostic_observer,
            lock_attempts=10,
            lock_retry_seconds=2.0,
            lock_retry_delay=lock_retry_delay,
            drain_on_cancel=True,
        )

    def acquire_rgb600_a4_jpeg(
        self, *, cancel_requested: Callable[[], bool] = lambda: False
    ) -> AcquiredDocument:
        return self._acquisition.acquire(cancel_requested=cancel_requested)
