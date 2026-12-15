"""run_hidden 的平台差异：只验证参数注入，不启动真实进程。"""

from __future__ import annotations

import subprocess

import pytest

from core import subprocess_utils
from core.subprocess_utils import CREATE_NO_WINDOW, run_hidden


@pytest.fixture
def fake_run(monkeypatch):
    calls: list[tuple[tuple, dict]] = []
    completed = subprocess.CompletedProcess(args=["ffmpeg"], returncode=0, stdout="", stderr="")

    def recorder(*args, **kwargs):
        calls.append((args, kwargs))
        return completed

    monkeypatch.setattr(subprocess_utils.subprocess, "run", recorder)
    return calls, completed


def _patch_platform(monkeypatch, platform: str) -> None:
    monkeypatch.setattr(subprocess_utils.sys, "platform", platform)


def test_windows_injects_create_no_window(fake_run, monkeypatch):
    _patch_platform(monkeypatch, "win32")
    calls, completed = fake_run

    result = run_hidden(
        ["ffmpeg", "-version"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert result is completed
    args, kwargs = calls[0]
    assert args == (["ffmpeg", "-version"],)
    assert kwargs["creationflags"] == 0x08000000
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["timeout"] == 15
    assert kwargs["check"] is False


def test_windows_ors_existing_creationflags(fake_run, monkeypatch):
    _patch_platform(monkeypatch, "win32")
    calls, _ = fake_run

    run_hidden(["ffmpeg"], creationflags=0x00000010)

    assert calls[0][1]["creationflags"] == 0x00000010 | CREATE_NO_WINDOW


def test_non_windows_does_not_inject_creationflags(fake_run, monkeypatch):
    _patch_platform(monkeypatch, "linux")
    calls, _ = fake_run

    run_hidden(["ffmpeg"], capture_output=True, text=True, timeout=5)

    assert "creationflags" not in calls[0][1]
    assert calls[0][1]["timeout"] == 5


def test_non_windows_keeps_caller_creationflags(fake_run, monkeypatch):
    _patch_platform(monkeypatch, "linux")
    calls, _ = fake_run

    run_hidden(["ffmpeg"], creationflags=0x00000010)

    assert calls[0][1]["creationflags"] == 0x00000010
