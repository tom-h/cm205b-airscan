"""Exact-target deployment transactions. Reports and journals are operator-private."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path


class DeploymentError(RuntimeError):
    """A deployment failed; the message contains no private configuration."""


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def snapshot(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise DeploymentError("target must be a regular unlinked file")
    data = path.read_bytes()
    return {
        "data": base64.b64encode(data).decode(),
        "sha256": hashlib.sha256(data).hexdigest(),
        "mode": stat.S_IMODE(info.st_mode),
        "uid": info.st_uid,
        "gid": info.st_gid,
    }


def safe_path(path):
    # Inspect every existing component, including ancestors of missing targets.
    for part in (*reversed(path.parents), path):
        if part.is_symlink():
            raise DeploymentError("symlinks are not deployment targets")


def validate(config, *, inputs=True):
    required = {"schema", "scope", "root", "state_dir", "service", "files"}
    if set(config) != required or config["schema"] != 1:
        raise DeploymentError("invalid deployment schema")
    if config["scope"] not in {"isolated", "scanner"}:
        raise DeploymentError("invalid deployment scope")
    service = config["service"]
    if not re.fullmatch(r"cm205b-airscan(?:-rehearsal)?\.service", service):
        raise DeploymentError("service outside deployment allowlist")
    root, state = Path(config["root"]), Path(config["state_dir"])
    if (
        not root.is_absolute()
        or not state.is_absolute()
        or root == state
        or (root != Path("/") and root in state.parents)
    ):
        raise DeploymentError("invalid deployment roots")
    if config["scope"] == "isolated" and (service != "cm205b-airscan-rehearsal.service"):
        raise DeploymentError("invalid isolated scope")
    if config["scope"] == "scanner" and (root != Path("/") or service != "cm205b-airscan.service"):
        raise DeploymentError("invalid scanner scope")
    safe_path(root)
    safe_path(state)
    if state.exists():
        info = state.stat()
        if not state.is_dir() or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid():
            raise DeploymentError("transaction directory must be owner-private")
        for item in state.iterdir():
            item_info = item.lstat()
            if (
                not stat.S_ISREG(item_info.st_mode)
                or item_info.st_nlink != 1
                or item_info.st_uid != os.geteuid()
                or stat.S_IMODE(item_info.st_mode) != 0o600
            ):
                raise DeploymentError("unsafe transaction file")
    if not root.is_dir() or not config["files"]:
        raise DeploymentError("missing deployment root or files")
    seen = set()
    for entry in config["files"]:
        if set(entry) != {"path", "source", "mode", "uid", "gid"}:
            raise DeploymentError("invalid artifact manifest")
        name = entry["path"]
        if (
            not isinstance(name, str)
            or not name
            or name.startswith("/")
            or any(x in {"", ".", ".."} for x in name.split("/"))
            or not re.fullmatch(r"[a-zA-Z0-9_./-]+", name)
        ):
            raise DeploymentError("unsafe manifest path")
        if name in seen or any(name.startswith(n + "/") or n.startswith(name + "/") for n in seen):
            raise DeploymentError("duplicate or overlapping targets")
        if root == Path("/"):
            if config["scope"] == "scanner":
                allowed = (
                    re.fullmatch(
                        r"opt/cm205b-airscan/releases/[A-Za-z0-9_-]+/(?:cm205b_airscan/[a-z_0-9]+\.py|serve\.py|dependency-inventory\.json)",
                        name,
                    )
                    or (
                        re.fullmatch(
                            r"opt/cm205b-airscan/releases/[A-Za-z0-9_-]+/dependencies/(?:PIL|zeroconf|ifaddr|(?:pillow|zeroconf|ifaddr)\.libs|(?:pillow|zeroconf|ifaddr)-[0-9.]+\.dist-info)/[A-Za-z0-9_./-]+",
                            name,
                        )
                        and not name.endswith((".pth", ".pyc"))
                    )
                    or name
                    in {
                        "opt/cm205b-airscan/selected-release",
                        "etc/cm205b-airscan/config.json",
                        "etc/systemd/system/cm205b-airscan.service",
                        "etc/sudoers.d/cm205b-airscan",
                    }
                    or re.fullmatch(
                        r"usr/local/libexec/cm205b-airscan-(?:acquire|preview-acquire|greyscale-acquire|rgb600-acquire)",
                        name,
                    )
                )
                if state != Path("/var/lib/cm205b-airscan-deploy"):
                    raise DeploymentError("unexpected scanner backup root")
            else:
                allowed = (
                    name.startswith("var/lib/cm205b-airscan-rehearsal/target/")
                    or name == "etc/systemd/system/cm205b-airscan-rehearsal.service"
                )
                if state != Path("/var/lib/cm205b-airscan-rehearsal-deploy"):
                    raise DeploymentError("unexpected isolated backup root")
            if not allowed or entry["uid"] != 0:
                raise DeploymentError("target outside reviewed scanner scope")
        seen.add(name)
        if entry["mode"] not in {0o400, 0o440, 0o600, 0o640, 0o644, 0o750, 0o755} or any(
            type(entry[k]) is not int or entry[k] < 0 for k in ("uid", "gid")
        ):
            raise DeploymentError("unsafe ownership or mode")
        safe_path(root / name)
        if not inputs:
            continue
        source = Path(entry["source"])
        safe_path(source)
        data = snapshot(source)
        if data is None or data["mode"] & 0o022:
            raise DeploymentError("missing or writable input artifact")


def directory_snapshot(path):
    safe_path(path)
    if not path.exists():
        return None
    info = path.stat()
    if not path.is_dir() or info.st_mode & 0o022 or info.st_uid not in {0, os.geteuid()}:
        raise DeploymentError("unsafe target directory")
    return {"mode": stat.S_IMODE(info.st_mode), "uid": info.st_uid, "gid": info.st_gid}


def target_directories(root, names):
    result = {}
    for name in names:
        parent = (root / name).parent
        while parent != root:
            result[str(parent.relative_to(root))] = directory_snapshot(parent)
            parent = parent.parent
    return dict(sorted(result.items(), key=lambda item: (item[0].count("/"), item[0])))


class Deployment:
    def __init__(self, config, services, *, checkpoint=lambda name: None):
        self.config = config
        self.services = services
        self.checkpoint = checkpoint
        self._phase = ""
        if hasattr(self.services, "checkpoint"):
            self.services.checkpoint = lambda point: self.checkpoint(self._phase + point)
        self.root = Path(config["root"])
        self.state = Path(config["state_dir"])

    def preflight(self, operation="install"):
        validate(self.config)
        facts = self.services.check(self.config)
        if facts.get("pending_jobs") is not False or facts.get("dependencies") is not True:
            raise DeploymentError("host prerequisites failed")
        receipt = self._receipt()
        names = {f["path"] for f in self.config["files"]} | (
            set(receipt["files"]) if receipt else set()
        )
        targets = {name: snapshot(self.root / name) for name in sorted(names)}
        directories = target_directories(self.root, targets)
        if receipt:
            for directory in receipt["directories"]:
                directories.setdefault(directory, directory_snapshot(self.root / directory))
            directories = dict(
                sorted(directories.items(), key=lambda item: (item[0].count("/"), item[0]))
            )
        for directory in directories:
            if os.path.lexists(self.root / directory / ".cm205b-deploy-pending"):
                raise DeploymentError("unexpected pending file requires restore")
        service_before = self.services.inspect(self.config["service"])
        if set(service_before) != {"active", "enabled", "exists"} or any(
            type(v) is not bool for v in service_before.values()
        ):
            raise DeploymentError("unknown prior service state")
        artifacts = {f["path"]: snapshot(Path(f["source"])) for f in self.config["files"]}
        receipt = self._receipt()
        conflicts = []
        if self.state.exists():
            for journal in self.state.glob("*.json"):
                if journal.name == "receipt.json":
                    continue
                if self._record(journal.stem)["status"] in {
                    "pending",
                    "restoring",
                    "restoration-fault",
                }:
                    conflicts.append("unfinished transaction requires restore")
        if operation not in {"install", "upgrade", "uninstall"}:
            raise DeploymentError("invalid operation")
        if operation == "install":
            if receipt or service_before["exists"] or any(v is not None for v in targets.values()):
                conflicts.append("unowned target or existing installation")
        elif (
            receipt is None
            or any(targets[name] != value for name, value in receipt["files"].items())
            or any(
                value is not None for name, value in targets.items() if name not in receipt["files"]
            )
        ):
            conflicts.append("installation missing or drifted")
        if receipt:
            owned = set(targets) | set(directories) | set(receipt["directories"])
            for directory, existed in receipt["directories"].items():
                if not existed and (self.root / directory).exists():
                    for child in (self.root / directory).rglob("*"):
                        if str(child.relative_to(self.root)) not in owned:
                            conflicts.append("unexpected file in managed directory")
        desired = {
            entry["path"]: artifacts[entry["path"]]
            | {key: entry[key] for key in ("uid", "gid", "mode")}
            for entry in self.config["files"]
        }
        desired = {name: desired.get(name) for name in targets}
        service_after = {"exists": True, "active": True, "enabled": True}
        if operation == "uninstall" and receipt:
            desired = {name: receipt["original"].get(name) for name in targets}
            service_after = receipt["service_original"]
        report = {
            "service": self.config["service"],
            "service_after": service_after,
            "desired": desired,
            "enablement_link": "/etc/systemd/system/multi-user.target.wants/"
            + self.config["service"],
            "directories": directories,
            "operation": operation,
            "config": digest(self.config),
            "targets": targets,
            "artifacts": artifacts,
            "service_before": service_before,
            "host": facts,
            "conflicts": conflicts,
            "receipt": receipt,
            "backup": str(self.state),
            "rollback": "restore exact files, metadata, directories and service state",
        }
        report["plan_id"] = digest(report)
        return report

    def install(self, plan):
        return self._apply("install", plan)

    def upgrade(self, plan):
        return self._apply("upgrade", plan)

    def uninstall(self, plan):
        return self._apply("uninstall", plan)

    def _receipt(self):
        path = self.state / "receipt.json"
        return json.loads(path.read_text()) if path.exists() else None

    @contextmanager
    def _locked(self):
        safe_path(self.state)
        self.state.mkdir(mode=0o700, exist_ok=True)
        sync_directory(self.state.parent)
        descriptor = os.open(self.state / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise DeploymentError("concurrent deployment refused") from error
            pending = self.state / ".cm205b-deploy-pending"
            if pending.exists():
                info = pending.lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600
                ):
                    raise DeploymentError("unsafe interrupted control file")
                pending.unlink()
                sync_directory(self.state)
            yield
        finally:
            os.close(descriptor)

    def _apply(self, operation, plan):
        # Validate before creating even the private control directory.
        if self.preflight(operation) != plan or plan["conflicts"]:
            raise DeploymentError("reviewed plan has drifted or conflicts")
        with self._locked():
            return self._apply_locked(operation, plan)

    def _apply_locked(self, operation, plan):
        import uuid

        current = self.preflight(operation)
        if current != plan or current["conflicts"]:
            raise DeploymentError("reviewed plan has drifted")
        self.state.mkdir(mode=0o700, exist_ok=True)
        transaction = uuid.uuid4().hex
        previous = self._receipt()
        after = {
            f["path"]: current["artifacts"][f["path"]] | {k: f[k] for k in ("mode", "uid", "gid")}
            for f in self.config["files"]
        }
        after = {name: after.get(name) for name in current["targets"]}
        if operation == "uninstall":
            after = {name: previous["original"].get(name) for name in current["targets"]}
        directories = current["directories"]
        record = {
            "id": transaction,
            "root": str(self.root),
            "service": self.config["service"],
            "before": current["targets"],
            "after": after,
            "directories": directories,
            "service_before": current["service_before"],
            "receipt_before": previous,
            "host_before": current["host"],
            "status": "pending",
        }
        self._save(record)
        self.verify_backup(transaction)
        try:
            self.checkpoint("after:backup")
            self.checkpoint("before:stop")
            self.services.set_state(
                self.config["service"],
                current["service_before"] | {"active": False, "enabled": False},
            )
            self.checkpoint("after:stop")
            for directory in directories:
                self.checkpoint("before:mkdir:" + directory)
                path = self.root / directory
                if not path.exists():
                    path.mkdir(mode=0o755)
                    self.checkpoint("after:create-directory:" + directory)
                    os.chmod(path, 0o755)
                    self.checkpoint("after:chmod-directory:" + directory)
                sync_directory((self.root / directory).parent)
                self.checkpoint("after:mkdir:" + directory)
            for name, value in after.items():
                write_snapshot(
                    self.root / name, value, lambda point: self.checkpoint(point + ":file:" + name)
                )
            if operation == "uninstall":
                for directory, existed in sorted(previous["directories"].items(), reverse=True):
                    if not existed:
                        self.checkpoint("before:rmdir:" + directory)
                        (self.root / directory).rmdir()
                        sync_directory((self.root / directory).parent)
                        self.checkpoint("after:rmdir:" + directory)
            self.checkpoint("before:reload")
            self.services.reload()
            self.checkpoint("after:reload")
            self.checkpoint("before:activate")
            desired = (
                previous["service_original"]
                if operation == "uninstall"
                else {"active": True, "enabled": True, "exists": True}
            )
            self.services.set_state(self.config["service"], desired)
            self.checkpoint("after:activate")
            if desired["active"] and not self.services.healthy(self.config["service"]):
                raise DeploymentError("service health validation failed")
            if self.services.check(self.config) != current["host"]:
                raise DeploymentError("postflight host state differs")
            receipt = {
                "files": {name: value for name, value in after.items() if value is not None},
                "original": (current["targets"] | previous["original"])
                if previous
                else current["targets"],
                "service_original": previous["service_original"]
                if previous
                else current["service_before"],
                "directories": (directories | previous["directories"]) if previous else directories,
            }
            self.checkpoint("before:receipt")
            if operation == "uninstall":
                receipt = None
                (self.state / "receipt.json").unlink()
                sync_directory(self.state)
            else:
                write_json(self.state / "receipt.json", receipt)
            self.checkpoint("after:receipt")
            record["receipt_after"] = receipt
            record["status"] = "committed"
            self.checkpoint("before:commit")
            self._save(record)
            self.checkpoint("after:commit")
        except BaseException as error:
            try:
                self._restore(transaction)
            except BaseException as restoration:
                record["status"] = "restoration-fault"
                self._save(record)
                raise DeploymentError(
                    "restoration fault; explicit restore required"
                ) from restoration
            raise DeploymentError("deployment failed; prior state restored") from error

        self._phase = ""
        return transaction

    def _save(self, record):
        record.pop("checksum", None)
        record["checksum"] = digest(record)
        write_json(self.state / (record["id"] + ".json"), record)

    def _record(self, transaction):
        if not re.fullmatch(r"[a-f0-9]{32}", transaction):
            raise DeploymentError("invalid transaction identifier")
        record = json.loads((self.state / (transaction + ".json")).read_text())
        checksum = record.pop("checksum", None)
        if (
            digest(record) != checksum
            or record["root"] != str(self.root)
            or record["service"] != self.config["service"]
        ):
            raise DeploymentError("transaction verification failed")
        if set(record["before"]) != set(record["after"]):
            raise DeploymentError("transaction manifest mismatch")
        validation = dict(self.config)
        validation["files"] = [
            {
                "path": name,
                "source": "/unused",
                "mode": 0o644,
                "uid": os.geteuid(),
                "gid": os.getegid(),
            }
            for name in record["before"]
        ]
        validate(validation, inputs=False)
        return record

    def verify_backup(self, transaction):
        record = self._record(transaction)
        for value in record["before"].values():
            if (
                value is not None
                and hashlib.sha256(base64.b64decode(value["data"], validate=True)).hexdigest()
                != value["sha256"]
            ):
                raise DeploymentError("backup verification failed")
        return True

    def rollback(self, transaction):
        self.restore(transaction)

    def restore(self, transaction):
        validate(self.config, inputs=False)
        self.verify_backup(transaction)
        with self._locked():
            try:
                return self._restore(transaction)
            except BaseException as error:
                record = self._record(transaction)
                if record["status"] == "restoring":
                    record["status"] = "restoration-fault"
                    self._save(record)
                raise DeploymentError("restoration fault; explicit restore required") from error

    def _restore(self, transaction):
        self._phase = "restore:"
        self.verify_backup(transaction)
        record = self._record(transaction)
        owned = set(record["before"]) | set(record["directories"])
        for directory, previous in record["directories"].items():
            path = self.root / directory
            actual = directory_snapshot(path)
            if previous is not None and actual not in (None, previous):
                raise DeploymentError("restore directory metadata has drifted")
            if previous is None and path.exists():
                for child in path.rglob("*"):
                    relative = str(child.relative_to(self.root))
                    pending = child.name == ".cm205b-deploy-pending" and any(
                        (self.root / name).parent == child.parent for name in record["before"]
                    )
                    if relative not in owned and not pending:
                        raise DeploymentError("unknown content prevents restoration")
        for name, before in record["before"].items():
            safe_path(self.root / name)
            actual = snapshot(self.root / name)
            if actual not in (before, record["after"][name]):
                raise DeploymentError("restore target has drifted")
        if record["status"] == "restored":
            if (
                any(snapshot(self.root / name) != value for name, value in record["before"].items())
                or self.services.inspect(record["service"]) != record["service_before"]
            ):
                raise DeploymentError("restored transaction no longer matches")
            return
        record["status"] = "restoring"
        self._save(record)
        self.checkpoint("restore:before:stop")
        self.services.set_state(
            record["service"], {"exists": False, "active": False, "enabled": False}
        )
        for directory, existed in record["directories"].items():
            if existed:
                path = self.root / directory
                path.mkdir(mode=existed["mode"], exist_ok=True)
                os.chmod(path, existed["mode"])
                os.chown(path, existed["uid"], existed["gid"])
        for name, value in record["before"].items():
            (self.root / name).parent.joinpath(".cm205b-deploy-pending").unlink(missing_ok=True)
            write_snapshot(
                self.root / name,
                value,
                lambda point: self.checkpoint("restore:" + point + ":file:" + name),
            )
        for directory, existed in sorted(record["directories"].items(), reverse=True):
            if not existed and (self.root / directory).exists():
                (self.root / directory).rmdir()
        self.services.reload()
        self.services.set_state(record["service"], record["service_before"])
        if record["receipt_before"] is None:
            (self.state / "receipt.json").unlink(missing_ok=True)
        else:
            write_json(self.state / "receipt.json", record["receipt_before"])
        if self.services.inspect(record["service"]) != record["service_before"]:
            raise DeploymentError("restored service state differs")
        if any(snapshot(self.root / name) != value for name, value in record["before"].items()):
            raise DeploymentError("restored file state differs")
        record["status"] = "restored"
        self._save(record)
        self._phase = ""


def write_snapshot(path, value, checkpoint=lambda point: None):
    safe_path(path)
    checkpoint("before:write")
    if value is None:
        path.unlink(missing_ok=True)
        if path.parent.exists():
            sync_directory(path.parent)
        checkpoint("after:write")
        return
    data = base64.b64decode(value["data"], validate=True)
    temp = path.parent / ".cm205b-deploy-pending"
    with os.fdopen(
        os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb"
    ) as stream:
        checkpoint("after:temp-create")
        os.fchmod(stream.fileno(), value["mode"])
        checkpoint("after:chmod")
        os.fchown(stream.fileno(), value["uid"], value["gid"])
        checkpoint("after:chown")
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
        checkpoint("after:temp-write")
    os.replace(temp, path)
    checkpoint("after:replace")
    sync_directory(path.parent)
    checkpoint("after:write")


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_json(path, value):
    data = json.dumps(value, sort_keys=True).encode()
    write_snapshot(
        path,
        {
            "data": base64.b64encode(data).decode(),
            "mode": 0o600,
            "uid": os.geteuid(),
            "gid": os.getegid(),
        },
    )


def read_private_json(path):
    path = Path(path)
    safe_path(path)
    value = snapshot(path)
    if value is None or value["uid"] != os.geteuid() or value["mode"] != 0o600:
        raise DeploymentError("configuration and plans must be owner-private")
    return json.loads(base64.b64decode(value["data"]))


def main(argv=None, *, services=None, output=None):
    import argparse
    import sys

    parser = argparse.ArgumentParser(
        description="Exact-target scanner deployment; preflight output is PRIVATE"
    )
    parser.add_argument(
        "operation", choices=("preflight", "install", "upgrade", "rollback", "uninstall", "restore")
    )
    parser.add_argument("--config", required=True)
    parser.add_argument(
        "--for",
        dest="planned_operation",
        choices=("install", "upgrade", "uninstall"),
        default="install",
    )
    parser.add_argument("--plan")
    parser.add_argument("--transaction")
    args = parser.parse_args(argv)
    output = output or sys.stdout
    try:
        if services is None:
            from .deployment_systemd import SystemdServices

            services = SystemdServices()
        deployment = Deployment(read_private_json(args.config), services)
        if args.operation == "preflight":
            result = deployment.preflight(args.planned_operation)
        elif args.operation in {"restore", "rollback"}:
            if not args.transaction:
                raise DeploymentError("transaction identifier required")
            getattr(deployment, args.operation)(args.transaction)
            result = {"status": "restored", "transaction": args.transaction}
        else:
            if not args.plan:
                raise DeploymentError("reviewed private plan required")
            transaction = getattr(deployment, args.operation)(read_private_json(args.plan))
            result = {"status": "committed", "transaction": transaction}
        print(json.dumps(result, sort_keys=True), file=output)
        return 0
    except Exception:
        # Never interpolate input, source paths, command stderr or private values.
        print(
            json.dumps(
                {"status": "fault", "action": "inspect private transaction and restore explicitly"}
            ),
            file=output,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
