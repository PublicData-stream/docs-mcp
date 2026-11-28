"""Fast tests for inputs the host and workload must reject before building."""

import io
from pathlib import Path
import tarfile
import tempfile
import unittest

import workload
import wire


class BuilderTests(unittest.TestCase):
    def test_safe_archive_rejects_duplicates_and_nonregular_members(self):
        ordinary = ("workspace/src/lib.rs", tarfile.REGTYPE)
        for entries in ([ordinary, ordinary], [("workspace/../outside", tarfile.REGTYPE)],
                        [("workspace/symlink", tarfile.SYMTYPE)],
                        [("workspace/hardlink", tarfile.LNKTYPE)]):
            with self.subTest(entries=entries), tempfile.TemporaryDirectory(dir="/tmp") as root:
                root = Path(root)
                archive = root / "input.tar"
                with tarfile.open(archive, "w") as output:
                    for name, entry_type in entries:
                        header = tarfile.TarInfo(name)
                        header.type = entry_type
                        output.addfile(header)
                with self.assertRaises(ValueError):
                    workload.unpack(archive, root, workspace_bundle=True)
                self.assertFalse((root / "outside").exists())

    def test_wire_limits_and_truncation(self):
        with self.assertRaises(EOFError):
            wire.read_header(io.BytesIO(b"\x00\x00\x00\x04{}"))
        with self.assertRaises(ValueError):
            wire.read_header(io.BytesIO((wire.HEADER_BYTES + 1).to_bytes(4, "big")))
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            with self.assertRaises(EOFError):
                wire.read_body(io.BytesIO(b"short"), 10, 10, Path(root) / "artifact")

    def test_pinned_cargo_arguments_preserve_docs_rs_metadata(self):
        metadata = {"features": ["fixture"], "no-default-features": True,
                    "rustc-args": ["--cfg", "local"], "rustdoc-args": ["--cfg", "custom"]}
        for macro in (False, True):
            args = workload.doc_arguments(metadata, macro)
            self.assertIn("--locked", args)
            self.assertIn("--offline", args)
            self.assertIn("fixture", args)
            self.assertIn("--no-default-features", args)
            self.assertEqual("--target" in args, not macro)
            self.assertEqual("-Zhost-config" in args, not macro)
            self.assertIn('build.rustflags=["--cfg", "local"]', args)
            self.assertTrue(any('"docsrs", "--cfg", "custom", "--output-format", "json"' in arg
                                for arg in args))


if __name__ == "__main__":
    unittest.main()
