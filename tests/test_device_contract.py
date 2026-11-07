import datetime
import hashlib
import unittest

from cm205b_airscan.contract import RGB300_A4_CONTRACT, RGB600_A4_CONTRACT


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
        first = RGB300_A4_CONTRACT.settings_packet(now=datetime.datetime(2026, 9, 7, 21, 47))
        second = RGB300_A4_CONTRACT.settings_packet(now=datetime.datetime(4097, 1, 2, 3, 4))

        changed_offsets = [
            index for index, pair in enumerate(zip(first, second)) if pair[0] != pair[1]
        ]

        self.assertEqual(changed_offsets, [16, 17, 18, 19, 20, 21])


if __name__ == "__main__":
    unittest.main()
