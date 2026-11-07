"""Exclusive scan-job lifetime, retained results and consistent status snapshots."""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from .config import ServiceConfig
from .source import ScanSourceBusy

DocumentAcquisition = Callable[[Callable[[], bool]], bytes]
_MAX_JOB_RECORDS = 32


@dataclass(frozen=True)
class JobStatus:
    job_id: str
    state: str
    has_document: bool


@dataclass(frozen=True)
class ScannerStatus:
    jobs: tuple[JobStatus, ...]
    health: str
    active_jobs: int
    cleanup_pending_jobs: int
    faulted_jobs: int
    retained_results: int

    @property
    def device_owned(self) -> bool:
        return self.active_jobs > 0


@dataclass(frozen=True)
class DocumentResponse:
    status: int
    document: bytes | None = field(default=None, repr=False)
    content_type: str = "text/plain"
    retry: bool = False


@dataclass
class _ScanJob:
    job_id: str
    document_format: str
    acquire: DocumentAcquisition = field(repr=False)
    state: str = "Processing"
    acquiring: bool = False
    document: bytes | None = field(default=None, repr=False)
    blocked_state: str | None = None
    owns_device: bool = True
    cancel_requested: threading.Event = field(default_factory=threading.Event, repr=False)
    created_at: float = field(default_factory=time.monotonic)
    terminal_at: float | None = None


class ScanJobs:
    """Own every mutable job fact; callers receive status or a document lease."""

    def __init__(self, config: ServiceConfig) -> None:
        self._config = config
        self._jobs: dict[str, _ScanJob] = {}
        self._lock = threading.Lock()
        self._acquisitions: set[threading.Event] = set()
        self._delivery: _ScanJob | None = None
        self._stopping = False

    def create(self, *, document_format: str, acquire: DocumentAcquisition) -> str | None:
        with self._lock:
            if (
                self._stopping
                or self._delivery is not None
                or any(job.owns_device or job.document is not None for job in self._jobs.values())
            ):
                return None
            if len(self._jobs) >= _MAX_JOB_RECORDS:
                # New jobs need room; retain the latest fault until DELETE/expiry.
                latest_fault = next(
                    (job for job in reversed(self._jobs.values()) if job.state == "Aborted"), None
                )
                oldest = next(
                    (
                        job
                        for job in self._jobs.values()
                        if job is not latest_fault
                        and job is not self._delivery
                        and job.state in ("Completed", "Canceled", "Aborted")
                        and not job.owns_device
                        and not job.acquiring
                        and job.document is None
                    ),
                    None,
                )
                if oldest is None:
                    return None
                self._jobs.pop(oldest.job_id)
            job_id = secrets.token_hex(8)
            self._jobs[job_id] = _ScanJob(job_id, document_format, acquire)
            return job_id

    @contextmanager
    def next_document(self, job_id: str) -> Iterator[DocumentResponse]:
        acquisition = False
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                response = DocumentResponse(404)
            elif job.acquiring or job is self._delivery:
                response = DocumentResponse(503, retry=True)
            elif job.document is not None:
                response = self._claim_document(job)
            elif job.state == "Processing":
                acquisition = True
                job.acquiring = True
                job.blocked_state = None
                completed = threading.Event()
                # Track the operation, not the persistent HTTP request thread.
                self._acquisitions.add(completed)
                if self._config.acquisition_response_wait_seconds is not None:
                    try:
                        worker = threading.Thread(
                            target=self._acquire_document, args=(job, completed)
                        )
                        worker.start()
                    except Exception:
                        job.state = "Aborted"
                        job.acquiring = False
                        job.owns_device = False
                        job.terminal_at = time.monotonic()
                        self._acquisitions.discard(completed)
                        completed.set()
            else:
                response = DocumentResponse(404)

        if acquisition:
            if self._config.acquisition_response_wait_seconds is None:
                self._acquire_document(job, completed)
            else:
                completed.wait(self._config.acquisition_response_wait_seconds)
            with self._lock:
                if job.acquiring or job is self._delivery:
                    response = DocumentResponse(503, retry=True)
                elif job.document is not None:
                    response = self._claim_document(job)
                elif job.state == "Canceled":
                    response = DocumentResponse(409)
                else:
                    response = DocumentResponse(503, retry=job.state == "Processing")

        delivered = False
        try:
            yield response
            delivered = True
        finally:
            if response.document is not None:
                with self._lock:
                    self._delivery = None
                    if delivered:
                        job.document = None

    def delete(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            if job.acquiring:
                job.cancel_requested.set()
                job.state = "Canceled"
            elif job.state == "Processing":
                job.cancel_requested.set()
                job.state = "Canceled"
                job.owns_device = False
                job.terminal_at = time.monotonic()
            else:
                job.document = None
                self._jobs.pop(job_id)
            return True

    def job_status(self, job_id: str) -> JobStatus | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return self._job_status(job) if job is not None else None

    def snapshot(self) -> ScannerStatus:
        with self._lock:
            jobs = tuple(self._jobs.values())
            active = sum(job.owns_device for job in jobs)
            cleanup = sum(job.acquiring and job.cancel_requested.is_set() for job in jobs)
            faults = sum(job.state == "Aborted" for job in jobs)
            if cleanup:
                health = "cleaning_up"
            elif any(job.acquiring for job in jobs):
                health = "scanning"
            elif any(job.blocked_state == "printing" for job in jobs):
                health = "printing"
            elif active:
                health = "busy"
            elif faults:
                health = "faulted"
            else:
                health = "ready"
            return ScannerStatus(
                jobs=tuple(self._job_status(job) for job in jobs),
                health=health,
                active_jobs=active,
                cleanup_pending_jobs=cleanup,
                faulted_jobs=faults,
                retained_results=sum(job.document is not None for job in jobs),
            )

    def reap_expired(self) -> None:
        now = time.monotonic()
        with self._lock:
            for job_id, job in tuple(self._jobs.items()):
                lifetime_started = job.terminal_at or job.created_at
                lifetime_seconds = (
                    self._config.active_acquisition_timeout_seconds
                    if job.acquiring and self._config.active_acquisition_timeout_seconds is not None
                    else self._config.job_lifetime_seconds
                )
                if job.document is not None and job is not self._delivery:
                    # Leave room for the next periodic wake within the promised bound.
                    lifetime_seconds -= min(2.0, lifetime_seconds / 2)
                if now - lifetime_started < lifetime_seconds:
                    continue
                if job.acquiring:
                    job.cancel_requested.set()
                    job.state = "Canceled"
                else:
                    job.document = None
                    self._jobs.pop(job_id)

    def request_stop(self) -> None:
        now = time.monotonic()
        with self._lock:
            self._stopping = True
            for job in self._jobs.values():
                job.document = None
                if not job.owns_device:
                    continue
                job.cancel_requested.set()
                job.state = "Canceled"
                if not job.acquiring:
                    job.owns_device = False
                    job.terminal_at = now

    def wait_for_acquisitions(self) -> None:
        with self._lock:
            acquisitions = tuple(self._acquisitions)
        for completed in acquisitions:
            completed.wait()

    @staticmethod
    def _job_status(job: _ScanJob) -> JobStatus:
        return JobStatus(job.job_id, job.state, job.document is not None)

    def _claim_document(self, job: _ScanJob) -> DocumentResponse:
        # Keep admission fenced even if deletion/expiry removes the visible job.
        self._delivery = job
        return DocumentResponse(200, job.document, job.document_format)

    def _acquire_document(self, job: _ScanJob, completed: threading.Event) -> None:
        try:
            document = job.acquire(job.cancel_requested.is_set)
        except ScanSourceBusy as error:
            with self._lock:
                job.acquiring = False
                if job.cancel_requested.is_set():
                    job.state = "Canceled"
                    job.owns_device = False
                    job.terminal_at = time.monotonic()
                else:
                    job.blocked_state = error.health_state
        except Exception:
            # Status never includes private source/encoder exception details.
            with self._lock:
                job.state = "Canceled" if job.cancel_requested.is_set() else "Aborted"
                job.acquiring = False
                job.owns_device = False
                job.terminal_at = time.monotonic()
        else:
            with self._lock:
                canceled = job.cancel_requested.is_set()
                job.state = "Canceled" if canceled else "Completed"
                job.acquiring = False
                job.owns_device = False
                job.terminal_at = time.monotonic()
                if not canceled:
                    job.document = document
        finally:
            with self._lock:
                self._acquisitions.discard(completed)
                completed.set()
