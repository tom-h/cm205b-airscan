import subprocess
import tempfile
import unittest
from pathlib import Path

from cm205b_airscan.coordinator import AcquiredDocument, CoordinatedPhysicalBoundary
from cm205b_airscan.linux import LinuxCoordinatedHost, LinuxHostPaths
from cm205b_airscan.physical import UsbDeviceIdentity


class StatefulPrintCommands:
    def __init__(self) -> None:
        self.queues = {"CM205b": True, "CM205b-Greyscale": False}
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, command: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        self.calls.append(command)
        if command == ("/usr/bin/lpstat", "-W", "not-completed", "-o"):
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:2] == ("/usr/bin/lpstat", "-p"):
            queue = command[2]
            state = "enabled" if self.queues[queue] else "disabled"
            return subprocess.CompletedProcess(
                command, 0, f"printer {queue} is idle.  {state} since now\n", ""
            )
        if command[0] == "/usr/sbin/cupsdisable":
            self.queues[command[1]] = False
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[0] == "/usr/sbin/cupsenable":
            self.queues[command[1]] = True
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(f"unexpected command: {command!r}")


class LinuxHostTest(unittest.TestCase):
    def test_linux_host_runs_the_coordinated_scan_with_fixed_scanner_targets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            device = root / "devices" / "1-1.2"
            interface = device / "1-1.2:1.1"
            interface.mkdir(parents=True)
            (device / "idVendor").write_text("0550\n", encoding="ascii")
            (device / "idProduct").write_text("00ff\n", encoding="ascii")
            usblp = root / "drivers" / "usblp"
            usblp.mkdir(parents=True)
            (usblp / "bind").write_text("", encoding="ascii")
            (usblp / "unbind").write_text("", encoding="ascii")
            (usblp / interface.name).symlink_to(interface)

            commands = StatefulPrintCommands()
            host = LinuxCoordinatedHost(
                paths=LinuxHostPaths(
                    usb_devices=device.parent,
                    usblp_driver=usblp,
                    scanner_lock=root / "cm205b-scan.lock",
                ),
                run_command=commands,
            )

            class Acquisition:
                def acquire_rgb300_a4_jpeg(self) -> AcquiredDocument:
                    return AcquiredDocument(b"jpeg", 26_357_760, True)

            boundary = CoordinatedPhysicalBoundary(
                host=host,
                acquisition=Acquisition(),
            )

            self.assertEqual(boundary.probe_identity(), UsbDeviceIdentity(0x0550, 0x00FF))
            result = boundary.acquire_rgb300_a4_jpeg()

            self.assertEqual(result.document, b"jpeg")
            self.assertEqual(commands.queues, {"CM205b": True, "CM205b-Greyscale": False})
            self.assertEqual((usblp / "unbind").read_text(encoding="ascii"), interface.name)
            self.assertEqual((usblp / "bind").read_text(encoding="ascii"), interface.name)
            self.assertEqual(
                [call for call in commands.calls if call[0].startswith("/usr/sbin/cups")],
                [
                    ("/usr/sbin/cupsdisable", "CM205b"),
                    ("/usr/sbin/cupsenable", "CM205b"),
                ],
            )


if __name__ == "__main__":
    unittest.main()
