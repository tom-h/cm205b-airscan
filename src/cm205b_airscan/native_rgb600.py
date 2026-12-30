"""Bounded planning for the opt-in approximate RGB600 native route."""

from __future__ import annotations

import datetime
import os
import re
import select
import struct
import time
from dataclasses import dataclass

from .contract import RGB600_A4_CONTRACT
from .geometry import RGB300_SELECTABLE_HEIGHT, RGB300_SELECTABLE_WIDTH, ScanRegion

OPT_IN = "approximate_rgb600_regions"
_GUARD = 24  # native pixels, approximately 1 mm per side before alignment
_MAX_PIXELS = RGB600_A4_CONTRACT.width * RGB600_A4_CONTRACT.height // 2
_REQUEST_LIMIT = 32


@dataclass(frozen=True)
class NativeRgb600Plan:
    window: tuple[int, int, int, int]
    crop_box: tuple[int, int, int, int]
    deadline_seconds = RGB600_A4_CONTRACT.deadline_seconds
    max_bands = RGB600_A4_CONTRACT.max_bands

    @property
    def expected_raster_bytes(self) -> int:
        return self.window[2] * self.window[3] * 3

    def settings_packet(self, *, now: datetime.datetime | None = None) -> bytes:
        # Derive only rectangle fields from a validated plan; never replace or
        # relax the fingerprint of the full-page recorded settings.
        packet = bytearray(RGB600_A4_CONTRACT.settings_packet(now=now))
        struct.pack_into("<4I", packet, 100, *self.window)
        return bytes(packet)


def plan_native_rgb600(region: ScanRegion) -> NativeRgb600Plan | None:
    """Cover an inset eSCL request without clamping, padding the output, or resampling."""
    x, y, right, bottom = (value * 2 for value in region.pixel_box)
    # Preserve the phases used in the padded-window experiment (X=0 mod 32,
    # Y=8 mod 24). These are candidate restrictions, not inferred firmware rules.
    left = (x - _GUARD) // 32 * 32
    top = (y - _GUARD - 8) // 24 * 24 + 8
    width = ((right + _GUARD - left + 31) // 32) * 32
    height = ((bottom + _GUARD - top + 23) // 24) * 24
    if (
        left < 0
        or top < 0
        or left + width > RGB300_SELECTABLE_WIDTH * 2
        or top + height > RGB300_SELECTABLE_HEIGHT * 2
        or width * height > _MAX_PIXELS
    ):
        return None
    return NativeRgb600Plan(
        (left, top, width, height), (x - left, y - top, right - left, bottom - top)
    )


def native_request(region: ScanRegion) -> bytes:
    return f"{region.x_offset} {region.y_offset} {region.width} {region.height}\n".encode("ascii")


def read_native_request(fd: int) -> ScanRegion | None:
    """Read an optional, tiny stdin frame with a deadline, not a command or a path."""
    deadline = time.monotonic() + 2
    frame = bytearray()
    blocking = os.get_blocking(fd)
    os.set_blocking(fd, False)
    try:
        while len(frame) <= _REQUEST_LIMIT:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                raise ValueError("native request input timed out")
            try:
                chunk = os.read(fd, _REQUEST_LIMIT + 1 - len(frame))
            except BlockingIOError:
                continue
            if not chunk:
                if not frame:
                    return None  # existing argument-free full-page invocation
                match = re.fullmatch(
                    rb"([0-9]{1,4}) ([0-9]{1,4}) ([0-9]{1,4}) ([0-9]{1,4})\n", frame
                )
                if match is None:
                    break
                return ScanRegion(*(int(field) for field in match.groups()))
            frame.extend(chunk)
    finally:
        os.set_blocking(fd, blocking)
    raise ValueError("invalid native request input")
