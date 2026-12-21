"""Harness 日志解析和在说/在听状态。样例按拍学机源码里的真实日志文案构造。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "cam_app"))

from nomacook_page.logs import (  # noqa: E402
    DELIVERY,
    MAX_SPEAK,
    MIN_SPEAK,
    OPEN_SPEAK,
    SUBTITLE_FADE,
    SUBTITLE_HOLD,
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
    # crates/o5-audio/src/audio_io.rs ensure_sink：aplay 新建或重建后第一次出声。
    "12:00:07 INFO o5.audio_io: 播放通道就绪: 24000 Hz": Event("playback"),
    # 调试开关 PAXUEJI_TRACE=1：o5-perf trace_ev，dl 来自 session.rs，flush 来自 audio_io.rs。
    "12:00:07 INFO trace: [trace] 1766300000123 dl bytes=9600 rate=24000": Event(
        "dl", at_ms=1766300000123, seconds=0.2
    ),
    "12:00:07 INFO trace: [trace] 1766300000456 flush": Event("flush", at_ms=1766300000456),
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
    # trace 只认 dl 和 flush；其余高频行和格式不对的都忽略。
    "12:00:07 INFO trace: [trace] 1766300000123 mic_unit rms=812",
    "12:00:07 INFO trace: [trace] 1766300000123 gate on=true",
    "12:00:07 INFO trace: [trace] 1766300000123 interrupt src=server_yield",
    "12:00:07 INFO trace: [trace] 1766300000123 spoken_end reason=turn_eos speaking=true",
    "12:00:07 INFO trace: [trace] 1766300000123 dl bytes=9600 rate=0",
    "12:00:07 INFO trace: [trace] 1766300000123 dl rate=24000",
    "12:00:07 INFO trace: [trace] 1766300000123 dlx bytes=9600 rate=24000",
    "12:00:07 INFO trace: [trace] dl bytes=9600 rate=24000",
    "12:00:07 INFO trace: [trace] 1766300000123 sink_open rate=24000",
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
    """预装 Harness 没有 trace：按播放通道就绪、口播回合、打断估算在说。"""

    def test_duration_estimate(self) -> None:
        # 每秒约 4.5 个字，逗号停 0.15 秒、句号停 0.35 秒，最短 MIN_SPEAK、最长 MAX_SPEAK。
        self.assertAlmostEqual(speaking_seconds("一二三四五六七八九"), 2.0)
        self.assertAlmostEqual(speaking_seconds("一二三四五六七八九，一二三四五六七八九。"), 4.5)
        self.assertEqual(speaking_seconds("好"), MIN_SPEAK)
        self.assertEqual(speaking_seconds("好" * 500), MAX_SPEAK)
        self.assertEqual(speaking_seconds("一 二\t三四"), MIN_SPEAK)

    def test_turn_text_without_start_speaks_at_once_for_the_rest(self) -> None:
        # 不知道什么时候开始出声：文字收齐时按下发比例估计还剩 1 - 1/DELIVERY。
        voice = Voice()
        text = "好" * 90  # 20 秒
        voice.apply(Event("speech", text), 100.0)
        self.assertTrue(voice.speaking(100.0))
        rest = 20.0 * (1 - 1 / DELIVERY)
        self.assertTrue(voice.speaking(100.0 + rest - 0.1))
        self.assertFalse(voice.speaking(100.0 + rest + 0.1))
        self.assertEqual(voice.subtitle, text)

    def test_playback_ready_starts_speaking_until_turn_text(self) -> None:
        voice = Voice()
        voice.apply(Event("playback"), 100.0)
        self.assertTrue(voice.speaking(100.0))
        self.assertTrue(voice.speaking(114.0))
        # 15 秒后一句 22 秒的话收齐：从出声算起 22 秒后结束。
        voice.apply(Event("speech", "好" * 99), 115.0)
        self.assertTrue(voice.speaking(121.9))
        self.assertFalse(voice.speaking(122.1))

    def test_playback_without_turn_text_gives_up(self) -> None:
        voice = Voice()
        voice.apply(Event("playback"), 0.0)
        self.assertTrue(voice.speaking(OPEN_SPEAK - 0.1))
        self.assertFalse(voice.speaking(OPEN_SPEAK + 0.1))

    def test_turn_text_after_estimated_end_still_shows_speaking_briefly(self) -> None:
        voice = Voice()
        voice.apply(Event("playback"), 0.0)
        voice.apply(Event("speech", "好的"), 10.0)
        self.assertTrue(voice.speaking(10.0 + MIN_SPEAK - 0.1))
        self.assertFalse(voice.speaking(10.0 + MIN_SPEAK + 0.1))

    def test_turn_start_is_used_once(self) -> None:
        # 播放通道只在重建时就绪；下一句没有新的开始时间，按没有开始时间估算。
        voice = Voice()
        voice.apply(Event("playback"), 0.0)
        voice.apply(Event("speech", "好" * 9), 5.0)
        voice.apply(Event("speech", "好" * 90), 40.0)
        rest = 20.0 * (1 - 1 / DELIVERY)
        self.assertTrue(voice.speaking(40.0 + rest - 0.1))
        self.assertFalse(voice.speaking(40.0 + rest + 0.1))

    def test_interrupt_listens_at_once_and_keeps_subtitle(self) -> None:
        voice = Voice()
        voice.apply(Event("playback"), 0.0)
        voice.apply(Event("speech", "好" * 40), 3.0)
        voice.apply(Event("interrupt"), 4.0)
        self.assertFalse(voice.speaking(4.0))
        self.assertEqual(voice.caption(4.0), ("好" * 40, 1.0))
        # 打断后下一句开头 aplay 重建：重新开始在说。
        voice.apply(Event("playback"), 6.0)
        self.assertTrue(voice.speaking(6.0))

    def test_subtitle_kept_until_next_turn(self) -> None:
        voice = Voice()
        voice.apply(Event("speech", "第一句"), 0.0)
        self.assertEqual(voice.caption(10.0), ("第一句", 1.0))
        voice.apply(Event("speech", "第二句"), 12.0)
        self.assertEqual(voice.caption(12.0), ("第二句", 1.0))

    def test_subtitle_fades_after_quiet(self) -> None:
        voice = Voice()
        voice.apply(Event("speech", "好" * 90), 0.0)  # 说到约 6.7 秒
        end = voice.speaking_until
        self.assertEqual(voice.caption(end + SUBTITLE_HOLD - 0.1), ("好" * 90, 1.0))
        text, alpha = voice.caption(end + SUBTITLE_HOLD + SUBTITLE_FADE / 2)
        self.assertEqual(text, "好" * 90)
        self.assertAlmostEqual(alpha, 0.5)
        self.assertEqual(voice.caption(end + SUBTITLE_HOLD + SUBTITLE_FADE + 0.1), ("", 0.0))
        self.assertEqual(voice.subtitle, "")

    def test_subtitle_held_while_still_speaking(self) -> None:
        # 下一轮已经开始出声（还没收齐文字）：上一句字幕不淡出。
        voice = Voice()
        voice.apply(Event("speech", "上一句"), 0.0)
        voice.apply(Event("playback"), 15.0)
        self.assertEqual(voice.caption(40.0), ("上一句", 1.0))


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
        self.assertEqual(voice.caption(2.0), ("", 0.0))
        self.assertEqual(voice.link, "failed")



class TraceVoiceTest(unittest.TestCase):
    """支持 PAXUEJI_TRACE 的 Harness：按实际收到的语音时长判断在说。"""

    def test_dl_duration_accumulates_from_first_chunk(self) -> None:
        voice = Voice()
        # 服务器约 1.5 倍实时下发：每 0.4 秒到一块 0.6 秒的语音，共 10 块。
        for i in range(10):
            voice.apply(Event("dl", seconds=0.6), 100.0 + i * 0.4)
        self.assertTrue(voice.speaking(105.9))
        self.assertFalse(voice.speaking(106.1))

    def test_gap_restarts_from_arrival(self) -> None:
        voice = Voice()
        voice.apply(Event("dl", seconds=1.0), 0.0)
        self.assertFalse(voice.speaking(3.0))
        voice.apply(Event("dl", seconds=1.0), 5.0)
        self.assertTrue(voice.speaking(5.9))
        self.assertFalse(voice.speaking(6.1))

    def test_flush_cuts_playback(self) -> None:
        voice = Voice()
        voice.apply(Event("dl", seconds=10.0), 0.0)
        voice.apply(Event("flush"), 2.0)
        self.assertFalse(voice.speaking(2.0))
        voice.apply(Event("dl", seconds=1.0), 3.0)
        self.assertTrue(voice.speaking(3.5))

    def test_interrupt_also_cuts_playback(self) -> None:
        voice = Voice()
        voice.apply(Event("dl", seconds=10.0), 0.0)
        voice.apply(Event("interrupt"), 2.0)
        self.assertFalse(voice.speaking(2.0))

    def test_turn_text_does_not_extend_traced_speech(self) -> None:
        voice = Voice()
        voice.apply(Event("dl", seconds=1.0), 0.0)
        voice.apply(Event("speech", "好" * 90), 0.5)
        self.assertEqual(voice.subtitle, "好" * 90)
        self.assertFalse(voice.speaking(1.1))

    def test_first_dl_replaces_estimate(self) -> None:
        # 先见到播放通道就绪（估算会算 30 秒），之后有 trace：以实际时长为准。
        voice = Voice()
        voice.apply(Event("playback"), 0.0)
        voice.apply(Event("dl", seconds=1.0), 0.1)
        self.assertFalse(voice.speaking(1.2))
        voice.apply(Event("playback"), 5.0)  # 有 trace 后不再按播放通道估算
        self.assertFalse(voice.speaking(5.0))

    def test_trace_timestamp_corrects_read_lag(self) -> None:
        voice = Voice()
        # 读到时已比 trace 时间晚 0.5 秒：从 0.5 秒前算起。
        voice.apply(Event("dl", at_ms=1_000_000, seconds=1.0), 10.0, wall=1_000.5)
        self.assertTrue(voice.speaking(10.4))
        self.assertFalse(voice.speaking(10.6))
        # 时钟对不上（差太多或在未来）：当作刚到。
        for wall in (1_000.0 - 1.0, 1_000.0 + 60.0):
            voice = Voice()
            voice.apply(Event("dl", at_ms=1_000_000, seconds=1.0), 10.0, wall=wall)
            self.assertTrue(voice.speaking(10.9))
            self.assertFalse(voice.speaking(11.1))

    def test_without_trace_estimates_still_apply(self) -> None:
        voice = Voice()
        for line in (
            "12:00:07 INFO trace: [trace] 1766300000123 mic_unit rms=812",
            "12:00:07 INFO o5.audio_io: 播放通道就绪: 24000 Hz",
        ):
            event = parse_line(line)
            if event is not None:
                voice.apply(event, 0.0)
        self.assertFalse(voice.traced)
        self.assertTrue(voice.speaking(10.0))


if __name__ == "__main__":
    unittest.main()
