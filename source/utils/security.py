# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2022-2026 NV Access Limited, Cyrille Bougot
# This file may be used under the terms of the GNU General Public License, version 2 or later.
# For more details see: https://github.com/nvaccess/nvda/blob/master/copying.txt

import hashlib
import os
from typing import (
	TYPE_CHECKING,
	Any,
	BinaryIO,
)

import extensionPoints
from linuxPlatform import session as _linuxSession
from logHandler import log
from winAPI.sessionTracking import isLockScreenModeActive

if TYPE_CHECKING:
	import NVDAObjects
	import scriptHandler
	import treeInterceptorHandler


def __getattr__(attrName: str) -> Any:
	"""Module level `__getattr__` used to preserve backward compatibility."""
	import NVDAState

	if NVDAState._allowDeprecatedAPI():
		if attrName == "isObjectAboveLockScreen":
			log.warning(
				"isObjectAboveLockScreen(obj) is deprecated. Instead use obj.isBelowLockScreen. ",
			)
			return _isObjectAboveLockScreen
		if attrName == "postSessionLockStateChanged":
			log.warning(
				"postSessionLockStateChanged is deprecated, use post_sessionLockStateChanged instead.",
			)
			return post_sessionLockStateChanged
	raise AttributeError(f"module {__name__!r} has no attribute {attrName!r}")


post_sessionLockStateChanged = extensionPoints.Action()
"""
Notifies when a session lock or unlock event occurs.
"""


def getSafeScripts() -> set["scriptHandler._ScriptFunctionT"]:
	"""Returns scripts which are safe to use on the lock screen."""
	from globalCommands import commands

	return {
		commands.script_reportCurrentFocus,
		commands.script_title,
		commands.script_dateTime,
		commands.script_say_battery_status,
		commands.script_moveMouseToNavigatorObject,
		commands.script_moveNavigatorObjectToMouse,
		commands.script_leftMouseClick,
		commands.script_rightMouseClick,
		commands.script_braille_scrollBack,
		commands.script_braille_scrollForward,
		commands.script_braille_routeTo,
		commands.script_braille_previousLine,
		commands.script_braille_nextLine,
		commands.script_navigatorObject_current,
		commands.script_navigatorObject_currentDimensions,
		commands.script_navigatorObject_toFocus,
		commands.script_navigatorObject_moveFocus,
		commands.script_navigatorObject_parent,
		commands.script_navigatorObject_next,
		commands.script_navigatorObject_previous,
		commands.script_navigatorObject_firstChild,
		commands.script_navigatorObject_nextInFlow,
		commands.script_navigatorObject_previousInFlow,
		commands.script_review_activate,
		commands.script_review_top,
		commands.script_review_previousLine,
		commands.script_review_currentLine,
		commands.script_review_nextLine,
		commands.script_review_bottom,
		commands.script_review_previousWord,
		commands.script_review_currentWord,
		commands.script_review_nextWord,
		commands.script_review_startOfLine,
		commands.script_review_previousCharacter,
		commands.script_review_currentCharacter,
		commands.script_review_nextCharacter,
		commands.script_review_endOfLine,
		commands.script_review_sayAll,
	}


def objectBelowLockScreenAndWindowsIsLocked(
	obj: "NVDAObjects.NVDAObject | treeInterceptorHandler.TreeInterceptor",
	shouldLog: bool = True,
) -> bool:
	"""Return True if the lock screen is active and obj is below the lock screen."""
	try:
		if not isLockScreenModeActive():
			return False

		import NVDAObjects

		if not isinstance(obj, NVDAObjects.NVDAObject):
			rootObj = getattr(obj, "rootNVDAObject", None)
			if rootObj is None:
				if shouldLog:
					log.debug(f"Unhandled object type {type(obj)}, considering object as safe.")
				return False
			obj = rootObj
		isObjectBelowLockScreen = obj.isBelowLockScreen
	except Exception:
		log.exception()
		return False

	if isObjectBelowLockScreen:
		if shouldLog and log.isEnabledFor(log.DEBUG):
			devInfo = "\n".join(obj.devInfo)
			log.debug(f"Attempt at navigating to an object below the lock screen: {devInfo}")
		return True

	return False


def _isObjectAboveLockScreen(obj: "NVDAObjects.NVDAObject") -> bool:
	log.error(
		"This function is deprecated. Instead use obj.isBelowLockScreen. ",
	)
	return not obj.isBelowLockScreen


def _isObjectBelowLockScreen(obj: "NVDAObjects.NVDAObject") -> bool:
	return _linuxSession.isBelowLockScreen(obj)


_hasSessionLockStateUnknownWarningBeenGiven = False


def warnSessionLockStateUnknown() -> None:
	"""Warn the user that the lock state of the computer can not be determined."""
	global _hasSessionLockStateUnknownWarningBeenGiven
	if _hasSessionLockStateUnknownWarningBeenGiven:
		return
	_hasSessionLockStateUnknownWarningBeenGiven = True

	log.warning(
		"NVDA is unable to determine if the session is locked."
		" While this instance of NVDA is running,"
		" your desktop will not be secure when the session is locked.",
	)

	unableToDetermineSessionLockStateMsg = _(
		"NVDA is unable to determine if the session is locked."
		" While this instance of NVDA is running,"
		" your desktop will not be secure when the session is locked.",
	)

	import wx  # noqa: I001
	import gui

	log.debug("Presenting session lock tracking failure warning.")
	gui.messageBox(
		unableToDetermineSessionLockStateMsg,
		caption=_("Lock screen not secure while using NVDA"),
		style=wx.ICON_ERROR | wx.OK,
	)


#: The read size for each chunk read from the file, prevents memory overuse with large files.
SHA_BLOCK_SIZE = 65536


def sha256_checksum(binaryReadModeFile: BinaryIO, blockSize: int = SHA_BLOCK_SIZE) -> str:
	sha256sum = hashlib.sha256()
	assert binaryReadModeFile.readable() and binaryReadModeFile.mode == "rb"
	f = binaryReadModeFile
	for block in iter(lambda: f.read(blockSize), b""):
		sha256sum.update(block)
	return sha256sum.hexdigest()


def isRunningOnSecureDesktop() -> bool:
	"""A display manager's login screen is the Linux counterpart of the secure desktop."""
	return _linuxSession.isGreeter()


def isRunningElevated() -> bool:
	"""Determine whether the process is running with root privileges."""
	return os.geteuid() == 0
