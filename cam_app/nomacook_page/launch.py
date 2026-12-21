"""启动 Harness 的小程序：在新进程里设好父进程死亡信号，再换成 Harness 本身。

    python3 -I launch.py <页面进程号> <Harness 程序> <参数...>

在 exec 之后、只有一个线程的新进程里运行，不在页面的多线程进程里 fork 后执行 Python
（subprocess 的 preexec_fn 有死锁风险）。只用标准库。

1. Linux 上调 prctl(PR_SET_PDEATHSIG, SIGTERM)：页面被强杀时，内核给 Harness 发 SIGTERM。
   失败（返回值不是 0、或不是 Linux）时照样启动：下次打开 NomaCook 的启动恢复会收掉没人管的 Harness。
2. 设好后核对父进程仍是页面：页面在设置之前就已经死了，内核不会补发信号，这时不启动 Harness。
3. os.execv 换成 Harness，进程号不变。
"""

import os
import signal
import sys

PR_SET_PDEATHSIG = 1
PARENT_GONE = 125


def set_parent_death_signal() -> bool:
    """成功返回 True。"""
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(PR_SET_PDEATHSIG, int(signal.SIGTERM), 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def main(argv, *, protect=set_parent_death_signal, getppid=os.getppid, execv=os.execv) -> int:
    if len(argv) < 2 or not argv[0].isdigit():
        return 2
    expected, program = int(argv[0]), argv[1]
    protect()
    if getppid() != expected:
        # 页面已经不在：不留下一个没人管的 Harness。
        return PARENT_GONE
    execv(program, [program, *argv[2:]])
    return 1  # execv 不会返回


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
