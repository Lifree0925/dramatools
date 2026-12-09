"""控制台子进程的统一入口。

sidecar 被 PyInstaller 以 console=False 打包后自身没有控制台，Windows 会为
它启动的每个控制台程序新建黑色终端窗口；整剧拆解时逐帧调用 ffmpeg 会因此
反复弹窗，所以所有外部命令都经由这里附加 CREATE_NO_WINDOW。
"""

from __future__ import annotations

import subprocess
import sys
from typing import Any

CREATE_NO_WINDOW = 0x08000000


def run_hidden(args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
    """在 Windows 下隐藏子进程控制台窗口，其余参数与返回值同 subprocess.run。

    非 Windows 平台保持调用方传入的 creationflags（没有就不传）。
    """
    if sys.platform == "win32":
        kwargs["creationflags"] = int(kwargs.get("creationflags", 0)) | CREATE_NO_WINDOW
    # check 由调用方决定，本函数只负责透传并隐藏控制台窗口
    return subprocess.run(args, **kwargs)  # noqa: S603, PLW1510
