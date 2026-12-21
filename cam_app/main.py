"""NomaCook | 松果 CAM 首页应用入口。

启动预装的无界面 O5 Harness（语音、看画面、调用做菜工具），屏幕显示 NomaCook 页面。
退出：点右上角「退出」、首页让应用退出（app.need_exit）或收到 SIGTERM，都会停掉 Harness 并归还 busy 标记。
"""

import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def stop_on_signal(signum, frame):
    # SIGTERM 按正常退出处理：经过 finally 停掉 Harness、释放屏幕和 busy 标记。
    raise SystemExit(128 + signum)


def main():
    from nomacook_page.maix_device import MaixDevice
    from nomacook_page.runner import App

    signal.signal(signal.SIGTERM, stop_on_signal)
    try:
        App(MaixDevice()).run()
    except SystemExit:
        raise
    except Exception as exc:
        # 只打印类型：异常文字可能带字幕或路径。
        print("nomacook 提前结束，类型", type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
