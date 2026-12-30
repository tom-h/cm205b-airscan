"""Session-owned libusb transport for CM205b scanner interface 0."""

from __future__ import annotations

import ctypes
import ctypes.util
import threading
import time
from collections.abc import Callable
from typing import Protocol

from .acquisition import MAX_BAND_BYTES
from .physical import AcquisitionIntegrityError, UsbBulkReadError

VENDOR_ID = 0x0550
PRODUCT_ID = 0x00FF
SCANNER_INTERFACE = 0
BULK_OUT = 0x02
BULK_IN = 0x82
USB_TIMEOUT_MS = 30_000
USB_READ_AHEAD_DEPTH = 8
LIBUSB_ERROR_NOT_SUPPORTED = -12
LIBUSB_ERROR_NOT_FOUND = -5
LIBUSB_ERROR_INTERRUPTED = -10
LIBUSB_TRANSFER_TYPE_BULK = 2
LIBUSB_TRANSFER_COMPLETED = 0
LIBUSB_TRANSFER_CANCELLED = 3


class _Timeval(ctypes.Structure):
    _fields_ = (("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long))


class _LibusbTransfer(ctypes.Structure):
    pass


_LibusbTransferCallback = ctypes.CFUNCTYPE(None, ctypes.POINTER(_LibusbTransfer))
_LibusbTransfer._fields_ = (
    ("dev_handle", ctypes.c_void_p),
    ("flags", ctypes.c_uint8),
    ("endpoint", ctypes.c_ubyte),
    ("type", ctypes.c_ubyte),
    ("timeout", ctypes.c_uint),
    ("status", ctypes.c_int),
    ("length", ctypes.c_int),
    ("actual_length", ctypes.c_int),
    ("callback", _LibusbTransferCallback),
    ("user_data", ctypes.c_void_p),
    ("buffer", ctypes.POINTER(ctypes.c_ubyte)),
    ("num_iso_packets", ctypes.c_int),
)


class BulkReadStream(Protocol):
    def read(self, length: int) -> bytes: ...
    def close(self) -> None: ...


class AsyncBulkReadEngine(Protocol):
    def allocate(self, handle, endpoint: int, max_length: int, timeout_ms: int, completed): ...
    def submit(self, token) -> None: ...
    def cancel(self, token) -> None: ...
    def result(self, token) -> tuple[int, bytes]: ...
    def handle_events(self, context, timeout_seconds: float) -> None: ...
    def free(self, token) -> None: ...


class _ReadStreamSetupError(AcquisitionIntegrityError):
    """Hand an incompletely drained startup back to the transport that owns it."""

    def __init__(self, stream: PipelinedBulkReadStream) -> None:
        super().__init__("USB read-ahead setup failed and cleanup was not confirmed")
        self.stream = stream


class PipelinedBulkReadStream:
    """Ordered bulk-IN reads; failed close retains ownership for a later close.

    A bounded wait can fail without making native teardown safe. Only joined
    event handling and drained callbacks permit freeing transfers. A setup
    failure that cannot close hands this owner to the transport via its error.
    """

    _COMPLETED = LIBUSB_TRANSFER_COMPLETED
    _CANCELLED = LIBUSB_TRANSFER_CANCELLED

    def __init__(
        self,
        *,
        engine: AsyncBulkReadEngine,
        context,
        handle,
        endpoint: int,
        max_length: int,
        timeout_ms: int,
        depth: int,
    ) -> None:
        if not 0 < max_length <= MAX_BAND_BYTES or not 1 < depth <= 16:
            raise AcquisitionIntegrityError("invalid USB read-ahead policy")
        self._engine = engine
        self._context = context
        self._handle = handle
        self._max_length = max_length
        self._max_buffer_bytes = max_length * (depth + 1)
        self._timeout_seconds = timeout_ms / 1000
        self._condition = threading.Condition()
        self._tokens: list[object] = []
        self._active: set[object] = set()
        self._sequences: dict[object, int] = {}
        self._results: dict[int, tuple[bytes, object]] = {}
        self._byte_buffer = bytearray()
        self._next_submit = 0
        self._next_read = 0
        self._error: Exception | None = None
        self._stopping = False
        self._closed = False
        self._event_thread = threading.Thread(
            target=self._event_loop,
            name="cm205b-usb-events",
            daemon=True,
        )
        try:
            for _ in range(depth):
                self._tokens.append(
                    engine.allocate(handle, endpoint, max_length, timeout_ms, self._completed)
                )
            self._event_thread.start()
            for token in self._tokens:
                self._submit(token)
        except Exception as error:
            try:
                self.close()
            except Exception as cleanup_error:
                raise _ReadStreamSetupError(self) from cleanup_error
            raise AcquisitionIntegrityError("USB read-ahead setup failed") from error

    def _submit(self, token: object) -> None:
        sequence = self._next_submit
        self._next_submit += 1
        self._sequences[token] = sequence
        self._active.add(token)
        try:
            self._engine.submit(token)
        except Exception:
            self._active.discard(token)
            raise

    def _completed(self, token: object) -> None:
        cancel: list[object] = []
        with self._condition:
            self._active.discard(token)
            sequence = self._sequences[token]
            try:
                status, value = self._engine.result(token)
                if status == self._COMPLETED:
                    if not 0 <= len(value) <= self._max_length:
                        raise AcquisitionIntegrityError("invalid pipelined USB transfer length")
                    self._results[sequence] = (value, token)
                elif not (self._stopping and status == self._CANCELLED):
                    raise AcquisitionIntegrityError(f"pipelined USB transfer failed ({status})")
            except Exception as error:
                if self._error is None:
                    self._error = error
                self._stopping = True
                cancel = list(self._active)
            self._condition.notify_all()
        for active in cancel:
            try:
                self._engine.cancel(active)
            except Exception:
                pass

    def _event_loop(self) -> None:
        while True:
            with self._condition:
                if self._stopping and not self._active:
                    self._condition.notify_all()
                    return
            try:
                self._engine.handle_events(self._context, 0.05)
            except Exception as error:
                with self._condition:
                    if self._error is None:
                        self._error = error
                    self._stopping = True
                    active = list(self._active)
                    self._condition.notify_all()
                for token in active:
                    try:
                        self._engine.cancel(token)
                    except Exception:
                        pass

    def read(self, length: int) -> bytes:
        if not 0 < length <= self._max_length:
            raise AcquisitionIntegrityError("USB read exceeds stream policy")
        deadline = time.monotonic() + self._timeout_seconds
        with self._condition:
            if self._stopping:
                raise AcquisitionIntegrityError("USB read-ahead is stopping or closed")
            while len(self._byte_buffer) < length:
                while self._next_read not in self._results:
                    if self._error is not None:
                        raise AcquisitionIntegrityError("USB read-ahead failed") from self._error
                    if self._stopping:
                        raise AcquisitionIntegrityError("USB read-ahead is stopping or closed")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AcquisitionIntegrityError("USB read-ahead timed out")
                    self._condition.wait(remaining)
                value, token = self._results.pop(self._next_read)
                self._next_read += 1
                self._byte_buffer.extend(value)
                if len(self._byte_buffer) > self._max_buffer_bytes:
                    raise AcquisitionIntegrityError("USB read-ahead buffer exceeded policy")
                if not self._stopping:
                    try:
                        self._submit(token)
                    except Exception as error:
                        if self._error is None:
                            self._error = error
                        self._stopping = True
                        active = list(self._active)
                        self._condition.notify_all()
                        for active_token in active:
                            try:
                                self._engine.cancel(active_token)
                            except Exception:
                                pass
                        raise AcquisitionIntegrityError(
                            "USB read-ahead resubmission failed"
                        ) from error
            result = bytes(self._byte_buffer[:length])
            del self._byte_buffer[:length]
            return result

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._stopping = True
            active = list(self._active)
            self._condition.notify_all()
        cancellation_errors = False
        for token in active:
            try:
                self._engine.cancel(token)
            except Exception:
                cancellation_errors = True
        # Allocation or thread startup can fail before there is a thread to join.
        # Even with zero active transfers, a started handler must return first.
        if self._event_thread.ident is not None:
            self._event_thread.join(timeout=self._timeout_seconds)
        with self._condition:
            if self._active or self._event_thread.is_alive() or cancellation_errors:
                raise AcquisitionIntegrityError("USB read-ahead cleanup failed")
        for token in list(self._tokens):
            try:
                self._engine.free(token)
            except Exception:
                continue
            self._tokens.remove(token)
        if self._tokens:
            raise AcquisitionIntegrityError("USB read-ahead cleanup failed")
        with self._condition:
            self._results.clear()
            self._byte_buffer.clear()
            self._sequences.clear()
            self._closed = True


class _CtypesTransferToken:
    def __init__(
        self,
        *,
        transfer: ctypes.POINTER(_LibusbTransfer),
        buffer,
        completed,
    ) -> None:
        self.transfer = transfer
        self.buffer = buffer
        self.completed = completed


class _CtypesAsyncBulkReadEngine:
    def __init__(self, usb) -> None:
        self._usb = usb
        self._tokens: dict[int, _CtypesTransferToken] = {}
        self._callback_error: BaseException | None = None
        self._callback = _LibusbTransferCallback(self._on_completed)

    @staticmethod
    def _address(transfer: ctypes.POINTER(_LibusbTransfer)) -> int:
        return ctypes.addressof(transfer.contents)

    @staticmethod
    def _check(result: int, operation: str) -> None:
        if result < 0:
            raise AcquisitionIntegrityError(f"{operation} failed ({result})")

    def allocate(
        self, handle, endpoint: int, max_length: int, timeout_ms: int, completed
    ) -> _CtypesTransferToken:
        transfer = self._usb.libusb_alloc_transfer(0)
        if not transfer:
            raise AcquisitionIntegrityError("allocate USB read-ahead transfer failed")
        buffer = (ctypes.c_ubyte * max_length)()
        value = transfer.contents
        value.dev_handle = handle
        value.flags = 0
        value.endpoint = endpoint
        value.type = LIBUSB_TRANSFER_TYPE_BULK
        value.timeout = timeout_ms
        value.length = max_length
        value.actual_length = 0
        value.callback = self._callback
        value.user_data = None
        value.buffer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
        value.num_iso_packets = 0
        token = _CtypesTransferToken(
            transfer=transfer,
            buffer=buffer,
            completed=completed,
        )
        self._tokens[self._address(transfer)] = token
        return token

    def submit(self, token: _CtypesTransferToken) -> None:
        token.transfer.contents.actual_length = 0
        self._check(
            self._usb.libusb_submit_transfer(token.transfer),
            "submit USB read-ahead transfer",
        )

    def cancel(self, token: _CtypesTransferToken) -> None:
        result = self._usb.libusb_cancel_transfer(token.transfer)
        if result not in (0, LIBUSB_ERROR_NOT_FOUND):
            self._check(result, "cancel USB read-ahead transfer")

    def result(self, token: _CtypesTransferToken) -> tuple[int, bytes]:
        transfer = token.transfer.contents
        if not 0 <= transfer.actual_length <= transfer.length:
            raise AcquisitionIntegrityError("invalid USB read-ahead result length")
        return transfer.status, bytes(token.buffer[: transfer.actual_length])

    def handle_events(self, context, timeout_seconds: float) -> None:
        seconds = int(timeout_seconds)
        microseconds = int((timeout_seconds - seconds) * 1_000_000)
        timeval = _Timeval(seconds, microseconds)
        result = self._usb.libusb_handle_events_timeout_completed(
            context, ctypes.byref(timeval), None
        )
        if result not in (0, LIBUSB_ERROR_INTERRUPTED):
            self._check(result, "handle USB read-ahead events")
        if self._callback_error is not None:
            error = self._callback_error
            self._callback_error = None
            raise AcquisitionIntegrityError("USB read-ahead callback failed") from error

    def free(self, token: _CtypesTransferToken) -> None:
        address = self._address(token.transfer)
        self._usb.libusb_free_transfer(token.transfer)
        self._tokens.pop(address, None)

    def _on_completed(self, transfer: ctypes.POINTER(_LibusbTransfer)) -> None:
        try:
            token = self._tokens.get(self._address(transfer))
            if token is None:
                raise AcquisitionIntegrityError("unknown USB read-ahead transfer")
            token.completed(token)
        except BaseException as error:
            self._callback_error = error


class LibusbApi(Protocol):
    def init(self): ...
    def open_device(self, context, vendor_id: int, product_id: int): ...
    def kernel_driver_active(self, handle, interface: int) -> int: ...
    def detach_kernel_driver(self, handle, interface: int) -> None: ...
    def claim_interface(self, handle, interface: int) -> None: ...
    def bulk_write(self, handle, endpoint: int, payload: bytes, timeout_ms: int) -> None: ...
    def bulk_read(self, handle, endpoint: int, length: int, timeout_ms: int) -> bytes: ...
    def open_bulk_read_stream(
        self,
        context,
        handle,
        endpoint: int,
        max_length: int,
        timeout_ms: int,
        depth: int,
    ) -> BulkReadStream: ...
    def release_interface(self, handle, interface: int) -> None: ...
    def attach_kernel_driver(self, handle, interface: int) -> None: ...
    def close_device(self, handle) -> None: ...
    def exit(self, context) -> None: ...


class LibusbScannerTransport:
    """Byte I/O with opt-in pipelines, subject to the configured read-ahead policy."""

    def __init__(
        self,
        *,
        api_factory: Callable[[], LibusbApi] = lambda: CtypesLibusbApi(),
        read_ahead: bool = True,
    ) -> None:
        if not isinstance(read_ahead, bool):
            raise ValueError("USB read-ahead policy must be boolean")
        self._api_factory = api_factory
        self._read_ahead = read_ahead
        self._api: LibusbApi | None = None
        self._context = None
        self._handle = None
        self._initialized = False
        self._claimed = False
        self._detached = False
        self._read_stream: BulkReadStream | None = None

    def open(self) -> None:
        if self._initialized:
            raise AcquisitionIntegrityError("USB transport is already open")
        self._api = self._api_factory()
        try:
            self._context = self._api.init()
            self._initialized = True
            self._handle = self._api.open_device(self._context, VENDOR_ID, PRODUCT_ID)
            if not self._handle:
                raise AcquisitionIntegrityError("CM205b USB device is unavailable")
            active = self._api.kernel_driver_active(self._handle, SCANNER_INTERFACE)
            if active == 1:
                self._api.detach_kernel_driver(self._handle, SCANNER_INTERFACE)
                self._detached = True
            elif active < 0 and active != LIBUSB_ERROR_NOT_SUPPORTED:
                raise AcquisitionIntegrityError("cannot determine scanner-interface ownership")
            self._api.claim_interface(self._handle, SCANNER_INTERFACE)
            self._claimed = True
        except Exception as error:
            try:
                self.close()
            except Exception as cleanup_error:
                raise AcquisitionIntegrityError(
                    "USB open failed and cleanup was not confirmed"
                ) from cleanup_error
            if isinstance(error, AcquisitionIntegrityError):
                raise
            raise AcquisitionIntegrityError("USB transport open failed") from error

    def write(self, payload: bytes, *, stream_response: bool = False) -> None:
        if self._api is None or self._handle is None or not self._claimed:
            raise AcquisitionIntegrityError("USB transport is not open")
        if not 0 < len(payload) <= 164:
            raise AcquisitionIntegrityError("USB write exceeds command policy")
        # Quiesce reads before any write, regardless of the bytes being sent.
        self.stop_read_stream()
        self._api.bulk_write(self._handle, BULK_OUT, payload, USB_TIMEOUT_MS)
        if stream_response and self._read_ahead:
            try:
                self._read_stream = self._api.open_bulk_read_stream(
                    self._context,
                    self._handle,
                    BULK_IN,
                    MAX_BAND_BYTES,
                    USB_TIMEOUT_MS,
                    USB_READ_AHEAD_DEPTH,
                )
            except _ReadStreamSetupError as error:
                self._read_stream = error.stream
                raise

    def read(self, length: int) -> bytes:
        if self._api is None or self._handle is None or not self._claimed:
            raise AcquisitionIntegrityError("USB transport is not open")
        if not 0 < length <= MAX_BAND_BYTES:
            raise AcquisitionIntegrityError("USB read exceeds band policy")
        if self._read_stream is None:
            return self._api.bulk_read(self._handle, BULK_IN, length, USB_TIMEOUT_MS)
        try:
            value = self._read_stream.read(length)
            if len(value) > length:
                raise AcquisitionIntegrityError("pipelined USB read exceeded request")
            return value
        except Exception:
            self.stop_read_stream()
            raise

    def stop_read_stream(self) -> None:
        stream = self._read_stream
        if stream is not None:
            stream.close()
            self._read_stream = None

    def close(self) -> None:
        api = self._api
        errors: list[str] = []

        def attempt(label: str, operation) -> None:
            try:
                operation()
            except Exception:
                errors.append(label)

        # Failed drain is a hard stop: retain the entire session and allow close
        # to be retried after callbacks finish. Never infer safety from a timeout.
        self.stop_read_stream()
        if api is not None and self._handle is not None and self._claimed:
            attempt(
                "release scanner interface",
                lambda: api.release_interface(self._handle, SCANNER_INTERFACE),
            )
            if not errors:
                self._claimed = False
        if api is not None and self._handle is not None and self._detached:
            previous_errors = len(errors)
            attempt(
                "reattach scanner interface",
                lambda: api.attach_kernel_driver(self._handle, SCANNER_INTERFACE),
            )
            if len(errors) == previous_errors:
                self._detached = False
        if api is not None and self._handle is not None:
            try:
                api.close_device(self._handle)
            except Exception as error:
                raise AcquisitionIntegrityError("USB transport cleanup failed") from error
            self._handle = None
            self._claimed = self._detached = False
        if api is not None and self._initialized:
            try:
                api.exit(self._context)
            except Exception as error:
                raise AcquisitionIntegrityError("USB transport cleanup failed") from error
            self._initialized = False

        self._api = None
        self._context = None
        if errors:
            raise AcquisitionIntegrityError("USB transport cleanup failed")


class CtypesLibusbApi:
    def __init__(self) -> None:
        library_name = ctypes.util.find_library("usb-1.0")
        if not library_name:
            raise AcquisitionIntegrityError("system libusb-1.0 runtime not found")
        self._usb = ctypes.CDLL(library_name)
        self._declare_abi()

    def _declare_abi(self) -> None:
        usb = self._usb
        usb.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        usb.libusb_init.restype = ctypes.c_int
        usb.libusb_exit.argtypes = [ctypes.c_void_p]
        usb.libusb_open_device_with_vid_pid.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint16,
            ctypes.c_uint16,
        ]
        usb.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
        usb.libusb_close.argtypes = [ctypes.c_void_p]
        usb.libusb_kernel_driver_active.argtypes = [ctypes.c_void_p, ctypes.c_int]
        usb.libusb_kernel_driver_active.restype = ctypes.c_int
        usb.libusb_detach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
        usb.libusb_detach_kernel_driver.restype = ctypes.c_int
        usb.libusb_attach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
        usb.libusb_attach_kernel_driver.restype = ctypes.c_int
        usb.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        usb.libusb_claim_interface.restype = ctypes.c_int
        usb.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
        usb.libusb_release_interface.restype = ctypes.c_int
        usb.libusb_bulk_transfer.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ubyte,
            ctypes.POINTER(ctypes.c_ubyte),
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_uint,
        ]
        usb.libusb_bulk_transfer.restype = ctypes.c_int
        usb.libusb_alloc_transfer.argtypes = [ctypes.c_int]
        usb.libusb_alloc_transfer.restype = ctypes.POINTER(_LibusbTransfer)
        usb.libusb_free_transfer.argtypes = [ctypes.POINTER(_LibusbTransfer)]
        usb.libusb_free_transfer.restype = None
        usb.libusb_submit_transfer.argtypes = [ctypes.POINTER(_LibusbTransfer)]
        usb.libusb_submit_transfer.restype = ctypes.c_int
        usb.libusb_cancel_transfer.argtypes = [ctypes.POINTER(_LibusbTransfer)]
        usb.libusb_cancel_transfer.restype = ctypes.c_int
        usb.libusb_handle_events_timeout_completed.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_Timeval),
            ctypes.POINTER(ctypes.c_int),
        ]
        usb.libusb_handle_events_timeout_completed.restype = ctypes.c_int
        usb.libusb_error_name.argtypes = [ctypes.c_int]
        usb.libusb_error_name.restype = ctypes.c_char_p

    def _check(self, result: int, operation: str) -> None:
        if result < 0:
            raise AcquisitionIntegrityError(f"{operation} failed ({result})")

    def init(self):
        context = ctypes.c_void_p()
        self._check(self._usb.libusb_init(ctypes.byref(context)), "libusb init")
        return context

    def open_device(self, context, vendor_id: int, product_id: int):
        return self._usb.libusb_open_device_with_vid_pid(context, vendor_id, product_id)

    def kernel_driver_active(self, handle, interface: int) -> int:
        return self._usb.libusb_kernel_driver_active(handle, interface)

    def detach_kernel_driver(self, handle, interface: int) -> None:
        self._check(
            self._usb.libusb_detach_kernel_driver(handle, interface),
            "detach scanner interface",
        )

    def claim_interface(self, handle, interface: int) -> None:
        self._check(
            self._usb.libusb_claim_interface(handle, interface),
            "claim scanner interface",
        )

    def bulk_write(self, handle, endpoint: int, payload: bytes, timeout_ms: int) -> None:
        buffer = (ctypes.c_ubyte * len(payload)).from_buffer_copy(payload)
        transferred = ctypes.c_int()
        self._check(
            self._usb.libusb_bulk_transfer(
                handle,
                endpoint,
                buffer,
                len(payload),
                ctypes.byref(transferred),
                timeout_ms,
            ),
            "USB bulk write",
        )
        if transferred.value != len(payload):
            raise AcquisitionIntegrityError("short USB command write")

    def bulk_read(self, handle, endpoint: int, length: int, timeout_ms: int) -> bytes:
        buffer = (ctypes.c_ubyte * length)()
        transferred = ctypes.c_int()
        result = self._usb.libusb_bulk_transfer(
            handle, endpoint, buffer, length, ctypes.byref(transferred), timeout_ms
        )
        if result < 0:
            # Only a timeout defines a potentially useful partial count here.
            partial = (
                transferred.value
                if result == UsbBulkReadError.TIMEOUT_CODE and 0 <= transferred.value <= length
                else None
            )
            raise UsbBulkReadError(result, partial)
        if not 0 <= transferred.value <= length:
            raise AcquisitionIntegrityError("invalid USB transfer count")
        return bytes(buffer[: transferred.value])

    def open_bulk_read_stream(
        self,
        context,
        handle,
        endpoint: int,
        max_length: int,
        timeout_ms: int,
        depth: int,
    ) -> BulkReadStream:
        return PipelinedBulkReadStream(
            engine=_CtypesAsyncBulkReadEngine(self._usb),
            context=context,
            handle=handle,
            endpoint=endpoint,
            max_length=max_length,
            timeout_ms=timeout_ms,
            depth=depth,
        )

    def release_interface(self, handle, interface: int) -> None:
        self._check(
            self._usb.libusb_release_interface(handle, interface),
            "release scanner interface",
        )

    def attach_kernel_driver(self, handle, interface: int) -> None:
        self._check(
            self._usb.libusb_attach_kernel_driver(handle, interface),
            "reattach scanner interface",
        )

    def close_device(self, handle) -> None:
        self._usb.libusb_close(handle)

    def exit(self, context) -> None:
        self._usb.libusb_exit(context)
