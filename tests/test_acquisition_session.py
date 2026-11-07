import collections
import unittest

from cm205b_airscan.acquisition import (
    Greyscale300A4Acquisition,
    Rgb300A4Acquisition,
    Rgb300PreviewAcquisition,
    Rgb600A4Acquisition,
)
from cm205b_airscan.contract import (
    GREYSCALE300_A4_CONTRACT,
    RGB300_A4_CONTRACT,
    RGB300_PREVIEW_CONTRACT,
    RGB600_A4_CONTRACT,
)
from cm205b_airscan.physical import AcquisitionIntegrityError
from cm205b_airscan.source import ScanSourceCancelled


def status(code: int = 0) -> bytes:
    return bytes((ord("S"), code, 0, 0, 0, 0, 0, 0))


def data_header(length: int) -> bytes:
    return bytes((ord("D"),)) + length.to_bytes(4, "little") + b"\0\0\0"


class ScriptedTransport:
    def __init__(self, responses: list[bytes | Exception]) -> None:
        self.responses = collections.deque(responses)
        self.writes: list[bytes] = []
        self.events: list[str] = []

    def open(self) -> None:
        self.events.append("open")

    def write(self, payload: bytes, *, stream_response: bool = False) -> None:
        self.writes.append(payload)

    def read(self, length: int) -> bytes:
        response = self.responses.popleft()
        if isinstance(response, Exception):
            raise response
        if len(response) > length:
            self.responses.appendleft(response[length:])
            return response[:length]
        return response

    def close(self) -> None:
        self.events.append("close")

    def stop_read_stream(self) -> None:
        pass


class AcquisitionSessionTest(unittest.TestCase):
    def test_preview_uses_recorded_bounded_two_second_lock_polling(self) -> None:
        delays: list[float] = []
        transport = ScriptedTransport([status(3), status(), status(), status(), status()])

        class Encoder:
            def encode_rgb300_preview(self, raster: bytes) -> bytes:
                raise AssertionError("partial raster reached encoder")

        acquisition = Rgb300PreviewAcquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
            lock_retry_delay=delays.append,
        )

        with self.assertRaisesRegex(AcquisitionIntegrityError, "byte count"):
            acquisition.acquire_rgb300_preview_jpeg()

        self.assertEqual(delays, [2.0])
        self.assertEqual(transport.writes[:2], [b"L\0\0\0"] * 2)
        self.assertEqual(transport.writes[-1], b"U\0\0\0")

    def test_greyscale_uses_recorded_bounded_two_second_lock_polling(self) -> None:
        delays: list[float] = []
        transport = ScriptedTransport(
            [
                status(3),
                status(2),
                status(),
                status(),
                status(),
                status(),
            ]
        )

        class Encoder:
            def encode_greyscale300_a4(self, raster: bytes) -> bytes:
                raise AssertionError("partial raster reached encoder")

        acquisition = Greyscale300A4Acquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
            lock_retry_delay=delays.append,
        )

        with self.assertRaisesRegex(AcquisitionIntegrityError, "byte count"):
            acquisition.acquire_greyscale300_a4_jpeg()

        self.assertEqual(delays, [2.0, 2.0])
        self.assertEqual(transport.writes[:3], [b"L\0\0\0"] * 3)
        self.assertEqual(transport.writes[-1], b"U\0\0\0")

    def test_greyscale_diagnostic_reports_only_bounded_transfer_metadata(self) -> None:
        diagnostics: list[dict[str, object]] = []
        transport = ScriptedTransport(
            [status(), status(), data_header(3), b"abc", status(), status()]
        )

        class Encoder:
            def encode_greyscale300_a4(self, raster: bytes) -> bytes:
                raise AssertionError("partial raster reached encoder")

        acquisition = Greyscale300A4Acquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
            diagnostic_observer=diagnostics.append,
        )

        with self.assertRaisesRegex(AcquisitionIntegrityError, "byte count"):
            acquisition.acquire_greyscale300_a4_jpeg()

        self.assertEqual(
            diagnostics,
            [
                {
                    "phase": "raster-validation",
                    "lock_status": 0,
                    "settings_status": 0,
                    "terminal_status": 0,
                    "unlock_status": 0,
                    "recovery_abort_status": None,
                    "recovery_unlock_status": None,
                    "cleanup_recovery": None,
                    "unlock_failure": None,
                    "band_count": 1,
                    "raster_bytes_received": 3,
                    "device_completed": True,
                    "cleanup_succeeded": True,
                    "error_type": "AcquisitionIntegrityError",
                }
            ],
        )

    def test_rgb300_and_overview_diagnostics_report_failed_acquisition_phase(self) -> None:
        from cm205b_airscan.acquisition import Rgb300A4Acquisition, Rgb300PreviewAcquisition

        for acquisition_type, method, encoder_method in (
            (Rgb300A4Acquisition, "acquire_rgb300_a4_jpeg", "encode_rgb300_a4"),
            (Rgb300PreviewAcquisition, "acquire_rgb300_preview_jpeg", "encode_rgb300_preview"),
        ):
            with self.subTest(method=method):
                diagnostics: list[dict[str, object]] = []
                transport = ScriptedTransport([status(3)] * 10)

                class Encoder:
                    def __getattr__(self, name):
                        if name != encoder_method:
                            raise AttributeError(name)
                        return lambda raster: self.fail(raster)

                    @staticmethod
                    def fail(_raster):
                        raise AssertionError("busy scanner reached encoder")

                acquisition = acquisition_type(
                    transport_factory=lambda: transport,
                    encoder=Encoder(),
                    diagnostic_observer=diagnostics.append,
                    **(
                        {"lock_retry_delay": lambda _: None}
                        if acquisition_type is Rgb300PreviewAcquisition
                        else {}
                    ),
                )
                with self.assertRaises(AcquisitionIntegrityError):
                    getattr(acquisition, method)()
                self.assertEqual(len(diagnostics), 1)
                self.assertEqual(diagnostics[0]["phase"], "scanner-lock")
                self.assertEqual(diagnostics[0]["lock_status"], 3)
                self.assertEqual(diagnostics[0]["band_count"], 0)
                self.assertTrue(diagnostics[0]["cleanup_succeeded"])
                self.assertEqual(diagnostics[0]["error_type"], "TemporaryScannerBusy")

    def test_rgb300_active_cancellation_drains_queued_raster_before_unlock(self) -> None:
        cancellation_requested = False
        band_size = 16384
        remaining = RGB300_A4_CONTRACT.expected_raster_bytes
        responses = [status(), status()]
        band = bytes(band_size)
        while remaining:
            chunk = band if remaining >= band_size else bytes(remaining)
            responses.extend((data_header(len(chunk)), chunk))
            remaining -= len(chunk)
        responses.extend((status(), status()))

        class CancelAfterFirstBandTransport(ScriptedTransport):
            def __init__(self) -> None:
                super().__init__(responses)
                self.read_count = 0

            def read(self, length: int) -> bytes:
                nonlocal cancellation_requested
                value = super().read(length)
                self.read_count += 1
                if self.read_count == 4:
                    cancellation_requested = True
                return value

        transport = CancelAfterFirstBandTransport()
        diagnostics: list[dict[str, object]] = []

        class Encoder:
            def encode_rgb300_a4(self, raster: bytes) -> bytes:
                raise AssertionError("canceled raster reached encoder")

        acquisition = Rgb300A4Acquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
            diagnostic_observer=diagnostics.append,
        )

        with self.assertRaises(ScanSourceCancelled):
            acquisition.acquire_rgb300_a4_jpeg(cancel_requested=lambda: cancellation_requested)

        self.assertEqual(transport.writes[-1], b"U\0\0\0")
        self.assertNotIn(b"A\0\0\0", transport.writes)
        self.assertEqual(transport.events, ["open", "close"])
        self.assertEqual(len(diagnostics), 1)
        # This fixture uses 16,384-byte bands: 1,608 full bands plus a tail.
        # The physical source uses different band lengths and reports 1,760.
        self.assertEqual(diagnostics[0]["band_count"], 1609)
        self.assertEqual(
            diagnostics[0]["raster_bytes_received"], RGB300_A4_CONTRACT.expected_raster_bytes
        )
        self.assertEqual(diagnostics[0]["terminal_status"], 0)
        self.assertEqual(diagnostics[0]["unlock_status"], 0)
        self.assertTrue(diagnostics[0]["device_completed"])
        self.assertTrue(diagnostics[0]["cleanup_succeeded"])
        self.assertEqual(diagnostics[0]["error_type"], "ScanSourceCancelled")

    def test_other_release_sources_drain_active_cancellation_before_unlock(self) -> None:
        for acquisition_type, contract, method in (
            (Rgb300PreviewAcquisition, RGB300_PREVIEW_CONTRACT, "acquire_rgb300_preview_jpeg"),
            (Greyscale300A4Acquisition, GREYSCALE300_A4_CONTRACT, "acquire_greyscale300_a4_jpeg"),
            (Rgb600A4Acquisition, RGB600_A4_CONTRACT, "acquire_rgb600_a4_jpeg"),
        ):
            with self.subTest(method=method):
                cancellation_requested = False
                band_size = 1024 * 1024
                remaining = contract.expected_raster_bytes
                responses = [status(), status()]
                band = bytes(band_size)
                while remaining:
                    chunk = band if remaining >= band_size else bytes(remaining)
                    responses.extend((data_header(len(chunk)), chunk))
                    remaining -= len(chunk)
                responses.extend((status(), status()))

                class CancelAfterFirstBandTransport(ScriptedTransport):
                    def __init__(self) -> None:
                        super().__init__(responses)
                        self.read_count = 0

                    def read(self, length: int) -> bytes:
                        nonlocal cancellation_requested
                        value = super().read(length)
                        self.read_count += 1
                        if self.read_count == 4:
                            cancellation_requested = True
                        return value

                class Encoder:
                    def encode_rgb300_preview(self, _raster):
                        raise AssertionError("canceled raster reached encoder")

                    encode_greyscale300_a4 = encode_rgb300_preview
                    encode_rgb600_a4 = encode_rgb300_preview

                transport = CancelAfterFirstBandTransport()
                diagnostics: list[dict[str, object]] = []
                acquisition = acquisition_type(
                    transport_factory=lambda: transport,
                    encoder=Encoder(),
                    diagnostic_observer=diagnostics.append,
                )
                with self.assertRaises(ScanSourceCancelled):
                    getattr(acquisition, method)(cancel_requested=lambda: cancellation_requested)
                self.assertEqual(transport.writes[-1], b"U\0\0\0")
                self.assertNotIn(b"A\0\0\0", transport.writes)
                self.assertEqual(
                    diagnostics[0]["raster_bytes_received"], contract.expected_raster_bytes
                )
                self.assertEqual(diagnostics[0]["terminal_status"], 0)
                self.assertEqual(diagnostics[0]["unlock_status"], 0)
                self.assertTrue(diagnostics[0]["device_completed"])
                self.assertTrue(diagnostics[0]["cleanup_succeeded"])
                self.assertEqual(diagnostics[0]["error_type"], "ScanSourceCancelled")

    def test_active_cancellation_drain_failures_remain_fail_closed(self) -> None:
        first_band = bytes(16384)

        class CancelAfterFirstBandTransport(ScriptedTransport):
            def __init__(self, responses: list[bytes | Exception]) -> None:
                super().__init__(
                    [status(), status(), data_header(len(first_band)), first_band] + responses
                )
                self.cancel_requested = False
                self.read_count = 0

            def read(self, length: int) -> bytes:
                value = super().read(length)
                self.read_count += 1
                if self.read_count == 4:
                    self.cancel_requested = True
                return value

        class Encoder:
            def encode_rgb300_a4(self, _raster):
                raise AssertionError("canceled or failed raster reached encoder")

        remaining = RGB300_A4_CONTRACT.expected_raster_bytes - len(first_band)
        completed_raster: list[bytes] = []
        while remaining:
            size = min(1024 * 1024, remaining)
            completed_raster.extend((data_header(size), bytes(size)))
            remaining -= size

        for name, responses, expected_writes, expected_cleanup, expected_terminal in (
            (
                "stalled-raster",
                [TimeoutError("stalled raster"), status(), status()],
                [b"A\0\0\0", b"U\0\0\0"],
                True,
                None,
            ),
            (
                "nonzero-terminal",
                [status(7), status(), status()],
                [b"A\0\0\0", b"U\0\0\0"],
                True,
                7,
            ),
            (
                "deadline",
                [TimeoutError("deadline"), status(), status()],
                [b"A\0\0\0", b"U\0\0\0"],
                True,
                None,
            ),
            (
                "failed-unlock",
                completed_raster + [status(), data_header(1)],
                [b"U\0\0\0", b"A\0\0\0"],
                False,
                0,
            ),
        ):
            with self.subTest(case=name):
                transport = CancelAfterFirstBandTransport(responses)
                diagnostics: list[dict[str, object]] = []
                acquisition = Rgb300A4Acquisition(
                    transport_factory=lambda: transport,
                    encoder=Encoder(),
                    diagnostic_observer=diagnostics.append,
                )
                with self.assertRaises(AcquisitionIntegrityError):
                    acquisition.acquire_rgb300_a4_jpeg(
                        cancel_requested=lambda: transport.cancel_requested
                    )
                self.assertEqual(transport.writes[-len(expected_writes) :], expected_writes)
                self.assertEqual(transport.events, ["open", "close"])
                self.assertEqual(len(diagnostics), 1)
                self.assertEqual(diagnostics[0]["terminal_status"], expected_terminal)
                self.assertEqual(diagnostics[0]["cleanup_succeeded"], expected_cleanup)
                if name == "failed-unlock":
                    self.assertEqual(diagnostics[0]["unlock_failure"], "response")
                self.assertLessEqual(
                    diagnostics[0]["raster_bytes_received"],
                    RGB300_A4_CONTRACT.expected_raster_bytes,
                )

    def test_contract_deadline_is_active_until_cleanup_is_protected(self) -> None:
        events: list[str] = []
        band_size = 1024 * 1024
        remaining = RGB300_A4_CONTRACT.expected_raster_bytes
        responses = [status(), status()]
        while remaining:
            length = min(band_size, remaining)
            responses.extend((data_header(length), bytes(length)))
            remaining -= length
        responses.extend((status(), status()))

        class Transport(ScriptedTransport):
            def close(self) -> None:
                events.append("transport-close")
                super().close()

        transport = Transport(responses)

        class Guard:
            def __init__(self, seconds: int) -> None:
                self.seconds = seconds

            def __enter__(self):
                events.append(f"deadline:{self.seconds}")
                return self

            def protect_cleanup(self) -> None:
                events.append("protect-cleanup")

            def __exit__(self, *args) -> None:
                events.append("deadline-exit")

        class Encoder:
            def encode_rgb300_a4(self, raster: bytes) -> bytes:
                events.append("encode")
                return b"jpeg"

        Rgb300A4Acquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
            guard_factory=Guard,
        ).acquire_rgb300_a4_jpeg()

        self.assertEqual(
            events,
            [
                "deadline:90",
                "protect-cleanup",
                "transport-close",
                "deadline-exit",
                "encode",
            ],
        )

    def test_abort_failure_still_attempts_unlock_and_close_and_blocks_result(self) -> None:
        transport = ScriptedTransport(
            [status(), status(), TimeoutError("simulated deadline"), status(9), status()]
        )

        class Encoder:
            def encode_rgb300_a4(self, raster: bytes) -> bytes:
                raise AssertionError("cleanup-failed raster reached encoder")

        acquisition = Rgb300A4Acquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
        )

        with self.assertRaisesRegex(AcquisitionIntegrityError, "cleanup"):
            acquisition.acquire_rgb300_a4_jpeg()

        self.assertEqual(transport.writes[-2:], [b"A\0\0\0", b"U\0\0\0"])
        self.assertEqual(transport.events, ["open", "close"])

    def test_timed_out_read_is_aborted_unlocked_closed_and_never_encoded(self) -> None:
        transport = ScriptedTransport(
            [status(), status(), TimeoutError("simulated deadline"), status(), status()]
        )

        class Encoder:
            def encode_rgb300_a4(self, raster: bytes) -> bytes:
                raise AssertionError("timed-out raster reached encoder")

        acquisition = Rgb300A4Acquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
        )

        with self.assertRaisesRegex(AcquisitionIntegrityError, "acquisition failed"):
            acquisition.acquire_rgb300_a4_jpeg()

        self.assertEqual(transport.writes[-2:], [b"A\0\0\0", b"U\0\0\0"])
        self.assertEqual(transport.events, ["open", "close"])

    def test_oversized_band_is_aborted_unlocked_and_never_encoded(self) -> None:
        transport = ScriptedTransport(
            [status(), status(), data_header(1024 * 1024 + 1), status(), status()]
        )

        class Encoder:
            def encode_rgb300_a4(self, raster: bytes) -> bytes:
                raise AssertionError("oversized raster reached encoder")

        acquisition = Rgb300A4Acquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
        )

        with self.assertRaisesRegex(AcquisitionIntegrityError, "band length"):
            acquisition.acquire_rgb300_a4_jpeg()

        self.assertEqual(transport.writes[-2:], [b"A\0\0\0", b"U\0\0\0"])
        self.assertEqual(transport.events, ["open", "close"])

    def test_short_completed_raster_is_rejected_without_encoding(self) -> None:
        transport = ScriptedTransport(
            [status(), status(), data_header(3), b"rgb", status(), status()]
        )

        class Encoder:
            def encode_rgb300_a4(self, raster: bytes) -> bytes:
                raise AssertionError("partial raster reached encoder")

        acquisition = Rgb300A4Acquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
        )

        with self.assertRaisesRegex(AcquisitionIntegrityError, "byte count"):
            acquisition.acquire_rgb300_a4_jpeg()

        self.assertEqual(transport.writes[-1], b"U\0\0\0")
        self.assertEqual(transport.events, ["open", "close"])

    def test_complete_exact_raster_is_encoded_only_after_usb_cleanup(self) -> None:
        band_size = 1024 * 1024
        remaining = RGB300_A4_CONTRACT.expected_raster_bytes
        responses = [status(), status()]
        while remaining:
            length = min(band_size, remaining)
            responses.extend((data_header(length), bytes(length)))
            remaining -= length
        responses.extend((status(), status()))
        transport = ScriptedTransport(responses)

        class Encoder:
            def encode_rgb300_a4(self, raster: bytes) -> bytes:
                self.assert_cleanup_completed()
                self.assert_exact_size(raster)
                return b"encoded-jpeg"

            @staticmethod
            def assert_cleanup_completed() -> None:
                if transport.events != ["open", "close"]:
                    raise AssertionError("encoding occurred before USB cleanup")

            @staticmethod
            def assert_exact_size(raster: bytes) -> None:
                if len(raster) != RGB300_A4_CONTRACT.expected_raster_bytes:
                    raise AssertionError("encoder received an incomplete raster")

        result = Rgb300A4Acquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
        ).acquire_rgb300_a4_jpeg()

        self.assertEqual(result.document, b"encoded-jpeg")
        self.assertEqual(result.raster_bytes_received, 26_357_760)
        self.assertTrue(result.acquisition_completed)
        self.assertEqual(transport.writes[0], b"L\0\0\0")
        self.assertEqual(transport.writes[1][0:4], b"I\0\0\0")
        self.assertEqual(len(transport.writes[1]), 164)
        self.assertEqual(transport.writes[2], b"U\0\0\0")

    def test_completed_scan_recovers_one_failed_unlock_before_encoding(self) -> None:
        responses = [status(), status()]
        remaining = RGB300_A4_CONTRACT.expected_raster_bytes
        while remaining:
            length = min(1024 * 1024, remaining)
            responses.extend((data_header(length), bytes(length)))
            remaining -= length
        responses.extend((status(), status(3), status(), status()))
        transport = ScriptedTransport(responses)

        class Encoder:
            def encode_rgb300_a4(self, raster: bytes) -> bytes:
                if transport.events != ["open", "close"]:
                    raise AssertionError("encoding occurred before recovered cleanup")
                return b"recovered-jpeg"

        result = Rgb300A4Acquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
        ).acquire_rgb300_a4_jpeg()

        self.assertEqual(result.document, b"recovered-jpeg")
        self.assertEqual(
            transport.writes[-3:],
            [b"U\0\0\0", b"A\0\0\0", b"U\0\0\0"],
        )

    def test_completed_scan_recovery_is_bounded_and_blocks_unconfirmed_result(
        self,
    ) -> None:
        responses = [status(), status()]
        remaining = RGB300_A4_CONTRACT.expected_raster_bytes
        while remaining:
            length = min(1024 * 1024, remaining)
            responses.extend((data_header(length), bytes(length)))
            remaining -= length
        responses.extend((status(), status(3), status(), status(3)))
        transport = ScriptedTransport(responses)

        class Encoder:
            def encode_rgb300_a4(self, raster: bytes) -> bytes:
                raise AssertionError("unconfirmed recovery reached encoder")

        with self.assertRaisesRegex(AcquisitionIntegrityError, "cleanup"):
            Rgb300A4Acquisition(
                transport_factory=lambda: transport,
                encoder=Encoder(),
            ).acquire_rgb300_a4_jpeg()

        self.assertEqual(
            transport.writes[-3:],
            [b"U\0\0\0", b"A\0\0\0", b"U\0\0\0"],
        )
        self.assertEqual(transport.events, ["open", "close"])

    def test_completed_scan_recovery_reports_only_bounded_status_metadata(
        self,
    ) -> None:
        expected_bytes = 8_785_920
        responses = [status(), status()]
        remaining = expected_bytes
        while remaining:
            length = min(1024 * 1024, remaining)
            responses.extend((data_header(length), bytes(length)))
            remaining -= length
        responses.extend((status(), status(3), status(), status()))
        transport = ScriptedTransport(responses)
        diagnostics: list[dict[str, object]] = []

        class Encoder:
            def encode_greyscale300_a4(self, raster: bytes) -> bytes:
                return b"recovered-greyscale"

        result = Greyscale300A4Acquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
            diagnostic_observer=diagnostics.append,
        ).acquire_greyscale300_a4_jpeg()

        self.assertEqual(result.document, b"recovered-greyscale")
        self.assertEqual(diagnostics[0]["unlock_status"], 3)
        self.assertEqual(diagnostics[0]["recovery_abort_status"], 0)
        self.assertEqual(diagnostics[0]["recovery_unlock_status"], 0)
        self.assertEqual(
            diagnostics[0]["cleanup_recovery"],
            "completed_scan_abort_unlock",
        )

    def test_completed_scan_recovers_one_unlock_transport_exception(self) -> None:
        responses = [status(), status()]
        remaining = 8_785_920
        while remaining:
            length = min(1024 * 1024, remaining)
            responses.extend((data_header(length), bytes(length)))
            remaining -= length
        responses.extend(
            (
                status(),
                RuntimeError("simulated unlock response transport failure"),
                status(),
                status(),
            )
        )
        transport = ScriptedTransport(responses)

        class Encoder:
            def encode_greyscale300_a4(self, raster: bytes) -> bytes:
                return b"recovered-after-transport-error"

        diagnostics: list[dict[str, object]] = []
        result = Greyscale300A4Acquisition(
            transport_factory=lambda: transport,
            encoder=Encoder(),
            diagnostic_observer=diagnostics.append,
        ).acquire_greyscale300_a4_jpeg()

        self.assertEqual(result.document, b"recovered-after-transport-error")
        self.assertEqual(diagnostics[0]["unlock_failure"], "response")
        self.assertEqual(
            transport.writes[-3:],
            [b"U\0\0\0", b"A\0\0\0", b"U\0\0\0"],
        )

    def test_completed_scan_remains_fail_closed_when_protocol_recovery_fails(
        self,
    ) -> None:
        responses = [status(), status()]
        remaining = 8_785_920
        while remaining:
            length = min(1024 * 1024, remaining)
            responses.extend((data_header(length), bytes(length)))
            remaining -= length
        responses.extend(
            (
                status(),
                RuntimeError("simulated unlock response timeout"),
                RuntimeError("simulated abort response timeout"),
            )
        )

        class ResettableTransport(ScriptedTransport):
            reset_calls = 0

            def reset_after_cleanup_failure(self) -> None:
                self.reset_calls += 1

        transport = ResettableTransport(responses)
        diagnostics: list[dict[str, object]] = []

        class Encoder:
            def encode_greyscale300_a4(self, raster: bytes) -> bytes:
                raise AssertionError("unconfirmed cleanup reached encoder")

        with self.assertRaisesRegex(AcquisitionIntegrityError, "cleanup"):
            Greyscale300A4Acquisition(
                transport_factory=lambda: transport,
                encoder=Encoder(),
                diagnostic_observer=diagnostics.append,
            ).acquire_greyscale300_a4_jpeg()

        self.assertEqual(transport.reset_calls, 0)
        self.assertEqual(transport.events, ["open", "close"])
        self.assertEqual(
            diagnostics[0]["cleanup_recovery"],
            "completed_scan_abort_unlock",
        )

    def test_lock_response_failure_is_an_explicit_fault_without_logical_reset(
        self,
    ) -> None:
        class ResettableTransport(ScriptedTransport):
            reset_calls = 0

            def reset_after_cleanup_failure(self) -> None:
                self.reset_calls += 1

        transport = ResettableTransport([RuntimeError("simulated stale lock response timeout")])

        class Encoder:
            def encode_greyscale300_a4(self, raster: bytes) -> bytes:
                raise AssertionError("stale lock state reached encoder")

        with self.assertRaisesRegex(AcquisitionIntegrityError, "acquisition failed"):
            Greyscale300A4Acquisition(
                transport_factory=lambda: transport,
                encoder=Encoder(),
            ).acquire_greyscale300_a4_jpeg()

        self.assertEqual(transport.writes, [b"L\0\0\0"])
        self.assertEqual(transport.reset_calls, 0)
        self.assertEqual(transport.events, ["open", "close"])


if __name__ == "__main__":
    unittest.main()
