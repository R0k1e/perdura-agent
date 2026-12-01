"""The operating-system processes one browser launch started.

A Playwright session is two processes the runtime does not answer for: the
Playwright driver, and the browser that driver launched. Playwright starts the
browser as the leader of its own process group, and every helper it spawns
(GPU, network service, renderers) joins that group. The launch reads the
browser's own process id from the browser it launched; the driver is that
browser's parent. Nothing here searches the process table.
"""

from __future__ import annotations

import os
import signal
from typing import TYPE_CHECKING

import psutil
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from playwright.async_api import Browser

_BROWSER_PROCESS_TYPE = "browser"


class _ProcessInfoEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    type: str
    id: int = Field(gt=0)


class _ProcessInfo(BaseModel):
    """The part of CDP's `SystemInfo.getProcessInfo` answer this module reads."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    entries: tuple[_ProcessInfoEntry, ...] = Field(alias="processInfo")


class LaunchedProcesses:
    """The Playwright driver process and the browser process group it launched."""

    def __init__(self, *, driver: psutil.Process, browser: psutil.Process) -> None:
        self._driver = driver
        self._browser = browser

    @classmethod
    async def of(cls, browser: Browser) -> LaunchedProcesses:
        """Read the processes behind one freshly launched Chromium browser."""

        session = await browser.new_browser_cdp_session()
        try:
            answer = await session.send("SystemInfo.getProcessInfo")
        finally:
            await session.detach()
        info = _ProcessInfo.model_validate(answer)
        browser_pids = tuple(
            entry.id for entry in info.entries if entry.type == _BROWSER_PROCESS_TYPE
        )
        if len(browser_pids) != 1:
            raise RuntimeError(
                "LaunchedProcesses.of: expected exactly one browser process; "
                f"browser_pids={browser_pids!r}"
            )
        browser_process = psutil.Process(browser_pids[0])
        if os.getpgid(browser_process.pid) != browser_process.pid:
            raise RuntimeError(
                "LaunchedProcesses.of: the browser does not lead its own process "
                f"group; browser_pid={browser_process.pid} "
                f"pgid={os.getpgid(browser_process.pid)}"
            )
        driver_process = browser_process.parent()
        if driver_process is None:
            raise RuntimeError(
                "LaunchedProcesses.of: the browser has no Playwright driver parent; "
                f"browser_pid={browser_process.pid}"
            )
        return cls(driver=driver_process, browser=browser_process)

    def terminate(self) -> None:
        """Kill the browser's process group, then the Playwright driver.

        A process that already ended, or whose id now names another process,
        is left alone.
        """

        if self._browser.is_running():
            try:
                os.killpg(self._browser.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            self._driver.kill()
        except psutil.NoSuchProcess:
            pass


__all__ = ["LaunchedProcesses"]
