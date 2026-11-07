"""Bounded Linux deployment boundary. Only the two scanner units may be mutated."""

import hashlib
import importlib.metadata
import json
import pwd
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from .deployment import DeploymentError

PROTECTED_SERVICES = (
    "cups.service",
    "avahi-daemon.service",
    "ssh.service",
    "NetworkManager.service",
)
PROTECTED_PATHS = (
    "/etc/cups/printers.conf",
    "/etc/cups/ppd",
    "/etc/cups/cupsd.conf",
    "/etc/dnsmasq.d",
    "/etc/network",
    "/etc/NetworkManager/system-connections",
    "/etc/dhcpcd.conf",
    "/etc/hosts",
    "/etc/hostname",
    "/etc/resolv.conf",
    "/etc/avahi",
    "/etc/ssh/sshd_config",
    "/etc/ssh/sshd_config.d",
    "/etc/nftables.conf",
)


def run_command(args):
    return subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=310 if args[:2] == ("systemctl", "stop") else 30,
        check=False,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
    )


def check_listener(address, port):
    with socket.socket() as probe:
        # Match the HTTP server: recently closed health connections may remain
        # in TIME_WAIT. This still refuses an existing listening socket.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((address, port))
        except OSError as error:
            raise DeploymentError("listener conflict") from error


class SystemdServices:
    def __init__(
        self,
        *,
        run=run_command,
        checkpoint=lambda point: None,
        runtime_directory=Path("/run/cm205b-airscan"),
    ):
        self.run = run
        self.checkpoint = checkpoint
        self.runtime = None
        self.runtime_directory = runtime_directory

    def _command(self, *args):
        result = self.run(tuple(args))
        if result.returncode:
            raise DeploymentError("bounded host command failed")
        return result.stdout

    def _properties(self, service):
        result = self.run(
            ("systemctl", "show", service, "--property=LoadState,ActiveState,UnitFileState")
        )
        properties = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if not {"LoadState", "ActiveState", "UnitFileState"} <= properties.keys():
            raise DeploymentError("unknown systemd state")
        return properties

    def inspect(self, service):
        p = self._properties(service)
        if p["LoadState"] == "not-found" and p["ActiveState"] == "inactive":
            return {"exists": False, "active": False, "enabled": False}
        if (
            p["LoadState"] != "loaded"
            or p["ActiveState"] not in {"active", "inactive"}
            or p["UnitFileState"] not in {"enabled", "disabled"}
        ):
            raise DeploymentError("unsupported prior service state")
        return {
            "exists": True,
            "active": p["ActiveState"] == "active",
            "enabled": p["UnitFileState"] == "enabled",
        }

    def set_state(self, service, state):
        if service not in {"cm205b-airscan.service", "cm205b-airscan-rehearsal.service"}:
            raise DeploymentError("service outside mutation allowlist")
        p = self._properties(service)
        if p["LoadState"] != "not-found":
            self.checkpoint("before:systemd-stop")
            self._command("systemctl", "stop", service)
            self.checkpoint("after:systemd-stop")
            if p["ActiveState"] == "failed":
                self._command("systemctl", "reset-failed", service)
            if self._properties(service)["ActiveState"] != "inactive":
                raise DeploymentError("service stop cleanup is unconfirmed")
            self._remove_empty_runtime(service)
            self.checkpoint("before:systemd-enable-state")
            self._command("systemctl", "enable" if state["enabled"] else "disable", service)
            self.checkpoint("after:systemd-enable-state")
        elif state["exists"]:
            raise DeploymentError("expected service is absent")
        else:
            self._remove_empty_runtime(service)
        if state["active"]:
            self.checkpoint("before:systemd-start")
            self._command("systemctl", "start", service)
            self.checkpoint("after:systemd-start")

    def _remove_empty_runtime(self, service):
        if service == "cm205b-airscan.service":
            # RuntimeDirectory is a mount inside the unit's filesystem namespace.
            # Remove only an empty directory, from the deployment host namespace.
            self.checkpoint("before:runtime-remove")
            try:
                self.runtime_directory.rmdir()
            except FileNotFoundError:
                pass
            except OSError as error:
                raise DeploymentError("scanner runtime cleanup is unconfirmed") from error
            self.checkpoint("after:runtime-remove")

    def reload(self):
        self._command("systemctl", "daemon-reload")

    def healthy(self, service):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                if not self.inspect(service)["active"]:
                    return False
                if self.runtime is None:
                    return True
                address, port = self.runtime["listen_address"], self.runtime["listen_port"]
                with urllib.request.urlopen(
                    f"http://{address}:{port}/health", timeout=1
                ) as response:
                    if json.load(response)["state"] == "ready":
                        return True
            except (OSError, ValueError, DeploymentError):
                pass
            time.sleep(0.1)
        return False

    def check(self, config):
        if sys.version_info < (3, 11):
            raise DeploymentError("Python dependency mismatch")
        protected = {}
        for service in PROTECTED_SERVICES:
            properties = self._properties(service)
            # Record unrelated services for drift detection without requiring
            # them to be installed or changing their existing state.
            if service == "cups.service" and properties["ActiveState"] != "active":
                raise DeploymentError("printing service is not active")
            protected[service] = properties
        fingerprints = {}
        for name in PROTECTED_PATHS:
            path = Path(name)
            paths = sorted(path.rglob("*")) if path.is_dir() else [path]
            for item in paths:
                if item.is_file():
                    info = item.stat()
                    fingerprints[str(item)] = {
                        "sha256": hashlib.sha256(item.read_bytes()).hexdigest(),
                        "uid": info.st_uid,
                        "gid": info.st_gid,
                        "mode": info.st_mode,
                    }
                elif not item.exists():
                    fingerprints[str(item)] = None
        pending = bool(self._command("lpstat", "-W", "not-completed", "-o").strip())
        queue_output = self._command("lpstat", "-p")
        queues = {}
        for line in queue_output.splitlines():
            if line.startswith("printer "):
                queues[line.split()[1]] = " enabled " in f" {line} "
        if not queues or not all(queues.values()):
            raise DeploymentError("printing baseline is not idle and enabled")
        if (
            Path("/run/cm205b-airscan").exists()
            and config["scope"] == "scanner"
            and not self.inspect(config["service"])["active"]
        ):
            raise DeploymentError("scanner runtime conflict")
        network = {
            "addresses": [],
            "routes": json.loads(self._command("ip", "-j", "route", "show")),
        }
        for interface in json.loads(self._command("ip", "-j", "address", "show")):
            network["addresses"].append(
                {
                    "interface": interface["ifname"],
                    "flags": interface.get("flags", []),
                    "mtu": interface.get("mtu"),
                    "addresses": [
                        {
                            key: address[key]
                            for key in ("family", "local", "prefixlen", "scope")
                            if key in address
                        }
                        for address in interface.get("addr_info", [])
                    ],
                }
            )
        dependencies = {"python": list(sys.version_info[:3])}
        for entry in config["files"]:
            source = Path(entry["source"])
            if entry["path"].endswith(".py") or entry["path"].startswith("usr/local/libexec/"):
                try:
                    compile(source.read_bytes(), "deployment-artifact", "exec")
                except (SyntaxError, ValueError) as error:
                    raise DeploymentError("invalid Python artifact") from error
            if entry["path"].endswith(".service"):
                self._command("systemd-analyze", "verify", str(source))
            if entry["path"] == "etc/sudoers.d/cm205b-airscan":
                self._command("visudo", "-c", "-f", str(source))
        if config["scope"] == "scanner":
            from .deployment_config import validate_runtime

            entries = {entry["path"]: entry for entry in config["files"]}
            runtime = validate_runtime(
                json.loads(Path(entries["etc/cm205b-airscan/config.json"]["source"]).read_text())
            )
            self.runtime = runtime
            account = pwd.getpwnam(runtime["account"])
            if account.pw_uid == 0 or not set(runtime["queues"]) <= queues.keys():
                raise DeploymentError("invalid service account or queue")
            addresses = json.loads(
                self._command("ip", "-j", "address", "show", "dev", runtime["interface"])
            )
            if not any(
                a.get("local") == runtime["listen_address"]
                for interface in addresses
                for a in interface["addr_info"]
            ):
                raise DeploymentError("listener is not on configured interface")
            if not self.inspect(config["service"])["active"]:
                check_listener(runtime["listen_address"], runtime["listen_port"])
            version = importlib.metadata.version("Pillow")
            if not 11 <= int(version.split(".")[0]) < 13:
                raise DeploymentError("Pillow dependency mismatch")
            dependencies["Pillow"] = version
            import ctypes
            import ctypes.util

            library = ctypes.util.find_library("usb-1.0")
            if library is None:
                raise DeploymentError("libusb dependency is absent")
            ctypes.CDLL(library)
            dependencies["libusb"] = True
            if runtime["discovery"]:
                if protected["avahi-daemon.service"]["ActiveState"] != "active":
                    raise DeploymentError("discovery service is not active")
                self._command("avahi-publish-service", "--version")
                dependencies["discovery"] = "system-avahi-publisher"
            from .linux import LinuxCoordinatedHost
            from .physical import UsbDeviceIdentity

            host = LinuxCoordinatedHost()
            if host.probe_identity() != UsbDeviceIdentity(0x0550, 0x00FF):
                raise DeploymentError("verified supported scanner is absent")
            if host.bound_usb_printer_interface(host.probe_identity()) is None:
                raise DeploymentError("USB printing is not restored")
        return {
            "pending_jobs": pending,
            "queues": queues,
            "dependencies": True,
            "versions": dependencies,
            "network": network,
            "protected_services": protected,
            "protected_files": fingerprints,
        }
