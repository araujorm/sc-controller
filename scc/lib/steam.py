"""Detection of running Steam client."""

from __future__ import annotations

import sys
import time
from pathlib import Path

# How often is checked whether Steam is running, in seconds
CHECK_INTERVAL = 2.0
STEAM_PID_FILE = Path("~/.steam/steam.pid")


def _is_running_linux(pid_file: Path = STEAM_PID_FILE, proc: Path = Path("/proc")) -> bool:
	# PID file is written on startup, but it's not removed when Steam exits, so process has to be verified as well
	try:
		pid = int(pid_file.expanduser().read_text().strip())
		return (proc / str(pid) / "comm").read_text().strip() == "steam"
	except (OSError, ValueError):
		return False


def _windows_steam_pid() -> int:
	import winreg

	try:
		with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam\ActiveProcess") as key:
			return int(winreg.QueryValueEx(key, "pid")[0])
	except (OSError, TypeError, ValueError):
		return 0


def _windows_process_path(pid: int) -> str | None:
	"""Return path to executable of running process or None if there is no such process."""
	import ctypes
	from ctypes import wintypes

	PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
	STILL_ACTIVE = 259

	kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
	kernel32.OpenProcess.argtypes = wintypes.DWORD, wintypes.BOOL, wintypes.DWORD
	kernel32.OpenProcess.restype = wintypes.HANDLE
	kernel32.GetExitCodeProcess.argtypes = wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)
	kernel32.GetExitCodeProcess.restype = wintypes.BOOL
	kernel32.QueryFullProcessImageNameW.argtypes = (
		wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
	)
	kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
	kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
	kernel32.CloseHandle.restype = wintypes.BOOL

	handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
	if not handle:
		return None
	try:
		code = wintypes.DWORD()
		if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != STILL_ACTIVE:
			return None
		size = wintypes.DWORD(32768)
		path = ctypes.create_unicode_buffer(size.value)
		if not kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
			return None
		return path.value
	finally:
		kernel32.CloseHandle(handle)


def _is_running_windows() -> bool:
	# PID is reset to zero on clean exit, but it stays there after crash and may be reused by unrelated process
	pid = _windows_steam_pid()
	if pid == 0:
		return False
	path = _windows_process_path(pid)
	return path is not None and path.replace("/", "\\").rsplit("\\", 1)[-1].lower() == "steam.exe"


def is_steam_running() -> bool:
	"""Return True if Steam client of the current user is running, no matter if its window is active or even visible."""
	if sys.platform == "linux":
		return _is_running_linux()
	if sys.platform == "win32":
		return _is_running_windows()
	return False


class SteamWatcher:
	"""Tells drivers when Valve controllers should be left to Steam."""

	def __init__(self) -> None:
		self._enabled = False
		self._running = False
		self._next_check = 0.0

	def configure(self, config: dict) -> None:
		"""Has to be called when configuration is loaded or changed."""
		self._enabled = bool(config["yield_to_steam"])
		self._next_check = 0.0

	def should_yield(self) -> bool:
		"""Return True if it is enabled in config and Steam is running. Cheap enough to be called from mainloop."""
		now = time.monotonic()
		if now >= self._next_check:
			self._next_check = now + CHECK_INTERVAL
			self._running = self._enabled and is_steam_running()
		return self._running


# Shared by all drivers
steam_watcher = SteamWatcher()
