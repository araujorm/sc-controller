"""Common code for all (one) USB-based drivers.

Driver that uses USB has to call
register_hotplug_device(callback, vendor_id, product_id, on_failure=None)
method to get notified about connected USB devices.

Callback will be called with following arguments:
	callback(device, handle)

Callback has to return created (SC?)USBDevice instance or None.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

import usb1

from scc.lib.steam import steam_watcher

if TYPE_CHECKING:
	from usb1 import USBContext, USBDevice, USBDeviceHandle, USBTransfer

	from scc.drivers.linux.hiddrv import HIDDrvFakeDaemon
	from scc.sccdaemon import SCCDaemon

log = logging.getLogger("USB")

VALVE_VENDOR_ID = 0x28DE


class SCUSBDevice:
	"""Base class for all handled usb devices."""

	def __init__(self, device: USBDevice, handle: USBDeviceHandle) -> None:
		self.device: USBDevice = device
		self.handle: USBDeviceHandle = handle
		self.syspath: str | None = None
		self._closed: bool = False
		self._claimed: list[int] = []
		self._detached: list[int] = []  # interfaces taken from kernel driver
		self._cmsg = []  # controll messages
		self._rmsg = []  # requests (excepts response)
		self._transfer_list: list[USBTransfer] = []

	def set_input_interrupt(self, endpoint: int, size: int, callback) -> None:
		"""Set up input transfer

		callback(endpoint, data) is called repeadedly with every packed received.
		"""

		def callback_wrapper(transfer: USBTransfer) -> None:
			if self._closed:
				return
			if transfer.getStatus() != usb1.TRANSFER_COMPLETED or transfer.getActualLength() != size:
				return

			data = transfer.getBuffer()
			try:
				callback(endpoint, data)
			except Exception:
				log.exception("Failed to handle received data")
			finally:
				try:  # https://github.com/C0rn3j/sc-controller/issues/57
					transfer.submit()
				except Exception:
					log.exception("Failed to submit the transfer!")

		transfer = self.handle.getTransfer()
		transfer.setInterrupt(
			usb1.ENDPOINT_IN | endpoint,
			size,
			callback=callback_wrapper,
		)
		transfer.submit()
		self._transfer_list.append(transfer)

	def send_control(self, index, data):
		"""Schedules writing control to device."""
		zeros = b"\x00" * (64 - len(data))

		self._cmsg.insert(
			0,
			(
				0x21,  # request_type
				0x09,  # request
				0x0300,  # value
				index,
				data + zeros,
				0,  # Timeout
			),
		)

	def overwrite_control(self, index, data) -> None:
		"""Similar to send_control, but this one checks and overwrites already scheduled controll for same device/index."""
		for x in self._cmsg:
			x_index, x_data, x_timeout = x[-3:]
			# First 3 bytes are for PacketType, size and ConfigType
			if x_index == index and x_data[0:3] == data[0:3]:
				self._cmsg.remove(x)
				break
		self.send_control(index, data)

	def make_request(self, index, callback, data, size=64) -> None:
		"""Schedule a synchronous request that requires response.

		Request is done ASAP and provided callback is called with received data.
		"""
		self._rmsg.append(
			(
				(
					0x21,  # request_type
					0x09,  # request
					0x0300,  # value
					index,
					data,
				),
				index,
				size,
				callback,
			),
		)

	def flush(self) -> None:
		"""Flush all prepared control messages to the device."""
		while len(self._cmsg):
			msg = self._cmsg.pop()
			self.handle.controlWrite(*msg)

		while len(self._rmsg):
			msg, index, size, callback = self._rmsg.pop()
			self.handle.controlWrite(*msg)
			data = self.handle.controlRead(
				0xA1,  # request_type
				0x01,  # request
				0x0300,  # value
				index,
				size,
			)
			callback(data)

	def force_restart(self) -> None:
		"""Restart device, close handle and try to re-grab it again.

		Don't use unless absolutely necessary.
		"""
		tp = self.device.getVendorID(), self.device.getProductID()
		syspath = self.syspath
		self.close()
		if syspath:
			_usb._retry_devices.append((syspath, tp))
		else:
			log.error("force_restart: no syspath for %.4x:%.4x, cannot queue for retry", *tp)

	def claim(self, number: int) -> None:
		"""Remember list of claimed interfaces and allow to unclaim them all at once using unclaim() method

		or automatically when device is closed.
		"""
		self.handle.claimInterface(number)
		self._claimed.append(number)

	def claim_by(self, klass: int, subclass: int, protocol: int) -> int:
		"""Claim all interfaces with specified parameters.

		Return number of claimed interfaces
		"""
		rv = 0
		for inter in self.device[0]:
			for setting in inter:
				number = setting.getNumber()
				if self.handle.kernelDriverActive(number):
					self.handle.detachKernelDriver(number)
					self._detached.append(number)
				ksp = setting.getClass(), setting.getSubClass(), setting.getProtocol()
				if ksp == (klass, subclass, protocol):
					self.claim(number)
					rv += 1
		return rv

	def unclaim(self) -> None:
		"""Unclaim all claimed interfaces."""
		for number in self._claimed:
			try:
				self.handle.releaseInterface(number)
			except usb1.USBErrorNoDevice:
				# Safe to ignore, happens when USB is removed
				log.debug("Failed unclaiming device - no device - USB removed?")
		self._claimed = []

	def attach_kernel_drivers(self) -> None:
		"""Return all interfaces that were taken from kernel drivers, not only those claimed later."""
		for number in self._detached:
			try:
				self.handle.attachKernelDriver(number)
			except (usb1.USBErrorNotFound, usb1.USBErrorBusy) as e:
				log.debug("Kernel driver not attached to interface %s: %s", number, e)
			except usb1.USBErrorNoDevice:
				log.debug("Failed attaching kernel driver - no device - USB removed?")
		self._detached = []

	def close(self) -> None:
		"""Called after device is disconnected."""
		# Data received before may still be waiting to be processed
		self._closed = True
		# Device is reset before it's returned to kernel, so drivers (or Steam) are not interrupted while using it
		for fn in (self.unclaim, self.handle.resetDevice, self.attach_kernel_drivers, self.handle.close):
			try:
				fn()
			except usb1.USBErrorNoDevice:
				log.debug("Device disconnected while closing")
			except Exception:
				log.exception("Unknown error closing device")


class USBDriver:
	def __init__(self) -> None:
		self.daemon: SCCDaemon | HIDDrvFakeDaemon | None = None
		self._known_ids = {}
		self._fail_cbs = {}
		self._devices = {}
		self._syspaths = {}
		self._started: bool = False
		self._retry_devices = []
		self._retry_devices_timer = 0
		self._ctx: USBContext | None = None  # Set by start method
		self._changed: int = 0
		self._yielding: bool = False
		# Valve devices left alone while Steam is running
		self._yielded_devices: dict[str, tuple[int, int]] = {}

	def set_daemon(self, daemon: SCCDaemon | HIDDrvFakeDaemon) -> None:
		self.daemon = daemon

	def on_exit(self, *a) -> None:
		"""Close all devices and unclaim all interfaces."""
		if len(self._devices):
			log.debug("Releasing devices...")
			to_release, self._devices, self._syspaths = self._devices.values(), {}, {}
			for d in to_release:
				d.close()

	def start(self) -> None:
		self._ctx = usb1.USBContext()

		def fd_cb(*a) -> None:
			self._changed += 1

		def register_fd(fd, events, *a) -> None:
			self.daemon.get_poller().register(fd, events, fd_cb)

		def unregister_fd(fd, *a) -> None:
			self.daemon.get_poller().unregister(fd)

		self._ctx.setPollFDNotifiers(register_fd, unregister_fd)
		for fd, events in self._ctx.getPollFDList():
			register_fd(fd, events)
		self._started = True

	def handle_new_device(self, syspath: str, vendor: int, product: int) -> bool | None:
		tp = vendor, product
		handle = None
		if tp not in self._known_ids:
			return None
		if self._yielding and vendor == VALVE_VENDOR_ID:
			log.debug("Leaving USB device %.4x:%.4x to Steam", *tp)
			self._yielded_devices[syspath] = tp
			return True
		bus, dev = self.daemon.get_device_monitor().get_usb_address(syspath)
		for device in self._ctx.getDeviceIterator():
			if (bus, dev) == (device.getBusNumber(), device.getDeviceAddress()):
				try:
					handle = device.open()
					break
				except usb1.USBError as e:
					log.exception("Failed to open USB device %.4x:%.4x : %s", tp[0], tp[1], e)
					if tp in self._fail_cbs:
						self._fail_cbs[tp](syspath, *tp)
						return None
					if self.daemon:
						self.daemon.add_error(
							f"usb:{tp[0]}:{tp[1]}",
							f"Failed to open USB device: {e}",
						)
					return None
		else:
			return None

		callback = self._known_ids[tp]
		handled_device = None
		try:
			handled_device = callback(device, handle)
		except usb1.USBErrorBusy as e:
			log.exception("Failed to claim USB device %.4x:%.4x : %s", tp[0], tp[1], e)
			if tp in self._fail_cbs:
				device.close()
				self._fail_cbs[tp](syspath, *tp)
				return False
			if self.daemon:
				self.daemon.add_error(
					f"usb:{tp[0]}:{tp[1]}",
					f"Failed to claim USB device: {e}",
				)
			self._retry_devices.append((syspath, tp))
			device.close()
			return True
		if handled_device:
			handled_device.syspath = syspath
			self._devices[device] = handled_device
			self._syspaths[syspath] = device
			log.debug("USB device added: %.4x:%.4x", *tp)
			self.daemon.remove_error(f"usb:{tp[0]}:{tp[1]}")
			return True
		log.warning("Known USB device ignored: %.4x:%.4x", *tp)
		device.close()
		return False

	def handle_removed_device(self, syspath: str, vendor: int, product: int) -> None:
		self._yielded_devices.pop(syspath, None)
		if syspath in self._syspaths:
			device = self._syspaths[syspath]
			handled_device = self._devices[device]
			del self._syspaths[syspath]
			del self._devices[device]
			handled_device.close()
			try:
				device.close()
			except usb1.USBErrorNoDevice:
				log.debug("Exception closing device - no device - USB removed?")
				# Safe to ignore, happens when device is physically removed

	def register_hotplug_device(self, callback, vendor_id: int, product_id: int, on_failure) -> None:
		self._known_ids[vendor_id, product_id] = callback
		if on_failure:
			self._fail_cbs[vendor_id, product_id] = on_failure
		monitor = self.daemon.get_device_monitor()
		monitor.add_callback("usb", vendor_id, product_id, self.handle_new_device, self.handle_removed_device)
		log.debug("Registered USB driver for %.4x:%.4x", vendor_id, product_id)

	def unregister_hotplug_device(self, callback, vendor_id: int, product_id: int) -> None:
		if self._known_ids.get((vendor_id, product_id)) == callback:
			del self._known_ids[vendor_id, product_id]
			if (vendor_id, product_id) in self._fail_cbs:
				del self._fail_cbs[vendor_id, product_id]
			log.debug("Unregistred USB driver for %.4x:%.4x", vendor_id, product_id)

	def check_steam(self) -> None:
		"""Release Valve devices when Steam is started and grab them back after it exits."""
		if steam_watcher.should_yield() == self._yielding:
			return
		self._yielding = not self._yielding
		if self._yielding:
			log.info("Steam is running, releasing Valve devices")
			for syspath, device in list(self._syspaths.items()):
				tp = device.getVendorID(), device.getProductID()
				if tp[0] == VALVE_VENDOR_ID:
					self.handle_removed_device(syspath, *tp)
					self._yielded_devices[syspath] = tp
		else:
			log.info("Steam is not running, grabbing Valve devices")
			yielded, self._yielded_devices = self._yielded_devices, {}
			for syspath, tp in yielded.items():
				self._retry_devices.append((syspath, tp))
			self._retry_devices_timer = 0

	def mainloop(self) -> None:
		self.check_steam()
		if self._changed > 0:
			self._ctx.handleEventsTimeout()
			self._changed = 0

		for d in self._devices.values():  # TODO: don't use .values() here
			try:
				d.flush()
			except usb1.USBErrorPipe:
				log.exception("USB device %s disconnected durring flush", d)
				d.close()
				break
		if len(self._retry_devices):
			if time.time() > self._retry_devices_timer:
				self._retry_devices_timer = time.time() + 5.0
				lst, self._retry_devices = self._retry_devices, []
				for syspath, (vendor, product) in lst:
					self.handle_new_device(syspath, vendor, product)


# USBDriver should be process-wide singleton
_usb = USBDriver()


def init(daemon: SCCDaemon, config: dict) -> bool:
	_usb.set_daemon(daemon)
	# Known before the first device is found, so nothing is grabbed from running Steam
	_usb.check_steam()
	daemon.add_on_exit(_usb.on_exit)
	daemon.add_mainloop(_usb.mainloop)
	return True


def start(daemon: SCCDaemon) -> None:
	_usb.start()


def register_hotplug_device(callback, vendor_id: int, product_id: int, on_failure=None) -> None:
	_usb.register_hotplug_device(callback, vendor_id, product_id, on_failure)


def unregister_hotplug_device(callback, vendor_id: int, product_id: int) -> None:
	_usb.unregister_hotplug_device(callback, vendor_id, product_id)
