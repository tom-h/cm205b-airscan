"""Run the configured Linux service, or a hardware-free loopback demonstration."""

import argparse
import io
import signal
import threading

from PIL import Image

from . import ServiceConfig, run_service
from .preview import PREVIEW_OUTPUT_DPI, PREVIEW_OUTPUT_SIZE
from .raster import MAX_RGB600_DOCUMENT_BYTES
from .source import ScanSourceCancelled


class _GeneratedSource:
    def __init__(self, mode: str, size: tuple[int, int], dpi: int):
        with Image.new(mode, size, 160 if mode == "L" else (40, 90, 140)) as image:
            output = io.BytesIO()
            image.save(output, format="JPEG", dpi=(dpi, dpi))
            self.document = output.getvalue()

    def scan(self, *, cancel_requested):
        if cancel_requested():
            raise ScanSourceCancelled("demo cancelled")
        return self.document


def demo_options(port: int) -> dict:
    """Exercise the supported output paths using generated, single-colour rasters."""
    colour = _GeneratedSource("RGB", (2480, 3508), 300)
    return {
        "config": ServiceConfig(
            display_name="CM205b demo (synthetic)",
            listen_host="127.0.0.1",
            listen_port=port,
            max_document_bytes=MAX_RGB600_DOCUMENT_BYTES,
            acquisition_response_wait_seconds=2,
            active_acquisition_timeout_seconds=240,
        ),
        "source": colour,
        "preview_source": _GeneratedSource("RGB", PREVIEW_OUTPUT_SIZE, PREVIEW_OUTPUT_DPI),
        "greyscale_source": _GeneratedSource("L", (2480, 3508), 300),
        "rgb600_source": _GeneratedSource("RGB", (4960, 7016), 600),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--demo",
        action="store_true",
        help="serve generated images on loopback; no USB or discovery",
    )
    parser.add_argument("--port", type=int, default=None, help="demo HTTP port (default: 8090)")
    args = parser.parse_args()
    if args.port is not None and (not args.demo or not 1024 <= args.port <= 65535):
        parser.error("--port requires --demo and must be between 1024 and 65535")
    if not args.demo:
        from .deployment_runtime import main as run_configured

        return run_configured()
    stopping = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopping.set())
    with run_service(**demo_options(args.port or 8090)) as url:
        print(f"Synthetic demo: {url}/eSCL/ScannerCapabilities", flush=True)
        stopping.wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
