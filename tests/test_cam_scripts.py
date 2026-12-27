"""Harness 配置生成和首页应用的安装、撤回。"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import install_cam_app  # noqa: E402
import make_harness_config  # noqa: E402

EXAMPLE = {
    "foreground": {
        "mode": "audio",
        "protocolVersion": "5",
        "omniMode": "video",
        "voice": "builtin:zh-female-bright",
        "taskPrompt": "默认人设",
        "autoStartSession": False,
        "apiKey": "",
    },
    "tools": {"custom": {"http": [{"name": "set_servo", "url": "http://127.0.0.1:8000/servo"}]}},
    "log": {"level": "info"},
}


class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.example = self.root / "config.example.json"
        self.example.write_text(json.dumps(EXAMPLE), encoding="utf-8")
        # 首页 O5 Harness 的配置：生成前后必须一字不差，且不被读取。
        self.home = self.root / "o5_config.json"
        self.home.write_text('{"foreground": {"taskPrompt": "用户自己的人设"}}', encoding="utf-8")
        self.home.chmod(0)
        self.addCleanup(self.home.chmod, 0o600)
        self.out = self.root / "nomacook_o5_config.json"

    def generate(self) -> dict:
        make_harness_config.generate(ROOT, self.example, self.out)
        return json.loads(self.out.read_text(encoding="utf-8"))

    def test_generated_config(self) -> None:
        config = self.generate()
        front = config["foreground"]
        self.assertIs(front["autoStartSession"], True)
        self.assertEqual(front["mode"], "omni")
        self.assertEqual((front["protocolVersion"], front["omniMode"]), ("5", "video"))
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        prompt = re.search(r"### taskPrompt.*?```text\n(.*?)\n```", readme, re.S).group(1)
        self.assertEqual(front["taskPrompt"], prompt)
        tools = json.loads((ROOT / "schemas" / "cpm-tools.json").read_text())["tools"]["custom"]["http"]
        http = config["tools"]["custom"]["http"]
        self.assertEqual(http[0]["name"], "set_servo")
        self.assertEqual(http[1:], tools)
        self.assertEqual(len(http[1:]), 11)
        self.assertEqual(config["log"], {"level": "info"})

    def test_camera_feeder_points_at_installed_nomacook_feeder(self) -> None:
        self.example.write_text(json.dumps({**EXAMPLE, "device": {"cameraIndex": 0}}), encoding="utf-8")
        config = self.generate()
        self.assertEqual(config["device"], {"cameraIndex": 0, "cameraFeederPath": make_harness_config.FEEDER})
        # 指向安装脚本装好的位置，且仓库里确有这个文件（安装时随 nomacook_page/*.py 一起复制）。
        installed = Path(install_cam_app.APPS) / install_cam_app.APP_ID / "nomacook_page" / "feeder.py"
        self.assertEqual(make_harness_config.FEEDER, str(installed))
        self.assertTrue((ROOT / "cam_app" / "nomacook_page" / "feeder.py").is_file())

    def test_private_and_home_config_untouched(self) -> None:
        before = self.home.stat()
        self.generate()
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o600)
        self.home.chmod(0o600)
        self.assertEqual(self.home.read_text(), '{"foreground": {"taskPrompt": "用户自己的人设"}}')
        self.assertEqual(self.home.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [
            "config.example.json", "nomacook_o5_config.json", "o5_config.json",
        ])

    def test_regenerate_replaces_our_tools_only_once(self) -> None:
        self.generate()
        self.example.write_text(self.out.read_text(), encoding="utf-8")
        config = self.generate()
        names = [tool["name"] for tool in config["tools"]["custom"]["http"]]
        self.assertEqual(len(names), len(set(names)))

    def test_refuses_home_config(self) -> None:
        self.home.chmod(0o600)
        with self.assertRaises(SystemExit):
            make_harness_config.generate(ROOT, self.example, self.home)
        with self.assertRaises(SystemExit):
            make_harness_config.generate(ROOT, self.home, self.out)
        self.assertEqual(self.home.read_text(), '{"foreground": {"taskPrompt": "用户自己的人设"}}')
        self.assertFalse(self.out.exists())

    def test_refuses_example_linked_to_home_config(self) -> None:
        self.home.chmod(0o600)
        self.home.write_text(json.dumps({"foreground": {"taskPrompt": "x", "homeOnly": "synthetic"}}))
        self.example.unlink()
        self.example.symlink_to(self.home)
        with self.assertRaises(SystemExit):
            make_harness_config.generate(ROOT, self.example, self.out)
        self.assertFalse(self.out.exists())

    def test_refuses_output_in_ota_directory(self) -> None:
        for out in ("/maixapp/modelbest/current/apps/map_omni_cam2/nomacook.json", "/maixapp/modelbest/x.json"):
            with self.subTest(out=out), self.assertRaises(SystemExit):
                make_harness_config.generate(ROOT, self.example, Path(out))

    def test_refuses_timeout_the_harness_would_skip(self) -> None:
        source = self.root / "src"
        (source / "schemas").mkdir(parents=True)
        (source / "README.md").write_text((ROOT / "README.md").read_text(encoding="utf-8"), encoding="utf-8")
        tools = json.loads((ROOT / "schemas" / "cpm-tools.json").read_text(encoding="utf-8"))
        tool = tools["tools"]["custom"]["http"][5]
        for value, allowed in ((1, True), (120, True), (0, False), (121, False), (3600, False), (15.0, False), ("15", False), (True, False), (None, False)):
            with self.subTest(value=value):
                tool["timeoutSeconds"] = value
                (source / "schemas" / "cpm-tools.json").write_text(json.dumps(tools), encoding="utf-8")
                self.out.unlink(missing_ok=True)
                if allowed:
                    make_harness_config.generate(source, self.example, self.out)
                    continue
                with self.assertRaises(SystemExit) as caught:
                    make_harness_config.generate(source, self.example, self.out)
                for words in (tool["name"], "1–120", "1.1.13"):
                    self.assertIn(words, str(caught.exception))
                self.assertFalse(self.out.exists())

    def test_default_paths(self) -> None:
        self.assertEqual(make_harness_config.OUT, "/root/nomacook_o5_config.json")
        self.assertTrue(make_harness_config.EXAMPLE.endswith("map_omni_cam2/config.example.json"))

    def test_cli_prints_no_config_content(self) -> None:
        done = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "make_harness_config.py"),
             "--example", str(self.example), "--out", str(self.out)],
            capture_output=True, text=True, check=True,
        )
        self.assertIn("工具 12 个", done.stdout)
        self.assertNotIn("NomaCook 厨房陪伴助手", done.stdout)


class InstallTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.apps = self.root / "apps"
        self.apps.mkdir()
        # 假的 gen_app_info.py：记录被调用的次数。
        (self.apps / "gen_app_info.py").write_text(
            "import pathlib\np = pathlib.Path('refreshed')\n"
            "p.write_text(str(int(p.read_text()) + 1 if p.exists() else 1))\n"
        )
        self.backup = self.root / "backup"

    def refreshed(self) -> int:
        path = self.apps / "refreshed"
        return int(path.read_text()) if path.exists() else 0

    def test_install_copies_app_files_only(self) -> None:
        cache = ROOT / "cam_app" / "nomacook_page" / "__pycache__"
        target = install_cam_app.install(ROOT / "cam_app", self.apps)
        self.assertEqual(target, self.apps / "nomacook")
        names = sorted(str(p.relative_to(target)) for p in target.rglob("*") if p.is_file())
        self.assertIn("app.yaml", names)
        self.assertIn("main.py", names)
        self.assertIn("icon.png", names)
        self.assertIn(os.path.join("nomacook_page", "runner.py"), names)
        self.assertFalse(any("__pycache__" in name for name in names), cache)
        self.assertEqual(self.refreshed(), 1)
        self.assertFalse((self.apps / ".nomacook.installing").exists())

    def test_existing_directory_stops_without_overwrite(self) -> None:
        existing = self.apps / "nomacook"
        existing.mkdir()
        (existing / "main.py").write_text("old")
        with self.assertRaises(install_cam_app.Stop):
            install_cam_app.install(ROOT / "cam_app", self.apps)
        self.assertEqual((existing / "main.py").read_text(), "old")
        self.assertEqual(sorted(p.name for p in existing.iterdir()), ["main.py"])
        self.assertEqual(self.refreshed(), 0)

    def test_existing_symlink_stops(self) -> None:
        (self.apps / "nomacook").symlink_to(self.root)
        with self.assertRaises(install_cam_app.Stop):
            install_cam_app.install(ROOT / "cam_app", self.apps)

    def test_not_a_pineacam(self) -> None:
        (self.apps / "gen_app_info.py").unlink()
        with self.assertRaises(install_cam_app.Stop):
            install_cam_app.install(ROOT / "cam_app", self.apps)
        self.assertFalse((self.apps / "nomacook").exists())

    def test_uninstall_moves_to_backup(self) -> None:
        install_cam_app.install(ROOT / "cam_app", self.apps)
        moved = install_cam_app.uninstall(self.apps, self.backup)
        self.assertFalse((self.apps / "nomacook").exists())
        self.assertTrue((moved / "main.py").is_file())
        self.assertEqual(moved.parent, self.backup)
        self.assertEqual(self.refreshed(), 2)
        with self.assertRaises(install_cam_app.Stop):
            install_cam_app.uninstall(self.apps, self.backup)

    def test_cli_stops_with_message(self) -> None:
        (self.apps / "nomacook").mkdir()
        done = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "install_cam_app.py"), "install",
             "--apps", str(self.apps), "--lock", str(self.root / "lock")],
            capture_output=True, text=True,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("已存在", done.stderr)

    def test_running_page_blocks_replacing_it(self) -> None:
        # 页面在运行（持有运行锁）：两版的 feeder 在同一个路径，换掉文件会让摄像头被打开两次。
        lock = self.root / "nomacook_cam.lock"

        def run(command: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "install_cam_app.py"), command, "--apps", str(self.apps),
                 "--backup", str(self.backup), "--lock", str(lock)],
                capture_output=True, text=True,
            )

        self.assertEqual(run("install").returncode, 0)
        page = os.open(lock, os.O_RDWR)
        self.addCleanup(os.close, page)
        fcntl.flock(page, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for command in ("uninstall", "install"):
            with self.subTest(command):
                done = run(command)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("请先退出 NomaCook", done.stderr)
                self.assertTrue((self.apps / "nomacook" / "main.py").is_file())
                self.assertFalse(self.backup.exists())
        fcntl.flock(page, fcntl.LOCK_UN)
        self.assertEqual(run("uninstall").returncode, 0)

    def test_no_autostart(self) -> None:
        source = (ROOT / "scripts" / "install_cam_app.py").read_text(encoding="utf-8")
        for word in ("systemctl", "autostart", "auto_start", "rc.local"):
            self.assertNotIn(word, source)


if __name__ == "__main__":
    unittest.main()
