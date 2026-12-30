"""Configured host entry points around the physically accepted service core."""

import json
import os
import pwd
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import DiscoveryConfig, ServiceConfig, run_service
from .contract import GREYSCALE300_A4_CONTRACT
from .deployment import DeploymentError, safe_path
from .deployment_config import validate_runtime
from .greyscale_helper import GREYSCALE_HELPER_COMMAND
from .helper_client import (
    NativeRgb600HelperSource,
    PrivilegedHelperBoundary,
    Rgb600PrivilegedHelperBoundary,
)
from .native_rgb600 import OPT_IN
from .physical import PhysicalGreyscale300A4Source, PhysicalRgb300A4Source, PhysicalRgb600A4Source
from .preview import PhysicalRgb300PreviewSource
from .preview_helper_client import PrivilegedPreviewHelperBoundary
from .raster import MAX_RGB600_DOCUMENT_BYTES

CONFIG_PATH = Path("/etc/cm205b-airscan/config.json")


def load_runtime():
    safe_path(CONFIG_PATH)
    info = CONFIG_PATH.stat()
    if info.st_uid != 0 or info.st_mode & 0o027:
        raise DeploymentError("unsafe runtime configuration")
    return validate_runtime(json.loads(CONFIG_PATH.read_text()))


class AvahiPublisher:
    @contextmanager
    def publish(self, record):
        command = (
            "/usr/bin/avahi-publish-service",
            "-s",
            record.instance_name,
            record.service_type.removesuffix(".local."),
            str(record.port),
            *(f"{key}={value}" for key, value in sorted(record.properties.items())),
        )
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        try:
            time.sleep(0.5)
            if process.poll() is not None:
                raise DeploymentError("discovery publisher failed")
            yield
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def service_options(config):
    validate_runtime(config)
    runtime = Path(config["runtime"])
    return {
        "config": ServiceConfig(
            display_name=config["display_name"],
            listen_host=config["listen_address"],
            listen_port=config["listen_port"],
            trusted_lans=tuple(config["trusted_lans"]),
            job_lifetime_seconds=config["job_lifetime"],
            active_acquisition_timeout_seconds=config["acquisition_timeout"],
            acquisition_response_wait_seconds=config["response_wait"],
            max_document_bytes=MAX_RGB600_DOCUMENT_BYTES,
        ),
        "source": PhysicalRgb300A4Source(
            boundary=PrivilegedHelperBoundary(state_directory=runtime)
        ),
        "preview_source": PhysicalRgb300PreviewSource(
            boundary=PrivilegedPreviewHelperBoundary(state_directory=runtime)
        ),
        "greyscale_source": PhysicalGreyscale300A4Source(
            boundary=PrivilegedHelperBoundary(
                state_directory=runtime,
                helper_command=GREYSCALE_HELPER_COMMAND,
                artifact_name="scan-gray.jpg",
                expected_raster_bytes=GREYSCALE300_A4_CONTRACT.expected_raster_bytes,
            )
        ),
        "rgb600_source": PhysicalRgb600A4Source(
            boundary=Rgb600PrivilegedHelperBoundary(state_directory=runtime)
        ),
        "rgb600_region_source": (
            NativeRgb600HelperSource(state_directory=runtime) if config.get(OPT_IN) else None
        ),
        "discovery": DiscoveryConfig(uuid=config["uuid"]) if config["discovery"] else None,
        "publisher": AvahiPublisher() if config["discovery"] else None,
    }


def main():
    try:
        config = load_runtime()
        owner = pwd.getpwnam(config["account"])
        if os.geteuid() != owner.pw_uid:
            raise DeploymentError("wrong service account")
        runtime = Path(config["runtime"])
        info = runtime.lstat()
        if (
            runtime.is_symlink()
            or info.st_uid != owner.pw_uid
            or info.st_mode & 0o027
            or any(runtime.iterdir())
        ):
            raise DeploymentError("unsafe scanner runtime")
        stopping = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, lambda *_: stopping.set())
        with run_service(**service_options(config)):
            stopping.wait()
        # run_service drains accepted acquisitions and removes retained results.
        if any(runtime.iterdir()):
            raise DeploymentError("scanner runtime cleanup is unconfirmed")
        return 0
    except Exception:
        print('{"status":"faulted"}', flush=True)
        return 1


def helper_main(kind):
    """The installed command fixes kind and uses the validated host configuration."""
    from .helper import run_mode_helper

    return run_mode_helper(
        kind,
        argv=sys.argv[1:],
        output=sys.stdout.buffer,
        config_loader=load_runtime,
        request_fd=sys.stdin.fileno() if kind == "rgb600" else None,
    )
