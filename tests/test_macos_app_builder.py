"""Exercise both Finder bundles without opening a browser or using a user's projects."""

import importlib.util
import json
import os
from pathlib import Path
import plistlib
import runpy
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
BUILDER = ROOT / "scripts/build_macos_app.py"
EXPORTER = ROOT / "scripts/export_oss_repo.py"
NAME = "个人AI视频制片总控台"
STYLES = {"胡泊电影科普", "复古剪纸", "超现实拼贴", "手绘笔记", "黑底科技", "立体卡通", "扁平流程图", "复古报刊", "霓虹赛博"}


def read_module(name, file):
    spec = importlib.util.spec_from_file_location(name, file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The existing OSS exporter also ships the test suite, without its host-only builder.
@unittest.skipUnless(sys.platform == "darwin" and BUILDER.is_file(), "需要 macOS 构建工作区")
class MacAppBuilderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.temp = Path(scratch.name).resolve()
        cls.apps = {}
        for mode in ("local", "standalone"):
            out = cls.temp / mode
            args = [sys.executable, "-B", str(BUILDER), "--out", str(out)]
            if mode == "standalone":
                args.append("--standalone")
            subprocess.run(args, check=True)
            cls.apps[mode] = out / (NAME + ".app")
        # Exercise Finder paths after distribution, including spaces and Unicode.
        moved = cls.temp / "另一台 Mac" / (NAME + ".app")
        moved.parent.mkdir()
        cls.apps["standalone"].rename(moved)
        cls.apps["standalone"] = moved
        cls.resources = moved / "Contents/Resources"

    def setUp(self):
        self.startup = read_module("console_startup", self.resources / "startup.py")

    def test_both_bundle_layouts_and_icons(self):
        for mode, app in self.apps.items():
            with self.subTest(mode=mode):
                contents = app / "Contents"
                info = plistlib.loads((contents / "Info.plist").read_bytes())
                self.assertEqual(info["CFBundleName"], NAME)
                self.assertEqual(info["CFBundleDisplayName"], NAME)
                self.assertRegex(info["CFBundleIdentifier"], r"^[a-z]+\.[a-z]+\.[a-z]+$")
                self.assertTrue(info["CFBundleVersion"])
                self.assertIs(info["LSUIElement"], True)
                self.assertIs(info["NSHighResolutionCapable"], True)
                self.assertEqual(info["CFBundlePackageType"], "APPL")
                self.assertEqual(info["CFBundleExecutable"], "launcher")
                subprocess.run(["/usr/bin/plutil", "-lint", str(contents / "Info.plist")], check=True)
                launcher = contents / "MacOS/launcher"
                self.assertTrue(os.access(launcher, os.X_OK))
                subprocess.run(["/bin/bash", "-n", str(launcher)], check=True)
                self.assertEqual(info["CFBundleIconFile"], "AppIcon.icns")
                raw = (contents / "Resources" / info["CFBundleIconFile"]).read_bytes()
                self.assertEqual(raw[:4], b"icns")
                self.assertGreater(len(raw), 8)
                self.assertEqual(struct.unpack(">I", raw[4:8])[0], len(raw))
                types = set()
                cursor = 8
                while cursor < len(raw):
                    tag, length = struct.unpack_from(">4sI", raw, cursor)
                    self.assertGreater(length, 8)
                    types.add(tag)
                    cursor += length
                self.assertEqual(cursor, len(raw))
                self.assertTrue({b"ic07", b"ic08", b"ic09", b"ic10"} <= types)
        local = self.apps["local"] / "Contents"
        self.assertFalse((local / "Resources/app").exists())
        self.assertIn(str(ROOT), (local / "MacOS/launcher").read_text())

    def test_export_and_privacy(self):
        payload = self.resources / "app"
        library = payload / "skins/library"
        self.assertEqual({f.parent.name for f in library.glob("*/模板_9x16.html")}, STYLES)
        exporter = runpy.run_path(str(EXPORTER))
        sensitive = exporter["local_sensitive_values"]()
        # The exporter knows its source allowlist and its synthetic test fixtures.
        exporter["verify"](payload, sensitive)
        needles = {str(ROOT), str(Path.home()), *sensitive.secrets}
        for path in self.apps["standalone"].rglob("*"):
            self.assertFalse(path.is_symlink())
            if path.is_file():
                raw = path.read_bytes()
                for needle in needles:
                    if needle.encode() in raw:
                        self.fail(f"分发包出现私人路径或凭据：{path.name}")
                if payload not in path.parents:
                    contents = raw.decode("utf-8", errors="ignore")
                    for rule in ("HOME_PATH", "SECRET_FORMATS"):
                        if exporter[rule].search(contents):
                            self.fail(f"运行时包含私人路径或凭据格式：{path.name}")

    def test_health_against_bundled_server(self):
        # Exercise the real HTTP request and handler through connected sockets
        # without listening on the user's port or requiring network permission.
        runtime = self.resources / "python"
        code = ("import socket, sys, types, server\n"
                "with socket.socket(fileno=int(sys.argv[1])) as sock:\n"
                "    sock.settimeout(5)\n"
                "    server.Handler(sock, ('127.0.0.1', 0), types.SimpleNamespace(store=None))")
        client, peer = socket.socketpair()
        def connect_pair(connection):
            connection.sock = client

        with client, peer, subprocess.Popen(
                [str(runtime / "bin/python3"), "-sSB", "-c", code, str(peer.fileno())],
                cwd=self.resources / "app", pass_fds=(peer.fileno(),),
                env=dict(os.environ, PYTHONHOME=str(runtime), PYTHONPATH="")) as server:
            peer.close()
            client.settimeout(5)
            with mock.patch.object(self.startup.HTTPConnection, "connect", connect_pair):
                self.assertEqual(self.startup.port_state(), "ready")
            self.assertEqual(server.wait(timeout=5), 0)

    def test_moved_embedded_interpreter_loads_server(self):
        runtime = self.resources / "python"
        env = {"HOME": str(self.temp), "PATH": "/usr/bin:/bin", "PYTHONHOME": str(runtime)}
        result = subprocess.run([str(runtime / "bin/python3"), "-sSB", "server.py", "--help"],
                                cwd=self.resources / "app", env=env, check=True,
                                capture_output=True, text=True)
        self.assertIn("--port", result.stdout)
        self.assertFalse((self.resources / "app/data").exists())
        # Run the actual shell entry point with a probe in a temporary bundle.
        # Only the probe replaces startup.py; it cannot bind a port or call open.
        with tempfile.TemporaryDirectory(dir=self.temp) as tmp:
            contents = Path(tmp) / "Probe.app/Contents"
            resources = contents / "Resources"
            resources.mkdir(parents=True)
            (resources / "python").symlink_to(runtime)
            (resources / "startup.py").write_text(
                "import json, os, sys\nprint(json.dumps([sys.argv[1:], os.isatty(1)]))\n")
            shutil.copytree(self.apps["standalone"] / "Contents/MacOS", contents / "MacOS")
            subprocess.run([str(contents / "MacOS/launcher")], env=dict(env, HOME=tmp), check=True)
            log = Path(tmp) / "Library/Logs/StudioConsole/server.log"
            args, tty = json.loads(log.read_text())
            self.assertEqual(args, [str(resources / "app"), "standalone"])
            self.assertFalse(tty)

    def test_existing_service_and_foreign_listener(self):
        startup = self.startup
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                startup, "SUPPORT", Path(tmp)), mock.patch.object(
                startup, "port_state", return_value="ready") as state, mock.patch.object(
                startup.subprocess, "Popen") as popen, mock.patch.object(
                startup.subprocess, "run") as opener, mock.patch.object(
                sys, "argv", ["startup", "project", "standalone"]):
            startup.main()
            popen.assert_not_called()
            opener.assert_called_once_with(["/usr/bin/open", "http://127.0.0.1:8899/"], check=True)
            opener.reset_mock()
            state.return_value = "occupied"
            with self.assertRaises(RuntimeError):
                startup.main()
            popen.assert_not_called()
            opener.assert_not_called()

    def test_cold_launch_preserves_project_and_waits_for_health(self):
        startup = self.startup
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                startup, "SUPPORT", Path(tmp)), mock.patch.object(
                startup, "port_state", side_effect=["free", "free", "ready"]), mock.patch.object(
                startup.subprocess, "Popen") as popen, mock.patch.object(
                startup.subprocess, "run") as opener, mock.patch.object(
                sys, "argv", ["startup", str(self.resources / "app"), "standalone"]):
            app = Path(tmp) / "app"
            project = app / "projects/existing/project.json"
            project.parent.mkdir(parents=True)
            project.write_text("{}")
            popen.return_value.poll.return_value = None
            startup.main()
            popen.assert_called_once_with([sys.executable, "-sSB", "server.py", "--port", "8899"],
                                          cwd=app, stdin=subprocess.DEVNULL, start_new_session=True)
            self.assertEqual(project.read_text(), "{}")
            self.assertTrue((app / "server.py").is_file())
            opener.assert_called_once()

    def test_iconutil_missing(self):
        builder = read_module("app_builder", BUILDER)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                builder.shutil, "which", return_value=None):
            resources = Path(tmp) / "resources"
            resources.mkdir()
            icon = builder.build_icon(resources, Path(tmp))
            self.assertTrue((resources / icon).read_bytes().startswith(b"icns"))
            self.assertTrue((resources / "AppIcon.png").read_bytes().startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
