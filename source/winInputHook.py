# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2006-2026 NV Access Limited, Linda contributors
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Input hook callback registration for Linda on Linux."""

from linuxPlatform import inputHook as _linuxInputHook

keyDownCallback = None
keyUpCallback = None
mouseCallback = None


def initialize():
	_linuxInputHook.initialize()


def setCallbacks(keyUp=None, keyDown=None, mouse=None):
	global keyUpCallback, keyDownCallback, mouseCallback
	if keyUp:
		keyUpCallback = keyUp
	if keyDown:
		keyDownCallback = keyDown
	if mouse:
		mouseCallback = mouse


def terminate():
	_linuxInputHook.terminate()
