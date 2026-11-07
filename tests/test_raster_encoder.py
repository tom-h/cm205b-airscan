import io
import unittest

from PIL import Image, ImageDraw

from cm205b_airscan.contract import RGB300_A4_CONTRACT
from cm205b_airscan.raster import PillowRgb300A4Encoder


class RasterEncoderTest(unittest.TestCase):
    def test_rgb300_native_raster_becomes_top_left_2480_by_3508_jpeg(self) -> None:
        source = Image.new(
            "RGB",
            (RGB300_A4_CONTRACT.width, RGB300_A4_CONTRACT.height),
            (20, 40, 180),
        )
        draw = ImageDraw.Draw(source)
        draw.rectangle((0, 0, source.width - 1, 5), fill=(220, 20, 20))
        draw.rectangle((0, 6, 7, source.height - 1), fill=(20, 220, 20))
        raster = source.tobytes()
        source.close()

        document = PillowRgb300A4Encoder().encode_rgb300_a4(raster)

        with Image.open(io.BytesIO(document)) as decoded:
            decoded.load()
            self.assertEqual(decoded.size, (2480, 3508))
            self.assertEqual(decoded.mode, "RGB")
            self.assertEqual(tuple(round(value) for value in decoded.info["dpi"]), (300, 300))
            top = decoded.getpixel((100, 2))
            left = decoded.getpixel((2, 100))
        self.assertGreater(top[0], top[2])
        self.assertGreater(left[1], left[2])


if __name__ == "__main__":
    unittest.main()
