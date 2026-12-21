"""Harness 日志解析和在说/在听状态。样例按拍学机源码里的真实日志文案构造。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "cam_app"))

from nomacook_page.logs import (  # noqa: E402
    MAX_SPEAK,
    MIN_SPEAK,
    Event,
    LogFollower,
    Voice,
    parse_line,
    reset_log,
    speaking_seconds,
)

# crates/o5-app/src/logging.rs：`%H:%M:%S LEVEL 模块: 内容`。
REAL = {
    # crates/o5-app/src/app.rs on_turn_end
    "12:00:01 INFO o5.main: [口播回合] 好的，现在是第2步，炒鸡蛋。": Event("speech", "好的，现在是第2步，炒鸡蛋。"),
    # crates/o5-app/src/app.rs 让位收束
    "12:00:02 INFO o5.main: [打断] 让位收束，清口播积压": Event("interrupt"),
    # crates/o5-audio/src/audio_io.rs
    "12:00:02 INFO o5.audio_io: 打断：播放缓冲已清空（aplay 重建）": Event("interrupt"),
    "12:00:02 INFO o5.audio_io: 打断：合块作废（aplay 重建）": Event("interrupt"),
    # crates/o5-session/src/session.rs
    '12:00:03 INFO o5.session: tool_call: get_cooking_context {}': Event("tool_start", "get_cooking_context"),
    '12:00:03 INFO o5.session: tool_call: submit_step_confirmation {"context_ref":"ctx-1"}': Event(
        "tool_start", "submit_step_confirmation"
    ),
    # crates/o5-app/src/app.rs 前台工具线程
    '12:00:04 INFO o5.main: 前台工具 get_cooking_context: {"ok":true,"speech":"现在是第2步"}': Event(
        "tool_done", "get_cooking_context"
    ),
    "12:00:00 INFO o5.session: 连接 wss://example.invalid/v1/realtime（mode=omni, protocol=5）": Event(
        "link", "connecting"
    ),
    "12:00:00 INFO o5.session: WebSocket 已连接，等待排队/会话": Event("link", "connecting"),
    "12:00:01 INFO o5.session: session.created: id=abc": Event("link", "ready"),
    "12:00:01 INFO o5.session: state -> Ready (会话就绪)": Event("link", "ready"),
    "12:00:09 ERROR o5.session: 会话失败: 网络中断": Event("link", "failed"),
    "12:00:09 INFO o5.session: state -> Failed (网络中断)": Event("link", "failed"),
    "12:00:09 INFO o5.session: state -> Closed (连接结束)": Event("link", "closed"),
}

# 任务说明里记的预装 1.1.13 写法（以真机为准）。
INSTALLED = {
    "12:00:04 INFO o5.main: 前台工具 pause_cooking ok=true": Event("tool_done", "pause_cooking", True),
    "12:00:04 INFO o5.main: 前台工具 pause_cooking ok=false": Event("tool_done", "pause_cooking", False),
    "12:00:05 INFO o5.main: 网络恢复检查": Event("link", "reconnecting"),
    "12:00:05 INFO o5.session: Ready": Event("link", "ready"),
    "12:00:05 INFO o5.session: Closed": Event("link", "closed"),
    "2026-12-21 12:00:01 INFO o5.main: [口播回合] 你好": Event("speech", "你好"),
}

IGNORED = (
    "12:00:00 INFO o5.main: MaixCAM2 O5 Harness v1.1.13（headless=true）",
    "12:00:00 INFO o5.main: 日志: /tmp/nomacook_o5.log",
    "12:00:03 INFO o5.session: tool_call 放弃: tc-1",
    "12:00:03 INFO o5.session: tool_call 错误帧，忽略不执行",
    "12:00:03 INFO o5.session: interrupt：下一个 unit 将带 force_listen=true",
    # 用户语音的识别文字不显示，也不能被当成任何事件。
    "12:00:06 INFO o5.main: [ASR 用户] state -> Ready 会话失败 Closed",
    "12:00:06 INFO o5.main: [测试] 打断",
    # 口播标记只认 o5.main 消息开头（crates/o5-app/src/app.rs:752）。
    # 用户语音（app.rs:840）和测试通道里出现同样的标记，也不能上字幕。
    "12:00:06 INFO o5.main: [ASR 用户] [口播回合] 合成测试内容",
    "12:00:06 INFO o5.main: [ASR] [口播回合] 合成测试内容",
    "12:00:06 INFO o5.main: [测试] [口播回合] 合成测试内容",
    "12:00:06 INFO o5.session: [口播回合] 合成测试内容",
    "12:00:06 INFO o5.main: 收到 [口播回合] 合成测试内容",
    "[口播回合] 没有日志格式的一行",
    "",
    "garbage without format",
)


class ParseTest(unittest.TestCase):
    def test_real_lines(self) -> None:
        for line, event in {**REAL, **INSTALLED}.items():
            with self.subTest(line=line):
                self.assertEqual(parse_line(line), event)

    def test_ignored_lines(self) -> None:
        for line in IGNORED:
            with self.subTest(line=line):
                self.assertIsNone(parse_line(line))

    def test_subtitle_text_is_never_an_event(self) -> None:
        tricky = "state -> Failed 会话失败 Closed Ready tool_call: finish_cooking 前台工具 x [打断]"
        event = parse_line(f"12:00:01 INFO o5.main: [口播回合] {tricky}")
        self.assertEqual(event, Event("speech", tricky))

    def test_tool_result_with_marker_is_not_speech(self) -> None:
        # 工具结果（app.rs:1314）里的文字来自 Backend 或用户，不能当字幕。
        line = '12:00:04 INFO o5.main: 前台工具 get_cooking_context: {"speech":"[口播回合] 合成测试内容"}'
        self.assertEqual(parse_line(line), Event("tool_done", "get_cooking_context"))
        line = "12:00:03 INFO o5.session: tool_call: finish_cooking {\"note\":\"[口播回合] 合成\"}"
        self.assertEqual(parse_line(line), Event("tool_start", "finish_cooking"))

    def test_empty_speech_is_ignored(self) -> None:
        self.assertIsNone(parse_line("12:00:01 INFO o5.main: [口播回合]   "))

    def test_speech_whitespace_collapsed(self) -> None:
        self.assertEqual(parse_line("1 INFO o5.main: [口播回合] 第一句\t 第二句").text, "第一句 第二句")


class FollowerTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = os.path.join(temp.name, "o5.log")

    def append(self, text: str) -> None:
        with open(self.path, "ab") as file:
            file.write(text.encode("utf-8"))

    def test_reads_only_new_complete_lines(self) -> None:
        self.append("old line\n")
        follower = LogFollower(self.path)
        follower.start_at_end()
        self.assertEqual(follower.lines(), [])
        self.append("12:00:01 INFO o5.main: [口播回合] 你")
        self.assertEqual(follower.lines(), [])
        self.append("好\n12:00:02 INFO o5.main: [打断] 让位收束\n")
        self.assertEqual(follower.events(), [Event("speech", "你好"), Event("interrupt")])

    def test_split_multibyte_character(self) -> None:
        follower = LogFollower(self.path)
        raw = "12:00:01 INFO o5.main: [口播回合] 炒鸡蛋\n".encode()
        with open(self.path, "wb") as file:
            file.write(raw[:-3])
        self.assertEqual(follower.lines(), [])
        with open(self.path, "ab") as file:
            file.write(raw[-3:])
        self.assertEqual(follower.events(), [Event("speech", "炒鸡蛋")])

    def test_truncated_file_is_read_from_start(self) -> None:
        self.append("a\nb\n")
        follower = LogFollower(self.path)
        follower.start_at_end()
        with open(self.path, "wb") as file:
            file.write(b"c\n")
        self.assertEqual(follower.lines(), ["c"])

    def test_replaced_file_is_read_from_start(self) -> None:
        self.append("a\n")
        follower = LogFollower(self.path)
        follower.start_at_end()
        os.unlink(self.path)
        self.append("new\nlonger line\n")
        self.assertEqual(follower.lines(), ["new", "longer line"])

    def test_missing_file(self) -> None:
        follower = LogFollower(self.path)
        follower.start_at_end()
        self.assertEqual(follower.lines(), [])
        self.append("x\n")
        self.assertEqual(follower.lines(), ["x"])

    def test_reset_log_empties_and_is_private(self) -> None:
        self.append("上一次的字幕\n")
        reset_log(self.path)
        self.assertEqual(os.path.getsize(self.path), 0)
        self.assertEqual(os.stat(self.path).st_mode & 0o077, 0)

    def test_reset_log_refuses_symlink(self) -> None:
        target = self.path + ".target"
        Path(target).write_text("keep")
        os.symlink(target, self.path)
        with self.assertRaises(OSError):
            reset_log(self.path)
        self.assertEqual(Path(target).read_text(), "keep")


class VoiceTest(unittest.TestCase):
    def test_speaking_estimated_from_length(self) -> None:
        voice = Voice()
        voice.apply(Event("speech", "一二三四五六七八九十一二三四五六七八九十"), 100.0)
        self.assertTrue(voice.speaking(104.9))
        self.assertFalse(voice.speaking(105.1))
        self.assertEqual(voice.subtitle, "一二三四五六七八九十一二三四五六七八九十")

    def test_duration_limits(self) -> None:
        self.assertEqual(speaking_seconds("好"), MIN_SPEAK)
        self.assertEqual(speaking_seconds("好" * 500), MAX_SPEAK)
        self.assertEqual(speaking_seconds("一 二\t三四"), 1.5)

    def test_interrupt_returns_to_listening(self) -> None:
        voice = Voice()
        voice.apply(Event("speech", "好" * 40), 0.0)
        voice.apply(Event("interrupt"), 1.0)
        self.assertFalse(voice.speaking(1.0))
        self.assertEqual(voice.subtitle, "")

    def test_new_turn_resets_timer_and_subtitle(self) -> None:
        voice = Voice()
        voice.apply(Event("speech", "好" * 40), 0.0)
        voice.apply(Event("speech", "嗯"), 5.0)
        self.assertEqual(voice.subtitle, "嗯")
        self.assertFalse(voice.speaking(6.6))

    def test_tools(self) -> None:
        voice = Voice()
        voice.apply(Event("tool_start", "pause_cooking"), 0.0)
        self.assertEqual(voice.current_tool(1.0), "pause_cooking")
        voice.apply(Event("tool_done", "pause_cooking", True), 2.0)
        self.assertEqual(voice.current_tool(2.0), "")
        self.assertEqual(voice.finished_tools, 1)
        voice.apply(Event("tool_start", "get_cooking_context"), 3.0)
        self.assertEqual(voice.current_tool(30.0), "")

    def test_link(self) -> None:
        voice = Voice()
        self.assertEqual(voice.link, "starting")
        voice.apply(Event("link", "ready"), 0.0)
        self.assertTrue(voice.ever_ready)
        voice.apply(Event("speech", "好" * 20), 1.0)
        voice.apply(Event("link", "failed"), 2.0)
        self.assertFalse(voice.speaking(2.0))
        self.assertEqual(voice.link, "failed")


if __name__ == "__main__":
    unittest.main()
