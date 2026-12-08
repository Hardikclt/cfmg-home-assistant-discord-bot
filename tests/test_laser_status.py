import json
import sys
import unittest
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons' / 'cfmg_occupancy'))

from laser_status import PanelCalibration, detect_panel  # noqa: E402


REFERENCE = {
    'width': 960,
    'height': 540,
    'lcd': [209, 271, 228, 282],
    'bezels': [[190, 268, 200, 276], [199, 289, 211, 299], [237, 271, 244, 281], [212, 258, 225, 263]],
    'lid': [282, 237, 302, 254],
    'stop_button': [238, 293, 258, 301],
}
CALIBRATION = PanelCalibration.from_json(json.dumps(REFERENCE))


def jpeg(image):
    output = BytesIO()
    image.save(output, format='JPEG', quality=80)
    return output.getvalue()


def panel(screen, bezel=(158, 170, 179), lid=(25, 32, 40), stop_button=(173, 81, 77)):
    """Draw a synthetic control panel with four surrounding bezel patches."""
    frame = Image.new('RGB', (CALIBRATION.width, CALIBRATION.height), (103, 103, 103))
    draw = ImageDraw.Draw(frame)
    draw.rectangle((185, 255, 267, 306), fill=bezel)
    draw.rectangle((207, 269, 230, 284), fill=screen)
    draw.rectangle((280, 235, 304, 256), fill=lid)
    draw.rectangle((236, 291, 260, 303), fill=stop_button)
    return frame


class PanelTests(unittest.TestCase):
    def test_calibration_requires_a_widescreen_reference_and_nonempty_bounded_boxes(self):
        invalid_overrides = (
            {'width': 320, 'height': 180},
            {'width': 640, 'height': 640},
            {'width': 4800, 'height': 2700},
            {'width': 960.0},
            {'height': True},
            {'lcd': [-1, 10, 20, 30]},
            {'lcd': [20, 10, 20, 30]},
            {'bezels': []},
            {'bezels': [[0, 0, 961, 540]]},
            {'lid': [True, 10, 20, 30]},
            {'stop_button': [0, 0, 10]},
        )
        for overrides in invalid_overrides:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                PanelCalibration.from_json(json.dumps(REFERENCE | overrides))

    def test_calibration_requires_a_json_object(self):
        for value in (None, {}, '', '[]', '{'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                PanelCalibration.from_json(value)

    def test_reads_blue_backlight_in_native_and_pillarboxed_frames(self):
        frame = panel((93, 136, 180))
        for size in ((640, 360), (1440, 810)):
            with self.subTest(size=size):
                self.assertEqual(detect_panel(jpeg(frame.resize(size)), CALIBRATION), 'on')
        screenshot = Image.new('RGB', (1200, 540))
        screenshot.paste(frame, (120, 0))
        self.assertEqual(detect_panel(jpeg(screenshot), CALIBRATION), 'on')

    def test_reads_dark_screen_relative_to_bezel_in_day_and_dim_color(self):
        self.assertEqual(detect_panel(jpeg(panel((59, 70, 76))), CALIBRATION), 'off')
        dim = panel((45, 26, 11), bezel=(89, 64, 47), lid=(41, 19, 4), stop_button=(91, 27, 13))
        self.assertEqual(detect_panel(jpeg(dim), CALIBRATION), 'off')

    def test_ir_requires_clear_darkness_and_never_claims_backlight(self):
        colors = dict(bezel=(117,) * 3, lid=(34,) * 3, stop_button=(127,) * 3)
        self.assertEqual(detect_panel(jpeg(panel((41,) * 3, **colors)), CALIBRATION), 'off')
        self.assertEqual(detect_panel(jpeg(panel((127,) * 3, **colors)), CALIBRATION), 'unknown')

    def test_blocked_reference_and_moved_camera_are_unknown(self):
        hidden = panel((93, 136, 180), stop_button=(33, 32, 31))
        self.assertEqual(detect_panel(jpeg(hidden), CALIBRATION), 'unknown')
        shifted = Image.new('RGB', (CALIBRATION.width, CALIBRATION.height))
        shifted.paste(panel((93, 136, 180)), (55, 0))
        self.assertEqual(detect_panel(jpeg(shifted), CALIBRATION), 'unknown')

    def test_borderline_candidate_is_unknown(self):
        self.assertEqual(detect_panel(jpeg(panel((81, 98, 115))), CALIBRATION), 'unknown')

    def test_wrong_image_and_small_frame_are_unknown(self):
        self.assertEqual(detect_panel(b'not a JPEG', CALIBRATION), 'unknown')
        self.assertEqual(detect_panel(jpeg(panel((93, 136, 180)).resize((320, 180))), CALIBRATION), 'unknown')
        zoom = Image.new('RGB', (1200, 540), (103, 103, 103))
        self.assertEqual(detect_panel(jpeg(zoom), CALIBRATION), 'unknown')

    def test_patch_too_small_at_frame_resolution_is_unknown(self):
        calibration = PanelCalibration.from_json(json.dumps(REFERENCE | {'lcd': [1, 1, 2, 2]}))
        frame = panel((93, 136, 180)).resize((640, 360))
        self.assertEqual(detect_panel(jpeg(frame), calibration), 'unknown')


if __name__ == '__main__':
    unittest.main()
