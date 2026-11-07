"""Evidence-backed, immutable CM205b device contracts."""

from __future__ import annotations

import datetime
import hashlib
import struct
from dataclasses import dataclass

_RGB300_A4_SETTINGS_HEX = (
    "49000000000000000000000000000000ea070907152f580234210000aa2d0000"
    "81ffffff7f0000000100000081ffffff7f000000010000000000000007000000"
    "ec1300004ffcffffe8030000040000001800000000000000000000002c010000"
    "2c0100000000000000000000c0090000c00d0000000000000000000000000000"
    "0000000000000000000000000000000001000000000000000100000000000000"
    "00000000"
)

_RGB300_PREVIEW_SETTINGS_HEX = (
    "49000000000000000000000000000000ea0709071210580234210000aa2d0000"
    "81ffffff7f0000000100000081ffffff7f000000010000000000000007000000"
    "ec1300004ffcffffe8030000040000001800000000000000000000002c010000"
    "2c0100000000000000000000000a0000c00d0000000000000000000000000000"
    "0000000000000000000000000000000001000000000000000100000000000000"
    "00000000"
)

_GREYSCALE300_A4_SETTINGS_HEX = (
    "49000000000000000000000000000000ea0709071602580234210000aa2d0000"
    "81ffffff7f0000000100000081ffffff7f000000010000000000000007000000"
    "ec1300004ffcffffe8030000020000000800000000000000000000002c010000"
    "2c0100000000000000000000c0090000c00d0000000000000000000000000000"
    "0000000000000000000000000000000001000000000000000100000000000000"
    "00000000"
)

_RGB600_A4_SETTINGS_HEX = (
    "49000000000000000000000000000000ea0709080f24580234210000aa2d0000"
    "81ffffff7f0000000100000081ffffff7f000000010000000000000007000000"
    "ec1300004ffcffffe80300000400000018000000000000000000000058020000"
    "58020000000000000000000080130000801b0000000000000000000000000000"
    "0000000000000000000000000000000001000000000000000100000000000000"
    "00000000"
)

MAX_RECORDED_RASTER_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True)
class RecordedRasterContract:
    name: str
    width: int
    height: int
    dpi: int
    channels: int
    original_sha256: str
    settings_hex: str
    deadline_seconds: int
    max_bands: int
    mode_selector: int = 4
    bit_depth: int = 24

    @property
    def expected_raster_bytes(self) -> int:
        return self.width * self.height * self.channels

    def settings_packet(self, *, now: datetime.datetime | None = None) -> bytes:
        original = bytes.fromhex(self.settings_hex)
        if (
            len(original) != 164
            or original[:4] != b"I\0\0\0"
            or hashlib.sha256(original).hexdigest() != self.original_sha256
        ):
            raise ValueError("recorded settings integrity check failed")
        fields = tuple(
            struct.unpack_from("<I", original, offset)[0]
            for offset in (76, 80, 92, 96, 100, 104, 108, 112)
        )
        if fields != (
            self.mode_selector,
            self.bit_depth,
            self.dpi,
            self.dpi,
            0,
            0,
            self.width,
            self.height,
        ):
            raise ValueError("recorded settings fields do not match the contract")
        if not 0 < self.expected_raster_bytes <= MAX_RECORDED_RASTER_BYTES:
            raise ValueError("recorded raster exceeds the acquisition resource policy")
        if not 0 < self.deadline_seconds <= 180 or not 0 < self.max_bands <= 16_384:
            raise ValueError("recorded contract exceeds time or band policy")

        timestamp = now or datetime.datetime.now()
        packet = bytearray(original)
        packet[16:18] = timestamp.year.to_bytes(2, "little")
        packet[18:22] = bytes((timestamp.month, timestamp.day, timestamp.hour, timestamp.minute))
        return bytes(packet)


RGB300_A4_CONTRACT = RecordedRasterContract(
    name="a4rgb300",
    width=2496,
    height=3520,
    dpi=300,
    channels=3,
    original_sha256=("c83ce1eb27ea6c94a6a999369f7604e25f6a017846f37e60adf9738ba8ffdea0"),
    settings_hex=_RGB300_A4_SETTINGS_HEX,
    deadline_seconds=90,
    max_bands=8192,
)

RGB300_PREVIEW_CONTRACT = RecordedRasterContract(
    name="platen-preview-rgb300",
    width=2560,
    height=3520,
    dpi=300,
    channels=3,
    original_sha256=("697eac327b0472aef47297e37fb925d6b1eadc95e8d3c0f9313bcb50bdff6900"),
    settings_hex=_RGB300_PREVIEW_SETTINGS_HEX,
    deadline_seconds=60,
    max_bands=8192,
)

GREYSCALE300_A4_CONTRACT = RecordedRasterContract(
    name="a4greyscale300",
    width=2496,
    height=3520,
    dpi=300,
    channels=1,
    original_sha256=("7a27c9e5c3545dfe7582b2fad88fa3c13bbc3ca705debdd72753df3ee16688a4"),
    settings_hex=_GREYSCALE300_A4_SETTINGS_HEX,
    deadline_seconds=90,
    max_bands=8192,
    mode_selector=2,
    bit_depth=8,
)

RGB600_A4_CONTRACT = RecordedRasterContract(
    name="a4rgb600",
    width=4992,
    height=7040,
    dpi=600,
    channels=3,
    original_sha256=("fb340f2a769bd18b88d2385aaced2e199d7c2eff708cc0ee645163baf6266e8f"),
    settings_hex=_RGB600_A4_SETTINGS_HEX,
    deadline_seconds=180,
    max_bands=16_384,
)
