"""Public archive checks use deliberately invented sensitive markers."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))


class PublicReleaseReviewTest(unittest.TestCase):
    def test_private_address_is_rejected_even_next_to_a_word(self):
        from release_review import review_files

        # Assemble invented markers so this test does not itself contain a LAN address.
        address = ".".join(("192", "168", "99", "123"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for value in (address, "endpoint" + address + ":8090", address + "suffix"):
                with self.subTest(context=value.replace(address, "<address>")):
                    (root / "example.md").write_text(value)
                    result = review_files(root, ["example.md"])
                    self.assertEqual(
                        result["findings"], [{"file": "example.md", "kind": "private-address"}]
                    )
                    self.assertNotIn(address, str(result))

    def test_unreviewed_embedded_payload_is_rejected_without_exposing_bytes(self):
        from release_review import review_files

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "module.py").write_text("payload = " + repr("ab" * 164) + "\n")
            report = review_files(root, ["module.py"])
            self.assertEqual(
                report["findings"], [{"file": "module.py", "kind": "unreviewed-embedded-payload"}]
            )
            self.assertNotIn("ab" * 100, str(report))

    def test_private_content_and_unlisted_files_cannot_enter_release(self):
        from release_review import review_files

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "module.py").write_text("value = 3\n")
            self.assertEqual(review_files(root, ["module.py"])["findings"], [])
            (root / "module.py").write_text('value = "/home/example-private/document.png"\n')
            result = review_files(root, ["module.py"])
            self.assertEqual(result["findings"], [{"file": "module.py", "kind": "private-path"}])
            self.assertNotIn("example-private", str(result))
            (root / "link.py").symlink_to(root / "module.py")
            self.assertEqual(review_files(root, ["link.py"])["findings"][0]["kind"], "symlink")
            self.assertEqual(
                review_files(root, ["../escape.py"])["findings"][0]["kind"], "unsafe-path"
            )
