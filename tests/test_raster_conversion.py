"""Real-codec checks for conversion cost, image ownership and rejection policy."""

import io
import unittest
from contextlib import nullcontext
from unittest.mock import patch

from PIL import Image, ImageDraw, JpegImagePlugin

from cm205b_airscan import preview, raster
from cm205b_airscan.geometry import RGB300_A4_REGION, ScanRegion
from cm205b_airscan.physical import AcquisitionIntegrityError


def jpeg(mode, size, dpi):
    with Image.new(mode, size, 180 if mode == "L" else (30, 70, 110)) as image:
        ImageDraw.Draw(image).rectangle((7, 11, 70, 90), fill=40 if mode == "L" else (220, 60, 20))
        output = io.BytesIO()
        image.save(output, format="JPEG", quality=90, dpi=(dpi, dpi))
        return output.getvalue()


def conversion_cases():
    region = ScanRegion(7, 11, 40, 30)
    for dpi, size in ((300, (2480, 3508)), (600, (4960, 7016))):
        source = jpeg("RGB", size, dpi)
        for document_format in ("image/jpeg", "image/png", "application/pdf"):
            for scope in ("a4", "region", "full-region"):
                name = f"RGB{dpi}/{scope}/{document_format}"
                if scope == "a4":
                    yield (
                        name,
                        getattr(raster, f"encode_rgb{dpi}_a4_document"),
                        (source, document_format),
                        {},
                    )
                else:
                    yield (
                        name,
                        getattr(raster, f"encode_rgb{dpi}_region_document"),
                        (
                            source,
                            document_format,
                            region if scope == "region" else RGB300_A4_REGION,
                        ),
                        {},
                    )
    source = jpeg("RGB", (620, 877), 72)
    for convert in (preview.encode_preview_document, preview.encode_greyscale_preview_document):
        for document_format in ("image/jpeg", "image/png", "application/pdf"):
            yield (
                f"{convert.__name__}/{document_format}",
                convert,
                (source, document_format),
                {"max_document_bytes": 8 * 1024 * 1024},
            )
    source = jpeg("L", (2480, 3508), 300)
    for document_format in ("image/jpeg", "image/png", "application/pdf"):
        yield (
            f"greyscale/{document_format}",
            raster.encode_greyscale300_region_document,
            (source, document_format, region),
            {},
        )
    for document_format in ("image/png", "application/pdf"):
        yield (
            f"Text/{document_format}",
            raster.encode_text300_region_document,
            (source, document_format, region, 127),
            {},
        )


class RasterConversionTest(unittest.TestCase):
    def test_each_conversion_decodes_its_source_jpeg_only_once(self):
        original = Image._getdecoder
        for name, convert, args, kwargs in conversion_cases():
            with self.subTest(conversion=name):
                decodes = []

                def decoder(mode, codec, *arguments, **options):
                    if codec == "jpeg":
                        decodes.append(codec)
                    return original(mode, codec, *arguments, **options)

                with patch.object(Image, "_getdecoder", side_effect=decoder):
                    document = convert(*args, **kwargs)
                self.assertTrue(document)
                self.assertEqual(len(decodes), 1)

    def test_decoded_sources_close_on_success_rejection_and_encoder_failure(self):
        region = ScanRegion(7, 11, 40, 30)
        original = JpegImagePlugin.JpegImageFile
        cases = (
            (
                raster.encode_rgb300_region_document,
                (jpeg("RGB", (2480, 3508), 72), "image/png", region),
                {},
            ),
            (raster.encode_rgb600_a4_document, (jpeg("RGB", (4960, 7016), 600), "image/png"), {}),
            (
                preview.encode_greyscale_preview_document,
                (jpeg("RGB", (620, 877), 72), "image/png"),
                {"max_document_bytes": 8 * 1024 * 1024},
            ),
        )
        for convert, args, kwargs in cases:
            for outcome in ("success", "limit", "encoder"):
                with self.subTest(conversion=convert.__name__, outcome=outcome):
                    opened = []

                    def open_image(*arguments, **options):
                        image = original(*arguments, **options)
                        opened.append(image)
                        return image

                    options = {
                        **kwargs,
                        **({"max_document_bytes": 1} if outcome == "limit" else {}),
                    }
                    encoder = (
                        patch.object(Image.Image, "save", side_effect=OSError("codec failure"))
                        if outcome == "encoder"
                        else nullcontext()
                    )
                    expected = (
                        self.assertRaises(AcquisitionIntegrityError)
                        if outcome != "success"
                        else nullcontext()
                    )
                    with (
                        patch.object(JpegImagePlugin, "JpegImageFile", side_effect=open_image),
                        encoder,
                        expected,
                    ):
                        convert(*args, **options)
                    self.assertTrue(opened)
                    for image in opened:
                        with self.assertRaisesRegex(ValueError, "closed image"):
                            image.getpixel((0, 0))

    def test_mode_checks_error_order_and_output_limits_are_preserved(self):
        rgb300 = jpeg("RGB", (2480, 3508), 72)
        overview = jpeg("RGB", (620, 877), 72)
        small = jpeg("RGB", (16, 16), 300)
        wrong600 = jpeg("RGB", (4960, 7016), 300)
        cases = (
            (
                raster.encode_rgb300_a4_document,
                (small, "image/tiff"),
                {},
                "RGB300 A4 source document metadata mismatch",
            ),
            (
                raster.encode_rgb300_a4_document,
                (rgb300, "image/tiff"),
                {},
                "unsupported RGB300 A4 document format",
            ),
            (
                raster.encode_rgb300_a4_document,
                (rgb300[:-20], "image/png"),
                {},
                "RGB300 A4 source document is not decodable",
            ),
            (
                raster.encode_rgb300_a4_document,
                (rgb300, "image/png"),
                {"max_document_bytes": 1},
                "encoded document exceeds output policy",
            ),
            (
                raster.encode_rgb600_a4_document,
                (wrong600, "image/tiff"),
                {},
                "RGB600 A4 source document metadata mismatch",
            ),
            (
                preview.encode_preview_document,
                (overview, "image/tiff"),
                {"max_document_bytes": 1},
                "preview document exceeds output policy",
            ),
            (
                preview.encode_preview_document,
                (overview, "image/tiff"),
                {"max_document_bytes": 8 * 1024 * 1024},
                "unsupported preview document format",
            ),
        )
        for convert, args, kwargs, message in cases:
            with self.subTest(conversion=convert.__name__, message=message):
                with self.assertRaises(AcquisitionIntegrityError) as error:
                    convert(*args, **kwargs)
                self.assertEqual(str(error.exception), message)
