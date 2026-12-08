"""Estimate controller-screen power from the fixed Laser Room camera view."""

from dataclasses import dataclass
from io import BytesIO
import json
from statistics import median
from typing import Literal

from PIL import Image


_MIN_WIDTH = 640
_MIN_HEIGHT = 360
_MAX_PIXELS = 12_000_000

Box = tuple[int, int, int, int]


def _is_widescreen(width: int, height: int) -> bool:
    return 1.74 <= width / height <= 1.81


@dataclass(frozen=True)
class PanelCalibration:
    width: int
    height: int
    lcd: Box
    bezels: tuple[Box, ...]
    lid: Box
    stop_button: Box

    @classmethod
    def from_json(cls, value: str) -> 'PanelCalibration':
        """Read pixel boxes measured in an unzoomed reference image."""
        if not isinstance(value, str):
            raise ValueError('Laser panel calibration must be a JSON object in text form')
        try:
            data = json.loads(value)
        except (ValueError, RecursionError):
            raise ValueError('Laser panel calibration must be a JSON object in text form') from None
        if not isinstance(data, dict):
            raise ValueError('Laser panel calibration must be a JSON object in text form')

        width, height = data.get('width'), data.get('height')
        if (type(width) is not int or type(height) is not int or width < _MIN_WIDTH or height < _MIN_HEIGHT
                or width * height > _MAX_PIXELS or not _is_widescreen(width, height)):
            raise ValueError('Laser calibration needs a 16:9 reference image of at least 640×360 and up to 12 megapixels')

        def parse_box(value, name):
            if not isinstance(value, list) or len(value) != 4 or any(type(pixel) is not int for pixel in value):
                raise ValueError(f'Laser calibration {name} must be a box of four integer coordinates')
            x0, y0, x1, y1 = value
            if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
                raise ValueError(f'Laser calibration {name} must be a nonempty box inside the reference image')
            return x0, y0, x1, y1

        bezels = data.get('bezels')
        if not isinstance(bezels, list) or not bezels:
            raise ValueError('Laser calibration must include at least one bezel box')
        return cls(
            width=width,
            height=height,
            lcd=parse_box(data.get('lcd'), 'lcd'),
            bezels=tuple(parse_box(box, 'bezel') for box in bezels),
            lid=parse_box(data.get('lid'), 'lid'),
            stop_button=parse_box(data.get('stop_button'), 'stop_button'),
        )


def _view_bounds(image: Image.Image) -> tuple[int, int] | None:
    """Return the true view's horizontal bounds, excluding phone UI bars."""
    width, height = image.size
    if _is_widescreen(width, height):
        return 0, width
    view_width = round(height * 16 / 9)
    bar = (width - view_width) // 2
    if not width * 0.06 <= bar <= width * 0.25:
        return None

    # Detect the matte bars using dark samples away from the app's overlaid UI.
    for x in (bar // 3, width - 1 - bar // 3):
        dark_rows = sum(max(image.getpixel((x, height * i // 10))) < 12 for i in range(1, 10))
        if dark_rows < 7:
            return None
    return bar, bar + view_width


def _region(image: Image.Image, view: tuple[int, int], box: Box, calibration: PanelCalibration) -> Image.Image:
    x0, y0, x1, y1 = box
    left, right = view
    scale_x = (right - left) / calibration.width
    scale_y = image.height / calibration.height
    return image.crop((
        left + round(x0 * scale_x), round(y0 * scale_y),
        left + round(x1 * scale_x), round(y1 * scale_y),
    ))


def _blue_bias(patch: Image.Image) -> float:
    return median(b - (r + g) / 2 for r, g, b in patch.get_flattened_data())


def _monochrome(patch: Image.Image) -> bool:
    return median(max(pixel) - min(pixel) for pixel in patch.get_flattened_data()) <= 4


def _read_panel(image: Image.Image, calibration: PanelCalibration) -> Literal['on', 'off', 'unknown']:
    view = _view_bounds(image)
    if view is None or view[1] - view[0] < _MIN_WIDTH or image.height < _MIN_HEIGHT:
        return 'unknown'

    lcd = _region(image, view, calibration.lcd, calibration)
    bezel = [_region(image, view, box, calibration) for box in calibration.bezels]
    lid = _region(image, view, calibration.lid, calibration)
    button = _region(image, view, calibration.stop_button, calibration)
    if any(patch.width == 0 or patch.height == 0 for patch in (lcd, lid, button, *bezel)):
        return 'unknown'

    bezel_levels = [median(patch.convert('L').get_flattened_data()) for patch in bezel]
    bezel_level = median(bezel_levels)
    lid_level = median(lid.convert('L').get_flattened_data())
    if min(bezel_levels) < 40 or max(bezel_levels) > 1.9 * min(bezel_levels) or lid_level > 0.55 * bezel_level:
        return 'unknown'

    level_ratio = median(lcd.convert('L').get_flattened_data()) / bezel_level

    # In IR, a clearly dark patch can describe the appearance of the LCD.
    # Treat brighter IR patches as uncertain until a powered-on IR reference
    # establishes how the backlight looks to this camera.
    if all(_monochrome(patch) for patch in (lcd, button, lid, *bezel)):
        button_level = median(button.convert('L').get_flattened_data())
        return 'off' if level_ratio <= 0.44 and button_level >= 0.75 * bezel_level else 'unknown'

    # The red stop button must still be visible for a color decision.
    if median(r - g for r, g, _ in button.get_flattened_data()) < 24:
        return 'unknown'

    ambient_blue = median(_blue_bias(patch) for patch in bezel)
    lcd_blue = _blue_bias(lcd)
    relative_blue = lcd_blue - ambient_blue
    if 0.59 <= level_ratio <= 1.20 and relative_blue >= 29 and lcd_blue >= 22:
        return 'on'
    if level_ratio <= 0.55 and relative_blue <= 16:
        return 'off'
    return 'unknown'


def detect_panel(frame_bytes: bytes, calibration: PanelCalibration) -> Literal['on', 'off', 'unknown']:
    """Identify a visibly lit or dark LCD in a usable JPEG/PNG camera image.

    The result describes the LCD, independent of laser firing or job state.
    Camera movement can invalidate the calibration. IR cannot establish an
    ``on`` result. ``off`` means the visible LCD patch appears dark.
    """
    try:
        with Image.open(BytesIO(frame_bytes), formats=('JPEG', 'PNG')) as image:
            if image.width * image.height > _MAX_PIXELS:
                return 'unknown'
            return _read_panel(image.convert('RGB'), calibration)
    except (OSError, ValueError, Image.DecompressionBombError):
        return 'unknown'
