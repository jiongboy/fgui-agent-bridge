import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from mcp.shared.memory import create_connected_server_and_client_session

from fairygui_agent import adaptation
from fairygui_agent import mcp_server as server
from fairygui_agent.bridge_client import BridgeCommandError
from fairygui_agent.project_locator import ProjectLocator


class AdaptationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "Game.fairy").touch()
        self.page = self.root / "assets/UI/Home.xml"
        self.page.parent.mkdir(parents=True)
        self.settings = self.root / "settings/Adaptation.json"
        self.settings.parent.mkdir()
        self.page.write_text(
            '<component size="800,400"><displayList>'
            '<component id="a" name="body"><relation target="" sidePair="center-center,height-height"/></component>'
            '<component id="b" name="footer"><relation target="" sidePair=""/></component>'
            "</displayList></component>"
        )
        self.state = {
            "file": str(self.page),
            "url": "ui://test",
            "modified": False,
            "branch": "",
            "width": 800,
            "height": 400,
            "settingsStamp": None,
            "settings": {
                "scaleMode": "ConstantPixelSize",
                "screenMathMode": "MatchWidthOrHeight",
                "designResolutionX": 0,
                "designResolutionY": 0,
                "devices": [],
            },
        }
        self.doc = {"url": "ui://test", "packageName": "UI", "itemName": "Home", "itemPath": "/01_页面/"}
        self.views = [
            {
                "device": [w, h],
                "size": [w, h],
                "bounds": [["a", (w - 800) / 2, 0, 800, h - 50], ["b", (w - 800) / 2, h - 50, 800, 50]],
            }
            for w, h in [(800, 400), (800, 500), (1067, 400), (800, 400)]
        ]
        self.client = Mock()
        self.snapshot = {"state": self.state, "views": self.views}
        self.client.call.return_value = self.snapshot
        for attr, value in [("_locator", ProjectLocator(str(self.root))), ("_client", self.client)]:
            guard = patch.object(server, attr, value)
            guard.start()
            self.addCleanup(guard.stop)

    def configure(self):
        settings = self.state["settings"]
        changes, devices = adaptation.settings_plan(self.state)
        settings.update(**changes, devices=settings["devices"] + devices)
        self.settings.write_text(json.dumps(settings))

    def bind(self, pair="center-center,bottom-bottom"):
        self.page.write_text(self.page.read_text().replace('sidePair=""', f'sidePair="{pair}"'))

    async def test_preview_apply_and_idempotence_over_mcp(self):
        self.state["settings"]["devices"] = [{"name": "My device", "resolutionX": 960, "resolutionY": 540}]
        original = self.page.read_bytes()

        def call(action, params=None):
            if action == "apply_adaptation":
                self.assertEqual([b["id"] for b in params["bindings"]], ["b"])
                self.configure()
                self.bind()
            return deepcopy(self.snapshot)

        self.client.call.side_effect = call
        async with create_connected_server_and_client_session(server.mcp) as c:

            async def run(**args):
                result = await c.call_tool("fgui_configure_adaptation", args)
                self.assertFalse(result.isError, result.content)
                return result.structuredContent

            plan = await run()
            self.assertFalse(plan["passed"])
            self.assertFalse(self.settings.exists())
            self.assertEqual(plan["design"], [800, 400])
            self.assertEqual(len(plan["addDevices"]), 3)
            verified = await run(dry_run=False, plan_hash=plan["planHash"])
            self.assertTrue(verified["passed"])
            self.assertFalse(verified["runtimeVerified"])
            self.assertEqual(verified["settings"]["devices"][0]["name"], "My device")
            self.assertEqual((Path(verified["backup"]) / "page.xml").read_bytes(), original)
            self.assertFalse((await run(dry_run=False, plan_hash=verified["planHash"]))["applied"])

    def test_preserves_manual_bindings_and_catches_gaps_and_drift(self):
        self.configure()
        self.bind("top-top")
        self.views[1]["bounds"][0][4] = 330
        self.views[1]["bounds"][1][2] = 350
        self.views[-1]["bounds"][0][1] = 5
        plan = server.fgui_check_adaptation()
        self.assertFalse(plan["passed"])
        self.assertEqual(plan["bindings"], [])
        codes = {e["code"] for v in plan["previews"] for e in v["issues"]}
        self.assertTrue({"sectionGap", "anchorMismatch", "resetDrift"} <= codes)

    def test_unknown_nodes_images_and_broken_targets(self):
        self.page.write_text(
            '<component size="800,400"><displayList><image name="bg" id="a"/><component id="b" name="unclassified"/></displayList></component>'
        )
        result = server.fgui_check_adaptation()
        self.assertEqual([e["code"] for e in result["issues"]], ["confirmStretch", "chooseRole"])
        plan = server.fgui_configure_adaptation(roles={"a": "fill", "b": "bottom"})
        self.assertEqual(len(plan["bindings"]), 2)
        self.assertEqual(plan["previews"][0]["issues"][0]["code"], "uncoveredBackground")
        self.page.write_text(
            self.page.read_text().replace(
                'name="bg" id="a"/>', 'name="bg" id="a"><relation target="bad" sidePair="top-top"/></image>'
            )
        )
        self.assertEqual(server.fgui_check_adaptation()["issues"][0]["code"], "invalidTarget")
        for roles in [{"wrong": "top"}, {"a": "invalid"}]:
            with self.assertRaises(ValueError):
                server.fgui_check_adaptation(roles)

    def test_stale_plan_and_unsafe_documents_are_rejected(self):
        plan = server.fgui_check_adaptation()
        self.page.write_text(self.page.read_text() + "\n")
        with self.assertRaisesRegex(ValueError, "计划"):
            server.fgui_configure_adaptation(dry_run=False, plan_hash=plan["planHash"])
        for key, value in [("modified", True), ("branch", "demo"), ("file", str(self.root / "Game.fairy"))]:
            with patch.dict(self.state, {key: value}), self.assertRaises(ValueError):
                server.fgui_check_adaptation()
        self.settings.write_text('{"scaleMode":"unexpected"}')
        with self.assertRaisesRegex(ValueError, "磁盘"):
            server.fgui_check_adaptation()
        self.assertEqual({c.args[0] for c in self.client.call.call_args_list}, {"get_adaptation"})

    def test_failed_write_keeps_backup(self):
        plan = server.fgui_check_adaptation()
        with self.assertRaises(BridgeCommandError) as caught:
            server.fgui_configure_adaptation(dry_run=False, plan_hash=plan["planHash"])
        self.assertTrue((Path(caught.exception.details["backup"]) / "page.xml").exists())

    def test_auto_check_on_pages_only(self):
        self.client.call.side_effect = [{"document": self.doc}, self.snapshot]
        self.assertFalse(server.fgui_verify_document()["adaptation"]["passed"])
        self.client.call.side_effect = [
            dict(self.doc, itemPath="/", itemName="Popup"),
            dict(self.doc, itemName="MainScreen", modified=True),
        ]
        self.assertNotIn("adaptation", server.fgui_save_document())
        self.assertTrue(server.fgui_verify_document()["adaptation"]["skipped"])
