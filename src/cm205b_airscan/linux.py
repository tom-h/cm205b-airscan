"""Linux host operations used by the fixed privileged acquisition helper."""

from __future__ import annotations

import fcntl
import os
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .physical import ScannerOwnershipBusy, UsbDeviceIdentity

_ALLOWED_QUEUES = frozenset(("CM205b", "CM205b-Greyscale"))


@dataclass(frozen=True)
class LinuxHostPaths:
    usb_devices: Path = Path("/sys/bus/usb/devices")
    usblp_driver: Path = Path("/sys/bus/usb/drivers/usblp")
    scanner_lock: Path = Path("/run/lock/cm205b-scan.lock")


CommandRunner = Callable[[tuple[str, ...]], subprocess.CompletedProcess[str]]


def _run_command(command: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
    )


class LinuxCoordinatedHost:
    def __init__(
        self,
        *,
        paths: LinuxHostPaths = LinuxHostPaths(),
        allowed_queues: tuple[str, ...] = tuple(sorted(_ALLOWED_QUEUES)),
        run_command: CommandRunner = _run_command,
    ) -> None:
        self._allowed_queues = frozenset(allowed_queues)
        self._paths = paths
        self._run_command = run_command

    def probe_identity(self) -> UsbDeviceIdentity:
        for candidate in sorted(self._paths.usb_devices.iterdir()):
            try:
                vendor = int((candidate / "idVendor").read_text().strip(), 16)
                product = int((candidate / "idProduct").read_text().strip(), 16)
            except (OSError, ValueError):
                continue
            if (vendor, product) == (0x0550, 0x00FF):
                return UsbDeviceIdentity(vendor, product)
        return UsbDeviceIdentity(0, 0)

    @contextmanager
    def exclusive_scan(self) -> Iterator[None]:
        descriptor = os.open(
            self._paths.scanner_lock,
            os.O_RDWR | os.O_CREAT | os.O_CLOEXEC,
            0o660,
        )
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ScannerOwnershipBusy("another scanner operation is active") from error
            yield
        finally:
            os.close(descriptor)

    def has_pending_print_jobs(self) -> bool:
        completed = self._checked(("/usr/bin/lpstat", "-W", "not-completed", "-o"))
        return bool(completed.stdout.strip())

    def queue_is_enabled(self, queue: str) -> bool:
        self._require_queue(queue)
        completed = self._checked(("/usr/bin/lpstat", "-p", queue))
        line = completed.stdout.strip()
        if not line.startswith(f"printer {queue} "):
            raise RuntimeError("unexpected print queue status")
        if " enabled " in f" {line} ":
            return True
        if " disabled " in f" {line} ":
            return False
        raise RuntimeError("print queue status omitted enabled state")

    def disable_queue(self, queue: str) -> None:
        self._require_queue(queue)
        self._checked(("/usr/sbin/cupsdisable", queue))

    def enable_queue(self, queue: str) -> None:
        self._require_queue(queue)
        self._checked(("/usr/sbin/cupsenable", queue))

    def bound_usb_printer_interface(self, identity: UsbDeviceIdentity) -> str | None:
        if identity != UsbDeviceIdentity(0x0550, 0x00FF):
            return None
        for interface in sorted(self._paths.usblp_driver.glob("*:*")):
            if self._interface_matches(interface, identity):
                return interface.name
        return None

    def unbind_usb_printer(self, interface: str) -> None:
        self._write_binding("unbind", interface)

    def bind_usb_printer(self, interface: str) -> None:
        self._write_binding("bind", interface)

    def usb_printer_is_bound(self, interface: str) -> bool:
        return self._interface_matches(
            self._paths.usblp_driver / interface,
            UsbDeviceIdentity(0x0550, 0x00FF),
        )

    def _interface_matches(self, interface: Path, identity: UsbDeviceIdentity) -> bool:
        if not interface.is_symlink():
            return False
        try:
            device = interface.resolve(strict=True).parent
            vendor = int((device / "idVendor").read_text().strip(), 16)
            product = int((device / "idProduct").read_text().strip(), 16)
        except (OSError, ValueError):
            return False
        return (vendor, product) == (identity.vendor_id, identity.product_id)

    def _write_binding(self, operation: str, interface: str) -> None:
        if not interface or "/" in interface or "\0" in interface:
            raise RuntimeError("invalid USB printer interface")
        (self._paths.usblp_driver / operation).write_text(interface, encoding="ascii")

    def _checked(self, command: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        completed = self._run_command(command)
        if completed.returncode != 0:
            raise RuntimeError("required print-service command failed")
        return completed

    def _require_queue(self, queue: str) -> None:
        if queue not in self._allowed_queues:
            raise RuntimeError("print queue is outside the scanner allowlist")
