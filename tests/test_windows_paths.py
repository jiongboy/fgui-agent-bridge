"""Exercise real filesystem and stdio on Windows CI. No running editor is required."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from fairygui_agent import __version__, workflows
from fairygui_agent.bridge_client import BridgeClient, BridgeError
from fairygui_agent.editor_launcher import EditorLauncher
from fairygui_agent.guarded_writes import repair
from fairygui_agent.project_locator import ProjectLocator
from fairygui_agent.resource_index import ResourceIndex, safe_child
from scripts import sync_to_project

ROOT = Path(__file__).resolve().parents[1]


class ProjectPathTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name).resolve()
        self.root = self.workspace / "Game UI 中文"
        self.pkg = self.root / "assets" / "背包"
        (self.pkg / "图标").mkdir(parents=True)
        self.project = self.root / "界面.fairy"
        self.project.write_text('<projectDescription type="Unity"/>', encoding="utf-8")
        (self.pkg / "package.xml").write_text(
            '<packageDescription id="fixture0"><resources>'
            '<component id="page" name="HomeScreen.xml" path="/"/>'
            '<image id="pic" name="红 药水.png" path="/图标/"/>'
            "</resources></packageDescription>",
            encoding="utf-8",
        )
        self.image = self.pkg / "图标" / "红 药水.png"
        self.image.write_bytes(b"test")
        self.page = self.pkg / "HomeScreen.xml"
        self.page.write_text(
            '<component><displayList><image id="n1" name="icon" src="pic" '
            'fileName="old.png"/></displayList></component>',
            encoding="utf-8",
        )

    async def test_stdio_index_by_native_and_portable_paths(self):
        config = json.loads((ROOT / ".mcp.windows.example.json").read_text(encoding="utf-8"))["mcpServers"][
            "fgui"
        ]
        args = config["args"]
        args[args.index("--project") + 1] = str(self.project)
        if sys.platform == "win32":
            # Exercise the installed uv console launcher shown in the Windows guide.
            command = Path(sys.executable).with_name(Path(config["command"]).name)
            self.assertTrue(command.is_file(), command)
        else:
            command = Path(sys.executable)
            args = ["-m", "fairygui_agent.mcp_server", *args]
        server = StdioServerParameters(command=str(command), args=args, env=config["env"])
        async with stdio_client(server) as streams, ClientSession(*streams) as client:
            hello = await client.initialize()
            self.assertEqual(hello.serverInfo.version, __version__)
            for query in [str(self.image), self.image.as_posix(), r"图标\红 药水.png"]:
                result = await client.call_tool("fgui_locate_resource", {"query": query})
                self.assertFalse(result.isError, result.content)
                self.assertEqual(result.structuredContent["total"], 1)
                item = result.structuredContent["matches"][0]
                self.assertEqual(item["file"], "图标/红 药水.png")
                self.assertEqual(Path(item["path"]), self.image)
                self.assertEqual(item["instances"][0]["instancePath"], "icon")

    def test_repair_writes_portable_filename_and_keeps_backup(self):
        client = BridgeClient(ProjectLocator(str(self.root)))
        ctx = client.project_context()
        original = self.page.read_bytes()
        plan = repair(client, ctx, True, None)
        self.assertEqual(plan["slots"][0]["new"], "图标/红 药水.png")
        result = repair(client, ctx, False, plan["planId"])
        self.assertEqual((Path(result["backup"]) / self.page.relative_to(self.root)).read_bytes(), original)
        self.assertIn('fileName="图标/红 药水.png"', self.page.read_text(encoding="utf-8"))
        self.assertFalse(ResourceIndex(self.root).stale)

    def test_untrusted_manifest_stays_strict(self):
        for value in ("../escape", "/absolute", "D:relative", "x:stream", r"..\file", r"\\host\share\file"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                safe_child(self.pkg, value)
        manifest = self.pkg / "package.xml"
        manifest.write_text(manifest.read_text(encoding="utf-8").replace("/图标/", "/../"), encoding="utf-8")
        with self.assertRaises(ValueError):
            ResourceIndex(self.root)

    def test_local_adapter_windows_separators_and_escapes(self):
        self.assertEqual(workflows.local_file(self.workspace, r"Game UI 中文\界面.fairy"), self.project)
        for path in (
            r"..\outside.py",
            r"scripts\..\other.py",
            r"C:\tasks\check.py",
            r"\\server\share\check.py",
            r"\check.py",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                workflows.local_file(self.workspace, path)

    def test_installer_preview_apply_repeat(self):
        plugin = self.root / "plugins" / "agent-bridge"
        cmd = [sys.executable, str(ROOT / "scripts/sync_to_project.py"), "--project", str(self.project)]
        for args, expected in [([], False), (["--apply"], True), (["--apply"], True)]:
            result = subprocess.run(
                cmd + args,
                capture_output=True,
                encoding="utf-8",
                env={**os.environ, "PYTHONUTF8": "1"},
                check=True,
            )
            self.assertEqual(plugin.is_dir(), expected)
            self.assertIn(str(self.root), result.stdout)
        self.assertIn("create=0, update=0", result.stdout)
        self.assertEqual(
            json.loads((plugin / "package.json").read_text(encoding="utf-8"))["version"], __version__
        )
        self.assertEqual((plugin / "main.js").read_bytes(), (ROOT / "plugin/main.js").read_bytes())

    def test_windows_missing_heartbeat_never_launches_editor(self):
        client = BridgeClient(ProjectLocator(str(self.root)))
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(client.launcher, "wake") as wake,
            patch.object(time, "monotonic", side_effect=[0, 3, 3, 9]),
            self.assertRaises(BridgeError),
        ):
            client.ensure_ready()
        wake.assert_not_called()

    def test_windows_stale_heartbeat_recovers_without_launch(self):
        client = BridgeClient(ProjectLocator(str(self.root)))
        fresh = {"timestamp": "2099-01-01T00:00:00Z"}
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(client.launcher, "wake") as wake,
            patch.object(client, "read_status", side_effect=[{"timestamp": "2000-01-01T00:00:00Z"}, fresh]),
            patch.object(client, "_validate_status") as validate,
        ):
            self.assertIs(client.ensure_ready(), fresh)
        validate.assert_called_once_with(fresh)
        wake.assert_not_called()

    def test_windows_slow_request_does_not_launch_or_retry(self):
        client = BridgeClient(ProjectLocator(str(self.root)), timeout=2, timeout_grace=0)
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(client.launcher, "wake") as wake,
            patch.object(client, "ensure_ready", return_value={}),
            patch.object(os, "replace", wraps=os.replace) as enqueue,
            patch.object(time, "monotonic", side_effect=[0, 0, 1.1, 1.1, 3, 3, 3]),
            patch.object(time, "sleep"),
            self.assertRaises(TimeoutError),
        ):
            client.call_raw("ping")
        wake.assert_not_called()
        enqueue.assert_called_once()

    def test_mac_keeps_automatic_wake(self):
        client = BridgeClient(ProjectLocator(str(self.root)))
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(client.launcher, "wake") as wake,
            patch.object(time, "monotonic", side_effect=[0, 3, 3, 9]),
            self.assertRaises(BridgeError),
        ):
            client.ensure_ready()
        self.assertEqual(wake.call_count, 2)
        wake.assert_called_with(self.project, open_project=True)

    def test_windows_wake_passes_executable_and_project_as_separate_arguments(self):
        exe = self.workspace / "Editor Tools" / "FairyGUI-Editor.exe"
        exe.parent.mkdir()
        exe.touch()
        with patch.object(sys, "platform", "win32"), patch("subprocess.Popen") as launch:
            self.assertTrue(EditorLauncher(str(exe)).wake(self.project, open_project=True))
        self.assertEqual(launch.call_args.args[0], [str(exe), str(self.project)])

    def test_windows_picker_uses_utf8_for_non_ascii_paths(self):
        with (
            patch.object(sync_to_project.platform, "system", return_value="Windows"),
            patch.object(sync_to_project.shutil, "which", return_value="powershell.exe"),
            patch.object(sync_to_project.subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess([], 0, stdout=str(self.root) + "\r\n")
            self.assertEqual(sync_to_project.choose_project_directory(), self.root)
            self.assertIn("UTF8Encoding", run.call_args.args[0][-1])
            self.assertEqual(run.call_args.kwargs["encoding"], "utf-8-sig")
