"""macOS 状态提示音：复用 :mod:`core.sound` 的 WAV 合成，用 ``afplay`` 播放。

为什么是 ``afplay`` 而不是 AudioToolbox
--------------------------------------
提示音的 WAV 是 :mod:`core.sound` 用纯 Python 算出来的（``math`` + ``struct``），
那部分没有任何平台依赖。macOS 只需要「把文件异步播出来」这一步，而
``/usr/bin/afplay`` 是系统自带、行为稳定、不需要任何框架绑定。
用 ``subprocess`` 起一个后台进程即可，播放失败也只是听不到提示音。
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess

log = logging.getLogger(__name__)

#: afplay 的绝对路径（找不到时为 None，此时 available() 返回 False）
_AFPLAY = shutil.which("afplay") or (
    "/usr/bin/afplay" if os.path.exists("/usr/bin/afplay") else None)


class MacAudio:
    """提示音后端。"""

    def __init__(self) -> None:
        self._enabled = True

    def available(self) -> bool:
        return _AFPLAY is not None

    def play(self, cue: str) -> bool:
        if not self._enabled or _AFPLAY is None:
            return False
        try:
            from core import sound as snd

            path = snd.wav_path(cue)
        except Exception:  # pragma: no cover - 合成/落盘失败只可能是极端情况
            log.debug("提示音合成失败", exc_info=True)
            return False
        try:
            subprocess.Popen(
                [_AFPLAY, path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        except Exception:  # pragma: no cover - 设备被独占等
            log.debug("afplay 启动失败", exc_info=True)
            return False

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
