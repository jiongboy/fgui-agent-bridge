import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mcp.shared.memory import create_connected_server_and_client_session

from fairygui_agent import mcp_server as server
from fairygui_agent.bridge_client import BridgeCommandError
from fairygui_agent.project_locator import ProjectLocator


def item(name, kind="component", path="/", uid="a"):
    return {"name": name, "path": path, "type": kind, "url": "ui://pkg" + uid}


class FolderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "test.fairy").touch()
        self.config = root / "fgui-folders.json"
        self.config.write_text(
            json.dumps(
                {
                    "Game": {
                        "pages": ["Lobby"],
                        "modules": {
                            "04_背包/通用": ["Item"],
                            "04_背包/药水": ["ItemPotion"],
                            "05_底部": ["Confirm"],
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        self.client = Mock()
        self.client.call.return_value = {}
        for name, obj in [("_locator", ProjectLocator(str(root))), ("_client", self.client)]:
            override = patch.object(server, name, obj)
            override.start()
            self.addCleanup(override.stop)

    def test_creation(self):
        for name in ["Lobby", "BagScreen", "InventoryPage", "设置页面"]:
            server.fgui_create_component("Game", name)
            self.assertEqual(self.client.call.call_args.args[1]["folderPath"], "/01_页面/")
        server.fgui_create_component("Game", "Lobby", is_page=False, module="07_大厅")
        self.assertEqual(self.client.call.call_args.args[1]["folderPath"], "/02_组件/07_大厅/")
        server.fgui_create_component("Game", "Welcome", is_page=True)
        self.assertEqual(self.client.call.call_args.args[1]["folderPath"], "/01_页面/")
        server.fgui_create_button("Game", "ConfirmButton")
        self.assertEqual(self.client.call.call_args.args[1]["folderPath"], "/02_组件/05_底部/")
        server.fgui_import_image("Game", "ConfirmButtonFace.png")
        self.assertEqual(self.client.call.call_args.args[1]["folderPath"], "/03_图片/05_底部/")
        server.fgui_import_image("Game", "source.png", resource_name="itempotion.png")
        self.assertEqual(self.client.call.call_args.args[1]["folderPath"], "/03_图片/04_背包/药水/")
        server.fgui_import_image("Other", "ConfirmButtonFace.png")
        self.assertEqual(self.client.call.call_args.args[1]["folderPath"], "/03_图片/00_通用/")

    def test_overrides_and_validation(self):
        server.fgui_create_button("Game", "Confirm", folder_path="/", module="05_底部")
        self.assertEqual(self.client.call.call_args.args[1]["folderPath"], "/")
        server.fgui_import_image("Game", "Confirm.png", folder_path="/legacy/")
        self.assertEqual(self.client.call.call_args.args[1]["folderPath"], "/legacy/")
        for module in ["../outside", "a//b", "a/:branch", "/root", ""]:
            with self.assertRaises(ValueError):
                server.fgui_create_component("Game", "Confirm", module=module)
        self.config.write_text('{"Game":{"modules":{"../bad":["Confirm"]}}}', encoding="utf-8")
        with self.assertRaises(ValueError):
            server.fgui_create_component("Game", "Confirm")
        self.assertEqual(self.client.call.call_count, 2)

    def test_existing_image_replacement(self):
        existing = item("Confirm", "image", "/legacy/")
        self.client.call.return_value = {"items": [existing]}
        server.fgui_import_image("Game", "Confirm.png", conflict_policy="replace")
        self.assertEqual(self.client.call.call_args.args[1]["folderPath"], "/legacy/")
        self.client.call.return_value = {"items": [existing, item("Confirm", "image")]}
        with self.assertRaises(ValueError):
            server.fgui_import_image("Game", "Confirm.png", conflict_policy="replace")
        self.assertEqual(self.client.call.call_args.args[0], "list_items")

    def fixture(self, count=2):
        import xml.etree.ElementTree as ET
        from datetime import datetime, timezone

        root = self.config.parent
        (root / "test.fairy").write_text('<projectDescription type="CocosCreator"/>')
        pkg = root / "assets/Game"
        pkg.mkdir(parents=True)
        self.pkg = pkg
        self.client.read_status.return_value = dict(
            project=dict(basePath=str(root)), timestamp=datetime.now(timezone.utc).isoformat()
        )
        self.listing = dict(
            package=dict(id="pkg", basePath=str(pkg)),
            openDocuments=dict(supported=True, documents=[]),
            items=[],
        )
        self.manifest = ET.fromstring('<packageDescription id="pkg"><resources/></packageDescription>')
        self.moves = 0
        self.fail = None
        for i in range(count):
            name = "Lobby" if i == 0 else f"Confirm{i}"
            uid = str(i)
            self.listing["items"].append(item(name, uid=uid))
            ET.SubElement(self.manifest[0], "component", id=uid, name=name + ".xml", path="/")
            (pkg / (name + ".xml")).write_text(
                "<component><displayList>"
                + ('<component id="node" name="confirm" src="1" fileName="Confirm1.xml"/>' if i == 0 else "")
                + "</displayList></component>"
            )

        def save():
            ET.ElementTree(self.manifest).write(pkg / "package.xml", encoding="utf-8")

        save()

        def call(action, args):
            if action == "list_items":
                return self.listing
            self.assertEqual(action, "move_package_item")
            self.moves += 1
            i = int(args["url"][8:])
            obj = self.listing["items"][i]
            folder = args["folderPath"]
            dest = pkg / folder.strip("/")
            dest.mkdir(parents=True, exist_ok=True)
            (pkg / (obj["name"] + ".xml")).rename(dest / (obj["name"] + ".xml"))
            self.manifest[0][i].set("path", folder)
            obj["path"] = folder
            save()
            if self.moves == self.fail:
                raise TimeoutError("lost reply")
            return {}

        self.client.call.side_effect = call

    async def test_mcp_preview_and_apply(self):
        self.fixture()
        async with create_connected_server_and_client_session(server.mcp) as session:
            r = await session.call_tool(
                "fgui_resolve_folder",
                dict(package_name="Game", resource_type="image", resource_name="ConfirmIcon"),
            )
            self.assertEqual(r.structuredContent["folderPath"], "/03_图片/05_底部/")
            self.client.call.assert_not_called()
            p = await session.call_tool("fgui_organize_package", dict(package_name="Game"))
            self.assertEqual(p.structuredContent["checkedCount"], 2)
            self.assertEqual(self.moves, 0)
            args = dict(
                package_name="Game", dry_run=False, plan_id=p.structuredContent["planId"], request_id="abc"
            )
            a = await session.call_tool("fgui_organize_package", args)
            self.assertEqual(a.structuredContent["movedCount"], 2)
            self.assertTrue((Path(a.structuredContent["backup"]) / "assets/Game/Lobby.xml").exists())
            self.assertEqual(a.structuredContent["staleFileNameSlots"][0]["nodeId"], "node")
            self.assertTrue(
                (await session.call_tool("fgui_organize_package", args)).structuredContent["replay"]
            )
            self.assertEqual(self.moves, 2)
            self.client.read_status.return_value = None
            preview = server.fgui_repair_filenames()
            self.assertEqual(preview["documents"], 1)
            server.fgui_repair_filenames(False, preview["planId"])
            self.assertEqual(server.fgui_repair_filenames()["documents"], 0)
            self.assertIn("02_组件/05_底部/Confirm1.xml", (self.pkg / "01_页面/Lobby.xml").read_text())

    def test_conflict_and_branch_do_not_move(self):
        self.fixture()
        self.listing["items"].append(item("Lobby", path="/01_页面/"))
        with self.assertRaises(BridgeCommandError) as err:
            server.fgui_organize_package("Game", False, plan_id="a", request_id="b")
        self.assertEqual(err.exception.code, "conflict")
        self.listing["activeBranch"] = "de"
        with self.assertRaises(ValueError):
            server.fgui_organize_package("Game")
        self.assertEqual(self.moves, 0)

    def test_partial_failure_reports_completed_moves(self):
        self.fixture(12)
        self.fail = 10
        args = dict(dry_run=False, plan_id=server.fgui_organize_package("Game")["planId"], request_id="ten")
        with self.assertRaises(BridgeCommandError) as err:
            server.fgui_organize_package("Game", **args)
        self.assertEqual(err.exception.details["movedCount"], 9)
        self.assertEqual(err.exception.details["failedMove"]["url"], "ui://pkg9")
        with self.assertRaises(ValueError):
            server.fgui_organize_package("Game", **args)
        result = server.fgui_organize_package("Game", resume=True, **args)
        self.assertEqual(result["movedCount"], 12)
        self.assertEqual(self.moves, 12)

    def test_stale_dirty_and_wrong_project(self):
        self.fixture()
        args = dict(dry_run=False, plan_id=server.fgui_organize_package("Game")["planId"], request_id="guard")
        self.listing["openDocuments"]["documents"] = [dict(modified=True)]
        with self.assertRaises(ValueError):
            server.fgui_organize_package("Game", **args)
        self.listing["openDocuments"]["documents"] = []
        (self.pkg / "Confirm1.xml").write_text('<component size="90,90"/>')
        with self.assertRaises(BridgeCommandError) as err:
            server.fgui_organize_package("Game", **args)
        self.assertEqual(err.exception.code, "stale_plan")
        self.client.read_status.return_value["project"]["basePath"] = "/elsewhere"
        with self.assertRaises(ValueError):
            server.fgui_organize_package("Game")
        self.assertEqual(self.moves, 0)

    def test_engine_scope_and_alias(self):
        self.fixture()
        self.config.with_name("fgui-aliases.json").write_text('{"Game":{"Confirm1":"确认按钮"}}')
        self.assertEqual(server.fgui_platform_capabilities()["projectType"], "CocosCreator")
        with patch.object(server.workflows, "run_preset") as run:
            self.assertEqual(server.fgui_verify_screen()["reason"], "unsupported_engine")
            self.assertEqual(server.fgui_verify_screen("Unity")["reason"], "engine_mismatch")
            run.assert_not_called()
        item = server.fgui_locate_resource("确认按钮")["matches"][0]
        self.assertEqual(item["instances"][0]["instancePath"], "confirm")
        self.assertEqual(server.fgui_locate_resource(item["url"])["total"], 1)

    def test_preview_image_guards(self):
        import base64

        for rgba in [b"\0" * 4, b"\x01"]:
            self.client.call.return_value = dict(canvas=[1, 1], rgba=base64.b64encode(rgba).decode())
            r = server.fgui_get_layout_snapshot(include_image=True)
            self.assertFalse(json.loads(r[0].text)["previewAvailable"])
        self.client.call.return_value = dict(canvas=[1, 1], rgba="/////w==")
        r = server.fgui_get_layout_snapshot(include_image=True)
        self.assertTrue(base64.b64decode(r[1].data).startswith(b"\x89PNG"))
        self.assertFalse(json.loads(r[0].text)["runtimeVerified"])

    def test_reuse_identical_does_not_import(self):
        self.fixture()
        import xml.etree.ElementTree as ET

        source = self.pkg / "Icon.png"
        source.write_bytes(b"same bytes")
        for key in ("first", "second"):
            path = self.pkg / (key + ".png")
            path.write_bytes(source.read_bytes())
            ET.SubElement(self.manifest[0], "image", id=key, name=path.name, path="/", exported="true")
            ET.ElementTree(self.manifest).write(self.pkg / "package.xml", encoding="utf-8")
            self.listing["items"].append(dict(url="ui://pkg" + key, type="image", file=str(path)))
            if key == "first":
                result = server.fgui_import_image("Game", str(source), reuse_identical=True)
                self.assertEqual(result["operation"], "reused")
                self.assertFalse(result["wroteFiles"])
            else:
                with self.assertRaises(ValueError):
                    server.fgui_import_image("Game", str(source), reuse_identical=True)
        self.assertEqual([c.args[0] for c in self.client.call.call_args_list], ["list_items", "list_items"])

    def test_runtime_and_design_require_their_own_scripts(self):
        self.fixture()
        root = self.config.parent.resolve()
        config = root / server.workflows.CONFIG
        config.write_text(
            json.dumps(
                {
                    "project": "test.fairy",
                    "engine": "CocosCreator",
                    "verify": {
                        "script": "check.py",
                        "requires": ["input.txt"],
                        "platform": "darwin",
                        "target": "Preview",
                    },
                    "design": {"script": "layout.py"},
                }
            )
        )
        with (
            patch.object(server, "_workflow_root", root),
            patch.object(server.workflows.sys, "platform", "darwin"),
        ):
            self.assertEqual(server.fgui_verify_screen()["reason"], "preset_unavailable")
            with self.assertRaisesRegex(ValueError, "未绑定"):
                server.fgui_apply_design()
            (root / "check.py").write_text(
                'import json,sys\nprint(json.dumps(dict(engine="CocosCreator",target="Preview",exitCode=0,passed=True,built="--build" in sys.argv)))'
            )
            (root / "input.txt").touch()
            caps = server.fgui_platform_capabilities()
            self.assertTrue(caps["runtime"]["CocosCreator"]["available"])
            self.assertFalse(caps["runtime"]["Unity"]["available"])
            self.assertIsNone(caps["designPreset"])
            result = server.fgui_verify_screen(build=True)
            self.assertTrue(result["passed"] and result["executed"] and result["built"])
            (root / "layout.py").write_text(
                'import json,sys\nprint(json.dumps(dict(dryRun=len(sys.argv)==1,planId="a"*64)))'
            )
            self.assertTrue(server.fgui_apply_design()["dryRun"])
            self.client.read_status.return_value = {}
            self.assertFalse(server.fgui_apply_design(False, "a" * 64)["dryRun"])
            (root / "input.txt").unlink()
            (root / "input.txt").symlink_to(root / "test.fairy")
            with self.assertRaisesRegex(ValueError, "符号链接"):
                server.fgui_verify_screen()

    def test_adapter_opt_in_scope_and_paths(self):
        self.fixture()
        root = self.config.parent.resolve()
        config = root / server.workflows.CONFIG
        spec = {"project": "test.fairy", "engine": "CocosCreator", "design": {"script": "task.py"}}
        (root / "task.py").touch()
        config.write_text(json.dumps(spec))
        with patch.object(server, "_workflow_root", None):
            self.assertIsNone(server.fgui_platform_capabilities()["designPreset"])
        with (
            patch.object(server, "_workflow_root", root),
            patch.object(server.workflows.subprocess, "run") as run,
        ):
            for change in [{"engine": "Unity"}, {"project": "other.fairy"}]:
                config.write_text(json.dumps({**spec, **change}))
                with self.assertRaises(ValueError):
                    server.fgui_apply_design()
            for path in ["../outside.py", str(root / "task.py"), "C:/bad.py", "bad.sh"]:
                config.write_text(json.dumps({**spec, "design": {"script": path}}))
                with self.assertRaises(ValueError):
                    server.fgui_apply_design()
            run.assert_not_called()

    def test_incorrect_verification_evidence_never_passes(self):
        self.fixture()
        root = self.config.parent.resolve()
        script = root / "verify.py"
        script.touch()
        config = root / server.workflows.CONFIG
        config.write_text(
            json.dumps(
                {
                    "project": "test.fairy",
                    "engine": "CocosCreator",
                    "verify": {"script": "verify.py", "target": "web", "platform": "linux"},
                }
            )
        )
        with (
            patch.object(server, "_workflow_root", root),
            patch.object(server.workflows.subprocess, "run") as run,
            patch.object(server.workflows.sys, "platform", "linux"),
        ):
            data = {"engine": "CocosCreator", "target": "web", "passed": True}
            run.return_value.returncode = 0
            for change in [{"engine": "Unity"}, {"target": "device"}]:
                run.return_value.stdout = json.dumps({**data, **change, "exitCode": 0})
                with self.assertRaisesRegex(ValueError, "不符"):
                    server.fgui_verify_screen()
            for code in [None, False, 1]:
                run.return_value.stdout = json.dumps({**data, "exitCode": code})
                self.assertFalse(server.fgui_verify_screen()["passed"])
            with patch.object(server.workflows.sys, "platform", "darwin"):
                self.assertEqual(server.fgui_verify_screen()["reason"], "preset_unavailable")
