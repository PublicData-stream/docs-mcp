"""Fast tests for inputs the host and workload must reject before building."""

import io
from hashlib import sha256
import json
import os
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

import runner
import slot
import workload
import wire
from builder_fixtures.sysroot_adapter import write_artifacts


class BuilderTests(unittest.TestCase):
    def test_synthetic_sysroot_uses_the_four_artifact_contract(self):
        job = {"build_key": "a" * 64, "identity": {"bundle_sha256": "b" * 64, "commit_oid": "c" * 40}}
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary:
            manifest, *crate_files = write_artifacts(job, Path(temporary))
            self.assertEqual([path.name for path in (manifest, *crate_files)],
                             [name for name, _ in wire.SYSROOT_ARTIFACTS])
            receipt = json.loads(manifest.read_bytes())
            self.assertEqual(receipt["build_key"], job["build_key"])
            self.assertEqual(receipt["commit_oid"], job["identity"]["commit_oid"])
            for artifact, path in zip(receipt["artifacts"], crate_files, strict=True):
                raw = path.read_bytes()
                self.assertEqual(artifact, {"name": path.name, "bytes": len(raw),
                                            "sha256": sha256(raw).hexdigest()})
                self.assertEqual(json.loads(raw)["format_version"], receipt["format"])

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

    def test_sysroot_deadline_does_not_reset_on_progress(self):
        sock = Mock()
        sock.recv.return_value = b"x"
        with patch.object(wire.time, "monotonic", side_effect=[0, 1, 2, 3]):
            stream = wire.DeadlineStream(sock, 3)
            self.assertEqual(stream.read(1), b"x")
            self.assertEqual(stream.read(1), b"x")
            with self.assertRaises(TimeoutError):
                stream.read(1)
        self.assertEqual([item.args for item in sock.settimeout.call_args_list], [(2,), (1,)])

    def test_sysroot_rpc_sends_artifacts_in_descriptor_order(self):
        request = {"operation": "complete", "artifacts": [
            {"name": name} for name, _ in wire.SYSROOT_ARTIFACTS
        ]}
        sent = io.BytesIO()
        receive = io.BytesIO()
        wire.write_header(receive, {"status": "accepted"})
        receive.seek(0)
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.send.side_effect = sent.write
        sock.recv.side_effect = receive.read
        tls = Mock()
        tls.wrap_socket.return_value = sock
        config = SimpleNamespace(host="localhost", port=443, server_name="localhost")
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            paths = tuple(Path(root) / descriptor["name"] for descriptor in request["artifacts"])
            for path in paths:
                path.write_bytes(path.name.encode())
            with patch.object(runner.socket, "create_connection", return_value=sock):
                self.assertEqual(runner.rpc(config, tls, request, outgoing=paths, sysroot=True),
                                 {"status": "accepted"})
        sent.seek(0)
        self.assertEqual(wire.read_header(sent), {"version": 2, "request": request})
        self.assertEqual(sent.read(), b"".join(path.name.encode() for path in paths))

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
            self.assertEqual(real.artifacts, (("documents.json", wire.DOCUMENTS_BYTES),))
            self.assertEqual(real.limits, wire.RuntimeLimits(6, 12, 24, 1800))
            path.write_text(json.dumps({**profile, "toolchain": "fixture"}))
            with self.assertRaises(ValueError):
                runner.Profile.load(path, fixture=True)
            path.write_text(json.dumps({**profile, "implementation": "synthetic-1", "toolchain": "fixture"}))
            with self.assertRaises(ValueError):
                runner.Profile.load(path, fixture=False)
            synthetic = runner.Profile.load(path, fixture=True)
            self.assertEqual(synthetic.artifacts, (("projection.json", wire.DOCUMENTS_BYTES),))
            self.assertEqual(synthetic.limits, wire.RuntimeLimits(4, 8, 16, 1050))

    def test_sysroot_profile_requires_pinned_toolchain(self):
        profile = {
            "builder": "rust_sysroot_rustdoc", "contract": 1,
            "implementation": "rust-sysroot-1", "toolchain": "rust-1_100_1",
            "image_digest": "a" * 64, "provision_manifest": "b" * 64,
        }
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            path = Path(root) / "profile.json"
            path.write_text(json.dumps(profile))
            loaded = runner.Profile.load(path, fixture=False)
            self.assertEqual(loaded.runtime, "rust-sysroot")
            self.assertEqual(loaded.limits, wire.RuntimeLimits(12, 24, 64, 5400, 524_288))
            self.assertEqual(loaded.artifacts, (
                ("sysroot-manifest.json", 256 * 1024), ("alloc.json", 192 * 1024**2),
                ("core.json", 192 * 1024**2), ("std.json", 192 * 1024**2),
            ))
            path.write_text(json.dumps({**profile, "toolchain": "fixture"}))
            with self.assertRaisesRegex(ValueError, "wrong Rust sysroot toolchain"):
                runner.Profile.load(path, fixture=True)
            path.write_text(json.dumps({**profile, "implementation": "synthetic-1"}))
            with self.assertRaisesRegex(ValueError, "requested builder is disabled"):
                runner.Profile.load(path, fixture=False)
            fixture = runner.Profile.load(path, fixture=True)
            self.assertEqual(fixture.artifacts, (("projection.json", wire.DOCUMENTS_BYTES),))

    def test_sysroot_archive_requires_review_and_rejects_external_packages(self):
        reviewed = (wire.SYSROOT_REVIEW, "workspace/x.py")
        refused = ("registry/unreviewed.crate", "workspace/.git/config",
                   "workspace/.cargo/config.toml", "workspace/library/backtrace/unreviewed.rs")
        for names in (reviewed, reviewed[1:], *((*reviewed, other) for other in refused)):
            with self.subTest(names=names), tempfile.TemporaryDirectory(dir="/tmp") as root:
                root = Path(root)
                path = root / "job.tar"
                with tarfile.open(path, "w") as archive:
                    for name in names:
                        member = tarfile.TarInfo(name)
                        member.mode = 0o755 if name.endswith(".py") else 0o644
                        archive.addfile(member)
                if names == reviewed:
                    workload.unpack(path, root, workspace_bundle=True, sysroot=True)
                    self.assertEqual((root / "workspace/x.py").stat().st_mode & 0o777, 0o755)
                else:
                    with self.assertRaises(ValueError):
                        workload.unpack(path, root, workspace_bundle=True, sysroot=True)

    def test_sysroot_collection_checks_all_sizes_before_spooling(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as root:
            root = Path(root)
            slot_paths = {"work": root / "work", "input": root / "input"}
            artifacts = slot_paths["work"] / "run"
            artifacts.mkdir(parents=True)
            slot_paths["input"].mkdir()
            for name, _ in wire.SYSROOT_ARTIFACTS:
                (artifacts / name).write_bytes(name.encode())
            fstat = os.fstat

            def effective_workload_stat(fd):
                info = fstat(fd)
                return SimpleNamespace(st_mode=info.st_mode, st_nlink=info.st_nlink,
                                       st_uid=12001, st_gid=12001, st_dev=info.st_dev,
                                       st_size=info.st_size)

            with patch.object(runner.os, "fstat", side_effect=effective_workload_stat):
                with self.assertRaisesRegex(ValueError, "artifact set exceeds byte limit"):
                    runner.collect(slot_paths, wire.SYSROOT_ARTIFACTS, 20)
                self.assertEqual(list(slot_paths["input"].iterdir()), [])
                link = artifacts / "extra.json"
                link.hardlink_to(artifacts / "std.json")
                with self.assertRaisesRegex(ValueError, "invalid builder artifact"):
                    runner.collect(slot_paths, wire.SYSROOT_ARTIFACTS, 1000)
                self.assertEqual(list(slot_paths["input"].iterdir()), [])
                link.unlink()
                paths, descriptors = runner.collect(slot_paths, wire.SYSROOT_ARTIFACTS, 1000)
            names = [name for name, _ in wire.SYSROOT_ARTIFACTS]
            self.assertEqual([path.name for path in paths], names)
            self.assertEqual(descriptors, [
                {"name": name, "bytes": len(name), "sha256": sha256(name.encode()).hexdigest()}
                for name in names
            ])

    def test_runner_checks_root_owned_slot_profile_before_use(self):
        docker = runner.Docker.__new__(runner.Docker)
        docker.runtime = "github-docs"
        with patch.object(runner, "scratch_rpc", return_value={"runtime_profile": "standard"}):
            with self.assertRaisesRegex(ValueError, "root-owned scratch runtime profile"):
                docker.installation(Path("/tmp/slot.sock"))

    def test_watchdog_enforces_execution_limit_for_its_root_owned_profile(self):
        for name in wire.RUNTIMES:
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
