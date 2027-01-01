"""Регрессии жизненного цикла камеры в обоих сайтах (без npm-зависимостей)."""
import shutil
import subprocess
import unittest
from pathlib import Path


class ScannerCamera(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js нужен для тестов JavaScript")
    def test_camera_lifecycle(self):
        suite = Path(__file__).with_suffix(".cjs")
        result = subprocess.run(
            ["node", "--test", str(suite)], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
