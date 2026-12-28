"""Tests for the image-check hint in custom_exe.py."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import custom_exe

TOOL = Path(__file__).resolve().parents[2] / 'tools' / 'custom_exe.py'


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


class ImageCheckCliTests(unittest.TestCase):
    def test_cli_exits_3_with_steam_hint_and_no_output(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = root / 'source'
            (source / 'tools').mkdir(parents=True)
            (source / 'build').mkdir()
            # A minimal source tree: the image check runs before any compilation, so the
            # stubs only need to provide Image/read and be importable.
            (source / 'tools' / 'build_and_match.py').write_text(
                'from pathlib import Path\n'
                'class Image:\n'
                '    def __init__(self, path):\n'
                '        self.data = Path(path).read_bytes()\n'
                '    def read(self, address, size):\n'
                '        return self.data[:size]\n'
            )
            (source / 'tools' / 'compare_builds.py').write_text('')
            (source / 'tools' / 'msvc.py').write_text('')
            (source / 'build' / 'image_check.json').write_text(json.dumps({
                'probes': [{'address': '0', 'size': 16, 'sha256': '0' * 64}],
                'need': 1,
            }))
            image = root / 'image.exe'
            image.write_bytes(b'not a real executable' * 4)
            out = root / 'out.exe'
            result = subprocess.run(
                [sys.executable, str(TOOL), '--image', str(image),
                 '--source', str(source), '--out', str(out)],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 3)
            self.assertIn('Steam', result.stdout)
            self.assertIn('DRM-wrapped', result.stdout)
            self.assertIn('plaintext', result.stdout)
            self.assertFalse(out.exists())


if __name__ == '__main__':
    unittest.main()