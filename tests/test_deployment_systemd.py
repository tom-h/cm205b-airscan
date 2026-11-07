import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cm205b_airscan.deployment import DeploymentError
from cm205b_airscan.deployment_systemd import SystemdServices, check_listener


class SystemdTests(unittest.TestCase):
    def test_preflight_records_optional_services_without_requiring_them(self):
        for service_name, load, active, allowed in (
            ("ssh.service", "not-found", "inactive", True),
            ("ssh.service", "loaded", "active", True),
            ("ssh.service", "loaded", "inactive", True),
            ("ssh.service", "loaded", "failed", True),
            ("NetworkManager.service", "not-found", "inactive", True),
            ("avahi-daemon.service", "not-found", "inactive", True),
            ("cups.service", "not-found", "inactive", False),
            ("cups.service", "loaded", "failed", False),
        ):
            with self.subTest(service=service_name, load=load, active=active):

                def run(args):
                    if args[0] == "systemctl":
                        state = (load, active) if args[2] == service_name else ("loaded", "active")
                        output = (
                            f"LoadState={state[0]}\nActiveState={state[1]}\nUnitFileState=enabled\n"
                        )
                    elif args == ("lpstat", "-p"):
                        output = "printer CM205b is idle.  enabled since test\n"
                    else:
                        output = "[]" if args[0] == "ip" else ""
                    return subprocess.CompletedProcess(args, 0, output, "")

                with patch("cm205b_airscan.deployment_systemd.PROTECTED_PATHS", ()):
                    services = SystemdServices(run=run)
                    if allowed:
                        result = services.check({"scope": "isolated", "files": []})
                        observed = result["protected_services"][service_name]
                        self.assertEqual(
                            (observed["LoadState"], observed["ActiveState"]), (load, active)
                        )
                    else:
                        with self.assertRaisesRegex(
                            DeploymentError, "printing service is not active"
                        ):
                            services.check({"scope": "isolated", "files": []})

    def test_listener_check_accepts_closed_health_connections_but_rejects_live_listener(self):
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            address, port = listener.getsockname()
            listener.listen()
            with self.assertRaisesRegex(DeploymentError, "listener conflict"):
                check_listener(address, port)
            with socket.create_connection((address, port), timeout=2) as client:
                accepted, _ = listener.accept()
                accepted.close()
                self.assertEqual(client.recv(1), b"")
        # The server closed first, so its port can have a TIME_WAIT connection.
        # The actual HTTP server permits address reuse, and preflight must agree.
        check_listener(address, port)

    def test_scanner_stop_removes_empty_runtime_in_host_namespace(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory) / "runtime"
            runtime.mkdir()

            def run(args):
                state = "LoadState=loaded\nActiveState=inactive\nUnitFileState=disabled\n"
                return subprocess.CompletedProcess(args, 0, state, "")

            service = SystemdServices(run=run, runtime_directory=runtime)
            service.set_state(
                "cm205b-airscan.service", {"exists": True, "active": False, "enabled": False}
            )
            self.assertFalse(runtime.exists())

    def test_scanner_stop_preserves_nonempty_runtime_and_reports_fault(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory) / "runtime"
            runtime.mkdir()
            retained = runtime / "retained"
            retained.write_bytes(b"private-placeholder")

            def run(args):
                return subprocess.CompletedProcess(
                    args, 0, "LoadState=loaded\nActiveState=inactive\nUnitFileState=disabled\n", ""
                )

            service = SystemdServices(run=run, runtime_directory=runtime)
            with self.assertRaisesRegex(DeploymentError, "runtime cleanup is unconfirmed"):
                service.set_state(
                    "cm205b-airscan.service", {"exists": True, "active": False, "enabled": False}
                )
            self.assertEqual(retained.read_bytes(), b"private-placeholder")

    def test_failed_service_stop_is_not_reported_as_clean_even_with_empty_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory) / "runtime"
            runtime.mkdir()
            stopped = False

            def run(args):
                nonlocal stopped
                if args[:2] == ("systemctl", "stop"):
                    stopped = True
                state = "failed" if stopped else "active"
                return subprocess.CompletedProcess(
                    args, 0, f"LoadState=loaded\nActiveState={state}\nUnitFileState=enabled\n", ""
                )

            service = SystemdServices(run=run, runtime_directory=runtime)
            with self.assertRaisesRegex(DeploymentError, "stop cleanup is unconfirmed"):
                service.set_state(
                    "cm205b-airscan.service", {"exists": True, "active": False, "enabled": False}
                )
            self.assertTrue(runtime.exists())

    def test_prior_absence_and_disabled_state_are_not_interpreted_as_unknown(self):
        commands = []
        state = "LoadState=not-found\nActiveState=inactive\nUnitFileState=\n"

        def run(args):
            commands.append(args)
            return subprocess.CompletedProcess(args, 0, state, "")

        service = SystemdServices(run=run)
        self.assertEqual(
            service.inspect("cm205b-airscan-rehearsal.service"),
            {"exists": False, "active": False, "enabled": False},
        )
        state = "LoadState=loaded\nActiveState=inactive\nUnitFileState=disabled\n"
        self.assertEqual(
            service.inspect("cm205b-airscan-rehearsal.service"),
            {"exists": True, "active": False, "enabled": False},
        )
        state = "LoadState=masked\nActiveState=failed\nUnitFileState=masked\n"
        with self.assertRaises(DeploymentError):
            service.inspect("cm205b-airscan-rehearsal.service")
        with self.assertRaises(DeploymentError):
            service.set_state("cups.service", {"exists": True, "active": False, "enabled": False})
