import tempfile
import unittest
import zipfile
from pathlib import Path
from app.main import safe_extract

class ZipSecurityTests(unittest.TestCase):
    def test_normal_zip_extracts(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "ok.zip"
            dst = Path(tmp) / "out"
            dst.mkdir()
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("demo/settings.gradle", "rootProject.name='demo'")
            safe_extract(src, dst)
            self.assertTrue((dst / "demo/settings.gradle").exists())

    def test_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "bad.zip"
            dst = Path(tmp) / "out"
            dst.mkdir()
            with zipfile.ZipFile(src, "w") as z:
                z.writestr("../escape.txt", "bad")
            with self.assertRaises(ValueError):
                safe_extract(src, dst)

if __name__ == "__main__":
    unittest.main()
