"""Hardware-free lifecycle contracts through the public deployment boundary."""

import copy
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from cm205b_airscan.deployment import Deployment, DeploymentError
from cm205b_airscan.deployment_systemd import SystemdServices


class Services:
    def __init__(self):
        self.state = {"active": False, "enabled": False, "exists": False}
        self.events = []
        self.facts = {
            "queues": {"synthetic": True},
            "pending_jobs": False,
            "dependencies": True,
            "protected": "synthetic-baseline",
        }

    def inspect(self, service):
        return dict(self.state)

    def check(self, config):
        return copy.deepcopy(self.facts)

    def set_state(self, service, state):
        self.events.append(dict(state))
        self.state = dict(state)

    def reload(self):
        self.events.append("reload")

    def healthy(self, service):
        return self.state["active"]


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.target = self.root / "target"
        self.target.mkdir()
        self.artifact = self.root / "artifact"
        self.artifact.write_bytes(b"release one\n")
        self.host = Services()
        self.config = {
            "schema": 1,
            "scope": "isolated",
            "root": str(self.target),
            "state_dir": str(self.root / "state"),
            "service": "cm205b-airscan-rehearsal.service",
            "files": [
                {
                    "path": "app/service.py",
                    "source": str(self.artifact),
                    "mode": 0o644,
                    "uid": os.getuid(),
                    "gid": os.getgid(),
                }
            ],
        }

    def deploy(self, **kw):
        return Deployment(self.config, self.host, **kw)

    def test_runtime_removal_boundary_failures_automatically_restore_installation(self):
        runtime = self.root / "runtime"
        target = self.target / "app/service.py"

        class Host(Services):
            # Translate the disposable lifecycle unit to the real scanner adapter;
            # only the subprocess boundary is simulated. Files/rmdir are real.
            def __init__(host):
                super().__init__()
                host.checkpoint = lambda point: None
                host.adapter = SystemdServices(
                    run=host.run,
                    runtime_directory=runtime,
                    checkpoint=lambda point: host.checkpoint(point),
                )

            def run(host, args):
                action = args[1]
                output = ""
                if action == "show":
                    loaded = "loaded" if target.exists() else "not-found"
                    active = "active" if host.state["active"] else "inactive"
                    enabled = (
                        ("enabled" if host.state["enabled"] else "disabled")
                        if target.exists()
                        else ""
                    )
                    output = f"LoadState={loaded}\nActiveState={active}\nUnitFileState={enabled}\n"
                elif action == "stop":
                    host.state["active"] = False
                elif action in {"enable", "disable"}:
                    host.state["enabled"] = action == "enable"
                elif action == "start":
                    runtime.mkdir(exist_ok=True)
                    host.state["active"] = True
                elif action != "daemon-reload":
                    raise AssertionError("unexpected subprocess operation")
                return subprocess.CompletedProcess(args, 0, output, "")

            def inspect(host, service):
                return host.adapter.inspect("cm205b-airscan.service")

            def set_state(host, service, state):
                host.adapter.set_state("cm205b-airscan.service", state)

            def reload(host):
                host.adapter.reload()

        self.host = Host()
        deployment = self.deploy()
        installed = deployment.install(deployment.preflight())
        self.artifact.write_bytes(b"release two\n")
        for operation in ("upgrade", "uninstall"):
            for point in ("before:runtime-remove", "after:runtime-remove"):
                with self.subTest(operation=operation, point=point):
                    fired = False

                    def fail_once(actual):
                        nonlocal fired
                        if actual == point and not fired:
                            fired = True
                            raise OSError("injected runtime boundary failure")

                    candidate = self.deploy(checkpoint=fail_once)
                    before = candidate.preflight(operation)
                    with self.assertRaisesRegex(DeploymentError, "prior state restored"):
                        getattr(candidate, operation)(before)
                    self.assertTrue(fired)
                    self.assertEqual(candidate.preflight(operation), before)
                    self.assertTrue(runtime.is_dir())
        deployment = self.deploy()
        deployment.rollback(installed)
        self.assertFalse(runtime.exists())
        self.assertFalse(target.exists())

    def test_preflight_is_read_only_and_reports_exact_absence_and_backup_plan(self):
        before = sorted(str(p) for p in self.root.rglob("*"))
        report = self.deploy().preflight("install")
        self.assertEqual(report["targets"], {"app/service.py": None})
        self.assertEqual(report["service_before"], self.host.state)
        self.assertEqual(report["host"]["queues"], {"synthetic": True})
        self.assertEqual(report["conflicts"], [])
        self.assertEqual(
            report["rollback"], "restore exact files, metadata, directories and service state"
        )
        self.assertTrue(report["plan_id"])
        self.assertEqual(before, sorted(str(p) for p in self.root.rglob("*")))
        self.assertEqual(self.host.events, [])

    def test_unsafe_or_incomplete_inputs_fail_before_mutation(self):
        variants = [
            {"schema": 2},
            {"scope": "production"},
            {"service": "cups.service"},
            {"files": []},
            {"root": "/"},
            {"state_dir": str(self.target / "state")},
        ]
        for changes in variants:
            with self.subTest(changes=changes):
                config = self.config | changes
                with self.assertRaises(DeploymentError):
                    Deployment(config, self.host).preflight()
        for path in ("../outside", "/etc/passwd", "app/../file", ".", "app//file"):
            with self.subTest(path=path):
                config = copy.deepcopy(self.config)
                config["files"][0]["path"] = path
                with self.assertRaises(DeploymentError):
                    Deployment(config, self.host).preflight()
        self.artifact.chmod(0o666)
        with self.assertRaises(DeploymentError):
            self.deploy().preflight()
        self.artifact.chmod(0o644)
        self.host.facts["pending_jobs"] = True
        with self.assertRaises(DeploymentError):
            self.deploy().preflight()
        self.assertEqual(self.host.events, [])
        self.assertFalse((self.root / "state").exists())

    def test_install_upgrade_and_rollback_preserve_unrelated_state(self):
        sentinel = self.target / "unrelated"
        sentinel.write_bytes(b"keep")
        d = self.deploy()
        plan = d.preflight()
        transaction = d.install(plan)
        installed = self.target / "app/service.py"
        self.assertEqual(installed.read_bytes(), b"release one\n")
        self.assertEqual(installed.stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.host.state, {"exists": True, "active": True, "enabled": True})
        self.assertTrue(d.verify_backup(transaction))
        self.artifact.write_bytes(b"release two\n")
        upgrade = d.upgrade(d.preflight("upgrade"))
        self.assertEqual(installed.read_bytes(), b"release two\n")
        d.rollback(upgrade)
        self.assertEqual(installed.read_bytes(), b"release one\n")
        self.assertEqual(sentinel.read_bytes(), b"keep")
        d.rollback(transaction)
        self.assertFalse(installed.exists())
        self.assertFalse(installed.parent.exists())
        self.assertEqual(self.host.state, {"exists": False, "active": False, "enabled": False})

    def test_conflicts_and_drift_are_rejected_without_stopping_service(self):
        d = self.deploy()
        plan = d.preflight()
        self.artifact.write_bytes(b"changed")
        with self.assertRaises(DeploymentError):
            d.install(plan)
        target = self.target / "app/service.py"
        target.parent.mkdir()
        target.write_bytes(b"foreign")
        self.assertTrue(d.preflight()["conflicts"])
        with self.assertRaises(DeploymentError):
            d.install(d.preflight())
        target.unlink()
        d.install(d.preflight())
        self.host.events.clear()
        target.chmod(0o600)
        with self.assertRaises(DeploymentError):
            d.upgrade(d.preflight("upgrade"))
        self.assertEqual(self.host.events, [])

    def test_failure_at_each_mutation_boundary_restores_exact_prior_state(self):
        events = []
        d = self.deploy(checkpoint=events.append)
        first = d.install(d.preflight())
        self.assertTrue(events, "deployment must expose mutation boundaries")
        boundaries = tuple(events)
        d.rollback(first)
        for boundary in boundaries:
            with self.subTest(boundary=boundary):

                def fail(name):
                    if name == boundary:
                        raise OSError("injected boundary failure")

                d = self.deploy(checkpoint=fail)
                with self.assertRaises(DeploymentError):
                    d.install(d.preflight())
                self.assertFalse((self.target / "app").exists())
                self.assertFalse(self.host.state["active"])
                self.assertFalse(self.host.state["enabled"])
                self.assertFalse(self.host.state["exists"])
                self.assertFalse(list(self.target.rglob(".cm205b-deploy-pending")))

    def test_uninstall_is_exact_and_its_restore_is_idempotent(self):
        d = self.deploy()
        d.install(d.preflight())
        sentinel = self.target / "keep"
        sentinel.write_text("unrelated")
        transaction = d.uninstall(d.preflight("uninstall"))
        self.assertFalse((self.target / "app").exists())
        self.assertEqual(sentinel.read_text(), "unrelated")
        self.assertEqual(self.host.state, {"exists": False, "active": False, "enabled": False})
        d.restore(transaction)
        d.restore(transaction)
        self.assertEqual((self.target / "app/service.py").read_bytes(), b"release one\n")
        self.assertTrue(self.host.state["active"])

    def test_upgrade_and_uninstall_failures_preserve_bytes_metadata_and_service(self):
        d = self.deploy()
        d.install(d.preflight())
        for operation in ("upgrade", "uninstall"):
            events = []
            d = self.deploy(checkpoint=events.append)
            transaction = getattr(d, operation)(d.preflight(operation))
            boundaries = tuple(events)
            d.restore(transaction)
            for boundary in boundaries:
                with self.subTest(operation=operation, boundary=boundary):
                    before = (self.target / "app/service.py").stat()

                    def fail(name):
                        if name == boundary:
                            raise OSError("failure")

                    d = self.deploy(checkpoint=fail)
                    with self.assertRaises(DeploymentError):
                        getattr(d, operation)(d.preflight(operation))
                    target = self.target / "app/service.py"
                    self.assertEqual(target.read_bytes(), b"release one\n")
                    self.assertEqual(
                        (target.stat().st_uid, target.stat().st_gid, target.stat().st_mode),
                        (before.st_uid, before.st_gid, before.st_mode),
                    )
                    self.assertTrue(self.host.state["active"])

    def test_restoration_failure_is_persisted_as_fault_and_can_be_retried(self):
        def fail(name):
            if name in {"after:replace:file:app/service.py", "restore:before:stop"}:
                raise OSError("fault")

        d = self.deploy(checkpoint=fail)
        with self.assertRaisesRegex(DeploymentError, "restoration fault"):
            d.install(d.preflight())
        import json

        journals = [
            json.loads(p.read_text())
            for p in (self.root / "state").glob("*.json")
            if p.name != "receipt.json"
        ]
        record = journals[0]
        self.assertEqual(record["status"], "restoration-fault")
        self.deploy().restore(record["id"])
        self.assertFalse((self.target / "app").exists())

    def test_interruption_blocks_new_work_and_explicit_restore_recovers(self):
        import multiprocessing

        def interrupted():
            def checkpoint(name):
                if name == "after:replace:file:app/service.py":
                    os._exit(73)

            self.deploy(checkpoint=checkpoint).install(self.deploy().preflight())

        process = multiprocessing.get_context("fork").Process(target=interrupted)
        process.start()
        process.join(5)
        self.assertEqual(process.exitcode, 73)
        self.assertTrue(self.deploy().preflight()["conflicts"])
        import json

        journal = next((self.root / "state").glob("*.json"))
        transaction = json.loads(journal.read_text())["id"]
        self.deploy().restore(transaction)
        self.deploy().restore(transaction)
        self.assertFalse((self.target / "app").exists())
        self.assertFalse(self.deploy().preflight()["conflicts"])

    def test_backup_corruption_and_target_drift_refuse_restore_before_service_stop(self):
        d = self.deploy()
        transaction = d.install(d.preflight())
        self.host.events.clear()
        (self.target / "app/service.py").write_bytes(b"outside change")
        with self.assertRaises(DeploymentError):
            d.restore(transaction)
        self.assertEqual(self.host.events, [])

    def test_concurrent_operations_and_insecure_journal_are_rejected(self):
        import fcntl

        d = self.deploy()
        d.install(d.preflight())
        self.host.events.clear()
        with (self.root / "state/lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(DeploymentError):
                d.upgrade(d.preflight("upgrade"))
        self.assertEqual(self.host.events, [])
        (self.root / "state").chmod(0o755)
        with self.assertRaises(DeploymentError):
            d.preflight("upgrade")

    def test_directory_drift_symlinks_unknown_files_and_corrupt_backups_fail_closed(self):
        d = self.deploy()
        (self.target / "app").mkdir(mode=0o750)
        plan = d.preflight()
        (self.target / "app").chmod(0o755)
        with self.assertRaises(DeploymentError):
            d.install(plan)
        (self.target / "app").rmdir()
        (self.target / "app").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(DeploymentError):
            d.preflight()
        (self.target / "app").unlink()
        transaction = d.install(d.preflight())
        unknown = self.target / "app/foreign"
        unknown.write_text("keep")
        self.host.events.clear()
        with self.assertRaises(DeploymentError):
            d.uninstall(d.preflight("uninstall"))
        self.assertEqual(self.host.events, [])
        unknown.unlink()
        import json

        record_path = self.root / "state" / (transaction + ".json")
        record = json.loads(record_path.read_text())
        record["before"]["app/service.py"] = record["after"]["app/service.py"]
        record_path.write_text(json.dumps(record))
        with self.assertRaises(DeploymentError):
            d.restore(transaction)
        self.assertEqual(self.host.events, [])

    def test_restore_validates_private_state_and_refuses_repeated_restore_after_drift(self):
        d = self.deploy()
        transaction = d.install(d.preflight())
        d.restore(transaction)
        (self.target / "app").mkdir()
        (self.target / "app/service.py").write_text("new owner")
        self.host.events.clear()
        with self.assertRaises(DeploymentError):
            d.restore(transaction)
        (self.target / "app/service.py").unlink()
        (self.root / "state").chmod(0o755)
        with self.assertRaises(DeploymentError):
            d.restore(transaction)
        self.assertEqual(self.host.events, [])

    def test_unknown_service_state_and_preexisting_transaction_temp_refuse_mutation(self):
        self.host.state["active"] = "unknown"
        with self.assertRaises(DeploymentError):
            self.deploy().preflight()
        self.host.state["active"] = False
        (self.target / "app").mkdir()
        (self.target / "app/.cm205b-deploy-pending").write_bytes(b"unrelated")
        with self.assertRaises(DeploymentError):
            self.deploy().install(self.deploy().preflight())
        self.assertEqual((self.target / "app/.cm205b-deploy-pending").read_bytes(), b"unrelated")
        self.assertEqual(self.host.events, [])

    def test_cli_emits_private_plan_and_requires_it_for_mutation(self):
        import io
        import json

        from cm205b_airscan.deployment import main

        config_file = self.root / "deploy.json"
        config_file.write_text(json.dumps(self.config))
        config_file.chmod(0o600)
        output = io.StringIO()
        self.assertEqual(
            main(["preflight", "--config", str(config_file)], services=self.host, output=output), 0
        )
        report = json.loads(output.getvalue())
        self.assertEqual(report["operation"], "install")
        plan_file = self.root / "plan.json"
        plan_file.write_text(json.dumps(report))
        plan_file.chmod(0o600)
        self.assertEqual(
            main(
                ["install", "--config", str(config_file), "--plan", str(plan_file)],
                services=self.host,
                output=io.StringIO(),
            ),
            0,
        )

    def test_upgrade_moves_release_manifest_and_restores_previous_release(self):
        d = self.deploy()
        d.install(d.preflight())
        self.config["files"][0]["path"] = "releases/two/service.py"
        self.artifact.write_bytes(b"release two")
        d = self.deploy()
        upgrade = d.upgrade(d.preflight("upgrade"))
        self.assertFalse((self.target / "app/service.py").exists())
        self.assertEqual((self.target / "releases/two/service.py").read_bytes(), b"release two")
        d.rollback(upgrade)
        self.assertEqual((self.target / "app/service.py").read_bytes(), b"release one\n")
        self.assertFalse((self.target / "releases").exists())

    def test_service_disabled_inactive_state_and_directory_metadata_are_restored(self):
        d = self.deploy()
        d.install(d.preflight())
        self.host.state = {"active": False, "enabled": False, "exists": True}
        (self.target / "app").chmod(0o750)
        transaction = d.upgrade(d.preflight("upgrade"))
        d.restore(transaction)
        self.assertEqual(self.host.state, {"active": False, "enabled": False, "exists": True})
        self.assertEqual((self.target / "app").stat().st_mode & 0o777, 0o750)

    def test_host_validation_failure_after_start_rolls_back_automatically(self):
        calls = 0
        original = self.host.check

        def check(config):
            nonlocal calls
            calls += 1
            # Initial preflight and two drift checks precede mutations.
            if calls == 4:
                raise DeploymentError("host verification failed")
            return original(config)

        self.host.check = check
        d = self.deploy()
        with self.assertRaises(DeploymentError):
            d.install(d.preflight())
        self.assertFalse((self.target / "app").exists())

    def test_rollback_disables_service_before_removing_installed_files(self):
        d = self.deploy()
        transaction = d.install(d.preflight())
        observed = []

        def checkpoint(point):
            if point == "restore:before:write:file:app/service.py":
                observed.append(dict(self.host.state))

        self.deploy(checkpoint=checkpoint).restore(transaction)
        self.assertTrue(observed)
        self.assertFalse(observed[0]["active"])
        self.assertFalse(observed[0]["enabled"])

    def test_restore_refuses_unknown_directory_content_before_mutation(self):
        d = self.deploy()
        transaction = d.install(d.preflight())
        sentinel = self.target / "app/foreign"
        sentinel.write_text("preserve")
        self.host.events.clear()
        with self.assertRaises(DeploymentError):
            d.restore(transaction)
        self.assertEqual(self.host.events, [])
        self.assertEqual((self.target / "app/service.py").read_bytes(), b"release one\n")
        self.assertEqual(sentinel.read_text(), "preserve")

    def test_preflight_reports_proposed_permissions_and_service_changes(self):
        self.config["files"][0]["mode"] = 0o440
        report = self.deploy().preflight()
        self.assertEqual(report["desired"]["app/service.py"]["mode"], 0o440)
        self.assertEqual(report["service"], self.config["service"])
        self.assertEqual(report["service_after"], {"exists": True, "active": True, "enabled": True})

    def test_restore_after_uninstall_accepts_absent_service_until_files_are_recreated(self):
        d = self.deploy()
        d.install(d.preflight())
        transaction = d.uninstall(d.preflight("uninstall"))
        original = self.host.set_state

        def missing_unit(service, state):
            if state["exists"] and not (self.target / "app/service.py").exists():
                raise DeploymentError("expected service is absent")
            original(service, state)

        self.host.set_state = missing_unit
        d.restore(transaction)
        self.assertEqual((self.target / "app/service.py").read_bytes(), b"release one\n")
        self.assertTrue(self.host.state["active"])

    def test_cli_fault_never_echoes_private_boundary_error_text(self):
        import io
        import json

        from cm205b_airscan.deployment import main

        config = self.root / "config.json"
        config.write_text(json.dumps(self.config))
        config.chmod(0o600)

        def failed(config):
            raise RuntimeError("PRIVATE_NETWORK_IDENTIFIER")

        self.host.check = failed
        output = io.StringIO()
        self.assertEqual(
            main(["preflight", "--config", str(config)], services=self.host, output=output), 1
        )
        self.assertNotIn("PRIVATE_NETWORK_IDENTIFIER", output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["status"], "fault")

    def test_uninstall_restore_after_release_change_restores_exact_directory_inventory(self):
        d = self.deploy()
        d.install(d.preflight())
        self.config["files"][0]["path"] = "releases/two/service.py"
        d = self.deploy()
        d.upgrade(d.preflight("upgrade"))
        before = sorted(str(p.relative_to(self.target)) for p in self.target.rglob("*"))
        transaction = d.uninstall(d.preflight("uninstall"))
        d.restore(transaction)
        after = sorted(str(p.relative_to(self.target)) for p in self.target.rglob("*"))
        self.assertEqual(after, before)
