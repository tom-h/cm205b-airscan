import copy
import unittest

from cm205b_airscan.deployment import DeploymentError
from cm205b_airscan.deployment_config import validate_runtime


class RuntimeConfigTests(unittest.TestCase):
    def config(self):
        return {
            "listen_address": "127.0.0.1",
            "listen_port": 18114,
            "interface": "lo",
            "trusted_lans": ["127.0.0.0/8"],
            "queues": ["synthetic-colour", "synthetic-gray"],
            "account": "scanner-test",
            "device": {"vendor": 0x0550, "product": 0x00FF},
            "runtime": "/run/cm205b-airscan",
            "lock": "/run/lock/cm205b-scan.lock",
            "display_name": "Scanner rehearsal",
            "uuid": "urn:uuid:205b0014-0000-4000-8000-000000000014",
            "discovery": False,
            "job_lifetime": 120,
            "acquisition_timeout": 240,
            "response_wait": 2,
            "memory_limit": 536870912,
            "storage_limit": 536870912,
        }

    def test_explicit_configuration_is_validated_without_host_defaults(self):
        config = self.config()
        self.assertEqual(validate_runtime(config), config)
        for change in (
            {"listen_address": "0.0.0.0"},
            {"trusted_lans": ["0.0.0.0/0"]},
            {"listen_port": 0},
            {"queues": ["bad;command"]},
            {"account": "root"},
            {"device": {"vendor": 1, "product": 2}},
            {"runtime": "/etc"},
            {"job_lifetime": 121},
            {"acquisition_timeout": 241},
            {"response_wait": 0},
            {"memory_limit": 0},
            {"storage_limit": 9999999999},
            {"interface": "eth0\nExecStart=evil"},
            {"approximate_rgb600_regions": 1},
            {"unexpected": True},
        ):
            with self.subTest(change=change), self.assertRaises(DeploymentError):
                validate_runtime(config | change)
        for key in config:
            value = copy.deepcopy(config)
            del value[key]
            with self.subTest(missing=key), self.assertRaises(DeploymentError):
                validate_runtime(value)

    def test_live_manifest_cannot_name_excluded_host_files(self):
        import tempfile
        from pathlib import Path

        from cm205b_airscan.deployment import validate

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory).resolve() / "artifact"
            source.write_bytes(b"safe")
            source.chmod(0o600)
            config = {
                "schema": 1,
                "scope": "scanner",
                "root": "/",
                "state_dir": "/var/lib/cm205b-airscan-deploy",
                "service": "cm205b-airscan.service",
                "files": [
                    {
                        "path": "etc/cups/printers.conf",
                        "source": str(source),
                        "mode": 0o644,
                        "uid": 0,
                        "gid": 0,
                    }
                ],
            }
            with self.assertRaises(DeploymentError):
                validate(config)
            config["files"][0]["path"] = "opt/cm205b-airscan/releases/review/serve.py"
            from unittest.mock import patch

            exists, symlink = Path.exists, Path.is_symlink
            with (
                patch.object(
                    Path, "exists", lambda p: False if str(p) == config["state_dir"] else exists(p)
                ),
                patch.object(
                    Path,
                    "is_symlink",
                    lambda p: False if str(p) in ("/var", "/etc") else symlink(p),
                ),
            ):
                validate(config)

    def test_configured_queue_names_reach_the_host_allowlist(self):
        import subprocess

        from cm205b_airscan.linux import LinuxCoordinatedHost

        commands = []

        def run(command):
            commands.append(command)
            return subprocess.CompletedProcess(
                command, 0, "printer configured-queue is idle. enabled since now", ""
            )

        host = LinuxCoordinatedHost(allowed_queues=("configured-queue",), run_command=run)
        self.assertTrue(host.queue_is_enabled("configured-queue"))
        with self.assertRaises(RuntimeError):
            host.queue_is_enabled("undeclared")
        self.assertEqual(len(commands), 1)

    def test_runtime_assembles_accepted_modes_and_bounded_retry_without_usb(self):
        from cm205b_airscan.deployment_runtime import service_options

        options = service_options(self.config())
        self.assertEqual(options["config"].active_acquisition_timeout_seconds, 240)
        self.assertEqual(options["config"].acquisition_response_wait_seconds, 2)
        self.assertEqual(options["config"].listen_host, "127.0.0.1")
        self.assertIsNone(options["discovery"])
        self.assertIsNone(options["rgb600_region_source"])
        enabled = service_options(self.config() | {"approximate_rgb600_regions": True})
        self.assertIsNotNone(enabled["rgb600_region_source"])
        self.assertEqual(
            set(options),
            {
                "config",
                "source",
                "preview_source",
                "greyscale_source",
                "rgb600_source",
                "rgb600_region_source",
                "discovery",
                "publisher",
            },
        )

    def test_bundle_has_exact_unit_helper_and_sudoers_manifest(self):
        import tempfile
        from pathlib import Path

        from test_deployment_bundle_dependencies import wheels_at

        from cm205b_airscan.deployment_bundle import build_bundle

        with tempfile.TemporaryDirectory() as directory:
            bundle = build_bundle(
                Path(__file__).resolve().parents[1],
                Path(directory).resolve() / "bundle",
                self.config(),
                account_gid=123,
                release="review14",
                dependency_wheels=wheels_at(Path(directory)),
            )
            files = {f["path"]: f for f in bundle["files"]}
            self.assertIn("etc/systemd/system/cm205b-airscan.service", files)
            self.assertIn("etc/cm205b-airscan/config.json", files)
            helpers = [p for p in files if p.startswith("usr/local/libexec/")]
            self.assertEqual(len(helpers), 4)
            sudoers = Path(files["etc/sudoers.d/cm205b-airscan"]["source"]).read_text()
            self.assertEqual(sudoers.count('""'), 4)
            self.assertNotIn("/usr/bin/python", sudoers)
            self.assertTrue(all(f["uid"] == 0 and not f["mode"] & 0o022 for f in files.values()))
            unit = Path(files["etc/systemd/system/cm205b-airscan.service"]["source"]).read_text()
            self.assertIn("IPAddressDeny=any", unit)
            self.assertIn("IPAddressAllow=127.0.0.0/8", unit)
            self.assertIn("TimeoutStopSec=300", unit)

    def test_unit_waits_for_network_and_bounds_failure_restarts(self):
        from configparser import ConfigParser

        from cm205b_airscan.deployment_bundle import unit_text

        unit = ConfigParser(strict=False)
        unit.read_string(unit_text(self.config(), "review14"))
        self.assertIn("network-online.target", unit["Unit"]["Wants"].split())
        self.assertEqual(unit["Unit"]["After"].split(), ["network-online.target", "cups.service"])
        self.assertEqual(unit["Unit"]["StartLimitIntervalSec"], "180s")
        self.assertEqual(unit["Unit"]["StartLimitBurst"], "10")
        self.assertEqual(unit["Service"]["Restart"], "on-failure")
        self.assertEqual(unit["Service"]["RestartSec"], "10s")

    def test_unit_preserves_runtime_for_empty_only_host_namespace_cleanup(self):
        from cm205b_airscan.deployment_bundle import unit_text

        unit = unit_text(self.config(), "review14")
        self.assertIn("RuntimeDirectoryPreserve=yes", unit)
        self.assertNotIn("ExecStopPost=", unit)

    def test_runtime_enforces_trusted_lans_before_any_request_reaches_acquisition(self):
        import http.client
        from dataclasses import replace
        from urllib.parse import urlsplit

        from cm205b_airscan import run_service
        from cm205b_airscan.deployment_runtime import service_options

        options = service_options(self.config())
        self.assertEqual(options["config"].trusted_lans, ("127.0.0.0/8",))
        options["config"] = replace(
            options["config"], listen_port=0, trusted_lans=("192.0.2.0/24",)
        )
        with run_service(**options) as url:
            parsed = urlsplit(url)
            connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=2)
            connection.request("GET", "/health")
            with self.assertRaises((http.client.RemoteDisconnected, ConnectionResetError)):
                connection.getresponse()
            connection.close()

    def test_service_config_retains_its_existing_positional_document_limit(self):
        from cm205b_airscan import ServiceConfig

        config = ServiceConfig("synthetic", "127.0.0.1", 18114, 1024)
        self.assertEqual(config.max_document_bytes, 1024)
