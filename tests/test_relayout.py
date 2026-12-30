import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import relayout as r


def app(bid):
    return {"bundleIdentifier": bid, "displayName": bid}


def folder(name, *items):
    return {"listType": "folder", "displayName": name, "iconLists": [list(items)]}


def config(**options):
    return {"pages": [], "folders": {}, **options}


class LayoutTests(unittest.TestCase):
    def test_explicit_catch_alls(self):
        names = ["Web Clips", "Other", "Offloaded"]
        clip = {"webClipURL": "https://example.org"}
        placeholder = {"displayIdentifier": "old"}
        result, _, total = r.build([[], [app("a"), placeholder, clip]], config(pages=[names]), {})
        self.assertEqual(result, [[], [folder("Web Clips", clip), folder("Other", app("a")),
                                       folder("Offloaded", placeholder)]])
        self.assertEqual(total, 3)

    def test_custom_shared_catch_all(self):
        layout = config(other_folder="Extra", offloaded_folder="Extra", folders={"Extra": ["a"]})
        result, _, total = r.build([[], [app("a"), {}]], layout, {})
        self.assertEqual(result, [[], [folder("Extra", app("a"), {})]])
        self.assertEqual(total, 2)

    def test_dock_folder_and_anonymous_icons(self):
        dock = [folder("Dock", app("d"), {"displayIdentifier": "e"})]
        clips = [{"webClipURL": url} for url in ("z", "a", "a")]
        state = [dock, [folder("Old", *clips), {}, {}, app("d"), app("e"), app("f")]]
        result, folders, total = r.build(state, config(loose=["d", "e"]), {})
        self.assertEqual(result, [dock, [folder("Other", app("f")), folder("Offloaded", {}, {}),
                                         folder("Web Clips", *clips)]])
        self.assertEqual(folders["Web Clips"], clips)
        self.assertEqual(total, 6)
        self.assertEqual(r.count_icons(state), 8)
        self.assertEqual(r.count_icons(result), 8)

    def test_web_clip_identity_across_dock_and_pages(self):
        first = dict(app("shared"), displayIdentifier="one", webClipURL="https://a.example")
        second = dict(first, displayIdentifier="two")
        third = dict(first, webClipURL="https://b.example")
        state = [[first], [first.copy(), second, third, second.copy(), app("shared")]]
        result, folders, total = r.build(state, config(), {})
        self.assertEqual(folders["Web Clips"], [second, third])
        self.assertEqual(folders["Other"], [app("shared")])
        self.assertEqual(total, 3)
        self.assertEqual(r.count_icons(state), 4)
        self.assertEqual(r.count_icons(result), 4)

    def test_blank_identifiers(self):
        blank = {"bundleIdentifier": " \t", "displayIdentifier": " "}
        fallback = dict(blank, displayIdentifier="known")
        self.assertIsNone(r.icon_id(blank))
        self.assertIsNone(r.icon_id({"bundleIdentifier": "", "displayIdentifier": ""}))
        self.assertEqual(r.icon_id(fallback), "known")
        state = [[blank], [blank.copy(), blank.copy(), fallback, fallback.copy()]]
        result, folders, total = r.build(state, config(), {})
        self.assertEqual(folders["Offloaded"], [blank, blank, fallback])
        self.assertEqual(total, 3)
        self.assertEqual(r.count_icons(state), 4)
        self.assertEqual(r.count_icons(result), 4)

    def test_loose_order_deduplication_and_named_copy(self):
        state = [[app("d")], [app("a"), {"bundleIdentifier": "b"}, app("d"), app("b"), app("a")]]
        layout = config(loose=["missing", "d", "b", "a", "b", "d"])
        result, _, total = r.build(state, layout, {})
        self.assertEqual(result, [[app("d")], [app("b"), app("a")]])
        self.assertEqual(total, 2)

    def test_full_page_spills_catch_alls(self):
        names = [str(n) for n in range(24)]
        layout = config(pages=[names], folders={name: [name] for name in names})
        state = [[], [app(name) for name in names] + [app("extra"), {}]]
        result, _, total = r.build(state, layout, {})
        self.assertEqual(result[1:], [[folder(n, app(n)) for n in names],
                                      [folder("Other", app("extra")), folder("Offloaded", {})]])
        self.assertEqual(total, 26)

    def test_configured_page_overflow(self):
        names = [str(n) for n in range(25)]
        layout = config(pages=[names], folders={name: [name] for name in names})
        with self.assertRaisesRegex(SystemExit, "25 items.*24"):
            r.build([[], [app(name) for name in names]], layout, {})

    def test_empty_pages_and_sparse_merge(self):
        names = [str(n) for n in range(30)]
        layout = config(pages=[[], names, ["unused"], []], folders={"0": ["a"]}, loose=["b"])
        for loose in ([], [app("b")]):
            with self.subTest(loose=loose):
                result, _, _ = r.build([[], loose + [app("a")]], layout, {})
                self.assertEqual(result, [[], loose + [folder("0", app("a"))]])
        self.assertEqual(r.build([[], []], layout, {})[0], [[]])

    def test_malformed_launch_values_sort_as_zero(self):
        usage = {"a": None, "b": "bad", "c": [], "d": {"launch": True},
                 "e": {"launch": None}, "f": {"launch": "7"}, "g": {},
                 "i": {"launch": 0.5}, "j": {"launch": 5}, "k": {"launch": {}}}
        state = [[], [app(n) for n in "kjihgfedcba"]]
        result, folders, _ = r.build(state, config(), usage)
        self.assertEqual(folders["Other"], [app(n) for n in "jiabcdefghk"])
        self.assertEqual(list(map(len, result[1][0]["iconLists"])), [9, 2])
        with self.assertRaisesRegex(SystemExit, "usage"):
            r.build(state, config(), [])

    def test_nonfinite_launch_counts_sort_as_zero(self):
        usage = {key: {"launch": value} for key, value in
                 zip("abcde", (float("nan"), float("inf"), float("-inf"), 1, -1))}
        _, folders, _ = r.build([[], [app(n) for n in "edcba"]], config(), usage)
        self.assertEqual(folders["Other"], [app(n) for n in "dabce"])

    def test_example_layout(self):
        layout = r.load_json(Path(r.HERE) / "layout.example.json")
        dock = [app("com.apple.mobilephone")]
        widget = {"gridSize": {"width": 2}, "displayName": "Clock"}
        sms, chat, maps, extra = map(app, ("com.apple.MobileSMS", "com.openai.chat",
                                           "com.apple.Maps", "unknown"))
        state = [dock, [widget, chat, extra], [folder("Old", maps, sms)]]
        result, _, total = r.build(state, layout, {})
        self.assertEqual(result, [dock, [widget], [folder("Social", sms), folder("AI", chat),
                                                   folder("Travel", maps), folder("Other", extra)]])
        self.assertEqual(total, 4)
        self.assertEqual(r.count_icons(result), 5)


class ValidationTests(unittest.TestCase):
    def test_invalid_state(self):
        for invalid in (None, {}, [], [None], [[], {}], [[1]], [["icon"]]):
            with self.subTest(state=invalid), self.assertRaises(SystemExit):
                r.validate_state(invalid)

    def test_invalid_folders_in_dock_and_home(self):
        for fields in ({}, {"gridSize": None, "iconLists": [[]]}, {"iconLists": None},
                       {"iconLists": {}}, {"iconLists": [[], {}]}, {"iconLists": [[], [None]]},
                       {"iconLists": [[app("a")], [folder("Nested")]]}):
            item = dict(fields, listType="folder")
            for state in ([[item]], [[], [app("a"), item]]):
                with self.subTest(state=state), self.assertRaises(SystemExit):
                    r.validate_state(state)

    def test_blank_bundle_ids(self):
        for bid in ("", " \t"):
            for layout in (config(folders={"Other": [bid]}), config(loose=[bid])):
                with self.subTest(layout=layout), self.assertRaises(SystemExit):
                    r.validate_config(layout)

    def test_conflicting_bundle_assignments(self):
        layout = config(pages=[["Tools", "Work"]], folders={"Tools": ["com.test", "com.test"]})
        r.validate_config(layout)
        layout["folders"]["Work"] = ["com.test"]
        with self.assertRaisesRegex(SystemExit, r"com\.test.*Tools.*Work"):
            r.validate_config(layout)

    def test_invalid_config(self):
        for invalid in (None, [], {}, {"pages": []}, {"folders": {}}, config(pages={}),
                        config(pages=["bad"]), config(pages=[[None]]), config(pages=[[" "]]),
                        config(folders=[]), config(folders={"": []}), config(folders={"Other": "a"}),
                        config(folders={"Other": [1]}), config(loose="a"), config(loose=[None]),
                        config(other_folder=""), config(offloaded_folder=None),
                        config(webclips_folder=1), config(usage=False)):
            with self.subTest(layout=invalid), self.assertRaises(SystemExit):
                r.validate_config(invalid)
        r.validate_config(config(usage=None))

    def test_duplicate_folder(self):
        for pages in ([["Tools", "Tools"]], [["Tools"], ["Tools"]]):
            with self.subTest(pages=pages), self.assertRaisesRegex(SystemExit, "duplicate.*Tools"):
                r.build([[]], config(pages=pages), {})

    def test_unlisted_folders(self):
        with self.assertRaisesRegex(SystemExit, "pages.*AI.*Tools"):
            r.build([[]], config(folders={"Tools": [], "AI": ["a"]}), {})


class JsonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_load_errors_include_path(self):
        path = self.root / "bad.json"
        for content in (None, b"{", b"\xff"):
            if content is not None:
                path.write_bytes(content)
            with self.subTest(content=content), self.assertRaises(SystemExit) as error:
                r.load_json(path)
            self.assertIn(str(path), str(error.exception))

    def test_atomic_save(self):
        path = self.root / "nested" / "data.json"
        r.save_json(path, ["old"])
        with patch.object(os, "replace", wraps=os.replace) as replace:
            r.save_json(path, ["新"])
        replace.assert_called_once()
        tmp, dest = replace.call_args.args
        self.assertEqual(Path(tmp).parent, path.parent)
        self.assertNotEqual(Path(tmp), path)
        self.assertEqual(Path(dest), path)
        self.assertEqual(r.load_json(path), ["新"])
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_save_failures_preserve_original_and_clean_up(self):
        path = self.root / "data.json"
        path.write_bytes(b"original")
        with patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
            r.save_json(path, ["new"])
        circular = []
        circular.append(circular)
        with self.assertRaises(ValueError):
            r.save_json(path, circular)
        self.assertEqual(path.read_bytes(), b"original")
        self.assertEqual(list(self.root.iterdir()), [path])

    @patch("relayout.time.strftime", return_value="stamp")
    def test_backup_device_suffix(self, _):
        for udid, suffix in (("prefixA1-z_9", "A1-z_9"), ("../\\é!", "______"), ("", "device")):
            with self.subTest(udid=udid):
                path = Path(r.backup_path(self.root, udid, "backup"))
                self.assertEqual(path, self.root / f"homescreen-{suffix}-backup-stamp.json")

    @patch("relayout.time.strftime", return_value="stamp")
    def test_backup_collisions(self, _):
        for suffix in ("", "-1", "-2"):
            path = Path(r.backup_path(self.root, "0123456", "backup"))
            self.assertEqual(path, self.root / f"homescreen-123456-backup-stamp{suffix}.json")
            path.touch()


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.args = SimpleNamespace(udid=None, wireless=False, out=None, save=None,
                                    backup_dir=self.root / "backups", backup=self.root / "old.json",
                                    layout=self.root / "layout.json")
        self.args.layout.write_text(json.dumps(config()), encoding="utf-8")
        self.state = [[], [app("a"), app("b")]]
        self.sb = AsyncMock()
        self.sb.get_icon_state.return_value = self.state
        devices = patch.object(r, "list_devices", return_value=[{"udid": "phone", "via": "USB"}])
        self.devices = devices.start()
        self.addCleanup(devices.stop)
        connection = patch.object(r, "open_springboard")
        self.open = connection.start()
        self.addCleanup(connection.stop)
        self.open.return_value.__aenter__.return_value = self.sb

    async def command(self, name):
        self.args.command = name
        output = io.StringIO()
        with redirect_stdout(output):
            await r.run(self.args)
        return output.getvalue()

    def check_backup(self, tag):
        paths = list(self.args.backup_dir.iterdir())
        self.assertEqual(len(paths), 1)
        self.assertIn(f"-{tag}-", paths[0].name)
        self.assertEqual(r.load_json(paths[0]), self.state)
        return paths[0]

    def check_no_contact(self):
        self.devices.assert_not_called()
        self.open.assert_not_called()
        self.assertFalse(self.args.backup_dir.exists())

    async def test_devices(self):
        self.assertIn("phone USB", await self.command("devices"))
        self.devices.assert_awaited_once_with(False)
        self.open.assert_not_called()

    async def test_backup(self):
        self.assertIn("icons: 2", await self.command("backup"))
        self.open.assert_called_once_with("phone", False)
        self.check_backup("backup")
        self.sb.set_icon_state.assert_not_awaited()

    async def test_invalid_device_state_prevents_backup_and_restore(self):
        r.save_json(self.args.backup, self.state)
        self.sb.get_icon_state.return_value = [[folder("Bad", None)]]
        for command in ("backup", "restore"):
            with self.subTest(command=command), patch.object(r, "save_json") as save:
                with self.assertRaises(SystemExit):
                    await self.command(command)
                save.assert_not_called()
                self.sb.set_icon_state.assert_not_called()
                self.assertFalse(self.args.backup_dir.exists())

    async def test_plan_relative_usage_and_save(self):
        r.save_json(self.args.layout, config(usage="usage.json"))
        r.save_json(self.root / "usage.json", {"b": {"launch": 3}, "a": None})
        self.args.save = self.root / "plan.json"
        self.assertIn("plan only", await self.command("plan"))
        self.assertEqual(r.load_json(self.args.save), [[], [folder("Other", app("b"), app("a"))]])
        self.sb.set_icon_state.assert_not_awaited()
        self.assertFalse(self.args.backup_dir.exists())

    async def test_apply(self):
        expected = [[], [folder("Other", app("a"), app("b"))]]
        self.sb.get_icon_state.side_effect = [self.state, expected]
        self.sb.set_icon_state.side_effect = lambda _: self.check_backup("before-apply")
        output = await self.command("apply")
        self.sb.set_icon_state.assert_awaited_once_with(expected)
        self.assertIn("before: 2, after: 2", output)
        self.assertNotIn("warning", output)

    async def test_apply_count_warning(self):
        self.sb.get_icon_state.side_effect = [self.state, [[], [app("a")]]]
        output = await self.command("apply")
        path = self.check_backup("before-apply")
        self.assertIn("warning: icon count changed", output)
        self.assertIn(f"restore {path}", output)

    async def test_restore(self):
        saved = [[app("d")], [app("c")]]
        r.save_json(self.args.backup, saved)
        self.sb.get_icon_state.side_effect = [self.state, saved]
        self.sb.set_icon_state.side_effect = lambda _: self.check_backup("before-restore")
        self.assertIn("icons now: 2", await self.command("restore"))
        self.sb.set_icon_state.assert_awaited_once_with(saved)

    async def test_restore_invalid_input(self):
        for content in (None, "{", json.dumps(config()), "[]", "[[null]]"):
            if content is not None:
                self.args.backup.write_text(content, encoding="utf-8")
            with self.subTest(content=content), self.assertRaises(SystemExit):
                await self.command("restore")
            self.check_no_contact()

    async def test_invalid_layout_or_usage(self):
        for command in ("plan", "apply"):
            for layout, usage in (("{", "{}"), ("{}", "{}"), (json.dumps(config(usage="u")), "[]"),
                                  (json.dumps(config(usage="u")), "{")):
                self.args.layout.write_text(layout, encoding="utf-8")
                (self.root / "u").write_text(usage, encoding="utf-8")
                with self.subTest(command=command, layout=layout, usage=usage), self.assertRaises(SystemExit):
                    await self.command(command)
                self.check_no_contact()


if __name__ == "__main__":
    unittest.main()
