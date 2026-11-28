"""Fast tests for inputs the host and workload must reject before building."""

import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

import runner
import slot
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

    def test_github_docs_archive_allows_only_workspace_and_review(self):
        workspace = "workspace/content/get-started/introduction.md"
        for names in ([workspace, wire.GITHUB_DOCS_REVIEW], [workspace],
                      [workspace, wire.GITHUB_DOCS_REVIEW, "registry/dependency"]):
            with self.subTest(names=names), tempfile.TemporaryDirectory(dir="/tmp") as root:
                root = Path(root)
                archive = root / "input.tar"
                with tarfile.open(archive, "w") as output:
                    for name in names:
                        member = tarfile.TarInfo(name)
                        member.mode = 0o755
                        output.addfile(member)
                if len(names) == 2:
                    with self.assertRaises(ValueError):
                        workload.unpack(archive, root / "standard", workspace_bundle=True)
                    workload.unpack(archive, root, workspace_bundle=True, github_docs=True)
                    self.assertEqual((root / workspace).stat().st_mode & 0o777, 0o644)
                else:
                    with self.assertRaises(ValueError):
                        workload.unpack(archive, root, workspace_bundle=True, github_docs=True)

    def test_real_github_docs_profile_and_fixture_are_distinct(self):
        profile = {
            "builder": "github_docs", "contract": 1, "implementation": wire.GITHUB_DOCS_IMPLEMENTATION,
            "toolchain": wire.GITHUB_DOCS_TOOLCHAIN, "image_digest": "a" * 64, "provision_manifest": "b" * 64,
        }
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path = Path(root) / "profile.json"
            path.write_text(json.dumps(profile))
            real = runner.Profile.load(path, fixture=False)
            self.assertEqual(real.artifact, ("documents.json", wire.DOCUMENTS_BYTES))
            self.assertEqual(real.limits, wire.RuntimeLimits(6, 12, 24, 1800))
            path.write_text(json.dumps({**profile, "toolchain": "fixture"}))
            with self.assertRaises(ValueError):
                runner.Profile.load(path, fixture=True)
            path.write_text(json.dumps({**profile, "implementation": "synthetic-1", "toolchain": "fixture"}))
            with self.assertRaises(ValueError):
                runner.Profile.load(path, fixture=False)
            synthetic = runner.Profile.load(path, fixture=True)
            self.assertEqual(synthetic.artifact, ("projection.json", wire.DOCUMENTS_BYTES))
            self.assertEqual(synthetic.limits, wire.RuntimeLimits(4, 8, 16, 1050))

    def test_runner_checks_root_owned_slot_profile_before_use(self):
        docker = runner.Docker.__new__(runner.Docker)
        docker.runtime = "github-docs"
        with patch.object(runner, "scratch_rpc", return_value={"runtime_profile": "standard"}):
            with self.assertRaisesRegex(ValueError, "root-owned scratch runtime profile"):
                docker.installation(Path("/tmp/slot.sock"))

    def test_watchdog_enforces_execution_limit_for_its_root_owned_profile(self):
        for name in ("standard", "github-docs"):
            with self.subTest(name=name):
                service = slot.Slot.__new__(slot.Slot)
                service.limits = wire.RUNTIMES[name]
                service.state = {"token": "token"}
                service.boot_id = "boot-id"
                service.save = Mock()
                arm = {"operation": "arm", "token": "token", "container": "a" * 64}
                maximum = service.limits.execution_seconds
                with self.assertRaises(ValueError):
                    service.reply({**arm, "seconds": maximum + 1})
                service.save.assert_not_called()
                with patch.object(slot, "boot_seconds", return_value=100):
                    self.assertEqual(service.reply({**arm, "seconds": maximum}), {})
                self.assertEqual(service.save.call_args.args[0]["deadline"], 100 + maximum)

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
