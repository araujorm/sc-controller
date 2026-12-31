"""Tests releasing of Valve devices while Steam is running."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from scc.drivers import sc2_hidapi, usb
from scc.lib import steam
from scc.lib.steam import steam_watcher
from scc.mapper import Mapper

if TYPE_CHECKING:
	from pathlib import Path

PUCK = (0x28DE, 0x1304)
DS4 = (0x054C, 0x09CC)


class _Device:
	def __init__(self, vendor: int, product: int) -> None:
		self.tp = vendor, product

	def getVendorID(self) -> int:
		return self.tp[0]

	def getProductID(self) -> int:
		return self.tp[1]

	def close(self) -> None:
		pass


class _Handled:
	closed = False

	def close(self) -> None:
		self.closed = True

	def flush(self) -> None:
		pass


@pytest.fixture
def driver(monkeypatch: pytest.MonkeyPatch):
	drv = usb.USBDriver()
	drv.steam = False
	drv.grabbed = []
	monkeypatch.setattr(steam, "is_steam_running", lambda: drv.steam)
	drv._known_ids = {PUCK: None, DS4: None}
	drv.handled = {}
	for syspath, tp in (("/puck", PUCK), ("/ds4", DS4)):
		device, handled = _Device(*tp), _Handled()
		drv._syspaths[syspath], drv._devices[device], drv.handled[syspath] = device, handled, handled
	steam_watcher.configure({"yield_to_steam": True})
	yield drv
	steam_watcher.configure({"yield_to_steam": False})


def _tick(drv: usb.USBDriver) -> None:
	steam_watcher._next_check = 0
	drv.check_steam()


def test_only_valve_devices_are_released(driver) -> None:
	_tick(driver)
	assert not driver.handled["/puck"].closed
	driver.steam = True
	_tick(driver)
	assert driver.handled["/puck"].closed
	assert not driver.handled["/ds4"].closed
	assert list(driver._syspaths) == ["/ds4"]


def test_not_grabbed_while_running_and_returned_after_exit(driver, monkeypatch: pytest.MonkeyPatch) -> None:
	driver.steam = True
	_tick(driver)
	assert driver.handle_new_device("/puck", *PUCK) is True
	assert "/puck" not in driver._syspaths
	calls = []
	driver.steam = False
	_tick(driver)
	monkeypatch.setattr(driver, "handle_new_device", lambda *a: calls.append(a))
	driver.mainloop()
	assert calls == [("/puck", *PUCK)]


def test_device_unplugged_while_steam_is_running_is_forgotten(driver) -> None:
	driver.steam = True
	_tick(driver)
	driver.handle_removed_device("/puck", *PUCK)
	driver.steam = False
	_tick(driver)
	assert driver._retry_devices == []


def test_disabled_by_config(driver) -> None:
	driver.steam = True
	steam_watcher.configure({"yield_to_steam": False})
	_tick(driver)
	assert not driver.handled["/puck"].closed


def test_disabling_returns_devices(driver) -> None:
	driver.steam = True
	_tick(driver)
	steam_watcher.configure({"yield_to_steam": False})
	_tick(driver)
	assert driver._retry_devices == [("/puck", PUCK)]


def test_steam_state_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
	calls = []
	monkeypatch.setattr(steam, "is_steam_running", lambda: calls.append(1) or True)
	watcher = steam.SteamWatcher()
	assert not watcher.should_yield()  # Disabled by default
	watcher.configure({"yield_to_steam": True})
	assert watcher.should_yield()
	assert watcher.should_yield()
	assert len(calls) == 1


@pytest.mark.parametrize(
	("pid", "comm", "expected"),
	[("42\n", "steam\n", True), ("42", "bash\n", False), ("43", "steam\n", False), ("", "steam\n", False)],
)
def test_linux_detection(tmp_path: Path, pid: str, comm: str, expected: bool) -> None:
	(tmp_path / "42").mkdir()
	(tmp_path / "42" / "comm").write_text(comm)
	(tmp_path / "steam.pid").write_text(pid)
	assert steam._is_running_linux(tmp_path / "steam.pid", tmp_path) is expected
	assert steam._is_running_linux(tmp_path / "missing", tmp_path) is False


@pytest.mark.parametrize(
	("pid", "path", "expected"),
	[
		(42, r"C:\Program Files (x86)\Steam\steam.exe", True),
		(42, r"D:\Games\Steam\Steam.exe", True),
		(42, r"C:\Windows\notepad.exe", False),  # PID reused after crash
		(42, None, False),  # Not running anymore
		(0, r"C:\Program Files (x86)\Steam\steam.exe", False),
	],
)
def test_windows_detection(monkeypatch: pytest.MonkeyPatch, pid: int, path: str | None, expected: bool) -> None:
	monkeypatch.setattr(steam, "_windows_steam_pid", lambda: pid)
	monkeypatch.setattr(steam, "_windows_process_path", lambda _pid: path)
	assert steam._is_running_windows() is expected


def test_windows_registry(monkeypatch: pytest.MonkeyPatch) -> None:
	class Key:
		def __enter__(self) -> Key:
			return self

		def __exit__(self, *a) -> None:
			pass

	def open_key(root, path: str) -> Key:
		assert (root, path) == ("HKCU", r"Software\Valve\Steam\ActiveProcess")
		return Key()

	winreg = SimpleNamespace(HKEY_CURRENT_USER="HKCU", OpenKey=open_key, QueryValueEx=lambda _key, name: ({"pid": 42}[name], 4))
	monkeypatch.setitem(sys.modules, "winreg", winreg)
	assert steam._windows_steam_pid() == 42

	def missing(*a) -> None:
		raise FileNotFoundError

	winreg.OpenKey = missing
	assert steam._windows_steam_pid() == 0


def test_hidapi_driver_releases_and_returns(driver, monkeypatch: pytest.MonkeyPatch) -> None:
	opened = []

	class Device:
		def __init__(self, drv, info: dict) -> None:
			self.drv, self.path = drv, info["path"]
			opened.append(self.path)

		def close(self) -> None:
			self.drv.devices.pop(self.path, None)

	monkeypatch.setattr(sc2_hidapi, "SC2HIDDevice", Device)
	hidapi = sc2_hidapi.SC2Driver(None)
	found = {b"puck": {"path": b"puck"}}
	hidapi._apply_scan(found)
	assert list(hidapi.devices) == [b"puck"]
	driver.steam = True
	steam_watcher._next_check = 0
	hidapi._apply_scan(found)
	assert hidapi.devices == {}
	driver.steam = False
	steam_watcher._next_check = 0
	hidapi._apply_scan(found)
	assert opened == [b"puck", b"puck"]


def test_device_is_reset_before_returned_to_kernel() -> None:
	calls = []

	class Handle:
		def __getattr__(self, name: str):
			return lambda *a: calls.append((name, *a))

	device = usb.SCUSBDevice(None, Handle())
	device._claimed, device._detached = [2], [0, 2]
	device.close()
	assert calls == [
		("releaseInterface", 2), ("resetDevice",), ("attachKernelDriver", 0), ("attachKernelDriver", 2), ("close",),
	]


def test_late_input_is_ignored_after_close() -> None:
	received = []

	class Transfer:
		submitted = 0

		def setInterrupt(self, _endpoint, _size, callback) -> None:
			self.callback = callback

		def submit(self) -> None:
			self.submitted += 1

		def getStatus(self) -> int:
			return usb.usb1.TRANSFER_COMPLETED

		def getActualLength(self) -> int:
			return 64

		def getBuffer(self) -> bytes:
			return bytes(64)

	class Handle:
		transfer = Transfer()

		def getTransfer(self) -> Transfer:
			return self.transfer

		def __getattr__(self, name: str):
			return lambda *a: None

	device = usb.SCUSBDevice(None, Handle())
	device.set_input_interrupt(3, 64, lambda endpoint, _data: received.append(endpoint))
	transfer = Handle.transfer
	transfer.callback(transfer)
	assert (received, transfer.submitted) == ([3], 2)
	device.close()
	transfer.callback(transfer)
	assert (received, transfer.submitted) == ([3], 2)


def test_virtual_gamepad_is_removed_and_restored(monkeypatch: pytest.MonkeyPatch) -> None:
	log = []

	class Gamepad:
		def __init__(self) -> None:
			log.append("created")

		def getDescriptor(self) -> int:
			return 7

		def __del__(self) -> None:
			log.append("destroyed")

	poller = SimpleNamespace(unregister=lambda fd: log.append(fd))
	monkeypatch.setattr(Mapper, "create_gamepad", lambda *_a: Gamepad())
	mapper = Mapper(None, None, keyboard=None, mouse=None, gamepad=True, poller=poller)
	mapper.syn_list.add(mapper.gamepad)
	mapper.suspend_gamepad()
	mapper.suspend_gamepad()
	assert log == ["created", 7, "destroyed"]
	assert mapper.resume_gamepad()
	assert not mapper.resume_gamepad()
	assert log == ["created", 7, "destroyed", "created"]


def test_disabled_gamepad_stays_disabled() -> None:
	mapper = Mapper(None, None, keyboard=None, mouse=None, gamepad=False)
	mapper.suspend_gamepad()
	assert not mapper.resume_gamepad()
