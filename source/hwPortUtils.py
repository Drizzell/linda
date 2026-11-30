# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2001-2026 Chris Liechti, NV Access Limited, Babbage B.V., Leonard de Ruijter,
# Linda contributors

"""Utilities for working with hardware connection ports."""

import typing

import config
from linuxPlatform import noteNoLinuxImplementation


def _isDebug():
	return config.conf["debugLog"]["hwIo"]


def listComPorts(onlyAvailable: bool = True) -> typing.Iterator[dict]:
	"""List serial ports on the system.
	:param onlyAvailable: Only return ports that are currently available.
	:return: Dicts including keys of port, friendlyName and hardwareID.
	"""
	# Listing from udev belongs with native Linux serial/HID/USB device I/O.
	noteNoLinuxImplementation("hwPortUtils.listComPorts")
	return
	yield


def listUsbDevices(onlyAvailable: bool = True) -> typing.Iterator[dict]:
	"""List USB devices on the system.
	:param onlyAvailable: Only return devices that are currently available.
	:return: Generates dicts including keys of usbID (VID and PID), devicePath and hardwareID.
	"""
	noteNoLinuxImplementation("hwPortUtils.listUsbDevices")
	return
	yield


def listHidDevices(onlyAvailable: bool = True) -> typing.Iterator[dict]:
	"""List HID devices on the system.
	:param onlyAvailable: Only return devices that are currently available.
	:return: Generates dicts including keys such as hardwareID,
		usbID (in the form "VID_xxxx&PID_xxxx")
		and devicePath.
	"""
	noteNoLinuxImplementation("hwPortUtils.listHidDevices")
	return
	yield
