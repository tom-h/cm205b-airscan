"""Evidence-backed, immutable CM205b device contracts."""

from __future__ import annotations

import datetime
import hashlib
import struct
from dataclasses import dataclass

MAX_RECORDED_RASTER_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True)
class RecordedRasterContract:
    name: str
    width: int
    height: int
    dpi: int
    channels: int
    deadline_seconds: int
    max_bands: int

    @property
    def expected_raster_bytes(self) -> int:
        return self.width * self.height * self.channels

    def settings_packet(self, *, now: datetime.datetime | None = None) -> bytes:
        if self.name not in _RECORDINGS:
            raise ValueError("unknown acquisition contract")
        if any(
            type(n) is not int or not 0 < n <= 0xFFFFFFFF
            for n in (self.width, self.height, self.dpi)
        ):
            raise ValueError("invalid acquisition geometry or resolution")
        if type(self.channels) is not int or self.channels not in (1, 3):
            raise ValueError("unsupported raster channels")
        if not 0 < self.expected_raster_bytes <= MAX_RECORDED_RASTER_BYTES:
            raise ValueError("recorded raster exceeds the acquisition resource policy")
        if not 0 < self.deadline_seconds <= 180 or not 0 < self.max_bands <= 16_384:
            raise ValueError("recorded contract exceeds time or band policy")

        recorded_at, expected_hash = _RECORDINGS[self.name]
        packet = self._encode_settings(recorded_at)
        if hashlib.sha256(packet).hexdigest() != expected_hash:
            raise ValueError("recorded settings integrity check failed")
        _set_clock(packet, now or datetime.datetime.now())
        return bytes(packet)

    def _encode_settings(self, recorded_at: datetime.datetime) -> bytearray:
        # Absolute offsets include the four-byte I command. Unassigned bytes
        # stay zero, including flatbed source, tone-map and reserved fields.
        packet = bytearray(164)
        packet[0] = ord("I")
        _set_clock(packet, recorded_at)
        # Preserve the recorded values, not the host's current timezone or
        # inferred calibration defaults from another scanner.
        struct.pack_into("<h", packet, 22, 600)
        struct.pack_into("<2I", packet, 24, 8500, 11690)
        struct.pack_into("<6i", packet, 32, -127, 127, 1, -127, 127, 1)
        struct.pack_into("<4i", packet, 60, 7, 5100, -945, 1000)
        selector, bits_per_pixel = (2, 8) if self.channels == 1 else (4, 24)
        struct.pack_into("<2I", packet, 76, selector, bits_per_pixel)
        # Always acquire from (0, 0); client regions are software crops.
        struct.pack_into("<6I", packet, 92, self.dpi, self.dpi, 0, 0, self.width, self.height)
        struct.pack_into("<3I", packet, 144, 1, 0, 1)
        return packet


def _set_clock(packet: bytearray, t: datetime.datetime) -> None:
    struct.pack_into("<H4B", packet, 16, t.year, t.month, t.day, t.hour, t.minute)


RGB300_A4_CONTRACT = RecordedRasterContract(
    name="a4rgb300",
    width=2496,
    height=3520,
    dpi=300,
    channels=3,
    deadline_seconds=90,
    max_bands=8192,
)

RGB300_PREVIEW_CONTRACT = RecordedRasterContract(
    name="platen-preview-rgb300",
    width=2560,
    height=3520,
    dpi=300,
    channels=3,
    deadline_seconds=60,
    max_bands=8192,
)

GREYSCALE300_A4_CONTRACT = RecordedRasterContract(
    name="a4greyscale300",
    width=2496,
    height=3520,
    dpi=300,
    channels=1,
    deadline_seconds=90,
    max_bands=8192,
)

RGB600_A4_CONTRACT = RecordedRasterContract(
    name="a4rgb600",
    width=4992,
    height=7040,
    dpi=600,
    channels=3,
    deadline_seconds=180,
    max_bands=16_384,
)

# Independent fingerprints of the approved requests before clock substitution.
# Neither callers nor a modified raster contract can supply a new fingerprint.
_RECORDINGS = {
    RGB300_A4_CONTRACT.name: (
        datetime.datetime(2026, 9, 7, 21, 47),
        "c83ce1eb27ea6c94a6a999369f7604e25f6a017846f37e60adf9738ba8ffdea0",
    ),
    RGB300_PREVIEW_CONTRACT.name: (
        datetime.datetime(2026, 9, 7, 18, 16),
        "697eac327b0472aef47297e37fb925d6b1eadc95e8d3c0f9313bcb50bdff6900",
    ),
    GREYSCALE300_A4_CONTRACT.name: (
        datetime.datetime(2026, 9, 7, 22, 2),
        "7a27c9e5c3545dfe7582b2fad88fa3c13bbc3ca705debdd72753df3ee16688a4",
    ),
    RGB600_A4_CONTRACT.name: (
        datetime.datetime(2026, 9, 8, 15, 36),
        "fb340f2a769bd18b88d2385aaced2e199d7c2eff708cc0ee645163baf6266e8f",
    ),
}
