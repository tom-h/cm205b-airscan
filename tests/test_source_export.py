"""Publication boundary: only reviewed bytes, no history or local artifacts."""

import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from export_source import export_source
from release_review import review_files


class SourceExportTest(unittest.TestCase):
    def test_export_is_self_contained_and_excludes_unlisted_private_material(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "source"
            root.mkdir()
            (root / "PUBLIC_FILES.txt").write_text("README.md\nPUBLIC_FILES.txt\n")
            (root / "README.md").write_text("Public source\n")
            for name in (".git", ".local", ".scratch"):
                (root / name).mkdir()
                (root / name / "private.txt").write_text("private marker")
            output = Path(directory) / "export"
            report = export_source(root, output)
            self.assertEqual(
                set(p.name for p in output.iterdir()),
                {"README.md", "PUBLIC_FILES.txt", "SOURCE-MANIFEST.json"},
            )
            for name, digest in report["manifest"].items():
                self.assertEqual(hashlib.sha256((output / name).read_bytes()).hexdigest(), digest)
            with zipfile.ZipFile(output.with_suffix(".zip")) as archive:
                self.assertEqual(
                    set(archive.namelist()), {"export/" + p.name for p in output.iterdir()}
                )
                self.assertNotIn(
                    b"private marker", b"".join(archive.read(n) for n in archive.namelist())
                )
            self.assertEqual(json.loads((output / "SOURCE-MANIFEST.json").read_text()), report)
            with self.assertRaises(ValueError):
                export_source(root, output)

    def test_private_directory_or_symlink_in_inventory_blocks_entire_export(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "source"
            root.mkdir()
            (root / "safe.py").write_text("value = 1\n")
            (root / "link.py").symlink_to(root / "safe.py")
            for entry in ("../outside.py", ".git/config", ".local/private.txt", "link.py"):
                with self.subTest(entry=entry):
                    (root / "PUBLIC_FILES.txt").write_text(entry + "\n")
                    output = Path(directory) / "export"
                    with self.assertRaises(ValueError):
                        export_source(root, output)
                    self.assertFalse(output.exists())
                    self.assertFalse(output.with_suffix(".zip").exists())

    def test_changed_synthetic_image_is_not_publishable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "tests/fixtures/synthetic-a4-300.jpg"
            fixture.parent.mkdir(parents=True)
            fixture.write_bytes(b"unreviewed image")
            findings = review_files(root, [fixture.relative_to(root).as_posix()])["findings"]
            self.assertEqual(findings[0]["kind"], "fixture-hash-mismatch")
