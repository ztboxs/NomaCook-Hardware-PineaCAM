"""NomaCook | 松果 CAM 首页应用入口。

启动预装的无界面 O5 Harness（语音、看画面、调用做菜工具），屏幕显示 NomaCook 页面。
退出：点右上角「退出」、首页让应用退出（app.need_exit）或收到 SIGTERM，都会停掉 Harness 并归还 busy 标记。
"""

import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def install_signals(app):
    """SIGTERM、SIGINT 只设退出标记，由主循环收尾。

    不在信号处理器里抛异常：清理途中（等 Harness 退出时）再收到信号，也不会打断清理，
    Harness、busy 标记和屏幕都会照样处理完。
    """

    def request_exit(signum, frame):
        app.request_exit()

    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, request_exit)


def main():
    from nomacook_page.maix_device import MaixDevice
    from nomacook_page.runner import App

    app = App(MaixDevice())
    install_signals(app)
    try:
        app.run()
    except Exception as exc:
        # 只打印类型：异常文字可能带字幕或路径。
        print("nomacook 提前结束，类型", type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
