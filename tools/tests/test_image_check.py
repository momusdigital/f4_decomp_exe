"""Tests for the image-check hint in custom_exe.py."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import custom_exe


class ImageCheckMessageTests(unittest.TestCase):
    def test_failed_check_explains_steam_drm(self):
        message = custom_exe.image_check_message(0, 16)
        self.assertIn('Steam', message)
        self.assertIn('DRM-wrapped', message)
        self.assertIn('plaintext', message)

    def test_passing_check_has_no_steam_hint(self):
        message = custom_exe.image_check_message(16, 16)
        self.assertEqual(message, 'custom_exe: image check passed')
        self.assertNotIn('Steam', message)


if __name__ == '__main__':
    unittest.main()