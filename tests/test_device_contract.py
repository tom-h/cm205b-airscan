import datetime
import hashlib
import struct
import unittest
from dataclasses import replace

from cm205b_airscan.contract import (
    GREYSCALE300_A4_CONTRACT,
    RGB300_A4_CONTRACT,
    RGB300_PREVIEW_CONTRACT,
    RGB600_A4_CONTRACT,
)


class DeviceContractTest(unittest.TestCase):
    def test_rgb600_a4_is_the_exact_independently_recorded_native_contract(self) -> None:
        recorded_at = datetime.datetime(2026, 9, 8, 15, 36)

        packet = RGB600_A4_CONTRACT.settings_packet(now=recorded_at)

        self.assertEqual(len(packet), 164)
        self.assertEqual(
            hashlib.sha256(packet).hexdigest(),
            "fb340f2a769bd18b88d2385aaced2e199d7c2eff708cc0ee645163baf6266e8f",
        )
        self.assertEqual(RGB600_A4_CONTRACT.width, 4992)
        self.assertEqual(RGB600_A4_CONTRACT.height, 7040)
        self.assertEqual(RGB600_A4_CONTRACT.dpi, 600)
        self.assertEqual(RGB600_A4_CONTRACT.expected_raster_bytes, 105_431_040)
        self.assertEqual(RGB600_A4_CONTRACT.deadline_seconds, 180)
        self.assertEqual(RGB600_A4_CONTRACT.max_bands, 16_384)

    def test_rgb300_a4_is_the_exact_recorded_native_contract(self) -> None:
        recorded_at = datetime.datetime(2026, 9, 7, 21, 47)

        packet = RGB300_A4_CONTRACT.settings_packet(now=recorded_at)

        self.assertEqual(len(packet), 164)
        self.assertEqual(
            hashlib.sha256(packet).hexdigest(),
            "c83ce1eb27ea6c94a6a999369f7604e25f6a017846f37e60adf9738ba8ffdea0",
        )
        self.assertEqual(RGB300_A4_CONTRACT.width, 2496)
        self.assertEqual(RGB300_A4_CONTRACT.height, 3520)
        self.assertEqual(RGB300_A4_CONTRACT.expected_raster_bytes, 26_357_760)

    def test_only_recorded_clock_bytes_may_change(self) -> None:
        for contract in (
            RGB300_A4_CONTRACT,
            RGB300_PREVIEW_CONTRACT,
            GREYSCALE300_A4_CONTRACT,
            RGB600_A4_CONTRACT,
        ):
            with self.subTest(contract=contract.name):
                first = contract.settings_packet(now=datetime.datetime(2026, 9, 7, 21, 47))
                second = contract.settings_packet(now=datetime.datetime(4097, 1, 2, 3, 4))
                self.assertEqual(len(second), 164)
                self.assertEqual(second[:4], b"I\0\0\0")
                self.assertEqual(first[:16], second[:16])
                self.assertEqual(second[16:22], bytes((1, 16, 1, 2, 3, 4)))
                self.assertEqual(first[22:], second[22:])
                self.assertEqual(
                    struct.unpack_from("<2I", second, 76),
                    (4, 24) if contract.channels == 3 else (2, 8),
                )
                self.assertEqual(
                    struct.unpack_from("<6I", second, 92),
                    (contract.dpi, contract.dpi, 0, 0, contract.width, contract.height),
                )

    def test_rejects_raster_channels_inconsistent_with_wire_mode(self) -> None:
        for contract, channels in ((RGB300_A4_CONTRACT, 1), (GREYSCALE300_A4_CONTRACT, 3)):
            with self.subTest(contract=contract.name), self.assertRaises(ValueError):
                replace(contract, channels=channels).settings_packet()

    def test_rejects_unrecorded_settings(self) -> None:
        for changes in (
            {"name": "unknown"},
            {"width": 2480},
            {"height": 3508},
            {"dpi": 75},
            {"dpi": 1200},
            {"dpi": -1},
            {"channels": 2},
            {"deadline_seconds": 181},
            {"max_bands": 16385},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(RGB300_A4_CONTRACT, **changes).settings_packet()


if __name__ == "__main__":
    unittest.main()
