import unittest

from cm205b_airscan.physical import (
    PhysicalAcquisitionResult,
    ScannerOwnershipBusy,
    TemporaryScannerBusy,
    UsbDeviceIdentity,
)
from cm205b_airscan.retry import RetryingPhysicalBoundary
from cm205b_airscan.source import ScanSourceCancelled


class BusyRetryTest(unittest.TestCase):
    def test_native_greyscale_gets_the_same_single_temporary_busy_retry(self) -> None:
        events: list[str] = []
        completed = PhysicalAcquisitionResult(
            document=b"greyscale-jpeg",
            raster_bytes_received=8_785_920,
            expected_raster_bytes=8_785_920,
            acquisition_completed=True,
            cleanup_succeeded=True,
            print_queues_restored=True,
            usb_printer_restored=True,
        )

        class Boundary:
            def __init__(self) -> None:
                self.attempts = 0

            def acquire_greyscale300_a4_jpeg(self) -> PhysicalAcquisitionResult:
                self.attempts += 1
                events.append(f"attempt:{self.attempts}")
                if self.attempts == 1:
                    raise TemporaryScannerBusy("temporary lock status")
                return completed

        retrying = RetryingPhysicalBoundary(
            boundary=Boundary(),
            delay=lambda seconds: events.append(f"delay:{seconds}"),
        )

        result = retrying.acquire_greyscale300_a4_jpeg()

        self.assertIs(result, completed)
        self.assertEqual(events, ["attempt:1", "delay:30", "attempt:2"])

    def test_print_or_scan_ownership_conflict_is_returned_without_internal_retry(self) -> None:
        events: list[str] = []

        class Boundary:
            def probe_identity(self) -> UsbDeviceIdentity:
                return UsbDeviceIdentity(0x0550, 0x00FF)

            def acquire_rgb300_a4_jpeg(self) -> PhysicalAcquisitionResult:
                events.append("attempt")
                raise ScannerOwnershipBusy("printing is active or queued")

        retrying = RetryingPhysicalBoundary(
            boundary=Boundary(),
            delay=lambda seconds: events.append(f"delay:{seconds}"),
        )

        with self.assertRaises(ScannerOwnershipBusy):
            retrying.acquire_rgb300_a4_jpeg()

        self.assertEqual(events, ["attempt"])

    def test_cancellation_during_busy_delay_prevents_second_attempt(self) -> None:
        cancellation_requested = False

        class Boundary:
            def __init__(self) -> None:
                self.attempts = 0

            def probe_identity(self) -> UsbDeviceIdentity:
                return UsbDeviceIdentity(0x0550, 0x00FF)

            def acquire_rgb300_a4_jpeg(self, *, cancel_requested):
                self.attempts += 1
                if not cancel_requested():
                    raise TemporaryScannerBusy("temporary lock status")
                raise AssertionError("canceled retry reached the scanner")

        boundary = Boundary()

        def delay(_seconds: float) -> None:
            nonlocal cancellation_requested
            cancellation_requested = True

        retrying = RetryingPhysicalBoundary(boundary=boundary, delay=delay)

        with self.assertRaises(ScanSourceCancelled):
            retrying.acquire_rgb300_a4_jpeg(cancel_requested=lambda: cancellation_requested)

        self.assertEqual(boundary.attempts, 1)

    def test_one_temporary_busy_result_gets_one_fully_restored_delayed_retry(self) -> None:
        events: list[str] = []
        completed = PhysicalAcquisitionResult(
            document=b"jpeg",
            raster_bytes_received=26_357_760,
            expected_raster_bytes=26_357_760,
            acquisition_completed=True,
            cleanup_succeeded=True,
            print_queues_restored=True,
            usb_printer_restored=True,
        )

        class Boundary:
            def __init__(self) -> None:
                self.attempts = 0

            def probe_identity(self) -> UsbDeviceIdentity:
                return UsbDeviceIdentity(0x0550, 0x00FF)

            def acquire_rgb300_a4_jpeg(self) -> PhysicalAcquisitionResult:
                self.attempts += 1
                events.append(f"attempt:{self.attempts}")
                if self.attempts == 1:
                    raise TemporaryScannerBusy("temporary lock status")
                return completed

        boundary = RetryingPhysicalBoundary(
            boundary=Boundary(),
            delay=lambda seconds: events.append(f"delay:{seconds}"),
        )

        result = boundary.acquire_rgb300_a4_jpeg()

        self.assertIs(result, completed)
        self.assertEqual(events, ["attempt:1", "delay:30", "attempt:2"])


if __name__ == "__main__":
    unittest.main()
