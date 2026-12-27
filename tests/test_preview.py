"""手机预览的 Bridge 这一侧：领任务、回报、什么时候让预览进程停。预览进程用假的，只做报到、报地址、断开。"""

from __future__ import annotations

import fcntl
import http.client
import json
import logging
import select
import threading
import time
from dataclasses import replace
from pathlib import Path
from unittest import mock

from cam_bridge import preview
from cam_bridge.config import Config
from cam_bridge.preview import lan_address
from cam_bridge.server import build_server
from tests.fake_backend import Reject, Session, private_endpoint
from tests.test_bridge import BridgeCase

URL = "http://127.0.0.1:40001/" + "a" * 32


class Viewer:
    """假的预览进程：和 viewer.py 走同样的两步。"""

    def __init__(self, port: int, number: int) -> None:
        self.http = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.number = number

    def post(self, step: str, **values: object) -> None:
        body = json.dumps({"id": self.number, **values})
        self.http.request("POST", f"/preview/{step}", body, {"Content-Type": "application/json"})

    def hello(self) -> str | None:
        self.post("hello")
        with self.http.getresponse() as response:
            return json.loads(response.read())["address"]

    def told_to_stop(self, wait: float = 3.0) -> bool:
        return self.http.sock is None or bool(select.select([self.http.sock], [], [], wait)[0])

    def close(self) -> None:
        self.http.close()


class PreviewCase(BridgeCase):
    page_opens = True

    def setUp(self) -> None:
        super().setUp()
        for name, value in {"IDLE_POLL": 0.3, "RETRY": 0.1, "TICK": 0.05, "HOLD": 0.3}.items():
            patch = mock.patch.object(preview, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(preview, "lan_address", return_value="127.0.0.1")
        self.address = patch.start()
        self.addCleanup(patch.stop)
        self.lock = Path(self.token).parent / "view.lock"
        patch = mock.patch.object(preview, "VIEW_LOCK", str(self.lock), create=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.calibration = self.backend.calibration
        self.backend.session = Session()
        self.backend.session.status = "ready"  # 会话已建，还没点开始
        self.server = build_server(Config(self.backend.url, self.token, listen_port=0, timeout_seconds=2.0))
        self.agent = self.server.service.preview  # type: ignore[attr-defined]
        self.monitor = self.server.service.monitor  # type: ignore[attr-defined]
        self.monitor.active_interval = 0.05
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.ready, self.open, self.seen = "ready", self.page_opens, 0
        self.closing = threading.Event()
        threading.Thread(target=self.page, daemon=True).start()
        self.monitor.start()
        self.agent.start()
        for step in (self.server.server_close, self.server.shutdown, self.monitor.stop, self.agent.stop, self.closing.set):
            self.addCleanup(step)
        if self.page_opens:
            self.wait(lambda: self.agent._live() and self.monitor.page_ready() and self.calibration.polls)

    def get(self, query: str) -> dict:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request("GET", "/status" + query)
            return json.loads(connection.getresponse().read())
        finally:
            connection.close()

    def page(self) -> None:
        """NomaCook 页面：一直来读状态。"""
        while not self.closing.is_set():
            if self.open:
                self.seen = self.get(f"?page={self.ready}&preview={self.seen}")["preview"]
            time.sleep(0.02)

    def wait(self, check, timeout: float = 5.0):  # noqa: ANN001, ANN201
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if found := check():
                return found
            time.sleep(0.005)
        self.fail("timed out")

    def viewer(self, hello: bool = True) -> Viewer:
        """页面看到编号，起了预览进程，报到。"""
        viewer = Viewer(self.server.server_port, self.wait(lambda: self.seen == self.agent.wanted and self.seen))
        self.addCleanup(viewer.close)
        if hello:
            self.assertEqual(viewer.hello(), "127.0.0.1")
        return viewer

    def opened(self) -> Viewer:
        self.calibration.create()
        viewer = self.viewer()
        viewer.post("ready", endpoint=URL)
        self.wait(lambda: self.status() == "ready")
        return viewer

    def status(self) -> str:
        return self.calibration.lease["status"]

    def names(self) -> list[str]:
        return [name for name, _body in self.calibration.reports]

    def released(self) -> bool:
        return self.calibration.lease["released"]


class LeaseTest(PreviewCase):
    def test_open_then_cancel_from_the_phone(self) -> None:
        began = time.monotonic()
        viewer = self.opened()
        self.assertLess(time.monotonic() - began, 1.0)
        self.assertEqual(self.calibration.lease["endpoint"], URL)
        self.assertFalse(viewer.told_to_stop(0.3))
        self.calibration.cancel()
        self.assertTrue(viewer.told_to_stop(1.0))
        time.sleep(0.2)
        self.assertEqual(self.names(), ["ready"])  # 预览进程还没退出：不能报 closed
        viewer.close()
        self.wait(self.released)
        self.assertEqual((self.names(), self.status()), (["ready", "closed"], "cancelled"))
        self.wait(lambda: self.seen == 0)
        # 紧接着再开一次：新的编号、新的一代。
        self.assertNotEqual(self.opened().number, viewer.number)
        self.assertEqual(self.calibration.generation, 2)

    def test_cooking_starts_stops_it_without_waiting_for_a_stop(self) -> None:
        viewer = self.opened()
        self.backend.session.status = "cooking"
        self.assertTrue(viewer.told_to_stop(1.0))
        viewer.close()
        self.wait(self.released)
        self.assertEqual(self.names(), ["ready", "failed", "closed"])
        self.assertEqual(self.calibration.lease["code"], "CALIBRATION_STREAM_UNAVAILABLE")

    def test_cancel_and_start_at_the_same_time_is_not_called_a_failure(self) -> None:
        # 手机点「开始烹饪」：先取消，不等确认，马上开始。CAM 先看到哪个都一样。
        viewer = self.opened()
        real = self.agent._current

        def current(wait: int = 0):  # noqa: ANN202
            if wait:
                time.sleep(1.0)  # 长轮询这次回得慢：先看到会话开始
            return real(wait)

        with mock.patch.object(self.agent, "_current", current):
            self.backend.session.status = "cooking"
            self.wait(self.monitor.cooking)
            self.calibration.cancel()
            self.assertTrue(viewer.told_to_stop(1.0))
            viewer.close()
            self.wait(self.released)
        self.assertEqual((self.names(), self.status()), (["ready", "closed"], "cancelled"))

    def test_page_gone_or_not_ready_stops_it(self) -> None:
        for case in ("not ready", "gone"):
            with self.subTest(case), mock.patch.object(preview, "PAGE_GONE", 0.6), mock.patch("cam_bridge.status.PAGE_GONE", 0.6):
                viewer = self.opened()
                if case == "gone":
                    self.open = False
                else:
                    self.ready = "waiting"
                self.assertTrue(viewer.told_to_stop(2.0))
                viewer.close()
                self.wait(self.released)
                self.assertEqual(self.names()[-3:], ["ready", "failed", "closed"])
                self.ready, self.open = "ready", True
                self.wait(lambda: not self.agent._blocked())

    def test_killed_viewer_is_reported(self) -> None:
        self.opened().close()
        self.wait(self.released)
        self.assertEqual(self.names(), ["ready", "failed", "closed"])

    def test_cannot_offer_means_failed_then_closed(self) -> None:
        def cooking() -> None:
            self.backend.session.status = "cooking"
            self.wait(self.monitor.cooking)

        def not_ready() -> None:
            self.backend.session.status = "ready"
            self.ready = "waiting"
            self.wait(lambda: not self.monitor.cooking() and self.monitor.page_ready() is False)

        for name, prepare in (("做菜中", cooking), ("没有画面", not_ready)):
            with self.subTest(name):
                self.calibration.reports.clear()
                prepare()
                self.calibration.create()
                self.wait(self.released)
                self.assertEqual((self.names(), self.status()), (["failed", "closed"], "failed"))
                self.assertEqual(self.seen, 0)  # 没让页面起过进程

    def test_no_lan_address(self) -> None:
        self.address.return_value = None
        self.calibration.create()
        viewer = self.viewer(hello=False)
        self.assertIsNone(viewer.hello())
        self.wait(self.released)
        self.assertEqual(self.names(), ["failed", "closed"])

    def test_no_picture_in_time(self) -> None:
        with mock.patch.object(preview, "START_WAIT", 0.3):
            self.calibration.create()
            viewer = self.viewer()
            self.assertTrue(viewer.told_to_stop(2.0))
            viewer.close()
            self.wait(self.released)
        self.assertEqual(self.names(), ["failed", "closed"])

    def test_viewer_that_comes_too_late_is_turned_away(self) -> None:
        self.calibration.create()
        viewer = self.viewer(hello=False)
        self.calibration.cancel()
        self.wait(self.released)  # 没报到过的进程没有端口：不用等它
        self.assertIsNone(viewer.hello())
        self.assertEqual(self.names(), ["closed"])

    def test_cancelled_while_starting(self) -> None:
        self.calibration.create()
        viewer = self.viewer()
        self.calibration.cancel()
        viewer.post("ready", endpoint=URL)
        self.assertTrue(viewer.told_to_stop(2.0))
        viewer.close()
        self.wait(self.released)
        self.assertEqual(self.status(), "cancelled")

    def test_only_one_viewer_and_only_its_own_connection(self) -> None:
        self.calibration.create()
        viewer = self.viewer()
        self.assertIsNone(Viewer(self.server.server_port, viewer.number).hello())
        other = Viewer(self.server.server_port, viewer.number)
        self.addCleanup(other.close)
        other.post("ready", endpoint=URL + "b")
        self.assertFalse(viewer.told_to_stop(0.3))
        self.assertEqual(self.names(), [])
        viewer.post("ready", endpoint=URL)
        self.wait(lambda: self.status() == "ready")

    def test_bridge_stopping_tells_the_viewer(self) -> None:
        viewer = self.opened()
        self.agent.stop()
        self.assertTrue(viewer.told_to_stop(1.0))


class NetworkTest(PreviewCase):
    def test_backend_unreachable_for_too_long_stops_it(self) -> None:
        viewer = self.opened()
        self.calibration.down = True
        with self.calibration.cv:
            self.calibration.cv.notify_all()
        with mock.patch.object(preview, "CONTACT_LOST", 0.5):
            self.assertTrue(viewer.told_to_stop(3.0))
        viewer.close()
        time.sleep(0.3)
        self.assertEqual(self.names(), ["ready"])
        self.calibration.down = False
        self.wait(self.released)  # 网回来了接着报
        self.assertEqual(self.names(), ["ready", "failed", "closed"])
        self.assertEqual(self.calibration.lease["code"], "CALIBRATION_CONTROL_UNAVAILABLE")

    def test_short_outage_keeps_the_picture(self) -> None:
        viewer = self.opened()
        self.calibration.down = True
        with self.calibration.cv:
            self.calibration.cv.notify_all()
        self.assertFalse(viewer.told_to_stop(0.6))
        self.calibration.down = False
        self.assertFalse(viewer.told_to_stop(0.3))
        self.assertEqual(self.status(), "ready")

    def test_lost_replies_are_repeated(self) -> None:
        self.calibration.lose = {"failed", "closed"}
        self.opened().close()
        self.wait(self.released)
        self.wait(lambda: self.agent._job is None)
        self.assertEqual(self.calibration.lease["status"], "failed")
        closed = [body for name, body in self.calibration.reports if name == "closed"]
        self.assertGreater(len(closed), 1)
        self.assertTrue(all(body == closed[0] for body in closed))
        self.opened()  # 不挡下一次

    def test_stop_does_not_wait_for_the_ready_reply(self) -> None:
        # Backend 收下了 ready，回应迟迟不到；这时手机取消。
        self.agent.config = replace(self.agent.config, timeout_seconds=6.0)
        self.calibration.slow = {"ready": 4.0}
        self.calibration.create()
        viewer = self.viewer()
        viewer.post("ready", endpoint=URL)
        self.wait(lambda: self.status() == "ready")
        began = time.monotonic()
        self.calibration.cancel()
        self.assertTrue(viewer.told_to_stop(2.0))
        self.assertEqual(self.agent.wanted, 0)
        viewer.close()
        self.wait(self.released, 1.0)
        self.assertLess(time.monotonic() - began, 3.0)  # 停和 closed 都没有等那个回应
        time.sleep(max(0.0, began + 4.3 - time.monotonic()))
        self.assertEqual(self.agent.wanted, 0)  # 迟到的回应不能让它活过来
        self.assertEqual((self.names(), self.status()), (["ready", "closed"], "cancelled"))

    def test_cooking_does_not_wait_for_the_ready_reply(self) -> None:
        self.agent.config = replace(self.agent.config, timeout_seconds=6.0)
        self.calibration.slow = {"ready": 4.0}
        self.calibration.create()
        viewer = self.viewer()
        viewer.post("ready", endpoint=URL)
        self.wait(lambda: self.status() == "ready")
        self.backend.session.status = "cooking"
        self.assertTrue(viewer.told_to_stop(1.5))

    def test_late_ready_reply_does_not_bring_it_back(self) -> None:
        self.calibration.slow = {"ready": 1.2}
        self.calibration.create()
        viewer = self.viewer()
        viewer.post("ready", endpoint=URL)
        self.wait(lambda: self.status() == "ready")
        began = time.monotonic()
        self.backend.session.status = "cooking"
        self.assertTrue(viewer.told_to_stop(1.0))
        while time.monotonic() < began + 1.6:  # 预览进程还没退，回应到了：一刻也不能又变成要
            self.assertEqual(self.agent.wanted, 0)
            time.sleep(0.001)
        self.assertEqual(self.names(), ["ready"])
        viewer.close()
        self.wait(self.released)
        self.assertEqual(self.names(), ["ready", "failed", "closed"])

    def test_unusable_answers_do_not_count_as_contact(self) -> None:
        # 都一直有响应，后三种还和正在看的是同一次，只有一处不合法。
        limits = {"max_clients": 1, "min_path_entropy_bits": 128, "control_watchdog_ms": 60000}
        good = {"contract_version": "calibration.contract.v3", "operation": "start",
                "start_deadline": "2026-12-27T10:00:00+08:00", "limits": limits}  # fmt: skip
        for name, change in (("empty", None), ("limits", {"limits": {}}), ("zone", {"start_deadline": "2026-12-27T10:00:00+08:60"}),
                             ("generation", {"generation": 2**64})):  # fmt: skip
            # 比同一个任务两次送来的间隔（1 秒）长：算联系上的话，就不会停。
            with self.subTest(name), mock.patch.object(preview, "CONTACT_LOST", 1.6):
                self.calibration.answer = None
                viewer = self.opened()
                lease = {"lease_id": self.calibration.lease["id"], "generation": self.calibration.lease["generation"]}
                count = len(self.calibration.polls)
                self.calibration.answer = {} if change is None else {**good, **lease, **change}
                with self.calibration.cv:
                    self.calibration.cv.notify_all()
                self.assertTrue(viewer.told_to_stop(2.6))
                self.assertGreater(len(self.calibration.polls), count + 5)
                viewer.close()
                self.calibration.answer = None
                self.wait(self.released)
                self.assertEqual(self.calibration.lease["code"], "CALIBRATION_CONTROL_UNAVAILABLE")

    def test_ready_accepted_but_the_reply_was_lost(self) -> None:
        self.calibration.lose = {"ready"}
        viewer = self.opened()
        self.wait(lambda: self.names() == ["ready", "ready"])  # 没收到回应，再报一次，被拒：其实已经收下了
        self.assertFalse(viewer.told_to_stop(0.5))
        self.assertEqual((self.names(), self.status()), (["ready", "ready"], "ready"))
        first, second = (body for _name, body in self.calibration.reports)
        self.assertEqual(first, second)  # 重试的内容一字不差，时间也是第一次的

    def test_new_lease_while_the_old_report_is_still_owed(self) -> None:
        # closed 收下了但回应丢了，手机已经开了下一次。
        viewer = self.opened()
        with mock.patch.object(preview, "RETRY", 30):
            self.calibration.lose = {"closed"}
            self.calibration.cancel()
            viewer.told_to_stop()
            viewer.close()
            self.wait(self.released)
            self.opened()
        self.assertEqual(self.calibration.generation, 2)

    def test_replaced_reports_are_forgotten(self) -> None:
        with mock.patch.object(preview, "RETRY", 30):
            for _ in range(3):  # 每次 closed 的回应都丢了，下一次抢在重试之前
                viewer = self.opened()
                self.calibration.lose = {"closed"}
                self.calibration.cancel()
                viewer.told_to_stop()
                viewer.close()
                self.wait(self.released)
            self.opened()
        lease = self.calibration.lease
        self.assertEqual({key[:2] for key in self.agent._sent}, {(lease["id"], lease["generation"])})

    def test_odd_assignments_are_ignored(self) -> None:
        good = {"contract_version": "calibration.contract.v3", "lease_id": "a-1", "generation": 1, "operation": "stop",
                "stop_reason": "app_close", "stop_deadline": "2026-01-01T00:00:00Z"}  # fmt: skip
        limits = {"max_clients": 1, "min_path_entropy_bits": 128, "control_watchdog_ms": 60000}
        start = {**{key: good[key] for key in ("contract_version", "lease_id", "generation")}, "operation": "start",
                 "start_deadline": "2026-08-13T10:00:20.123456789+08:00", "limits": limits}  # fmt: skip
        self.assertEqual(preview.parse(start).operation, "start")
        for zone in ("Z", "+00:00", "-00:59", "+23:59"):
            self.assertEqual(preview.parse({**start, "start_deadline": "2026-08-13T10:00:20" + zone}).operation, "start")
        for zone in ("+08:60", "+99:99", "+24:00", "-23:60", "+0\u0663:00", "+8:00", ""):
            for value, name in ((start, "start_deadline"), (good, "stop_deadline")):
                with self.subTest(zone, name=name), self.assertRaises(preview.BridgeError):
                    preview.parse({**value, name: "2026-08-13T10:00:20" + zone})
        self.assertEqual(preview.parse({**good, "generation": 2**64 - 1}).generation, 2**64 - 1)
        for generation in (2**64, -1, 1.0, "1"):
            with self.subTest(generation=generation), self.assertRaises(preview.BridgeError):
                preview.parse({**good, "generation": generation})
        for change in ({"start_deadline": ""}, {"start_deadline": None}, {"start_deadline": "2026-13-01T00:00:00Z"},
                       {"start_deadline": "2026-08-13T10:00:20"}, {"limits": {}}, {"limits": None}, {"limits": []},
                       {"limits": {**limits, "max_clients": True}}, {"limits": {**limits, "max_clients": 2}},
                       {"limits": {**limits, "min_path_entropy_bits": 256}}, {"limits": {**limits, "extra": 1}}):  # fmt: skip
            with self.subTest(change), self.assertRaises(preview.BridgeError):
                preview.parse({**start, **change})
        for change in ({"stop_reason": "because"}, {"stop_reason": ""}, {"stop_reason": []}, {"stop_deadline": "soon"},
                       {"stop_deadline": 5}):  # fmt: skip
            with self.subTest(change), self.assertRaises(preview.BridgeError):
                preview.parse({**good, **change})
        self.assertEqual(preview.parse(good).lease_id, "a-1")
        for change in ({"extra": 1}, {"lease_id": "../x"}, {"lease_id": "a:closed"}, {"generation": 0}, {"generation": True},
                       {"operation": "start"}, {"operation": []}, {"contract_version": "calibration.contract.v2"}):  # fmt: skip
            with self.subTest(change), self.assertRaises(preview.BridgeError):
                preview.parse({**good, **change})

    def test_other_work_goes_on_during_a_long_poll(self) -> None:
        self.assertIn(10, self.calibration.polls)
        began = time.monotonic()
        self.assertTrue(self.get("")["ok"])
        self.assertTrue(self.server.service.call("get_cooking_context", {})["ok"])
        self.assertLess(time.monotonic() - began, 0.5)


class LeftoverTest(PreviewCase):
    page_opens = False

    def test_old_stop_is_collected_with_the_page_closed(self) -> None:
        self.calibration.create()
        self.calibration.lease.update(status="ready", pending="")
        self.calibration.cancel()
        with self.assertRaises(Reject):
            self.calibration.lease["status"] = "expired"
            self.calibration.create()  # 手机这时会一直收到 CLOSE_UNCONFIRMED
        self.wait(self.released)
        self.assertEqual(self.names(), ["closed"])
        self.assertNotIn(10, self.calibration.polls)  # 页面没开：不长轮询
        self.calibration.create()

    def test_ready_lease_from_before_a_restart_expires_and_is_collected(self) -> None:
        self.calibration.create()
        self.calibration.lease.update(status="ready", pending="")
        self.calibration.expire()
        self.wait(self.released)
        self.assertEqual(self.names(), ["closed"])

    def test_leftover_stop_waits_for_the_old_viewer(self) -> None:
        # Bridge 重启过：上次的预览进程还握着锁，端口就还开着。
        with open(self.lock, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.calibration.create()
            self.calibration.lease.update(status="ready", pending="")
            self.calibration.cancel()
            count = len(self.calibration.polls)
            self.wait(lambda: len(self.calibration.polls) > count + 1)
            self.assertEqual(self.names(), [])
        self.wait(self.released)
        self.assertEqual(self.names(), ["closed"])

    def test_start_with_the_page_closed(self) -> None:
        self.calibration.create()
        self.wait(self.released)
        self.assertEqual((self.names(), self.status()), (["failed", "closed"], "failed"))

    def test_old_page_never_gets_a_preview(self) -> None:
        for _ in range(3):
            self.get("?page=ready")
            time.sleep(0.05)
        self.assertFalse(self.agent._live())
        self.calibration.create()
        self.wait(self.released)
        self.assertEqual(self.names(), ["failed", "closed"])

    def test_idle_polling_is_slow(self) -> None:
        self.wait(lambda: self.calibration.polls)
        with mock.patch.object(preview, "IDLE_POLL", 30):
            time.sleep(0.5)
            count = len(self.calibration.polls)
            time.sleep(0.6)
            self.assertLessEqual(len(self.calibration.polls) - count, 1)


class StatusTest(PreviewCase):
    def test_status_is_held_only_when_not_cooking(self) -> None:
        def took(query: str) -> float:
            began = time.monotonic()
            self.get(query)
            return time.monotonic() - began

        self.assertGreater(took("?page=ready&preview=0"), 0.25)
        self.assertLess(took("?page=ready&preview=1"), 0.2)  # 和手上的不一样：马上回
        self.assertLess(took(""), 0.2)
        self.backend.session.status = "paused"
        self.wait(self.monitor.cooking)
        self.assertLess(took("?page=ready&preview=0"), 0.2)

    def test_logs_and_status_have_no_address_or_lease(self) -> None:
        records: list[str] = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage())  # type: ignore[method-assign]
        logger = logging.getLogger("nomacook.cam_bridge")
        level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        self.addCleanup(logger.setLevel, level)
        self.addCleanup(logger.removeHandler, handler)
        viewer = self.opened()
        records.append(json.dumps(self.get("")))
        self.calibration.cancel()
        viewer.told_to_stop()
        viewer.close()
        self.wait(self.released)
        self.wait(lambda: self.agent._job is None)
        text = "\n".join(records)
        self.assertIn("preview ready", text)
        for secret in ("a" * 32, ":40001", self.calibration.lease["id"], "test-device-token"):
            self.assertNotIn(secret, text)

    def test_lan_address_is_private_ipv4_only(self) -> None:
        for address, wanted in (("192.168.1.7", True), ("10.2.3.4", True), ("172.20.1.1", True), ("172.32.0.1", False),
                                ("127.0.0.1", False), ("169.254.1.1", False), ("100.64.0.1", False), ("8.8.8.8", False)):  # fmt: skip
            with self.subTest(address), mock.patch("cam_bridge.preview.socket.socket") as made:
                made.return_value.__enter__.return_value.getsockname.return_value = (address, 5)
                self.assertEqual(lan_address("https://api.example.invalid"), address if wanted else None)
                made.return_value.__enter__.return_value.connect.assert_called_with(("api.example.invalid", 443))
                self.assertEqual(private_endpoint(f"http://{address}:1/{'a' * 32}") and wanted, wanted)
        self.assertIsNone(lan_address("http://127.0.0.1:1"))
