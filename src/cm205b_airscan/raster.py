"""Bounded RGB, greyscale and Text output for accepted 300-dpi geometry."""

from __future__ import annotations

import io
import zlib
from collections.abc import Iterator
from contextlib import closing, contextmanager

from PIL import Image, JpegImagePlugin

from .contract import (
    GREYSCALE300_A4_CONTRACT,
    RGB300_A4_CONTRACT,
    RGB600_A4_CONTRACT,
)
from .geometry import RGB300_A4_REGION, ScanRegion
from .native_rgb600 import NativeRgb600Plan
from .physical import AcquisitionIntegrityError

RGB300_A4_OUTPUT_SIZE = (2480, 3508)
RGB600_A4_OUTPUT_SIZE = (4960, 7016)
MAX_JPEG_BYTES = 32 * 1024 * 1024
MAX_DOCUMENT_BYTES = 32 * 1024 * 1024
MAX_RGB600_DOCUMENT_BYTES = 128 * 1024 * 1024
SUPPORTED_RGB300_A4_FORMATS = ("image/jpeg", "image/png", "application/pdf")
SUPPORTED_RGB600_A4_FORMATS = ("image/jpeg", "image/png", "application/pdf")
SUPPORTED_TEXT300_FORMATS = ("image/png", "application/pdf")
TEXT_THRESHOLD_MIN = 0
TEXT_THRESHOLD_MAX = 255
TEXT_THRESHOLD_DEFAULT = 127


@contextmanager
def _decoded_rgb_jpeg(
    source_jpeg: bytes, *, size: tuple[int, int], label: str, required_dpi: int | None = None
) -> Iterator[JpegImagePlugin.JpegImageFile]:
    """Own one decoded RGB source through validation/conversion, then close it."""
    try:
        with closing(JpegImagePlugin.JpegImageFile(io.BytesIO(source_jpeg))) as source:
            source.load()
            density = (
                tuple(round(value) for value in source.info.get("dpi", ()))
                if required_dpi is not None
                else None
            )
            if (
                source.format != "JPEG"
                or source.size != size
                or source.mode != "RGB"
                or (required_dpi is not None and density != (required_dpi, required_dpi))
            ):
                raise AcquisitionIntegrityError(f"{label} source document metadata mismatch")
            yield source
    except AcquisitionIntegrityError:
        raise
    except (OSError, ValueError) as error:
        raise AcquisitionIntegrityError(f"{label} source document is not decodable") from error


def rgb300_a4_jpeg_with_density(source_jpeg: bytes) -> bytes:
    with _decoded_rgb_jpeg(source_jpeg, size=RGB300_A4_OUTPUT_SIZE, label="RGB300 A4"):
        return _jpeg_with_density(source_jpeg, dpi=300)


def _jpeg_with_density(source_jpeg: bytes, *, dpi: int) -> bytes:
    """Set fixed JFIF density after the caller has validated the JPEG."""
    jfif = b"\xff\xe0\x00\x10JFIF\x00\x01\x02\x01" + dpi.to_bytes(2, "big") * 2 + b"\x00\x00"
    if source_jpeg[2:6] == b"\xff\xe0\x00\x10" and source_jpeg[6:11] == b"JFIF\x00":
        return source_jpeg[:2] + jfif + source_jpeg[20:]
    return source_jpeg[:2] + jfif + source_jpeg[2:]


def single_page_rgb_jpeg_pdf(jpeg: bytes, *, size: tuple[int, int], dpi: int) -> bytes:
    return _single_page_jpeg_pdf(
        jpeg,
        size=size,
        dpi=dpi,
        color_space="DeviceRGB",
    )


def single_page_greyscale_jpeg_pdf(jpeg: bytes, *, size: tuple[int, int], dpi: int) -> bytes:
    return _single_page_jpeg_pdf(
        jpeg,
        size=size,
        dpi=dpi,
        color_space="DeviceGray",
    )


def _single_page_jpeg_pdf(
    jpeg: bytes,
    *,
    size: tuple[int, int],
    dpi: int,
    color_space: str,
) -> bytes:
    return _single_page_image_pdf(
        jpeg,
        size=size,
        dpi=dpi,
        image_parameters=(f"/ColorSpace /{color_space} /BitsPerComponent 8 /Filter /DCTDecode"),
    )


def _single_page_image_pdf(
    image_data: bytes,
    *,
    size: tuple[int, int],
    dpi: int,
    image_parameters: str,
) -> bytes:
    page_width = size[0] * 72 / dpi
    page_height = size[1] * 72 / dpi
    width = f"{page_width:.2f}".rstrip("0").rstrip(".")
    height = f"{page_height:.2f}".rstrip("0").rstrip(".")
    content = f"q\n{width} 0 0 {height} 0 0 cm\n/Im0 Do\nQ\n".encode("ascii")
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
            "/Resources << /XObject << /Im0 4 0 R >> >> "
            "/Contents 5 0 R >>"
        ).encode("ascii"),
        (
            f"<< /Type /XObject /Subtype /Image "
            f"/Width {size[0]} "
            f"/Height {size[1]} "
            f"{image_parameters} "
            f"/Length {len(image_data)} >>\nstream\n"
        ).encode("ascii")
        + image_data
        + b"\nendstream",
        f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"endstream",
    )
    document = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(document))
        document.extend(f"{number} 0 obj\n".encode("ascii"))
        document.extend(body)
        document.extend(b"\nendobj\n")
    xref_offset = len(document)
    document.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    document.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        document.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    document.extend(
        (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(document)


def _single_page_one_bit_pdf(pixels: bytes, *, size: tuple[int, int], dpi: int) -> bytes:
    compressed = zlib.compress(pixels)
    return _single_page_image_pdf(
        compressed,
        size=size,
        dpi=dpi,
        image_parameters=("/ColorSpace /DeviceGray /BitsPerComponent 1 /Filter /FlateDecode"),
    )


def _image_document(image: Image.Image, document_format: str, *, dpi: int) -> bytes:
    """Encode an admitted RGB/L image, with shared density and PDF geometry."""
    encoded = io.BytesIO()
    if document_format in ("image/jpeg", "application/pdf"):
        image.save(encoded, format="JPEG", quality=90, dpi=(dpi, dpi))
    else:
        image.save(encoded, format="PNG", dpi=(dpi, dpi))
    document = encoded.getvalue()
    if document_format == "application/pdf":
        return _single_page_jpeg_pdf(
            document,
            size=image.size,
            dpi=dpi,
            color_space="DeviceGray" if image.mode == "L" else "DeviceRGB",
        )
    return document


def encode_greyscale300_region_document(
    source_jpeg: bytes,
    document_format: str,
    region: ScanRegion,
    *,
    max_document_bytes: int = MAX_DOCUMENT_BYTES,
) -> bytes:
    """Deliver one truthful 8-bit greyscale region at 300 output dpi."""
    if document_format not in SUPPORTED_RGB300_A4_FORMATS:
        raise AcquisitionIntegrityError("unsupported greyscale300 region document format")
    try:
        with Image.open(io.BytesIO(source_jpeg)) as source:
            source.load()
            if (
                source.format != "JPEG"
                or source.size != RGB300_A4_OUTPUT_SIZE
                or source.mode not in ("RGB", "L")
            ):
                raise AcquisitionIntegrityError("greyscale300 A4 source document metadata mismatch")
            cropped = source.crop(region.pixel_box)
            try:
                output = cropped.convert("L")
                try:
                    document = _image_document(output, document_format, dpi=300)
                finally:
                    output.close()
            finally:
                cropped.close()
    except AcquisitionIntegrityError:
        raise
    except (OSError, ValueError) as error:
        raise AcquisitionIntegrityError(
            "greyscale300 A4 source document is not decodable"
        ) from error
    if not 0 < len(document) <= max_document_bytes:
        raise AcquisitionIntegrityError("encoded document exceeds output policy")
    return document


def encode_text300_region_document(
    source_jpeg: bytes,
    document_format: str,
    region: ScanRegion,
    threshold: int,
    *,
    max_document_bytes: int = MAX_DOCUMENT_BYTES,
) -> bytes:
    """Deliver a software-thresholded one-bit region at 300 output dpi."""
    if document_format not in SUPPORTED_TEXT300_FORMATS:
        raise AcquisitionIntegrityError("unsupported Text300 region document format")
    if not TEXT_THRESHOLD_MIN <= threshold <= TEXT_THRESHOLD_MAX:
        raise AcquisitionIntegrityError("Text threshold is outside the accepted range")
    try:
        with Image.open(io.BytesIO(source_jpeg)) as source:
            source.load()
            if (
                source.format != "JPEG"
                or source.size != RGB300_A4_OUTPUT_SIZE
                or source.mode != "L"
            ):
                raise AcquisitionIntegrityError("Text300 A4 source document metadata mismatch")
            cropped = source.crop(region.pixel_box)
            try:
                output = cropped.point(
                    [0 if value <= threshold else 255 for value in range(256)],
                    mode="1",
                )
                try:
                    if document_format == "image/png":
                        encoded = io.BytesIO()
                        output.save(encoded, format="PNG", dpi=(300, 300))
                        document = encoded.getvalue()
                    else:
                        document = _single_page_one_bit_pdf(
                            output.tobytes(),
                            size=(region.width, region.height),
                            dpi=300,
                        )
                finally:
                    output.close()
            finally:
                cropped.close()
    except AcquisitionIntegrityError:
        raise
    except (OSError, ValueError) as error:
        raise AcquisitionIntegrityError("Text300 A4 source document is not decodable") from error
    if not 0 < len(document) <= max_document_bytes:
        raise AcquisitionIntegrityError("encoded document exceeds output policy")
    return document


def _rgb_document(
    source_jpeg: bytes,
    document_format: str,
    region: ScanRegion,
    *,
    dpi: int,
    max_document_bytes: int,
) -> bytes:
    full_page = region == RGB300_A4_REGION
    size = RGB600_A4_OUTPUT_SIZE if dpi == 600 else RGB300_A4_OUTPUT_SIZE
    formats = SUPPORTED_RGB600_A4_FORMATS if dpi == 600 else SUPPORTED_RGB300_A4_FORMATS
    with _decoded_rgb_jpeg(
        source_jpeg,
        size=size,
        label=f"RGB{dpi} A4",
        required_dpi=600 if dpi == 600 else None,
    ) as source:
        if document_format not in formats:
            scope = "A4" if full_page else "region"
            raise AcquisitionIntegrityError(f"unsupported RGB{dpi} {scope} document format")
        if full_page and document_format in ("image/jpeg", "application/pdf"):
            document = _jpeg_with_density(source_jpeg, dpi=300) if dpi == 300 else source_jpeg
        elif full_page:
            document = _image_document(source, document_format, dpi=dpi)
        else:
            box = tuple(value * dpi // 300 for value in region.pixel_box)
            with closing(source.crop(box)) as output:
                document = _image_document(output, document_format, dpi=dpi)
    # Pass-through PDF assembly does not need to retain a decoded full-page image.
    if full_page and document_format == "application/pdf":
        document = single_page_rgb_jpeg_pdf(document, size=size, dpi=dpi)
    limit = min(max_document_bytes, MAX_RGB600_DOCUMENT_BYTES) if dpi == 600 else max_document_bytes
    if not 0 < len(document) <= limit:
        raise AcquisitionIntegrityError(
            "encoded document exceeds RGB600 policy"
            if dpi == 600
            else "encoded document exceeds output policy"
        )
    return document


def encode_rgb300_a4_document(
    source_jpeg: bytes,
    document_format: str,
    *,
    max_document_bytes: int = MAX_DOCUMENT_BYTES,
) -> bytes:
    return _rgb_document(
        source_jpeg,
        document_format,
        RGB300_A4_REGION,
        dpi=300,
        max_document_bytes=max_document_bytes,
    )


def encode_rgb600_a4_document(
    source_jpeg: bytes,
    document_format: str,
    *,
    max_document_bytes: int = MAX_RGB600_DOCUMENT_BYTES,
) -> bytes:
    """Deliver the fixed evidence-backed RGB600 A4 result."""
    return _rgb_document(
        source_jpeg,
        document_format,
        RGB300_A4_REGION,
        dpi=600,
        max_document_bytes=max_document_bytes,
    )


def encode_rgb600_region_document(
    source_jpeg: bytes,
    document_format: str,
    region: ScanRegion,
    *,
    max_document_bytes: int = MAX_RGB600_DOCUMENT_BYTES,
) -> bytes:
    """Extract a 600-dpi region described in eSCL 1/300-inch units."""
    return _rgb_document(
        source_jpeg,
        document_format,
        region,
        dpi=600,
        max_document_bytes=max_document_bytes,
    )


def encode_native_rgb600_jpeg(raster: bytes | bytearray, plan: NativeRgb600Plan) -> bytes:
    """Crop nominal coordinates inside the padded native RGB raster, without resampling."""
    if len(raster) != plan.expected_raster_bytes:
        raise AcquisitionIntegrityError("native raster byte count mismatch")
    x, y, right, bottom = plan.crop_box
    width, height = plan.window[2:]
    if not (0 <= x < right <= width and 0 <= y < bottom <= height):
        raise AcquisitionIntegrityError("native crop exceeds captured raster")
    with closing(Image.frombytes("RGB", (width, height), raster)) as image:
        with closing(image.crop(plan.crop_box)) as output:
            return _image_document(output, "image/jpeg", dpi=600)


def render_native_rgb600_document(
    jpeg: bytes, document_format: str, region: ScanRegion, *, max_document_bytes: int
) -> bytes:
    """Validate an already-cropped RGB600 JPEG before using it as the client result."""
    size = (region.width * 2, region.height * 2)
    if document_format not in SUPPORTED_RGB600_A4_FORMATS:
        raise AcquisitionIntegrityError("unsupported RGB600 region document format")
    with _decoded_rgb_jpeg(jpeg, size=size, label="native RGB600", required_dpi=600) as source:
        document = (
            _image_document(source, "image/png", dpi=600)
            if document_format == "image/png"
            else jpeg
        )
    if document_format == "application/pdf":
        document = single_page_rgb_jpeg_pdf(document, size=size, dpi=600)
    if not 0 < len(document) <= min(max_document_bytes, MAX_RGB600_DOCUMENT_BYTES):
        raise AcquisitionIntegrityError("encoded document exceeds RGB600 policy")
    return document


def encode_rgb300_region_document(
    source_jpeg: bytes,
    document_format: str,
    region: ScanRegion,
    *,
    max_document_bytes: int = MAX_DOCUMENT_BYTES,
) -> bytes:
    """Extract a 300-dpi eSCL region from the proven full-page acquisition."""
    return _rgb_document(
        source_jpeg,
        document_format,
        region,
        dpi=300,
        max_document_bytes=max_document_bytes,
    )


class PillowRgb300A4Encoder:
    def encode_rgb300_a4(self, raster: bytes | bytearray) -> bytes:
        if len(raster) != RGB300_A4_CONTRACT.expected_raster_bytes:
            raise AcquisitionIntegrityError("physical raster byte count mismatch")

        acquired = Image.frombytes(
            "RGB",
            (RGB300_A4_CONTRACT.width, RGB300_A4_CONTRACT.height),
            raster,
        )
        try:
            # This is a profile-specific extraction, not a general trim rule.
            # Native A4 output is 2480x3508. Public region extraction uses this
            # selectable raster, while physical geometry acceptance stays gated.
            output = acquired.crop((0, 0, *RGB300_A4_OUTPUT_SIZE))
            try:
                encoded = io.BytesIO()
                output.save(
                    encoded,
                    format="JPEG",
                    quality=90,
                    dpi=(RGB300_A4_CONTRACT.dpi, RGB300_A4_CONTRACT.dpi),
                )
                document = encoded.getvalue()
            finally:
                output.close()
        finally:
            acquired.close()

        if not 0 < len(document) <= MAX_JPEG_BYTES:
            raise AcquisitionIntegrityError("encoded JPEG exceeds output policy")
        return document


class PillowRgb600A4Encoder:
    def encode_rgb600_a4(self, raster: bytes | bytearray) -> bytes:
        if len(raster) != RGB600_A4_CONTRACT.expected_raster_bytes:
            raise AcquisitionIntegrityError("physical raster byte count mismatch")

        acquired = Image.frombytes(
            "RGB",
            (RGB600_A4_CONTRACT.width, RGB600_A4_CONTRACT.height),
            raster,
        )
        try:
            # This fixed A4 extraction doubles the accepted public A4 extent.
            # It is not a coordinate conversion or arbitrary-region edge rule.
            output = acquired.crop((0, 0, *RGB600_A4_OUTPUT_SIZE))
            try:
                encoded = io.BytesIO()
                output.save(
                    encoded,
                    format="JPEG",
                    quality=90,
                    dpi=(RGB600_A4_CONTRACT.dpi, RGB600_A4_CONTRACT.dpi),
                )
                document = encoded.getvalue()
            finally:
                output.close()
        finally:
            acquired.close()

        if not 0 < len(document) <= MAX_RGB600_DOCUMENT_BYTES:
            raise AcquisitionIntegrityError("encoded JPEG exceeds RGB600 policy")
        return document


class PillowGreyscale300A4Encoder:
    def encode_greyscale300_a4(self, raster: bytes | bytearray) -> bytes:
        if len(raster) != GREYSCALE300_A4_CONTRACT.expected_raster_bytes:
            raise AcquisitionIntegrityError("physical raster byte count mismatch")

        acquired = Image.frombytes(
            "L",
            (
                GREYSCALE300_A4_CONTRACT.width,
                GREYSCALE300_A4_CONTRACT.height,
            ),
            raster,
        )
        try:
            output = acquired.crop((0, 0, *RGB300_A4_OUTPUT_SIZE))
            try:
                encoded = io.BytesIO()
                output.save(
                    encoded,
                    format="JPEG",
                    quality=90,
                    dpi=(300, 300),
                )
                document = encoded.getvalue()
            finally:
                output.close()
        finally:
            acquired.close()

        if not 0 < len(document) <= MAX_JPEG_BYTES:
            raise AcquisitionIntegrityError("encoded JPEG exceeds output policy")
        return document
