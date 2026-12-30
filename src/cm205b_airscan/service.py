"""eSCL request handling and rendering around the scan-job lifetime owner."""

from __future__ import annotations

import ipaddress
import json
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager

from .config import RequestMetadata, ServiceConfig, _safe_request_method, _safe_request_path
from .diagnostics import _diagnostics
from .discovery import DiscoveryConfig, DiscoveryPublisher, DiscoveryRecord
from .escl import _AcceptedScanSettings, _capabilities, _job_info, _status, _supported_scan_settings
from .http import BoundedHTTPRequestHandler, BoundedHTTPServer
from .jobs import ScanJobs
from .native_rgb600 import plan_native_rgb600
from .preview import encode_greyscale_preview_document, encode_preview_document
from .raster import (
    MAX_DOCUMENT_BYTES,
    MAX_RGB600_DOCUMENT_BYTES,
    SUPPORTED_RGB300_A4_FORMATS,
    encode_greyscale300_region_document,
    encode_rgb300_region_document,
    encode_rgb600_region_document,
    encode_text300_region_document,
    render_native_rgb600_document,
)
from .source import NativeRgb600ScanSource, ScanSource, ScanSourceError


def _acquire_document(
    source: ScanSource,
    settings: _AcceptedScanSettings,
    config: ServiceConfig,
    cancel_requested: Callable[[], bool],
) -> bytes:
    standard_document_limit = min(config.max_document_bytes, MAX_DOCUMENT_BYTES)
    source_document = source.scan(cancel_requested=cancel_requested)
    if cancel_requested():
        raise ScanSourceError("scan was canceled after cleanup")
    if settings.output_resolution == 600:
        document = encode_rgb600_region_document(
            source_document,
            settings.document_format,
            settings.region,
            max_document_bytes=config.max_document_bytes,
        )
    elif settings.output_resolution == 75:
        if settings.color_mode == "Grayscale8":
            document = encode_greyscale_preview_document(
                source_document,
                settings.document_format,
                max_document_bytes=standard_document_limit,
            )
        else:
            document = encode_preview_document(
                source_document,
                settings.document_format,
                max_document_bytes=standard_document_limit,
            )
    elif settings.color_mode == "Grayscale8":
        document = encode_greyscale300_region_document(
            source_document,
            settings.document_format,
            settings.region,
            max_document_bytes=standard_document_limit,
        )
    elif settings.color_mode == "BlackAndWhite1":
        assert settings.threshold is not None
        document = encode_text300_region_document(
            source_document,
            settings.document_format,
            settings.region,
            settings.threshold,
            max_document_bytes=standard_document_limit,
        )
    else:
        document = encode_rgb300_region_document(
            source_document,
            settings.document_format,
            settings.region,
            max_document_bytes=standard_document_limit,
        )
    return document


def _handler(
    source: ScanSource,
    config: ServiceConfig,
    preview_source: ScanSource | None,
    greyscale_source: ScanSource | None,
    rgb600_source: ScanSource | None,
    rgb600_region_source: NativeRgb600ScanSource | None,
    capability_uuid: str | None,
    jobs: ScanJobs,
) -> type[BoundedHTTPRequestHandler]:
    started_at = time.monotonic()
    rgb600_enabled = (
        rgb600_source is not None and config.max_document_bytes == MAX_RGB600_DOCUMENT_BYTES
    )

    class Handler(BoundedHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send(
                    200,
                    json.dumps(
                        {"schema_version": 1, "state": jobs.snapshot().health},
                        separators=(",", ":"),
                    ).encode("ascii"),
                    "application/json; charset=utf-8",
                )
                return
            if self.path == "/diagnostics":
                body = _diagnostics(jobs.snapshot(), config, started_at=started_at)
                self._send(200, body, "application/json; charset=utf-8")
                return
            if self.path == "/eSCL/ScannerCapabilities":
                self._send(
                    200,
                    _capabilities(
                        config,
                        preview_enabled=preview_source is not None,
                        text_enabled=greyscale_source is not None,
                        rgb600_enabled=rgb600_enabled,
                        uuid=capability_uuid,
                    ),
                    "text/xml; charset=utf-8",
                )
                return
            if self.path == "/eSCL/ScannerStatus":
                self._send(200, _status(jobs.snapshot()), "text/xml; charset=utf-8")
                return

            prefix = "/eSCL/ScanJobs/"
            suffix = "/NextDocument"
            if self.path.startswith(prefix) and self.path.endswith(suffix):
                job_id = self.path[len(prefix) : -len(suffix)]
                try:
                    with jobs.next_document(job_id) as response:
                        if response.document is not None:
                            self._deliver_document(response.document, response.content_type)
                        else:
                            self._send(
                                response.status,
                                b"",
                                response.content_type,
                                headers={"Retry-After": "1"} if response.retry else None,
                            )
                except (ConnectionError, TimeoutError):
                    self.close_connection = True
                return

            if self.path.startswith(prefix):
                job_id = self.path[len(prefix) :]
                job = jobs.job_status(job_id) if "/" not in job_id else None
                if job is not None:
                    body = ET.tostring(_job_info(job), encoding="utf-8", xml_declaration=True)
                    self._send(200, body, "text/xml; charset=utf-8")
                    return

            self._send(404, b"", "text/plain")

        def do_POST(self) -> None:
            if self.path != "/eSCL/ScanJobs":
                self.reject_request(404)
                return
            if self.headers.get_content_type() != "text/xml":
                self.reject_request(415)
                return

            settings = self.read_request_body()
            if settings is None:
                return
            accepted = _supported_scan_settings(
                settings,
                preview_enabled=preview_source is not None,
                text_enabled=greyscale_source is not None,
                rgb600_enabled=rgb600_enabled,
            )
            if accepted is None:
                self._send(400, b"", "text/plain")
                return

            scan_source = (
                preview_source
                if accepted.output_resolution == 75
                else (
                    rgb600_source
                    if accepted.output_resolution == 600
                    else (
                        greyscale_source
                        if accepted.color_mode in ("Grayscale8", "BlackAndWhite1")
                        and greyscale_source is not None
                        else source
                    )
                )
            )

            use_native = (
                rgb600_region_source is not None
                and accepted.output_resolution == 600
                and plan_native_rgb600(accepted.region) is not None
            )

            def acquire(cancel_requested: Callable[[], bool]) -> bytes:
                if use_native and rgb600_region_source is not None:
                    jpeg = rgb600_region_source.scan_region(
                        accepted.region, cancel_requested=cancel_requested
                    )
                    if cancel_requested():
                        raise ScanSourceError("scan was canceled after cleanup")
                    return render_native_rgb600_document(
                        jpeg,
                        accepted.document_format,
                        accepted.region,
                        max_document_bytes=config.max_document_bytes,
                    )
                return _acquire_document(scan_source, accepted, config, cancel_requested)

            job_id = jobs.create(document_format=accepted.document_format, acquire=acquire)
            if job_id is None:
                self._send(503, b"", "text/plain", headers={"Retry-After": "1"})
                return
            self.send_response(201)
            self.send_header("Location", f"/eSCL/ScanJobs/{job_id}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_DELETE(self) -> None:
            prefix = "/eSCL/ScanJobs/"
            if not self.path.startswith(prefix):
                self._send(404, b"", "text/plain")
                return
            job_id = self.path[len(prefix) :]
            if "/" in job_id:
                self._send(404, b"", "text/plain")
                return
            self._send(200 if jobs.delete(job_id) else 404, b"", "text/plain")

        def _deliver_document(self, document: bytes, content_type: str) -> None:
            previous_timeout = self.connection.gettimeout()
            try:
                # A stalled recipient must not hold delivery indefinitely.
                self.connection.settimeout(min(10.0, config.job_lifetime_seconds))
                self._send(200, document, content_type)
            finally:
                self.connection.settimeout(previous_timeout)

        def _send(
            self,
            status: int,
            body: bytes,
            content_type: str,
            *,
            headers: Mapping[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            if config.request_observer is not None and isinstance(code, int):
                config.request_observer(
                    RequestMetadata(
                        _safe_request_method(self.command),
                        _safe_request_path(self.path),
                        int(code),
                    )
                )

    return Handler


@contextmanager
def run_service(
    *,
    config: ServiceConfig,
    source: ScanSource,
    preview_source: ScanSource | None = None,
    greyscale_source: ScanSource | None = None,
    rgb600_source: ScanSource | None = None,
    rgb600_region_source: NativeRgb600ScanSource | None = None,
    discovery: DiscoveryConfig | None = None,
    publisher: DiscoveryPublisher | None = None,
) -> Iterator[str]:
    try:
        listen_address = ipaddress.ip_address(config.listen_host)
    except ValueError as error:
        raise ValueError("synthetic service requires a numeric loopback address") from error
    if listen_address.version != 4:
        raise ValueError("service requires an IPv4 listener")
    if listen_address.is_unspecified or listen_address.is_multicast:
        raise ValueError("service requires a specific IPv4 listener")
    if (discovery is None) != (publisher is None):
        raise ValueError("discovery configuration and publisher are both required")
    if not listen_address.is_loopback and discovery is None:
        raise ValueError("synthetic service requires a loopback listener")
    jobs = ScanJobs(config)
    handler = _handler(
        source,
        config,
        preview_source,
        greyscale_source,
        rgb600_source,
        rgb600_region_source,
        discovery.uuid if discovery is not None else None,
        jobs,
    )
    server = BoundedHTTPServer((config.listen_host, config.listen_port), handler, config=config)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    reaper_stop = threading.Event()

    def reap_jobs() -> None:
        interval = min(1.0, config.job_lifetime_seconds / 2)
        while not reaper_stop.wait(interval):
            jobs.reap_expired()

    reaper = threading.Thread(target=reap_jobs, daemon=True)
    thread.start()
    reaper.start()
    host, port = server.server_address[:2]
    try:
        base_url = f"http://{host}:{port}"
        if discovery is None or publisher is None:
            yield base_url
        else:
            record = DiscoveryRecord(
                service_type="_uscan._tcp.local.",
                instance_name=config.display_name,
                ipv4_address=host,
                port=port,
                properties={
                    "txtvers": "1",
                    "ty": config.display_name,
                    "pdl": ",".join(SUPPORTED_RGB300_A4_FORMATS),
                    "rs": "eSCL",
                    "cs": (
                        "color,grayscale,binary"
                        if greyscale_source is not None
                        else "color,grayscale"
                    ),
                    "is": "platen",
                    "duplex": "F",
                    "vers": "2.0",
                    "UUID": discovery.uuid,
                },
            )
            with publisher.publish(record):
                yield base_url
    finally:
        reaper_stop.set()
        jobs.request_stop()
        server.shutdown()
        server.server_close()
        jobs.wait_for_acquisitions()
        thread.join(timeout=2)
        reaper.join(timeout=2)
