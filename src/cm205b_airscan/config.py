"""Service configuration, public limits and privacy-safe request metadata."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from .raster import MAX_DOCUMENT_BYTES, MAX_RGB600_DOCUMENT_BYTES

SERVICE_VERSION = "0.9.0"
INCREMENTAL_MEMORY_LIMIT_BYTES = 512 * 1024 * 1024
TEMPORARY_STORAGE_LIMIT_BYTES = 512 * 1024 * 1024
PUBLISHABLE_FIXTURES = {
    "synthetic-a4-300.jpg": {
        "bytes": 51_368,
        "sha256": "accc502bebafaaf573dcd1eb88ef64728f8885a8367200a9c152f368f45a9305",
    }
}


@dataclass(frozen=True)
class RequestMetadata:
    method: str
    path: str
    status: int


def _safe_request_path(raw_path: str) -> str:
    path = raw_path.partition("?")[0]
    if path in {
        "/health",
        "/diagnostics",
        "/eSCL/ScannerCapabilities",
        "/eSCL/ScannerStatus",
        "/eSCL/ScanJobs",
    }:
        return path
    prefix = "/eSCL/ScanJobs/"
    if path.startswith(prefix):
        remainder = path[len(prefix) :]
        if remainder.endswith("/NextDocument"):
            job_id = remainder.removesuffix("/NextDocument")
            if job_id and "/" not in job_id:
                return "/eSCL/ScanJobs/{job}/NextDocument"
        elif remainder and "/" not in remainder:
            return "/eSCL/ScanJobs/{job}"
    return "/unrecognized"


def _safe_request_method(raw_method: str) -> str:
    return raw_method if raw_method in {"GET", "POST", "DELETE"} else "OTHER"


@dataclass(frozen=True)
class ServiceConfig:
    display_name: str
    listen_host: str
    listen_port: int
    max_document_bytes: int = MAX_DOCUMENT_BYTES
    job_lifetime_seconds: float = 120
    active_acquisition_timeout_seconds: float | None = None
    acquisition_response_wait_seconds: float | None = None
    request_observer: Callable[[RequestMetadata], None] | None = field(
        default=None, repr=False, compare=False
    )
    trusted_lans: tuple[str, ...] | None = None
    http_read_timeout_seconds: float = 10.0
    max_http_connections: int = 16

    def __post_init__(self) -> None:
        if (
            type(self.http_read_timeout_seconds) not in (int, float)
            or not 0 < self.http_read_timeout_seconds <= 10
        ):
            raise ValueError("HTTP request read deadline exceeds policy")
        if type(self.max_http_connections) is not int or not 2 <= self.max_http_connections <= 32:
            raise ValueError("HTTP connection limit exceeds policy")
        if (
            self.acquisition_response_wait_seconds is not None
            and not 0 < self.acquisition_response_wait_seconds <= 10
        ):
            raise ValueError("acquisition response wait exceeds policy")
        if not 0 < self.max_document_bytes <= MAX_RGB600_DOCUMENT_BYTES:
            raise ValueError("document byte limit exceeds policy")
        if not 0 < self.job_lifetime_seconds <= 120:
            raise ValueError("job lifetime exceeds privacy policy")
        if (
            self.active_acquisition_timeout_seconds is not None
            and not 0 < self.active_acquisition_timeout_seconds <= 240
        ):
            raise ValueError("active acquisition timeout exceeds policy")
