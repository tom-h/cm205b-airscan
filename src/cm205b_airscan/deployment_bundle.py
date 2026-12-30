"""Build reviewable deployment artifacts without installing them."""

import hashlib
import io
import json
import re
import stat
import zipfile
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

from .deployment import DeploymentError
from .deployment_config import validate_runtime

HELPERS = {
    "cm205b-airscan-acquire": "rgb300",
    "cm205b-airscan-preview-acquire": "preview",
    "cm205b-airscan-greyscale-acquire": "gray300",
    "cm205b-airscan-rgb600-acquire": "rgb600",
}


def unit_text(runtime, release):
    allow = "\n".join("IPAddressAllow=" + network for network in runtime["trusted_lans"])
    return f"""[Unit]
Description=CM205b AirScan service
Wants=network-online.target
After=network-online.target cups.service
StartLimitIntervalSec=180s
StartLimitBurst=10
[Service]
Type=simple
User={runtime["account"]}
ExecStart=/usr/bin/python3 -I -B /opt/cm205b-airscan/releases/{release}/serve.py
WorkingDirectory=/
RuntimeDirectory=cm205b-airscan
RuntimeDirectoryMode=0750
RuntimeDirectoryPreserve=yes
UMask=0077
KillMode=mixed
TimeoutStopSec=300
Restart=on-failure
RestartSec=10s
MemoryMax={runtime["memory_limit"]}
LimitFSIZE={runtime["storage_limit"]}
ProtectSystem=full
ProtectHome=yes
PrivateTmp=yes
IPAddressDeny=any
{allow}
RestrictNetworkInterfaces=lo {runtime["interface"]}
[Install]
WantedBy=multi-user.target
"""


def _dependency_contents(wheels):
    wheels = list(wheels)
    packages = {"pillow": "PIL", "zeroconf": "zeroconf", "ifaddr": "ifaddr"}
    if len(wheels) != 3 or {item["name"] for item in wheels} != set(packages):
        raise DeploymentError("complete pinned dependency set required")
    files, inventory = {}, []
    for item in wheels:
        path = Path(item["path"])
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise DeploymentError("dependency wheel hash mismatch")
        with zipfile.ZipFile(io.BytesIO(data)) as wheel:
            metadata = [name for name in wheel.namelist() if name.endswith(".dist-info/METADATA")]
            if len(metadata) != 1:
                raise DeploymentError("dependency metadata missing or ambiguous")
            parsed = BytesParser().parsebytes(wheel.read(metadata[0]))
            if (
                str(parsed["Name"]).lower() != item["name"]
                or parsed["Version"] != item["version"]
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", item["version"])
            ):
                raise DeploymentError("dependency identity mismatch")
            allowed = {
                packages[item["name"]],
                item["name"] + ".libs",
                item["name"] + "-" + item["version"] + ".dist-info",
            }
            if sum(entry.file_size for entry in wheel.infolist()) > 128 * 1024 * 1024:
                raise DeploymentError("dependency exceeds bundle bound")
            for entry in wheel.infolist():
                name = entry.filename.rstrip("/")
                parts = PurePosixPath(name).parts
                kind = stat.S_IFMT(entry.external_attr >> 16)
                if (
                    not parts
                    or name.startswith("/")
                    or "\\" in name
                    or any(part in ("", ".", "..") for part in name.split("/"))
                    or parts[0] not in allowed
                    or name.endswith((".pth", ".pyc"))
                    or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
                    or name in files
                ):
                    raise DeploymentError("unsafe or conflicting dependency member")
                if not entry.is_dir():
                    files[name] = wheel.read(entry)
        inventory.append({key: item[key] for key in ("name", "version", "sha256")})
    return files, {
        "schema": 1,
        "wheels": inventory,
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in sorted(files.items())},
    }


def build_bundle(project, output, runtime, *, account_gid, release, dependency_wheels):
    validate_runtime(runtime)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", release):
        raise DeploymentError("invalid release name")
    dependencies, inventory = _dependency_contents(dependency_wheels)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    entries = []

    def add(target, content, mode=0o644, gid=0):
        # Source basename is retained so systemd-analyze/visudo see the exact unit.
        source = output / target
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(content.encode() if isinstance(content, str) else content)
        source.chmod(0o600 if target.endswith("config.json") else 0o644)
        entries.append({"path": target, "source": str(source), "mode": mode, "uid": 0, "gid": gid})

    prefix = f"opt/cm205b-airscan/releases/{release}"
    for module in sorted((project / "src/cm205b_airscan").glob("*.py")):
        add(f"{prefix}/cm205b_airscan/{module.name}", module.read_bytes())
    for name, data in sorted(dependencies.items()):
        add(f"{prefix}/dependencies/{name}", data)
    add(
        f"{prefix}/dependency-inventory.json",
        json.dumps(inventory, indent=2, sort_keys=True) + "\n",
    )
    add(
        f"{prefix}/serve.py",
        "import sys\nfrom pathlib import Path\nroot = Path(__file__).resolve().parent\nsys.path[:0] = [str(root), str(root / 'dependencies')]\nfrom cm205b_airscan.deployment_runtime import main\nraise SystemExit(main())\n",
    )
    add("opt/cm205b-airscan/selected-release", release + "\n")
    add("etc/cm205b-airscan/config.json", json.dumps(runtime, sort_keys=True), 0o640, account_gid)
    add("etc/systemd/system/cm205b-airscan.service", unit_text(runtime, release))
    for name, kind in HELPERS.items():
        add(
            "usr/local/libexec/" + name,
            f"#!/usr/bin/python3 -I\nimport sys\nsys.dont_write_bytecode = True\nsys.path[:0] = ['/{prefix}', '/{prefix}/dependencies']\nfrom cm205b_airscan.deployment_runtime import helper_main\nraise SystemExit(helper_main('{kind}'))\n",
            0o755,
        )
    rules = "\n".join(
        f'{runtime["account"]} ALL=(root) NOPASSWD: /usr/local/libexec/{name} ""'
        for name in HELPERS
    )
    add("etc/sudoers.d/cm205b-airscan", rules + "\n", 0o440)
    return {
        "schema": 1,
        "scope": "scanner",
        "root": "/",
        "state_dir": "/var/lib/cm205b-airscan-deploy",
        "service": "cm205b-airscan.service",
        "files": entries,
    }
