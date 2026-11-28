"""Offline checks for the Rust sysroot provisioning and artifact adapters."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

import registry
import sysroot_adapter as adapter


class SysrootProvisionTests(unittest.TestCase):
    def test_registry_rejects_a_source_outside_crates_io(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            source = Path(temporary)
            for index, lock in enumerate(registry.LOCKS):
                path = source / lock
                path.parent.mkdir(parents=True, exist_ok=True)
                origin = "git+https://github.com/example/dependency" if index == 1 else registry.REGISTRY
                path.write_text('[[package]]\nname="example"\nversion="1.2.3"\n'
                                f'source="{origin}"\nchecksum="{"a" * 64}"\n')
            with self.assertRaisesRegex(ValueError, "Invalid locked"):
                registry.packages(source)

    def test_verified_archive_still_requires_safe_entries(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            source = Path(temporary)
            archives = source / "registry"
            archives.mkdir()
            archive = archives / "sample-1.0.0.crate"
            with tarfile.open(archive, "w:gz") as tar:
                link = tarfile.TarInfo("sample-1.0.0/not-regular")
                link.type = tarfile.SYMTYPE
                link.linkname = "../../outside"
                tar.addfile(link)
            checksum = sha256(archive.read_bytes()).hexdigest()
            for lock in registry.LOCKS:
                path = source / lock
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('[[package]]\nname="sample"\nversion="1.0.0"\n'
                                f'source="{registry.REGISTRY}"\nchecksum="{checksum}"\n')
            with self.assertRaisesRegex(ValueError, "Invalid entry"):
                registry.extract(source, archives, source / "vendor")
            self.assertFalse((source / "outside").exists())

    def test_manifest_preserves_raw_digests_for_each_crate(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            work = Path(temporary)
            workspace = work / "workspace"
            rustdoc = workspace / "build" / adapter.TARGET / "json-doc"
            rustdoc.mkdir(parents=True)
            expected = []
            for crate in adapter.CRATES:
                name = f"{crate}.json"
                body = json.dumps({"crate": crate}).encode()
                (rustdoc / name).write_bytes(body)
                expected.append({"name": name, "bytes": len(body), "sha256": sha256(body).hexdigest()})
            adapter.gather(work, workspace, {"bundle_sha256": "a" * 64}, "b" * 64,
                           {"rustc": "synthetic", "rustdoc": "synthetic", "cargo": "synthetic"})
            manifest = json.loads((work / "sysroot-manifest.json").read_bytes())
            self.assertEqual(manifest["artifacts"], expected)
            self.assertEqual(manifest["format"], 61)
            self.assertEqual(manifest["target"], adapter.TARGET)

    def test_rustdoc_guard_refuses_private_hidden_and_response_arguments(self):
        script = Path(__file__).with_name("public_rustdoc.py")
        for argument in ("--document-private-items", "--document-hidden-items", "@options"):
            with self.subTest(argument=argument):
                result = subprocess.run([sys.executable, "-B", script, argument],
                                        capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 1)
                self.assertIn("requires visible public items", result.stderr)


if __name__ == "__main__":
    unittest.main()
