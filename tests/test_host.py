import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from khazlai_ctl import host


def _pid_alive(pid):
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text()
        if ") Z" in stat_text:
            return False
    except OSError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class CaptureTests(unittest.TestCase):
    def _fds(self):
        return set(os.listdir("/proc/self/fd"))

    def test_capture_output(self):
        rc, out = host.capture(
            ["/usr/bin/printf", "hello"], env={"PATH": "/usr/bin:/bin"}
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "hello")

    def test_output_cap_kills_and_reaps(self):
        with self.assertRaises(host.HostError):
            host.capture(
                ["/usr/bin/yes", "x"],
                output_limit=1024,
                env={"PATH": "/usr/bin:/bin"},
            )

    def test_timeout_kills_and_reaps(self):
        with self.assertRaises(host.HostError):
            host.capture(
                ["/usr/bin/sleep", "30"],
                timeout=0.3,
                env={"PATH": "/usr/bin:/bin"},
            )

    def test_descendant_killed_after_leader_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = os.path.join(tmp, "child.pid")
            script = 'sleep 60 &\necho $! > "' + pid_file + '"\nexit 0\n'
            with self.assertRaises(host.HostError):
                host.capture(
                    ["/usr/bin/sh", "-c", script],
                    timeout=0.4,
                    env={"PATH": "/usr/bin:/bin"},
                )
            pid = int(Path(pid_file).read_text().strip())
            deadline = time.monotonic() + 5
            while _pid_alive(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(_pid_alive(pid))

    def test_pipe_holding_descendant_timeout_kills_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = os.path.join(tmp, "child.pid")
            script = 'sleep 60 &\necho $! > "' + pid_file + '"\ncat\n'
            with self.assertRaises(host.HostError):
                host.capture(
                    ["/usr/bin/sh", "-c", script],
                    timeout=0.4,
                    env={"PATH": "/usr/bin:/bin"},
                )
            pid = int(Path(pid_file).read_text().strip())
            deadline = time.monotonic() + 5
            while _pid_alive(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(_pid_alive(pid))

    def test_invalid_limits(self):
        for kwargs in (
            {"timeout": 0},
            {"timeout": float("inf")},
            {"timeout": float("nan")},
            {"timeout": True},
            {"output_limit": 0},
            {"output_limit": "x"},
        ):
            merged = {"timeout": 5, "output_limit": 1024}
            merged.update(kwargs)
            with self.assertRaises(host.HostError):
                host.capture(
                    ["/usr/bin/true"],
                    env={"PATH": "/usr/bin:/bin"},
                    **merged,
                )

    def test_no_fd_leak(self):
        before = self._fds()
        for _ in range(3):
            host.capture(["/usr/bin/printf", "ok"], env={"PATH": "/usr/bin:/bin"})
        self.assertEqual(before, self._fds())


def _props(**extra):
    base = {
        "LoadState": "loaded",
        "ActiveState": "active",
        "SubState": "running",
        "FragmentPath": "/x/a.service",
        "SourcePath": "",
        "DropInPaths": "",
        "Job": "0",
        "MainPID": "10",
        "ExecStop": "",
        "ExecStopPost": "",
        "KillMode": "control-group",
    }
    base.update(extra)
    return "".join(f"{k}={v}\n" for k, v in base.items())


class ShowUnitTests(unittest.TestCase):
    def _call(self, rc, out, name="demo.service"):
        def fake_capture(argv, **kw):
            return rc, out

        with mock.patch.object(host, "capture", fake_capture):
            return host.show_unit(name, {})

    def test_loaded_unit(self):
        props = self._call(0, _props())
        self.assertEqual(props["LoadState"], "loaded")
        self.assertEqual(props["MainPID"], "10")

    def test_not_found_rc0_and_rc1(self):
        for rc in (0, 1):
            self.assertIsNone(self._call(rc, _props(LoadState="not-found")))

    def test_error_rc(self):
        with self.assertRaises(host.HostError):
            self._call(127, "")
        with self.assertRaises(host.HostError):
            self._call(2, _props(LoadState="error"))

    def test_duplicate_property_fails(self):
        out = _props() + "Job=9\n"
        with self.assertRaises(host.HostError):
            self._call(0, out)

    def test_missing_property_fails(self):
        out = "LoadState=loaded\nActiveState=active\n"
        with self.assertRaises(host.HostError):
            self._call(0, out)

    def test_service_missing_mainpid_fails(self):
        props = _props()
        out = "".join(
            line
            for line in props.splitlines(keepends=True)
            if not line.startswith("MainPID=")
        )
        with self.assertRaises(host.HostError):
            self._call(0, out)

    def test_target_missing_service_properties_passes(self):
        props = _props()
        out = "".join(
            line
            for line in props.splitlines(keepends=True)
            if not line.startswith(
                ("MainPID=", "ExecStop=", "ExecStopPost=", "KillMode=")
            )
        )
        result = self._call(0, out, name="demo.target")
        self.assertEqual(result["LoadState"], "loaded")

    def test_service_missing_execstop_fails(self):
        props = _props()
        out = "".join(
            line
            for line in props.splitlines(keepends=True)
            if not line.startswith("ExecStopPost=")
        )
        with self.assertRaises(host.HostError):
            self._call(0, out)

    def test_omitted_empty_commands_require_typed_bus_proof(self):
        out = "".join(
            line
            for line in _props().splitlines(keepends=True)
            if not line.startswith(("ExecStop=", "ExecStopPost="))
        )
        proof = '{"type":"a(sasbttttuii)","data":[]}\n'
        with mock.patch.object(
            host, "capture", side_effect=[(0, out), (0, proof * 2)]
        ) as capture:
            result = host.show_unit("demo-a_b@2.service", {})
        self.assertEqual(result["ExecStop"], "")
        self.assertEqual(result["ExecStopPost"], "")
        self.assertIn("--all", capture.call_args_list[0].args[0])
        self.assertEqual(
            capture.call_args_list[1].args[0],
            [
                "busctl",
                "--user",
                "--json=short",
                "get-property",
                "org.freedesktop.systemd1",
                "/org/freedesktop/systemd1/unit/demo_2da_5fb_402_2eservice",
                "org.freedesktop.systemd1.Service",
                "ExecStop",
                "ExecStopPost",
            ],
        )

    def test_omitted_only_execstoppost_keeps_present_execstop(self):
        props = _props(ExecStop="unsafe cleanup")
        out = "".join(
            line
            for line in props.splitlines(keepends=True)
            if not line.startswith("ExecStopPost=")
        )
        proof = '{"type":"a(sasbttttuii)","data":[]}\n'
        with mock.patch.object(
            host, "capture", side_effect=[(0, out), (0, proof)]
        ) as capture:
            result = host.show_unit("demo.service", {})
        self.assertEqual(result["ExecStop"], "unsafe cleanup")
        self.assertEqual(result["ExecStopPost"], "")
        self.assertEqual(capture.call_args_list[1].args[0][-1], "ExecStopPost")
        self.assertNotIn("ExecStop", capture.call_args_list[1].args[0][7:])

    def test_omitted_commands_bad_proofs_fail_closed(self):
        props = _props()
        out = "".join(
            line
            for line in props.splitlines(keepends=True)
            if not line.startswith(("ExecStop=", "ExecStopPost="))
        )
        proof = '{"type":"a(sasbttttuii)","data":[]}\n'
        cases = [
            (1, proof * 2),  # busctl rc nonzero
            (0, ""),  # empty output
            (0, '{"type":"as","data":[]}\n' * 2),  # wrong type
            (0, '{"type":"a(sasbttttuii)","data":[["command"]]}\n' * 2),
            (0, "not-json\n" * 2),  # malformed JSON
            (0, '{"type":"a(sasbttttuii)"}\n' * 2),  # missing data key
            (0, proof),  # wrong response count
        ]
        for rc, reply in cases:
            with (
                self.subTest(reply=reply[:60]),
                mock.patch.object(host, "capture", side_effect=[(0, out), (rc, reply)]),
                self.assertRaises(host.HostError),
            ):
                host.show_unit("demo.service", {})

    def test_unit_object_path_encoding(self):
        self.assertEqual(
            host._unit_object_path("1demo.service"),
            "/org/freedesktop/systemd1/unit/_31demo_2eservice",
        )
        self.assertEqual(
            host._unit_object_path("demo-a_b@2.service"),
            "/org/freedesktop/systemd1/unit/demo_2da_5fb_402_2eservice",
        )

    def test_target_and_not_found_never_query_bus(self):
        props = _props()
        out = "".join(
            line
            for line in props.splitlines(keepends=True)
            if not line.startswith(
                ("MainPID=", "ExecStop=", "ExecStopPost=", "KillMode=")
            )
        )
        for unit, reply in (
            ("demo.target", out),
            ("demo.service", _props(LoadState="not-found")),
        ):
            with mock.patch.object(host, "capture", return_value=(0, reply)) as capture:
                host.show_unit(unit, {})
            self.assertEqual(capture.call_count, 1)

    def test_unknown_value_fails(self):
        with self.assertRaises(host.HostError):
            self._call(0, _props(LoadState="purple"))
        with self.assertRaises(host.HostError):
            self._call(0, _props(ActiveState="sideways"))


class ContainerMetadataTests(unittest.TestCase):
    def _call(self, rc, out):
        with mock.patch.object(host, "capture", lambda argv, **kw: (rc, out)):
            return host.container_metadata("demo", {})

    def test_valid(self):
        container_id = "ab" * 32
        self.assertEqual(
            self._call(0, f"{container_id} 4242\n"),
            (container_id, 4242),
        )

    def test_errors(self):
        with self.assertRaises(host.HostError):
            self._call(1, "boom")
        with self.assertRaises(host.HostError):
            self._call(0, "nothex 1")
        with self.assertRaises(host.HostError):
            self._call(0, "ab" * 32)
        with self.assertRaises(host.HostError):
            self._call(0, "ab" * 32 + " 0")


class DeviceAccessTests(unittest.TestCase):
    def test_uuid_selector_is_not_mapped(self):
        seen = []

        real_access = os.access

        def spy(path, mode):
            seen.append(path)
            return real_access(path, mode)

        with mock.patch.object(host.os, "access", spy):
            _ok, detail = host.device_accessible(
                {"id": "gpu-x", "backend": "hip", "selector": "GPU-1234-uuid"}
            )
        self.assertIn("selector mapping unqualified", detail)
        self.assertFalse(
            any("renderD1" == Path(p).name for p in seen) and len(seen) == 1
        )

    def test_render_nodes_sparse(self):
        files = {"/dev/dri": ["card0", "renderD128", "renderD129", "renderDx"]}
        stats = {
            p: os.stat(p)
            for p in ("/dev/kfd", "/dev/dri/renderD128", "/dev/dri/renderD129")
            if os.path.exists(p)
        }
        with (
            mock.patch.object(host.os, "listdir", lambda d: files.get(d, [])),
            mock.patch.object(
                host.os,
                "stat",
                lambda p, follow_symlinks=False: (
                    stats.get(p) or os.stat(p, follow_symlinks=False)
                ),
            ),
        ):
            _ok, detail = host.device_accessible(
                {"id": "gpu", "backend": "vulkan", "selector": "0"}
            )
        self.assertNotIn("renderDx", detail)


class ListenerTests(unittest.TestCase):
    def test_ipv6_family(self):
        seen = []

        class Sock:
            def bind(self, addr):
                seen.append(addr)

            def close(self):
                pass

        def factory(family, kind):
            seen.append(family)
            return Sock()

        with mock.patch.object(host.socket, "socket", factory):
            host.listener_free("::1", 9999)
        import socket as real_mod

        self.assertIn(real_mod.AF_INET6, seen)


if __name__ == "__main__":
    unittest.main()
