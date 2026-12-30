import ctypes
import threading
import time
import unittest
from types import SimpleNamespace

from cm205b_airscan.acquisition import MAX_BAND_BYTES, Rgb300A4Acquisition
from cm205b_airscan.contract import RGB300_PREVIEW_CONTRACT
from cm205b_airscan.physical import AcquisitionIntegrityError, UsbBulkReadError
from cm205b_airscan.usb import (
    CtypesLibusbApi,
    LibusbScannerTransport,
    PipelinedBulkReadStream,
    _CtypesAsyncBulkReadEngine,
    _LibusbTransfer,
)


class ScannerApi:
    """Scripted USB adapter; real transport and acquisition interpret the session."""

    def __init__(self, *, fragmented_status=False, fault=None):
        self.events = []
        self.fragmented_status = fragmented_status
        self.fault = fault
        self.pending = b""
        self.values = self._scan_values()
        self.stream_closed = False

    def _scan_values(self):
        status = b"S" + b"\0" * 7
        yield status
        # A raster band is opaque even when it resembles a status response.
        yield b"D" + (8).to_bytes(4, "little") + b"\0" * 3
        yield b"S1234567"
        remaining = 26_357_760 - 8
        while remaining:
            length = min(1024 * 1024, remaining)
            yield b"D" + length.to_bytes(4, "little") + b"\0" * 3
            yield bytes(length)
            remaining -= length
        yield status

    def init(self):
        return "context"

    def open_device(self, context, vendor_id, product_id):
        return "handle"

    def kernel_driver_active(self, handle, interface):
        return 0

    def claim_interface(self, handle, interface):
        self.events.append("claim")

    def bulk_write(self, handle, endpoint, payload, timeout_ms):
        self.events.append(("write", payload))

    def bulk_read(self, handle, endpoint, length, timeout_ms):
        self.events.append(("sync-read", length))
        if length != 8:
            raise AssertionError("a partial streamed status escaped into synchronous I/O")
        return b"S" + b"\0" * 7

    def open_bulk_read_stream(self, context, handle, endpoint, max_length, timeout_ms, depth):
        self.events.append("stream-open")
        if self.fault == "start":
            raise RuntimeError("simulated pipeline start failure")
        return self

    def read(self, length):
        if self.stream_closed:
            raise AssertionError("read from a closed USB stream")
        if not self.pending:
            self.pending = next(self.values)
        if self.fault == "read" and self.pending == b"S1234567":
            raise TimeoutError("simulated streamed read failure")
        take = min(length, len(self.pending))
        if self.fragmented_status and self.pending[:1] == b"S" and len(self.pending) == 8:
            take = min(take, 1)
        value, self.pending = self.pending[:take], self.pending[take:]
        self.events.append(("stream-read", len(value)))
        return value

    def close(self):
        self.events.append("stream-close")
        self.stream_closed = True
        if self.fault == "close":
            raise RuntimeError("simulated pipeline close failure")

    def release_interface(self, handle, interface):
        self.events.append("release")

    def close_device(self, handle):
        self.events.append("close-device")

    def exit(self, context):
        self.events.append("exit")


class HeldCallbackEngine:
    """Native stand-in with callbacks and event-handler return held independently."""

    def __init__(self, *, fail_submit=None, fail_allocate=None, fail_cancel=False):
        self.fail_submit = fail_submit
        self.fail_allocate = fail_allocate
        self.fail_cancel = fail_cancel
        self.fail_free = False
        self.entered = threading.Event()
        self.callbacks_allowed = threading.Event()
        self.handler_return_allowed = threading.Event()
        self.handler_return_allowed.set()
        self.callbacks_done = threading.Event()
        self.thread = None
        self.tokens = []
        self.active = set()
        self.freed = []
        self.submissions = 0
        self.cancellations = 0

    def allocate(self, handle, endpoint, max_length, timeout_ms, completed):
        if len(self.tokens) + 1 == self.fail_allocate:
            raise RuntimeError("scripted allocation failure")
        token = type("Token", (), {})()
        token.completed = completed
        token.status = 0
        self.tokens.append(token)
        return token

    def submit(self, token):
        if not self.entered.wait(1):
            raise AssertionError("event handler did not start")
        self.submissions += 1
        if self.submissions == self.fail_submit:
            raise RuntimeError("scripted submission failure")
        self.active.add(token)

    def cancel(self, token):
        self.cancellations += 1
        if self.fail_cancel:
            raise RuntimeError("scripted cancellation failure")
        token.status = 3

    def result(self, token):
        return token.status, b"data"

    def handle_events(self, context, timeout_seconds):
        self.thread = threading.current_thread()
        self.entered.set()
        if not self.callbacks_allowed.wait(2):
            raise AssertionError("test did not release callbacks")
        for token in list(self.active):
            token.completed(token)
            self.active.remove(token)
        self.callbacks_done.set()
        if not self.handler_return_allowed.wait(2):
            raise AssertionError("test did not release the event handler")
        time.sleep(0.001)

    def assert_quiescent(self):
        if self.active or (self.thread is not None and self.thread.is_alive()):
            raise AssertionError("native resources released before quiescence")

    def free(self, token):
        self.assert_quiescent()
        if token in self.freed:
            raise AssertionError("transfer freed twice")
        if self.fail_free:
            self.fail_free = False
            raise RuntimeError("scripted transfer free failure")
        self.freed.append(token)


class PipelineApi(ScannerApi):
    """Exercise the transport with the real pipeline and a scripted native engine."""

    def __init__(self, engine):
        super().__init__()
        self.engine = engine
        self.fail_device_close = False
        self.fail_exit = False

    def kernel_driver_active(self, handle, interface):
        return 1

    def detach_kernel_driver(self, handle, interface):
        self.events.append("detach")

    def attach_kernel_driver(self, handle, interface):
        self.events.append("attach")
        self.engine.assert_quiescent()

    def open_bulk_read_stream(self, context, handle, endpoint, max_length, timeout_ms, depth):
        return PipelinedBulkReadStream(
            engine=self.engine,
            context=context,
            handle=handle,
            endpoint=endpoint,
            max_length=max_length,
            timeout_ms=20,
            depth=2,
        )

    def release_interface(self, handle, interface):
        super().release_interface(handle, interface)
        self.engine.assert_quiescent()

    def close_device(self, handle):
        self.engine.assert_quiescent()
        if self.fail_device_close:
            self.fail_device_close = False
            self.events.append("close-device-failed")
            raise RuntimeError("scripted device close failure")
        super().close_device(handle)

    def exit(self, context):
        self.engine.assert_quiescent()
        if self.fail_exit:
            self.fail_exit = False
            self.events.append("exit-failed")
            raise RuntimeError("scripted context exit failure")
        super().exit(context)


class UsbLifetimeTest(unittest.TestCase):
    def pipeline(self, **script):
        engine = HeldCallbackEngine(**script)
        api = PipelineApi(engine)
        transport = LibusbScannerTransport(api_factory=lambda: api)
        transport.open()

        def finish():
            engine.callbacks_allowed.set()
            engine.handler_return_allowed.set()
            if engine.thread is not None:
                engine.thread.join(1)
                self.assertFalse(engine.thread.is_alive(), "test leaked an event thread")
            transport.close()

        self.addCleanup(finish)
        return transport, api, engine

    def assert_retained(self, api, engine, active):
        self.assertEqual(len(engine.active), active)
        self.assertTrue(engine.thread.is_alive())
        self.assertEqual(engine.freed, [])
        self.assertFalse(set(api.events) & {"release", "attach", "close-device", "exit"})

    def drain(self, engine):
        engine.callbacks_allowed.set()
        engine.handler_return_allowed.set()
        engine.thread.join(1)
        self.assertFalse(engine.thread.is_alive())

    def assert_closed_once(self, transport, api, engine):
        transport.close()
        transport.close()
        self.assertEqual(len(engine.freed), len(engine.tokens))
        self.assertEqual(api.events[-4:], ["release", "attach", "close-device", "exit"])
        self.assertEqual(api.events.count("exit"), 1)

    def test_delayed_callbacks_retain_native_resources_and_block_further_io(self):
        transport, api, engine = self.pipeline()
        transport.write(b"scan", stream_response=True)
        for operation in (transport.stop_read_stream, transport.close, transport.close):
            with self.assertRaisesRegex(AcquisitionIntegrityError, "cleanup"):
                operation()
            self.assert_retained(api, engine, 2)
        with self.assertRaises(AcquisitionIntegrityError):
            transport.open()
        writes = api.events.count(("write", b"cleanup"))
        with self.assertRaises(AcquisitionIntegrityError):
            transport.write(b"cleanup")
        self.assertEqual(api.events.count(("write", b"cleanup")), writes)
        with self.assertRaises(AcquisitionIntegrityError):
            transport.read(8)
        self.assertNotIn(("sync-read", 8), api.events)
        self.drain(engine)
        self.assert_closed_once(transport, api, engine)

    def test_cancellation_failure_retains_ownership_until_natural_callbacks_drain(self):
        transport, api, engine = self.pipeline(fail_cancel=True)
        transport.write(b"scan", stream_response=True)
        with self.assertRaisesRegex(AcquisitionIntegrityError, "cleanup"):
            transport.close()
        self.assertEqual(engine.cancellations, 2)
        self.assert_retained(api, engine, 2)
        self.drain(engine)
        self.assert_closed_once(transport, api, engine)

    def test_partial_submission_failure_keeps_the_pipeline_owned_by_transport(self):
        transport, api, engine = self.pipeline(fail_submit=2, fail_cancel=True)
        with self.assertRaisesRegex(AcquisitionIntegrityError, "setup"):
            transport.write(b"scan", stream_response=True)
        with self.assertRaisesRegex(AcquisitionIntegrityError, "cleanup"):
            transport.close()
        self.assert_retained(api, engine, 1)
        self.drain(engine)
        self.assert_closed_once(transport, api, engine)

    def test_first_submission_failure_still_waits_for_the_zero_active_event_thread(self):
        transport, api, engine = self.pipeline(fail_submit=1)
        with self.assertRaisesRegex(AcquisitionIntegrityError, "setup"):
            transport.write(b"scan", stream_response=True)
        with self.assertRaisesRegex(AcquisitionIntegrityError, "cleanup"):
            transport.close()
        self.assert_retained(api, engine, 0)
        self.drain(engine)
        self.assert_closed_once(transport, api, engine)

    def test_completed_callbacks_are_insufficient_until_event_handler_returns(self):
        transport, api, engine = self.pipeline()
        engine.handler_return_allowed.clear()
        transport.write(b"scan", stream_response=True)
        with self.assertRaises(AcquisitionIntegrityError):
            transport.stop_read_stream()
        engine.callbacks_allowed.set()
        self.assertTrue(engine.callbacks_done.wait(1))
        with self.assertRaises(AcquisitionIntegrityError):
            transport.close()
        self.assert_retained(api, engine, 0)
        self.drain(engine)
        self.assert_closed_once(transport, api, engine)

    def test_successful_cleanup_drains_frees_and_restores_before_native_teardown(self):
        transport, api, engine = self.pipeline()
        transport.write(b"scan", stream_response=True)
        engine.callbacks_allowed.set()
        self.assert_closed_once(transport, api, engine)

    def test_partial_allocation_failure_frees_unsubmitted_transfers(self):
        transport, api, engine = self.pipeline(fail_allocate=2)
        with self.assertRaisesRegex(AcquisitionIntegrityError, "setup"):
            transport.write(b"scan", stream_response=True)
        self.assertIsNone(engine.thread)
        self.assert_closed_once(transport, api, engine)

    def test_allocation_cleanup_failure_hands_unstarted_stream_back_to_transport(self):
        transport, api, engine = self.pipeline(fail_allocate=2)
        engine.fail_free = True
        with self.assertRaisesRegex(AcquisitionIntegrityError, "setup"):
            transport.write(b"scan", stream_response=True)
        self.assertIsNone(engine.thread)
        self.assertEqual(engine.freed, [])
        self.assert_closed_once(transport, api, engine)

    def test_failed_free_is_retained_without_double_freeing_other_transfers(self):
        transport, api, engine = self.pipeline()
        transport.write(b"scan", stream_response=True)
        with self.assertRaises(AcquisitionIntegrityError):
            transport.stop_read_stream()
        self.drain(engine)
        engine.fail_free = True
        with self.assertRaisesRegex(AcquisitionIntegrityError, "cleanup"):
            transport.close()
        self.assertNotIn("release", api.events)
        self.assertEqual(len(engine.freed), 1)
        self.assert_closed_once(transport, api, engine)

    def test_device_or_context_teardown_failure_keeps_native_ownership_for_retry(self):
        for failure in ("fail_device_close", "fail_exit"):
            with self.subTest(failure=failure):
                transport, api, engine = self.pipeline()
                transport.write(b"scan", stream_response=True)
                engine.callbacks_allowed.set()
                setattr(api, failure, True)
                with self.assertRaisesRegex(AcquisitionIntegrityError, "cleanup"):
                    transport.close()
                self.assertNotIn("exit", api.events)
                transport.close()
                transport.close()
                self.assertEqual(len(engine.freed), 2)
                self.assertEqual(api.events.count("release"), 1)
                self.assertEqual(api.events.count("close-device"), 1)
                self.assertEqual(api.events.count("exit"), 1)


class LibusbTransportTest(unittest.TestCase):
    def test_synchronous_read_timeout_exposes_valid_partial_count_only(self):
        api = CtypesLibusbApi.__new__(CtypesLibusbApi)
        for code, transferred, expected in ((-7, 3, 3), (-7, 9, None), (-9, 3, None)):
            with self.subTest(code=code, transferred=transferred):

                def bulk(_handle, _endpoint, buffer, _size, count, _timeout):
                    buffer[:3] = b"rgb"
                    ctypes.cast(count, ctypes.POINTER(ctypes.c_int))[0] = transferred
                    return code

                api._usb = SimpleNamespace(libusb_bulk_transfer=bulk)
                with self.assertRaises(UsbBulkReadError) as failure:
                    api.bulk_read(None, 0x82, 8, 30_000)
                self.assertEqual(failure.exception.code, code)
                self.assertEqual(failure.exception.received_bytes, expected)
                self.assertNotIn("rgb", str(failure.exception))

    @staticmethod
    def _acquire_with_usb(api):
        class Guard:
            def __init__(self, seconds):
                if seconds != 90:
                    raise AssertionError("wrong acquisition deadline")

            def __enter__(self):
                return self

            def protect_cleanup(self):
                api.events.append("protect-cleanup")

            def __exit__(self, *args):
                api.events.append("restore-deadline")

        class Encoder:
            def encode_rgb300_a4(self, raster):
                if api.events[-4:] != ["release", "close-device", "exit", "restore-deadline"]:
                    raise AssertionError("encoding preceded USB cleanup")
                if len(raster) != 26_357_760 or raster[:8] != b"S1234567":
                    raise AssertionError("encoder received the wrong physical raster")
                return b"encoded-jpeg"

        return Rgb300A4Acquisition(
            transport_factory=lambda: LibusbScannerTransport(api_factory=lambda: api),
            encoder=Encoder(),
            guard_factory=Guard,
        ).acquire_rgb300_a4_jpeg()

    def test_status_like_raster_bytes_do_not_end_the_acquisition_stream(self):
        api = ScannerApi()
        result = self._acquire_with_usb(api)
        self.assertEqual(result.document, b"encoded-jpeg")
        self.assertEqual(result.raster_bytes_received, 26_357_760)
        writes = [
            event[1] for event in api.events if isinstance(event, tuple) and event[0] == "write"
        ]
        self.assertEqual(writes[0], b"L\0\0\0")
        self.assertEqual(writes[-1], b"U\0\0\0")
        self.assertEqual(len(writes), 3)
        self.assertLess(api.events.index("stream-close"), api.events.index("protect-cleanup"))
        self.assertLess(
            api.events.index("protect-cleanup"), api.events.index(("write", b"U\0\0\0"))
        )

    def test_fragmented_status_and_raster_bytes_stay_in_the_stream_until_terminal_status(self):
        api = ScannerApi(fragmented_status=True)
        result = self._acquire_with_usb(api)
        self.assertEqual(result.document, b"encoded-jpeg")
        self.assertEqual(
            [event for event in api.events if isinstance(event, tuple) and event[0] == "sync-read"],
            [("sync-read", 8), ("sync-read", 8)],
        )
        self.assertEqual(api.events.count("stream-close"), 1)

    def test_pipeline_failures_attempt_protocol_cleanup_only_after_stream_quiescence(self):
        for fault in ("start", "read", "close"):
            with self.subTest(fault=fault):
                api = ScannerApi(fault=fault)
                with self.assertRaises(AcquisitionIntegrityError):
                    self._acquire_with_usb(api)
                writes = [
                    event[1]
                    for event in api.events
                    if isinstance(event, tuple) and event[0] == "write"
                ]
                self.assertEqual(writes[0], b"L\0\0\0")
                if fault == "close":
                    # This adapter fails every close. It tests failure propagation;
                    # the held-callback engine above tests actual native lifetime.
                    self.assertEqual(len(writes), 2)
                    self.assertNotIn("release", api.events)
                    self.assertNotIn("close-device", api.events)
                    self.assertNotIn("exit", api.events)
                    self.assertEqual(api.events[-1], "restore-deadline")
                    continue
                self.assertEqual(writes[-2:], [b"A\0\0\0", b"U\0\0\0"])
                self.assertEqual(len(writes), 4)
                self.assertEqual(
                    api.events[-4:], ["release", "close-device", "exit", "restore-deadline"]
                )
                if fault != "start":
                    self.assertLess(
                        api.events.index("stream-close"), api.events.index(("write", b"A\0\0\0"))
                    )

    def test_transport_streaming_is_explicit_and_payload_agnostic(self):
        api = ScannerApi()
        transport = LibusbScannerTransport(api_factory=lambda: api)
        settings = RGB300_PREVIEW_CONTRACT.settings_packet()
        transport.open()
        try:
            transport.write(settings)
            self.assertNotIn("stream-open", api.events)
            transport.write(b"opaque", stream_response=True)
            self.assertIn("stream-open", api.events)
            self.assertEqual(transport.read(8), b"S" + b"\0" * 7)
            self.assertEqual(transport.read(8), b"D" + (8).to_bytes(4, "little") + b"\0" * 3)
            self.assertEqual(transport.read(8), b"S1234567")
            self.assertFalse(api.stream_closed)
            # Every write quiesces existing reads, including a 164-byte payload.
            transport.write(settings)
            self.assertEqual(api.events[-2:], ["stream-close", ("write", settings)])
            self.assertEqual(api.events.count("stream-open"), 1)
        finally:
            transport.close()

    def test_pipeline_setup_failure_cancels_and_frees_submitted_transfers(self) -> None:
        class Token:
            def __init__(self, number: int, completed) -> None:
                self.number = number
                self.completed = completed
                self.status = 0

        class Engine:
            def __init__(self) -> None:
                self.tokens: list[Token] = []
                self.pending: list[Token] = []
                self.submit_count = 0
                self.cancelled: list[int] = []
                self.freed: list[int] = []

            def allocate(self, handle, endpoint, max_length, timeout_ms, completed):
                token = Token(len(self.tokens), completed)
                self.tokens.append(token)
                return token

            def submit(self, token: Token) -> None:
                self.submit_count += 1
                if self.submit_count == 2:
                    raise RuntimeError("simulated submit failure")

            def cancel(self, token: Token) -> None:
                token.status = 3
                self.cancelled.append(token.number)
                self.pending.append(token)

            def result(self, token: Token):
                return token.status, b""

            def handle_events(self, context, timeout_seconds: float) -> None:
                if self.pending:
                    token = self.pending.pop(0)
                    token.completed(token)
                else:
                    time.sleep(0.001)

            def free(self, token: Token) -> None:
                self.freed.append(token.number)

        engine = Engine()
        with self.assertRaisesRegex(AcquisitionIntegrityError, "setup"):
            PipelinedBulkReadStream(
                engine=engine,
                context="context",
                handle="handle",
                endpoint=0x82,
                max_length=1024,
                timeout_ms=100,
                depth=2,
            )

        self.assertEqual(engine.cancelled, [0])
        self.assertEqual(sorted(engine.freed), [0, 1])

    def test_ctypes_async_engine_delivers_and_cancels_real_transfer_structs(self) -> None:
        class Usb:
            def __init__(self) -> None:
                self.structs = []
                self.pending = []
                self.assigned = {}
                self.values = iter((b"first", b"second"))
                self.freed = 0

            def libusb_alloc_transfer(self, iso_packets):
                transfer = _LibusbTransfer()
                pointer = ctypes.pointer(transfer)
                self.structs.append((transfer, pointer))
                return pointer

            def libusb_submit_transfer(self, pointer):
                address = ctypes.addressof(pointer.contents)
                try:
                    self.assigned[address] = next(self.values)
                except StopIteration:
                    pass
                self.pending.append(pointer)
                return 0

            def libusb_cancel_transfer(self, pointer):
                pointer.contents.status = 3
                if pointer not in self.pending:
                    self.pending.append(pointer)
                return 0

            def libusb_free_transfer(self, pointer):
                self.freed += 1

            def libusb_handle_events_timeout_completed(self, context, timeval, completed):
                if not self.pending:
                    time.sleep(0.001)
                    return 0
                pointer = self.pending.pop(0)
                address = ctypes.addressof(pointer.contents)
                value = self.assigned.pop(address, None)
                if pointer.contents.status != 3 and value is None:
                    self.pending.append(pointer)
                    time.sleep(0.001)
                    return 0
                if pointer.contents.status != 3:
                    ctypes.memmove(pointer.contents.buffer, value, len(value))
                    pointer.contents.actual_length = len(value)
                    pointer.contents.status = 0
                pointer.contents.callback(pointer)
                return 0

        usb = Usb()
        stream = PipelinedBulkReadStream(
            engine=_CtypesAsyncBulkReadEngine(usb),
            context=ctypes.c_void_p(1),
            handle=ctypes.c_void_p(2),
            endpoint=0x82,
            max_length=1024,
            timeout_ms=30_000,
            depth=2,
        )

        self.assertEqual(stream.read(5), b"first")
        self.assertEqual(stream.read(6), b"second")
        stream.close()

        self.assertEqual(usb.freed, 2)

    def test_pipelined_stream_preserves_submission_order_and_cancels_on_close(self) -> None:
        class Token:
            def __init__(self, number: int, completed) -> None:
                self.number = number
                self.completed = completed
                self.status = 0
                self.value = b""

        class Engine:
            def __init__(self) -> None:
                self.tokens: list[Token] = []
                self.pending: list[Token] = []
                self.values = iter((b"firstsecond", b"third"))
                self.freed: list[int] = []

            def allocate(self, handle, endpoint, max_length, timeout_ms, completed):
                token = Token(len(self.tokens), completed)
                self.tokens.append(token)
                return token

            def submit(self, token: Token) -> None:
                try:
                    token.value = next(self.values)
                except StopIteration:
                    token.value = b""
                    return
                token.status = 0
                self.pending.append(token)

            def cancel(self, token: Token) -> None:
                token.status = 3
                token.value = b""
                if token not in self.pending:
                    self.pending.append(token)

            def result(self, token: Token):
                return token.status, token.value

            def handle_events(self, context, timeout_seconds: float) -> None:
                self.assert_context = context
                if not self.pending:
                    time.sleep(min(timeout_seconds, 0.001))
                    return
                index = 1 if len(self.pending) > 1 else 0
                token = self.pending.pop(index)
                token.completed(token)

            def free(self, token: Token) -> None:
                self.freed.append(token.number)

        engine = Engine()
        stream = PipelinedBulkReadStream(
            engine=engine,
            context="context",
            handle="handle",
            endpoint=0x82,
            max_length=1024,
            timeout_ms=30_000,
            depth=2,
        )

        self.assertEqual(stream.read(5), b"first")
        self.assertEqual(stream.read(6), b"second")
        stream.close()

        self.assertEqual(sorted(engine.freed), [0, 1])

    def test_scan_reads_are_pipelined_and_quiesced_before_unlock(self) -> None:
        events: list[object] = []
        scan_status = b"S\0\0\0\0\0\0\0"
        data_header = b"D\3\0\0\0\0\0\0"

        class Stream:
            def __init__(self) -> None:
                self._values = iter((scan_status, data_header, b"abc", scan_status))

            def read(self, length: int) -> bytes:
                events.append(("stream-read", length))
                return next(self._values)

            def close(self) -> None:
                events.append("stream-close")

        stream = Stream()

        class Api:
            def init(self):
                return "context"

            def open_device(self, context, vendor_id, product_id):
                return "handle"

            def kernel_driver_active(self, handle, interface):
                return 0

            def claim_interface(self, handle, interface):
                events.append("claim")

            def open_bulk_read_stream(
                self, context, handle, endpoint, max_length, timeout_ms, depth
            ):
                events.append(
                    (
                        "stream-open",
                        context,
                        handle,
                        endpoint,
                        max_length,
                        timeout_ms,
                        depth,
                    )
                )
                return stream

            def bulk_write(self, handle, endpoint, payload, timeout_ms):
                events.append(("write", payload))

            def bulk_read(self, handle, endpoint, length, timeout_ms):
                events.append(("sync-read", length))
                return scan_status

            def release_interface(self, handle, interface):
                events.append("release")

            def close_device(self, handle):
                events.append("close-device")

            def exit(self, context):
                events.append("exit")

        transport = LibusbScannerTransport(api_factory=Api)
        settings = RGB300_PREVIEW_CONTRACT.settings_packet()

        transport.open()
        transport.write(settings, stream_response=True)
        self.assertEqual(transport.read(8), scan_status)
        self.assertEqual(transport.read(8), data_header)
        self.assertEqual(transport.read(3), b"abc")
        self.assertEqual(transport.read(8), scan_status)
        transport.stop_read_stream()
        transport.write(b"U\0\0\0")
        self.assertEqual(transport.read(8), scan_status)
        transport.close()

        self.assertEqual(
            events,
            [
                "claim",
                ("write", settings),
                (
                    "stream-open",
                    "context",
                    "handle",
                    0x82,
                    MAX_BAND_BYTES,
                    30_000,
                    8,
                ),
                ("stream-read", 8),
                ("stream-read", 8),
                ("stream-read", 3),
                ("stream-read", 8),
                "stream-close",
                ("write", b"U\0\0\0"),
                ("sync-read", 8),
                "release",
                "close-device",
                "exit",
            ],
        )

    def test_synchronous_scan_mode_never_submits_read_ahead_transfers(self) -> None:
        events: list[object] = []
        scan_status = b"S\0\0\0\0\0\0\0"

        class Api:
            def init(self):
                return "context"

            def open_device(self, context, vendor_id, product_id):
                return "handle"

            def kernel_driver_active(self, handle, interface):
                return 0

            def claim_interface(self, handle, interface):
                events.append("claim")

            def open_bulk_read_stream(self, *args, **kwargs):
                raise AssertionError("synchronous mode opened read-ahead")

            def bulk_write(self, handle, endpoint, payload, timeout_ms):
                events.append(("write", payload))

            def bulk_read(self, handle, endpoint, length, timeout_ms):
                events.append(("sync-read", length))
                return scan_status

            def release_interface(self, handle, interface):
                events.append("release")

            def close_device(self, handle):
                events.append("close-device")

            def exit(self, context):
                events.append("exit")

        transport = LibusbScannerTransport(api_factory=Api, read_ahead=False)
        settings = RGB300_PREVIEW_CONTRACT.settings_packet()

        transport.open()
        transport.write(settings, stream_response=True)
        self.assertEqual(transport.read(8), scan_status)
        transport.stop_read_stream()
        transport.write(b"U\0\0\0")
        self.assertEqual(transport.read(8), scan_status)
        transport.close()

        self.assertEqual(
            events,
            [
                "claim",
                ("write", settings),
                ("sync-read", 8),
                ("write", b"U\0\0\0"),
                ("sync-read", 8),
                "release",
                "close-device",
                "exit",
            ],
        )

    def test_release_failure_still_attempts_reattach_close_and_exit(self) -> None:
        events: list[str] = []

        class Api:
            def init(self):
                return "context"

            def open_device(self, context, vendor_id, product_id):
                return "handle"

            def kernel_driver_active(self, handle, interface):
                return 1

            def detach_kernel_driver(self, handle, interface):
                events.append("detach")

            def claim_interface(self, handle, interface):
                events.append("claim")

            def release_interface(self, handle, interface):
                events.append("release-failed")
                raise RuntimeError("simulated release failure")

            def attach_kernel_driver(self, handle, interface):
                events.append("attach")

            def close_device(self, handle):
                events.append("close-device")

            def exit(self, context):
                events.append("exit")

            def bulk_write(self, handle, endpoint, payload, timeout_ms):
                pass

            def bulk_read(self, handle, endpoint, length, timeout_ms):
                return b""

        transport = LibusbScannerTransport(api_factory=Api)
        transport.open()

        with self.assertRaisesRegex(AcquisitionIntegrityError, "cleanup"):
            transport.close()

        self.assertEqual(
            events,
            ["detach", "claim", "release-failed", "attach", "close-device", "exit"],
        )

    def test_transport_opens_only_cm205b_scanner_interface_and_releases_it(self) -> None:
        events: list[object] = []

        class Api:
            def init(self):
                events.append("init")
                return "context"

            def open_device(self, context, vendor_id: int, product_id: int):
                events.append(("open-device", context, vendor_id, product_id))
                return "handle"

            def kernel_driver_active(self, handle, interface: int) -> int:
                events.append(("driver-active", handle, interface))
                return 1

            def detach_kernel_driver(self, handle, interface: int) -> None:
                events.append(("detach", handle, interface))

            def claim_interface(self, handle, interface: int) -> None:
                events.append(("claim", handle, interface))

            def bulk_write(self, handle, endpoint: int, payload: bytes, timeout_ms: int) -> None:
                events.append(("write", handle, endpoint, payload, timeout_ms))

            def bulk_read(self, handle, endpoint: int, length: int, timeout_ms: int) -> bytes:
                events.append(("read", handle, endpoint, length, timeout_ms))
                return b"abc"

            def release_interface(self, handle, interface: int) -> None:
                events.append(("release", handle, interface))

            def attach_kernel_driver(self, handle, interface: int) -> None:
                events.append(("attach", handle, interface))

            def close_device(self, handle) -> None:
                events.append(("close-device", handle))

            def exit(self, context) -> None:
                events.append(("exit", context))

        transport = LibusbScannerTransport(api_factory=Api)

        transport.open()
        transport.write(b"L\0\0\0")
        received = transport.read(8)
        transport.close()

        self.assertEqual(received, b"abc")
        self.assertEqual(
            events,
            [
                "init",
                ("open-device", "context", 0x0550, 0x00FF),
                ("driver-active", "handle", 0),
                ("detach", "handle", 0),
                ("claim", "handle", 0),
                ("write", "handle", 0x02, b"L\0\0\0", 30_000),
                ("read", "handle", 0x82, 8, 30_000),
                ("release", "handle", 0),
                ("attach", "handle", 0),
                ("close-device", "handle"),
                ("exit", "context"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
