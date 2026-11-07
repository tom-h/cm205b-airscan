"""Allowlisted, aggregate diagnostics; no scan data or host identities."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING

from .config import (
    INCREMENTAL_MEMORY_LIMIT_BYTES,
    PUBLISHABLE_FIXTURES,
    SERVICE_VERSION,
    TEMPORARY_STORAGE_LIMIT_BYTES,
    ServiceConfig,
)

if TYPE_CHECKING:
    from .jobs import ScannerStatus


def _diagnostics(
    status: ScannerStatus,
    config: ServiceConfig,
    *,
    started_at: float,
) -> bytes:
    report = {
        "activity": {
            "active_jobs": status.active_jobs,
            "cleanup_pending_jobs": status.cleanup_pending_jobs,
            "device_owned": status.device_owned,
            "faulted_jobs": status.faulted_jobs,
            "retained_results": status.retained_results,
        },
        "fixtures": PUBLISHABLE_FIXTURES,
        "health": {
            "state": status.health,
            "uptime_ms": int(max(0.0, time.monotonic() - started_at) * 1000),
        },
        "limits": {
            "abandoned_job_lifetime_seconds": config.job_lifetime_seconds,
            "incremental_memory_bytes": INCREMENTAL_MEMORY_LIMIT_BYTES,
            "max_document_bytes": config.max_document_bytes,
            "retained_results": 1,
            "temporary_storage_bytes": TEMPORARY_STORAGE_LIMIT_BYTES,
        },
        "schema_version": 1,
        "service": {"name": "cm205b-airscan", "version": SERVICE_VERSION},
    }
    return json.dumps(report, separators=(",", ":"), sort_keys=True).encode("ascii")
