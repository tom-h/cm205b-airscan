"""Client-facing output contract for a CM205b platen preview scan."""

from __future__ import annotations

import io
from collections.abc import Callable
from contextlib import closing
from typing import Protocol

from PIL import Image

from .contract import RGB300_PREVIEW_CONTRACT
from .physical import (
    AcquisitionIntegrityError,
    PhysicalAcquisitionResult,
    UnsupportedScannerError,
    UsbDeviceIdentity,
    validated_physical_document,
)
from .raster import _decoded_rgb_jpeg, _image_document, _jpeg_with_density, single_page_rgb_jpeg_pdf

PREVIEW_OUTPUT_DPI = 75
PREVIEW_OUTPUT_SIZE = (620, 877)
PREVIEW_SOURCE_AREA = (2480, 3508)
MAX_PREVIEW_JPEG_BYTES = 8 * 1024 * 1024
SUPPORTED_PREVIEW_FORMATS = ("image/jpeg", "image/png", "application/pdf")


class PhysicalPreviewBoundary(Protocol):
    def probe_identity(self) -> UsbDeviceIdentity: ...

    def acquire_rgb300_preview_jpeg(
        self, *, cancel_requested: Callable[[], bool]
    ) -> PhysicalAcquisitionResult: ...


class PhysicalRgb300PreviewSource:
    def __init__(self, *, boundary: PhysicalPreviewBoundary) -> None:
        self._boundary = boundary

    def scan(self, *, cancel_requested: Callable[[], bool]) -> bytes:
        identity = self._boundary.probe_identity()
        if identity != UsbDeviceIdentity(vendor_id=0x0550, product_id=0x00FF):
            raise UnsupportedScannerError("unsupported scanner; expected USB 0550:00ff")
        result = self._boundary.acquire_rgb300_preview_jpeg(cancel_requested=cancel_requested)
        return validated_physical_document(
            result,
            expected_raster_bytes=RGB300_PREVIEW_CONTRACT.expected_raster_bytes,
            preview=True,
        )


class PillowRgb300PreviewEncoder:
    def encode_rgb300_preview(self, raster: bytes | bytearray) -> bytes:
        if len(raster) != RGB300_PREVIEW_CONTRACT.expected_raster_bytes:
            raise AcquisitionIntegrityError("physical preview raster byte mismatch")

        acquired = Image.frombytes(
            "RGB",
            (RGB300_PREVIEW_CONTRACT.width, RGB300_PREVIEW_CONTRACT.height),
            raster,
        )
        try:
            # The current selectable area is the evidence-backed A4 extent. The
            # wider full-platen acquisition padding is not exposed as scan area.
            selectable_area = acquired.crop((0, 0, *PREVIEW_SOURCE_AREA))
            try:
                preview = selectable_area.resize(PREVIEW_OUTPUT_SIZE, Image.Resampling.BOX)
                try:
                    encoded = io.BytesIO()
                    preview.save(
                        encoded,
                        format="JPEG",
                        quality=90,
                        dpi=(PREVIEW_OUTPUT_DPI, PREVIEW_OUTPUT_DPI),
                    )
                    document = encoded.getvalue()
                finally:
                    preview.close()
            finally:
                selectable_area.close()
        finally:
            acquired.close()

        if not 0 < len(document) <= MAX_PREVIEW_JPEG_BYTES:
            raise AcquisitionIntegrityError("encoded preview exceeds output policy")
        return document


def preview_jpeg_with_density(source_jpeg: bytes, *, max_document_bytes: int) -> bytes:
    return encode_preview_document(source_jpeg, "image/jpeg", max_document_bytes=max_document_bytes)


def _preview_document(
    source_jpeg: bytes,
    document_format: str,
    *,
    max_document_bytes: int,
    greyscale: bool,
) -> bytes:
    with _decoded_rgb_jpeg(source_jpeg, size=PREVIEW_OUTPUT_SIZE, label="preview") as source:
        jpeg = _jpeg_with_density(source_jpeg, dpi=PREVIEW_OUTPUT_DPI)
        if not 0 < len(jpeg) <= max_document_bytes:
            raise AcquisitionIntegrityError("preview document exceeds output policy")
        if document_format not in SUPPORTED_PREVIEW_FORMATS:
            raise AcquisitionIntegrityError("unsupported preview document format")
        if greyscale:
            with closing(source.convert("L")) as output:
                document = _image_document(output, document_format, dpi=PREVIEW_OUTPUT_DPI)
        elif document_format == "image/png":
            document = _image_document(source, document_format, dpi=PREVIEW_OUTPUT_DPI)
        else:
            document = jpeg
    if not greyscale and document_format == "application/pdf":
        document = single_page_rgb_jpeg_pdf(
            document, size=PREVIEW_OUTPUT_SIZE, dpi=PREVIEW_OUTPUT_DPI
        )
    if not 0 < len(document) <= max_document_bytes:
        raise AcquisitionIntegrityError("preview document exceeds output policy")
    return document


def encode_preview_document(
    source_jpeg: bytes,
    document_format: str,
    *,
    max_document_bytes: int,
) -> bytes:
    return _preview_document(
        source_jpeg,
        document_format,
        max_document_bytes=max_document_bytes,
        greyscale=False,
    )


def encode_greyscale_preview_document(
    source_jpeg: bytes,
    document_format: str,
    *,
    max_document_bytes: int,
) -> bytes:
    return _preview_document(
        source_jpeg,
        document_format,
        max_document_bytes=max_document_bytes,
        greyscale=True,
    )
