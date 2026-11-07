"""Public scan-region geometry in eSCL 1/300-inch units."""

from __future__ import annotations

from dataclasses import dataclass

RGB300_SELECTABLE_WIDTH = 2480
RGB300_SELECTABLE_HEIGHT = 3508


@dataclass(frozen=True)
class ScanRegion:
    """A rectangle relative to the top-left of the selectable A4 area."""

    x_offset: int
    y_offset: int
    width: int
    height: int

    def __post_init__(self) -> None:
        values = (self.x_offset, self.y_offset, self.width, self.height)
        if any(type(value) is not int for value in values):
            raise ValueError("scan region coordinates must be integers")
        if self.x_offset < 0 or self.y_offset < 0:
            raise ValueError("scan region offsets must not be negative")
        if self.width <= 0 or self.height <= 0:
            raise ValueError("scan region extents must be positive")
        if self.x_offset + self.width > RGB300_SELECTABLE_WIDTH:
            raise ValueError("scan region exceeds the selectable width")
        if self.y_offset + self.height > RGB300_SELECTABLE_HEIGHT:
            raise ValueError("scan region exceeds the selectable height")

    @property
    def pixel_box(self) -> tuple[int, int, int, int]:
        return (
            self.x_offset,
            self.y_offset,
            self.x_offset + self.width,
            self.y_offset + self.height,
        )


RGB300_A4_REGION = ScanRegion(0, 0, 2480, 3508)
