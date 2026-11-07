"""Bundle boundary checks use synthetic wheels; no target binaries execute."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import test_deployment_configuration as configuration

from cm205b_airscan.deployment import DeploymentError
from cm205b_airscan.deployment_bundle import build_bundle


def wheels_at(directory):
    wheels = []
    for name, version, package in [
        ("pillow", "12.3.0", "PIL"),
        ("zeroconf", "0.151.3", "zeroconf"),
        ("ifaddr", "0.2.0", "ifaddr"),
    ]:
        path = directory / (name + ".whl")
        with zipfile.ZipFile(path, "w") as wheel:
            wheel.writestr(package + "/__init__.py", "ORIGIN = 'bundled fixture'\n")
            wheel.writestr(
                f"{name}-{version}.dist-info/METADATA", f"Name: {name}\nVersion: {version}\n"
            )
            wheel.writestr(f"{name}-{version}.dist-info/LICENSE", "synthetic license\n")
        wheels.append(
            {
                "path": path,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "name": name,
                "version": version,
            }
        )
    return wheels


class BundleDependencyTests(unittest.TestCase):
    def test_bundle_runs_with_its_pinned_dependencies_and_retains_license_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            package = project / "src/cm205b_airscan"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text("")
            (package / "deployment_runtime.py").write_text(
                "from PIL import ORIGIN\ndef main():\n print(ORIGIN)\n return 0\n"
            )
            wheels = wheels_at(root)
            bundle = build_bundle(
                project,
                root / "bundle",
                configuration.RuntimeConfigTests().config(),
                account_gid=123,
                release="review20",
                dependency_wheels=wheels,
            )
            entries = {entry["path"]: entry for entry in bundle["files"]}
            prefix = "opt/cm205b-airscan/releases/review20/"
            self.assertIn(prefix + "dependencies/PIL/__init__.py", entries)
            self.assertIn(prefix + "dependencies/pillow-12.3.0.dist-info/LICENSE", entries)
            inventory = json.loads(
                Path(entries[prefix + "dependency-inventory.json"]["source"]).read_text()
            )
            self.assertEqual(
                {item["name"] for item in inventory["wheels"]}, {"pillow", "zeroconf", "ifaddr"}
            )
            self.assertEqual(
                inventory["files"]["PIL/__init__.py"],
                hashlib.sha256(b"ORIGIN = 'bundled fixture'\n").hexdigest(),
            )
            run = subprocess.run(
                [sys.executable, "-I", "-B", entries[prefix + "serve.py"]["source"]],
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stdout.strip(), "bundled fixture")
            for entry in entries.values():
                if entry["path"].startswith("usr/local/libexec/"):
                    self.assertIn("/" + prefix + "dependencies", Path(entry["source"]).read_text())

    def test_bundle_rejects_incomplete_or_unsafe_dependencies_before_writing(self):
        cases = (
            "missing",
            "hash",
            "traversal",
            "absolute",
            "symlink",
            "duplicate",
            "pth",
            "identity",
            "data",
            "shadow",
        )
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                wheels = wheels_at(root)
                if case == "missing":
                    wheels.pop()
                elif case == "hash":
                    wheels[0]["sha256"] = "0" * 64
                elif case == "identity":
                    wheels[0]["version"] = "0.0.0"
                else:
                    with zipfile.ZipFile(wheels[0]["path"], "a") as wheel:
                        name = {
                            "traversal": "../../escape",
                            "absolute": "/escape",
                            "symlink": "PIL/link",
                            "duplicate": "ifaddr/__init__.py",
                            "pth": "PIL/unsafe.pth",
                            "data": "pillow.data/data/file",
                            "shadow": "json.py",
                        }[case]
                        entry = zipfile.ZipInfo(name)
                        if case == "symlink":
                            entry.create_system = 3
                            entry.external_attr = 0o120777 << 16
                        wheel.writestr(entry, "bad")
                    wheels[0]["sha256"] = hashlib.sha256(wheels[0]["path"].read_bytes()).hexdigest()
                output = root / "bundle"
                with self.assertRaises(DeploymentError):
                    build_bundle(
                        Path(__file__).resolve().parents[1],
                        output,
                        configuration.RuntimeConfigTests().config(),
                        account_gid=123,
                        release="review20",
                        dependency_wheels=wheels,
                    )
                self.assertFalse(output.exists())

    def test_pinned_bundle_passes_live_target_policy_without_touching_host_state(self):
        from unittest.mock import patch

        from cm205b_airscan.deployment import validate

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            bundle = build_bundle(
                Path(__file__).resolve().parents[1],
                root / "bundle",
                configuration.RuntimeConfigTests().config(),
                account_gid=123,
                release="review20",
                dependency_wheels=wheels_at(root),
            )
            # Model absent deployment state and Linux path layout at the filesystem boundary.
            exists, symlink = Path.exists, Path.is_symlink
            with (
                patch.object(
                    Path, "exists", lambda p: False if str(p) == bundle["state_dir"] else exists(p)
                ),
                patch.object(
                    Path,
                    "is_symlink",
                    lambda p: False if str(p) in ("/var", "/etc") else symlink(p),
                ),
            ):
                validate(bundle)
                entry = next(f for f in bundle["files"] if "/dependencies/" in f["path"])
                for forbidden in (
                    "etc/cups/printers.conf",
                    "opt/cm205b-airscan/releases/review20/dependencies/json.py",
                    "opt/cm205b-airscan/releases/review20/dependencies/PIL/unsafe.pth",
                ):
                    original = entry["path"]
                    entry["path"] = forbidden
                    with self.assertRaises(DeploymentError):
                        validate(bundle)
                    entry["path"] = original
