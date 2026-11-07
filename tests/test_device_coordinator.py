import contextlib
import unittest

from cm205b_airscan.coordinator import (
    AcquiredDocument,
    CoordinatedPhysicalBoundary,
)
from cm205b_airscan.physical import AcquisitionIntegrityError, UsbDeviceIdentity
from cm205b_airscan.source import ScanSourceCancelled


class FakeHost:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.queue_states = {"CM205b": True, "CM205b-Greyscale": False}
        self.printer_bound = True
        self.pending_results = [False, False]

    def probe_identity(self) -> UsbDeviceIdentity:
        self.events.append("probe")
        return UsbDeviceIdentity(0x0550, 0x00FF)

    @contextlib.contextmanager
    def exclusive_scan(self):
        self.events.append("lock")
        try:
            yield
        finally:
            self.events.append("unlock")

    def has_pending_print_jobs(self) -> bool:
        self.events.append("spool-check")
        return self.pending_results.pop(0)

    def queue_is_enabled(self, queue: str) -> bool:
        return self.queue_states[queue]

    def disable_queue(self, queue: str) -> None:
        self.events.append(f"disable:{queue}")
        self.queue_states[queue] = False

    def enable_queue(self, queue: str) -> None:
        self.events.append(f"enable:{queue}")
        self.queue_states[queue] = True

    def bound_usb_printer_interface(self, identity: UsbDeviceIdentity) -> str | None:
        if identity != UsbDeviceIdentity(0x0550, 0x00FF):
            raise AssertionError("wrong identity")
        return "1-1.2:1.1" if self.printer_bound else None

    def unbind_usb_printer(self, interface: str) -> None:
        self.events.append(f"unbind:{interface}")
        self.printer_bound = False

    def bind_usb_printer(self, interface: str) -> None:
        self.events.append(f"bind:{interface}")
        self.printer_bound = True

    def usb_printer_is_bound(self, interface: str) -> bool:
        return self.printer_bound


class DeviceCoordinatorTest(unittest.TestCase):
    def test_rgb600_uses_shared_print_and_usb_coordination(self) -> None:
        events: list[str] = []

        class Rgb600Acquisition:
            def acquire_rgb600_a4_jpeg(self) -> AcquiredDocument:
                events.append("acquire-rgb600")
                return AcquiredDocument(
                    document=b"private-rgb600-jpeg",
                    raster_bytes_received=105_431_040,
                    acquisition_completed=True,
                )

        host = FakeHost(events)
        boundary = CoordinatedPhysicalBoundary(
            host=host,
            acquisition=None,
            rgb600_acquisition=Rgb600Acquisition(),
            print_queues=("CM205b", "CM205b-Greyscale"),
        )

        result = boundary.acquire_rgb600_a4_jpeg()

        self.assertEqual(result.document, b"private-rgb600-jpeg")
        self.assertEqual(result.raster_bytes_received, 105_431_040)
        self.assertTrue(result.cleanup_succeeded)
        self.assertEqual(host.queue_states, {"CM205b": True, "CM205b-Greyscale": False})
        self.assertTrue(host.printer_bound)
        self.assertIn("acquire-rgb600", events)

    def test_native_greyscale_uses_shared_print_and_usb_coordination(self) -> None:
        events: list[str] = []

        class GreyscaleAcquisition:
            def acquire_greyscale300_a4_jpeg(self) -> AcquiredDocument:
                events.append("acquire-greyscale")
                return AcquiredDocument(
                    document=b"private-greyscale-jpeg",
                    raster_bytes_received=8_785_920,
                    acquisition_completed=True,
                )

        host = FakeHost(events)
        boundary = CoordinatedPhysicalBoundary(
            host=host,
            acquisition=None,
            greyscale_acquisition=GreyscaleAcquisition(),
            print_queues=("CM205b", "CM205b-Greyscale"),
        )

        result = boundary.acquire_greyscale300_a4_jpeg()

        self.assertEqual(result.document, b"private-greyscale-jpeg")
        self.assertEqual(result.raster_bytes_received, 8_785_920)
        self.assertTrue(result.cleanup_succeeded)
        self.assertEqual(host.queue_states, {"CM205b": True, "CM205b-Greyscale": False})
        self.assertTrue(host.printer_bound)
        self.assertIn("acquire-greyscale", events)

    def test_cancellation_restores_printing_before_it_is_reported(self) -> None:
        events: list[str] = []

        class CancelledAcquisition:
            def acquire_rgb300_a4_jpeg(self, *, cancel_requested) -> AcquiredDocument:
                events.append("acquire-canceled")
                self.assert_canceled(cancel_requested)
                raise ScanSourceCancelled("canceled after USB cleanup")

            @staticmethod
            def assert_canceled(cancel_requested) -> None:
                if not cancel_requested():
                    raise AssertionError("cancellation callback was not propagated")

        host = FakeHost(events)
        boundary = CoordinatedPhysicalBoundary(
            host=host,
            acquisition=CancelledAcquisition(),
            print_queues=("CM205b", "CM205b-Greyscale"),
        )

        with self.assertRaises(ScanSourceCancelled):
            boundary.acquire_rgb300_a4_jpeg(cancel_requested=lambda: True)

        self.assertEqual(host.queue_states, {"CM205b": True, "CM205b-Greyscale": False})
        self.assertTrue(host.printer_bound)
        self.assertEqual(
            events[-4:],
            ["acquire-canceled", "bind:1-1.2:1.1", "enable:CM205b", "unlock"],
        )

    def test_print_job_arriving_during_pause_restores_queue_without_touching_usb(self) -> None:
        events: list[str] = []
        host = FakeHost(events)
        host.pending_results = [False, True]

        class Acquisition:
            def acquire_rgb300_a4_jpeg(self) -> AcquiredDocument:
                events.append("acquire")
                raise AssertionError("print submission race reached acquisition")

        boundary = CoordinatedPhysicalBoundary(
            host=host,
            acquisition=Acquisition(),
            print_queues=("CM205b", "CM205b-Greyscale"),
        )

        with self.assertRaisesRegex(AcquisitionIntegrityError, "print job arrived"):
            boundary.acquire_rgb300_a4_jpeg()

        self.assertTrue(host.queue_states["CM205b"])
        self.assertFalse(any(event.startswith("unbind:") for event in events))
        self.assertNotIn("acquire", events)

    def test_pending_print_job_fails_before_queue_usb_or_acquisition_mutation(self) -> None:
        events: list[str] = []
        host = FakeHost(events)
        host.pending_results = [True]

        class Acquisition:
            def acquire_rgb300_a4_jpeg(self) -> AcquiredDocument:
                events.append("acquire")
                raise AssertionError("active print spool reached acquisition")

        boundary = CoordinatedPhysicalBoundary(
            host=host,
            acquisition=Acquisition(),
            print_queues=("CM205b", "CM205b-Greyscale"),
        )

        with self.assertRaisesRegex(AcquisitionIntegrityError, "printing"):
            boundary.acquire_rgb300_a4_jpeg()

        self.assertEqual(events, ["lock", "spool-check", "unlock"])
        self.assertEqual(host.queue_states, {"CM205b": True, "CM205b-Greyscale": False})
        self.assertTrue(host.printer_bound)

    def test_cleanup_failure_still_attempts_every_restoration_and_prevents_result(self) -> None:
        events: list[str] = []

        class BindFailedHost(FakeHost):
            def bind_usb_printer(self, interface: str) -> None:
                self.events.append(f"bind-failed:{interface}")
                raise RuntimeError("simulated bind failure")

        class Acquisition:
            def acquire_rgb300_a4_jpeg(self) -> AcquiredDocument:
                events.append("acquire")
                return AcquiredDocument(
                    document=b"must-not-escape",
                    raster_bytes_received=26_357_760,
                    acquisition_completed=True,
                )

        host = BindFailedHost(events)
        boundary = CoordinatedPhysicalBoundary(
            host=host,
            acquisition=Acquisition(),
            print_queues=("CM205b", "CM205b-Greyscale"),
        )

        with self.assertRaisesRegex(AcquisitionIntegrityError, "restoration failed"):
            boundary.acquire_rgb300_a4_jpeg()

        self.assertTrue(host.queue_states["CM205b"])
        self.assertIn("enable:CM205b", events)
        self.assertEqual(events[-1], "unlock")

    def test_acquisition_failure_restores_printing_before_reporting_failure(self) -> None:
        events: list[str] = []

        class FailedAcquisition:
            def acquire_rgb300_a4_jpeg(self) -> AcquiredDocument:
                events.append("acquire-failed")
                raise RuntimeError("simulated USB timeout")

        host = FakeHost(events)
        boundary = CoordinatedPhysicalBoundary(
            host=host,
            acquisition=FailedAcquisition(),
            print_queues=("CM205b", "CM205b-Greyscale"),
        )

        with self.assertRaisesRegex(AcquisitionIntegrityError, "physical acquisition failed"):
            boundary.acquire_rgb300_a4_jpeg()

        self.assertEqual(host.queue_states, {"CM205b": True, "CM205b-Greyscale": False})
        self.assertTrue(host.printer_bound)
        self.assertEqual(
            events[-4:],
            ["acquire-failed", "bind:1-1.2:1.1", "enable:CM205b", "unlock"],
        )

    def test_success_restores_only_the_queues_that_were_enabled_and_rebinds_usb(self) -> None:
        events: list[str] = []

        class Acquisition:
            def acquire_rgb300_a4_jpeg(self) -> AcquiredDocument:
                events.append("acquire")
                return AcquiredDocument(
                    document=b"private-jpeg",
                    raster_bytes_received=26_357_760,
                    acquisition_completed=True,
                )

        host = FakeHost(events)
        boundary = CoordinatedPhysicalBoundary(
            host=host,
            acquisition=Acquisition(),
            print_queues=("CM205b", "CM205b-Greyscale"),
        )

        identity = boundary.probe_identity()
        result = boundary.acquire_rgb300_a4_jpeg()

        self.assertEqual(identity, UsbDeviceIdentity(0x0550, 0x00FF))
        self.assertEqual(result.document, b"private-jpeg")
        self.assertTrue(result.cleanup_succeeded)
        self.assertTrue(result.print_queues_restored)
        self.assertTrue(result.usb_printer_restored)
        self.assertEqual(host.queue_states, {"CM205b": True, "CM205b-Greyscale": False})
        self.assertTrue(host.printer_bound)
        self.assertEqual(
            events,
            [
                "probe",
                "lock",
                "spool-check",
                "disable:CM205b",
                "spool-check",
                "unbind:1-1.2:1.1",
                "acquire",
                "bind:1-1.2:1.1",
                "enable:CM205b",
                "unlock",
            ],
        )


if __name__ == "__main__":
    unittest.main()
