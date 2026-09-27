import copy
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from test_elf_reader import make_dir, pin

from khazlai_ctl import artifacts

LIMITATIONS = [
    "static dependency closure under the declared search policy only; no binary or loader is executed",
    "host loader cache, default directories, preloads, hardware-capability selection, dlopen and symbol-version compatibility are not verified",
    "hash pins do not establish source-build provenance, upstream authenticity or hardware support",
    "point-in-time observation; concurrent edits and future changes are not prevented",
]


def manifest(entrypoints, files, library_path=()):
    return {
        "schema_version": 1,
        "kind": "elf_artifact_set",
        "entrypoints": list(entrypoints),
        "library_path": list(library_path),
        "files": list(files),
    }


def closure_fixture(test):
    root = make_dir(test)
    bin_dir = root / "bin"
    lib_dir = root / "lib"
    bin_dir.mkdir()
    lib_dir.mkdir()
    interp = pin(lib_dir, "ld-linux.so.2")
    libc = pin(lib_dir, "libc.so.6", soname="libc.so.6")
    liba = pin(lib_dir, "liba.so", needed=("libc.so.6",), soname="liba.so")
    server = pin(
        bin_dir,
        "server",
        mode=0o755,
        needed=("liba.so", "libc.so.6"),
        interpreter=str(lib_dir / "ld-linux.so.2"),
        etype=2,
    )
    return manifest(
        [server["path"]],
        [interp, libc, liba, server],
        [str(lib_dir)],
    )


def runpath_fixture(test, server_runpath=None, liba_runpath=None, library_path=()):
    root = make_dir(test)
    bin_dir = root / "bin"
    dir_a = root / "libA"
    dir_b = root / "libB"
    bin_dir.mkdir()
    dir_a.mkdir()
    dir_b.mkdir()
    libb = pin(dir_b, "libb.so", soname="libb.so")
    liba = pin(
        dir_a,
        "liba.so",
        needed=("libb.so",),
        runpath=liba_runpath,
        soname="liba.so",
    )
    server = pin(
        bin_dir,
        "server",
        mode=0o755,
        needed=("liba.so",),
        runpath=server_runpath,
        etype=2,
    )
    return manifest([server["path"]], [server, liba, libb], library_path)


def tree_bytes(root):
    snapshot = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() or path.is_symlink():
            snapshot[str(path.relative_to(root))] = (
                path.read_bytes() if path.is_file() else b"",
                path.lstat().st_mtime_ns,
            )
    return snapshot


class ManifestValidationTests(unittest.TestCase):
    def valid(self):
        return manifest(
            ["/abs/bin/server"],
            [{"path": "/abs/bin/server", "sha256": "a" * 64}],
            ["/abs/lib"],
        )

    def test_invalid_manifests_raise_before_io(self):
        cases: list = []
        changed = self.valid()
        changed["extra"] = True
        cases.append(changed)
        changed = self.valid()
        del changed["files"]
        cases.append(changed)
        for key, value in (
            ("kind", "elf"),
            ("schema_version", True),
            ("schema_version", 2),
            ("schema_version", "1"),
            ("entrypoints", "notalist"),
            ("entrypoints", []),
            ("entrypoints", ["/a", "/a"]),
            ("entrypoints", ["relative/bin"]),
            ("entrypoints", ["/a/../b"]),
            ("entrypoints", ["/a\nb"]),
            ("entrypoints", ["/a:b"]),
            ("entrypoints", ["/$a"]),
            ("entrypoints", ["/a\0b"]),
            ("entrypoints", ["/"]),
            ("entrypoints", ["/other/server"]),
            ("library_path", "notalist"),
            ("library_path", ["relative"]),
            ("library_path", ["/a", "/a"]),
            ("files", "notalist"),
            ("files", []),
            ("files", [{"path": "/abs/bin/server", "sha256": "a" * 64, "x": 1}]),
            ("files", [{"path": "/abs/bin/server"}]),
            ("files", [{"path": "/abs/bin/server", "sha256": "a" * 63}]),
            ("files", [{"path": "/abs/bin/server", "sha256": "A" * 64}]),
            ("files", [{"path": "/abs/bin/server", "sha256": 64}]),
            (
                "files",
                [
                    {"path": "/abs/bin/server", "sha256": "a" * 64},
                    {"path": "/abs/bin/server", "sha256": "b" * 64},
                ],
            ),
        ):
            changed = self.valid()
            changed[key] = value
            cases.append(changed)
        cases.append(
            {
                "schema_version": 1,
                "kind": "elf_artifact_set",
                "entrypoints": 42,
                "library_path": [],
                "files": [{"path": "/abs/bin/server", "sha256": "a" * 64}],
            }
        )
        cases.append("not a dict")
        with mock.patch.object(artifacts, "inspect_elf") as inspect:
            for bad in cases:
                with (
                    self.subTest(manifest=repr(bad)[:80]),
                    self.assertRaises((ValueError, TypeError)),
                ):
                    artifacts.verify_artifacts(bad)
        inspect.assert_not_called()


class VerifyArtifactsTests(unittest.TestCase):
    def test_full_closure_verified_report(self):
        manifest_in = closure_fixture(self)
        before = copy.deepcopy(manifest_in)
        report = artifacts.verify_artifacts(manifest_in)
        self.assertEqual(manifest_in, before)
        self.assertEqual(
            sorted(report),
            [
                "artifacts",
                "entrypoints",
                "errors",
                "library_path",
                "limitations",
                "operation",
                "promotes",
                "resolution_policy",
                "runtime_verified",
                "schema_version",
                "status",
            ],
        )
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["operation"], "verify_artifacts")
        self.assertEqual(
            report["resolution_policy"],
            "explicit_library_path_then_object_runpath",
        )
        self.assertEqual(report["entrypoints"], manifest_in["entrypoints"])
        self.assertEqual(report["library_path"], manifest_in["library_path"])
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["errors"], [])
        self.assertFalse(report["runtime_verified"])
        self.assertFalse(report["promotes"])
        self.assertEqual(report["limitations"], LIMITATIONS)
        self.assertEqual(len(report["artifacts"]), 4)
        server = next(
            item
            for item in report["artifacts"]
            if item["path"] == manifest_in["entrypoints"][0]
        )
        self.assertEqual(
            [(dep["needed"], dep["path"]) for dep in server["dependencies"]],
            [
                (
                    "liba.so",
                    str(Path(manifest_in["files"][2]["path"]).resolve()),
                ),
                (
                    "libc.so.6",
                    str(Path(manifest_in["files"][1]["path"]).resolve()),
                ),
            ],
        )
        self.assertEqual(
            server["interpreter_path"],
            str(Path(manifest_in["files"][0]["path"]).resolve()),
        )

    def test_needed_missing_or_unpinned_candidate_fails(self):
        manifest_in = closure_fixture(self)
        manifest_in["files"] = [
            record
            for record in manifest_in["files"]
            if not record["path"].endswith("libc.so.6")
        ]
        report = artifacts.verify_artifacts(manifest_in)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(
            report["errors"][0]["message"],
            "dependency resolves to an unpinned file",
        )
        lib_dir = Path(manifest_in["library_path"][0])
        (lib_dir / "libc.so.6").unlink()
        report = artifacts.verify_artifacts(manifest_in)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(
            report["errors"][0]["message"], "unresolved dependency: libc.so.6"
        )

    def test_first_unpinned_candidate_fails_closed(self):
        root = make_dir(self)
        bin_dir = root / "bin"
        dir_one = root / "one"
        dir_two = root / "two"
        bin_dir.mkdir()
        dir_one.mkdir()
        dir_two.mkdir()
        unpinned = pin(dir_one, "libx.so")
        pinned = pin(dir_two, "libx.so")
        server = pin(bin_dir, "server", mode=0o755, needed=("libx.so",), etype=2)
        manifest_in = manifest(
            [server["path"]],
            [server, pinned],
            [str(dir_one), str(dir_two)],
        )
        report = artifacts.verify_artifacts(manifest_in)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(
            report["errors"][0]["message"],
            "dependency resolves to an unpinned file",
        )
        self.assertTrue(Path(unpinned["path"]).exists())

    def test_modified_library_hash_fails(self):
        manifest_in = closure_fixture(self)
        manifest_in["files"][1]["sha256"] = "0" * 64
        report = artifacts.verify_artifacts(manifest_in)
        self.assertEqual(report["status"], "failed")
        self.assertIn("SHA-256 mismatch", report["errors"][0]["message"])

    def test_dependency_type_and_architecture_fail(self):
        root = make_dir(self)
        bin_dir = root / "bin"
        lib_dir = root / "lib"
        bin_dir.mkdir()
        lib_dir.mkdir()
        for name, kwargs, detail in (
            ("exedep", {"etype": 2}, "dependency is not a shared ELF object"),
            (
                "armdep",
                {"machine": 183},
                "dependency ELF architecture does not match its consumer",
            ),
        ):
            with self.subTest(name=name):
                dep = pin(lib_dir, f"{name}.so", **kwargs)
                server = pin(
                    bin_dir,
                    f"server-{name}",
                    mode=0o755,
                    needed=(f"{name}.so",),
                    etype=2,
                )
                report = artifacts.verify_artifacts(
                    manifest([server["path"]], [server, dep], [str(lib_dir)])
                )
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["errors"][0]["message"], detail)

    def test_nonexecutable_entrypoint_fails(self):
        root = make_dir(self)
        server = pin(root, "server", mode=0o644, etype=2)
        report = artifacts.verify_artifacts(manifest([server["path"]], [server]))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["errors"][0]["message"], "entrypoint is not executable")

    def test_interpreter_must_resolve_to_pinned_file(self):
        root = make_dir(self)
        bin_dir = root / "bin"
        lib_dir = root / "lib"
        bin_dir.mkdir()
        lib_dir.mkdir()
        interp = pin(lib_dir, "ld.so")
        server = pin(
            bin_dir,
            "server",
            mode=0o755,
            interpreter=str(lib_dir / "ld.so"),
            etype=2,
        )
        report = artifacts.verify_artifacts(
            manifest([server["path"]], [server, interp])
        )
        self.assertEqual(report["status"], "verified")
        item = next(i for i in report["artifacts"] if i["path"] == server["path"])
        self.assertEqual(item["interpreter_path"], interp["path"])
        report = artifacts.verify_artifacts(manifest([server["path"]], [server]))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(
            report["errors"][0]["message"],
            "interpreter resolves to an unpinned file",
        )
        missing = pin(
            bin_dir,
            "missing-interp",
            mode=0o755,
            interpreter=str(lib_dir / "absent.so"),
            etype=2,
        )
        report = artifacts.verify_artifacts(manifest([missing["path"]], [missing]))
        self.assertEqual(report["status"], "failed")

    def test_origin_runpath_expansion_and_precedence(self):
        report = artifacts.verify_artifacts(
            runpath_fixture(
                self,
                server_runpath="$ORIGIN/../libA",
                liba_runpath="$ORIGIN/../libB",
            )
        )
        self.assertEqual(report["status"], "verified")
        report = artifacts.verify_artifacts(
            runpath_fixture(
                self,
                server_runpath="${ORIGIN}/../libA",
                liba_runpath="${ORIGIN}/../libB",
            )
        )
        self.assertEqual(report["status"], "verified")

    def test_explicit_library_path_precedes_stale_runpath(self):
        root = make_dir(self)
        bin_dir = root / "bin"
        lib_dir = root / "lib"
        bin_dir.mkdir()
        lib_dir.mkdir()
        libx = pin(lib_dir, "libx.so")
        server = pin(
            bin_dir,
            "server",
            mode=0o755,
            needed=("libx.so",),
            runpath="/nonexistent/stale",
            etype=2,
        )
        report = artifacts.verify_artifacts(
            manifest([server["path"]], [server, libx], [str(lib_dir)])
        )
        self.assertEqual(report["status"], "verified")

    def test_runpath_is_not_inherited_by_dependencies(self):
        report = artifacts.verify_artifacts(
            runpath_fixture(self, server_runpath="$ORIGIN/../libA")
        )
        self.assertEqual(report["status"], "failed")
        self.assertEqual(
            report["errors"][0]["message"], "unresolved dependency: libb.so"
        )
        report = artifacts.verify_artifacts(
            runpath_fixture(
                self,
                server_runpath="$ORIGIN/../libA",
                liba_runpath="$ORIGIN/../libB",
            )
        )
        self.assertEqual(report["status"], "verified")

    def test_rejected_runpath_and_needed_forms(self):
        root = make_dir(self)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        cases = (
            ("rpath", {"rpath": "/abs/lib"}, "DT_RPATH is unsupported"),
            ("relative", {"runpath": "lib"}, "unsupported or relative"),
            ("empty", {"runpath": "/a::/b"}, "unsupported or relative"),
            ("token", {"runpath": "$LIB"}, "unsupported or relative"),
            ("platform", {"runpath": "$PLATFORM/x"}, "unsupported or relative"),
        )
        for name, kwargs, detail in cases:
            with self.subTest(name=name):
                server = pin(bin_dir, f"server-{name}", mode=0o755, etype=2, **kwargs)
                report = artifacts.verify_artifacts(
                    manifest([server["path"]], [server])
                )
                self.assertEqual(report["status"], "failed")
                self.assertIn(detail, report["errors"][0]["message"])
        for name in ("sub/libx.so", "..", "."):
            with self.subTest(needed=name):
                server = pin(
                    bin_dir,
                    f"server-need-{len(name)}",
                    mode=0o755,
                    needed=(name,),
                    etype=2,
                )
                report = artifacts.verify_artifacts(
                    manifest([server["path"]], [server])
                )
                self.assertEqual(report["status"], "failed")
                self.assertIn(
                    "unsupported DT_NEEDED name",
                    report["errors"][0]["message"],
                )

    def test_same_directory_alias_ok_cross_directory_fails(self):
        root = make_dir(self)
        bin_dir = root / "bin"
        lib_dir = root / "lib"
        other = root / "other"
        bin_dir.mkdir()
        lib_dir.mkdir()
        other.mkdir()
        real = pin(lib_dir, "liba.so.1", soname="liba.so")
        (lib_dir / "liba.so").symlink_to("liba.so.1")
        server = pin(bin_dir, "server", mode=0o755, needed=("liba.so",), etype=2)
        report = artifacts.verify_artifacts(
            manifest([server["path"]], [server, real], [str(lib_dir)])
        )
        self.assertEqual(report["status"], "verified")
        (other / "liba.so").symlink_to(real["path"])
        remote = pin(bin_dir, "server2", mode=0o755, needed=("liba.so",), etype=2)
        report = artifacts.verify_artifacts(
            manifest([remote["path"]], [remote, real], [str(other)])
        )
        self.assertEqual(report["status"], "failed")
        self.assertEqual(
            report["errors"][0]["message"],
            "cross-directory library symlinks are unsupported",
        )

    def test_interpreter_cross_directory_alias_rules(self):
        root = make_dir(self)
        bin_dir = root / "bin"
        lib_dir = root / "lib"
        alias_dir = root / "aliases"
        bin_dir.mkdir()
        lib_dir.mkdir()
        alias_dir.mkdir()
        interp = pin(lib_dir, "ld-linux.so.2")
        (alias_dir / "ld.so").symlink_to(interp["path"])
        server = pin(
            bin_dir,
            "server",
            mode=0o755,
            interpreter=str(alias_dir / "ld.so"),
            etype=2,
        )
        report = artifacts.verify_artifacts(
            manifest([server["path"]], [server, interp])
        )
        self.assertEqual(report["status"], "verified")
        interp_rp = pin(lib_dir, "ld-runpath.so.2", runpath="/anywhere")
        (alias_dir / "ld-rp.so").symlink_to(interp_rp["path"])
        server_rp = pin(
            bin_dir,
            "server-rp",
            mode=0o755,
            interpreter=str(alias_dir / "ld-rp.so"),
            etype=2,
        )
        report = artifacts.verify_artifacts(
            manifest([server_rp["path"]], [server_rp, interp_rp])
        )
        self.assertEqual(report["status"], "failed")
        self.assertEqual(
            report["errors"][0]["message"],
            "cross-directory interpreter symlinks are unsupported",
        )

    def test_ambiguous_soname_and_conflicting_resolution_fail(self):
        root = make_dir(self)
        dir_a = root / "a"
        dir_b = root / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        first = pin(dir_a, "libone.so", soname="libcommon.so")
        second = pin(dir_b, "libtwo.so", soname="libcommon.so")
        server = pin(root, "server", mode=0o755, etype=2)
        report = artifacts.verify_artifacts(
            manifest([server["path"]], [server, first, second])
        )
        self.assertEqual(report["status"], "failed")
        self.assertIn("SONAME", report["errors"][0]["message"])
        bin_dir = root / "bin"
        bin_dir.mkdir()
        ep_a = pin(
            bin_dir,
            "ep-a",
            mode=0o755,
            needed=("libx.so",),
            runpath=str(dir_a),
            etype=2,
        )
        ep_b = pin(
            bin_dir,
            "ep-b",
            mode=0o755,
            needed=("libx.so",),
            runpath=str(dir_b),
            etype=2,
        )
        libx = [pin(directory, "libx.so") for directory in (dir_a, dir_b)]
        report = artifacts.verify_artifacts(
            manifest([ep_a["path"], ep_b["path"]], [ep_a, ep_b, *libx])
        )
        self.assertEqual(report["status"], "failed")
        self.assertEqual(
            report["errors"][0]["message"],
            "conflicting resolutions for a dependency name",
        )

    def test_duplicate_canonical_alias_fails(self):
        root = make_dir(self)
        real_dir = root / "real"
        real_dir.mkdir()
        link_dir = root / "link"
        link_dir.symlink_to(real_dir)
        record = pin(real_dir, "liba.so")
        declared = str(link_dir / "liba.so")
        server = pin(root, "server", mode=0o755, etype=2)
        report = artifacts.verify_artifacts(
            manifest(
                [server["path"]],
                [server, record, {"path": declared, "sha256": record["sha256"]}],
            )
        )
        self.assertEqual(report["status"], "failed")
        self.assertIn("canonical", report["errors"][0]["message"])

    def test_glibc_hwcaps_directory_fails_closed(self):
        manifest_in = closure_fixture(self)
        (Path(manifest_in["library_path"][0]) / "glibc-hwcaps").mkdir()
        report = artifacts.verify_artifacts(manifest_in)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(
            report["errors"][0]["message"],
            "hardware-capability library directories are unsupported",
        )

    def test_dependency_cycle_terminates_verified(self):
        root = make_dir(self)
        bin_dir = root / "bin"
        lib_dir = root / "lib"
        bin_dir.mkdir()
        lib_dir.mkdir()
        liba = pin(lib_dir, "liba.so", needed=("libb.so",))
        libb = pin(lib_dir, "libb.so", needed=("liba.so",))
        server = pin(bin_dir, "server", mode=0o755, needed=("liba.so",), etype=2)
        report = artifacts.verify_artifacts(
            manifest([server["path"]], [server, liba, libb], [str(lib_dir)])
        )
        self.assertEqual(report["status"], "verified")

    def test_unreachable_member_is_still_checked(self):
        manifest_in = closure_fixture(self)
        root = Path(manifest_in["files"][0]["path"]).parent.parent
        stray = pin(root, "unreachable.so", machine=183)
        manifest_in["files"].append(stray)
        report = artifacts.verify_artifacts(manifest_in)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(len(report["artifacts"]), 5)
        manifest_in["files"][-1]["sha256"] = "0" * 64
        report = artifacts.verify_artifacts(manifest_in)
        self.assertEqual(report["status"], "failed")
        self.assertIn("SHA-256 mismatch", report["errors"][0]["message"])

    def test_origin_token_boundary_is_exact(self):
        for bad in ("$ORIGINsuffix", "$ORIGIN_foo", "$ORIGIN1"):
            with self.subTest(runpath=bad):
                root = make_dir(self)
                server = pin(root, "server", mode=0o755, runpath=bad, etype=2)
                report = artifacts.verify_artifacts(
                    manifest([server["path"]], [server])
                )
                self.assertEqual(report["status"], "failed")
                self.assertIn(
                    "unsupported or relative DT_RUNPATH",
                    report["errors"][0]["message"],
                )
        root = make_dir(self)
        server = pin(root, "server", mode=0o755, runpath="${ORIGIN}-suffix", etype=2)
        report = artifacts.verify_artifacts(manifest([server["path"]], [server]))
        self.assertEqual(report["status"], "verified")

    def test_symlink_loops_fail_with_controlled_message(self):
        root = make_dir(self)
        bin_dir = root / "bin"
        lib_dir = root / "lib"
        bin_dir.mkdir()
        lib_dir.mkdir()
        (lib_dir / "libloop.so").symlink_to("libloop.so")
        server = pin(bin_dir, "server", mode=0o755, needed=("libloop.so",), etype=2)
        report = artifacts.verify_artifacts(
            manifest([server["path"]], [server], [str(lib_dir)])
        )
        self.assertEqual(report["status"], "failed")
        self.assertEqual(
            report["errors"][0]["message"],
            "cannot inspect declared artifact or dependency",
        )
        (lib_dir / "ld.so").symlink_to("ld.so")
        server_interp = pin(
            bin_dir,
            "server-interp",
            mode=0o755,
            interpreter=str(lib_dir / "ld.so"),
            etype=2,
        )
        report = artifacts.verify_artifacts(
            manifest([server_interp["path"]], [server_interp])
        )
        self.assertEqual(report["status"], "failed")
        self.assertEqual(
            report["errors"][0]["message"],
            "cannot inspect declared artifact or dependency",
        )

    def test_dependency_name_must_not_conflict_with_soname_owner(self):
        for order in (0, 1):
            with self.subTest(order=order):
                root = make_dir(self)
                bin_dir = root / "bin"
                lib_dir = root / "lib"
                bin_dir.mkdir()
                lib_dir.mkdir()
                alias = pin(lib_dir, "libalias.so", soname="libx.so")
                real = pin(lib_dir, "libx.so")
                server = pin(
                    bin_dir,
                    "server",
                    mode=0o755,
                    needed=("libalias.so", "libx.so"),
                    etype=2,
                )
                files = [server, alias, real] if order == 0 else [server, real, alias]
                report = artifacts.verify_artifacts(
                    manifest([server["path"]], files, [str(lib_dir)])
                )
                self.assertEqual(report["status"], "failed")
                self.assertIn("SONAME", report["errors"][0]["message"])

    def test_no_subprocess_env_ignored_and_nonmutation(self):
        manifest_in = closure_fixture(self)
        root = Path(manifest_in["files"][0]["path"]).parent.parent
        clean = tree_bytes(root)
        with (
            mock.patch.dict(
                os.environ,
                {"LD_LIBRARY_PATH": "/bogus", "LD_PRELOAD": "/evil.so"},
            ),
            mock.patch("subprocess.run", side_effect=AssertionError("spawned")),
            mock.patch("subprocess.Popen", side_effect=AssertionError("spawned")),
        ):
            report = artifacts.verify_artifacts(manifest_in)
        self.assertEqual(report["status"], "verified")
        self.assertEqual(tree_bytes(root), clean)
        manifest_in["files"][1]["sha256"] = "0" * 64
        failed = tree_bytes(root)
        report = artifacts.verify_artifacts(manifest_in)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(tree_bytes(root), failed)


if __name__ == "__main__":
    unittest.main()
