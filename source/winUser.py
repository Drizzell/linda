# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2006-2026 NV Access Limited, Linda contributors
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Linux-backed compatibility subset of NVDA's winUser module."""

from ctypes import c_short

HWNDVal = int

# Mouse event flags
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
WHEEL_DELTA = 120
MOUSEEVENTF_ABSOLUTE = 0x8000

# Window messages
WM_NULL = 0
WM_DESTROY = 2
WM_PAINT = 0x000F
WM_QUIT = 18
WM_NOTIFY = 78
WM_TIMER = 0x0113
WM_DEVICECHANGE = 537
WM_DISPLAYCHANGE = 0x7E
WM_USER = 1024

# ShowWindow commands
SW_HIDE = 0
SW_SHOWNORMAL = 1
SW_SHOWNA = 8

# MapVirtualKey constants
MAPVK_VK_TO_CHAR = 2
MAPVK_VSC_TO_VK_EX = 3

# Key event flags
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002

# StickyKeys flags
SKF_STICKYKEYSON = 0x00000001
SKF_AUDIBLEFEEDBACK = 0x00000040
SKF_TRISTATE = 0x00000080
SKF_TWOKEYSOFF = 0x00000100

# Clipboard formats
CF_TEXT = 1
CF_UNICODETEXT = 13

# Virtual key codes
VK_LBUTTON = 1
VK_RBUTTON = 2
VK_CANCEL = 3
VK_MBUTTON = 4
VK_XBUTTON1 = 5
VK_XBUTTON2 = 6
VK_BACK = 8
VK_TAB = 9
VK_CLEAR = 12
VK_RETURN = 13
VK_SHIFT = 16
VK_CONTROL = 17
VK_MENU = 18
VK_PAUSE = 19
VK_CAPITAL = 20
VK_FINAL = 0x18
VK_ESCAPE = 0x1B
VK_CONVERT = 0x1C
VK_NONCONVERT = 0x1D
VK_ACCEPT = 0x1E
VK_MODECHANGE = 0x1F
VK_SPACE = 32
VK_PRIOR = 33
VK_NEXT = 34
VK_END = 35
VK_HOME = 36
VK_LEFT = 37
VK_UP = 38
VK_RIGHT = 39
VK_DOWN = 40
VK_SELECT = 41
VK_PRINT = 42
VK_EXECUTE = 43
VK_SNAPSHOT = 44
VK_INSERT = 45
VK_DELETE = 46
VK_HELP = 47
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_APPS = 0x5D
VK_SLEEP = 0x5F
VK_NUMPAD0 = 0x60
VK_NUMPAD1 = 0x61
VK_NUMPAD2 = 0x62
VK_NUMPAD3 = 0x63
VK_NUMPAD4 = 0x64
VK_NUMPAD5 = 0x65
VK_NUMPAD6 = 0x66
VK_NUMPAD7 = 0x67
VK_NUMPAD8 = 0x68
VK_NUMPAD9 = 0x69
VK_MULTIPLY = 0x6A
VK_ADD = 0x6B
VK_SEPARATOR = 0x6C
VK_SUBTRACT = 0x6D
VK_DECIMAL = 0x6E
VK_DIVIDE = 0x6F
VK_F1 = 0x70
VK_F2 = 0x71
VK_F3 = 0x72
VK_F4 = 0x73
VK_F5 = 0x74
VK_F6 = 0x75
VK_F7 = 0x76
VK_F8 = 0x77
VK_F9 = 0x78
VK_F10 = 0x79
VK_F11 = 0x7A
VK_F12 = 0x7B
VK_F13 = 0x7C
VK_F14 = 0x7D
VK_F15 = 0x7E
VK_F16 = 0x7F
VK_F17 = 0x80
VK_F18 = 0x81
VK_F19 = 0x82
VK_F20 = 0x83
VK_F21 = 0x84
VK_F22 = 0x85
VK_F23 = 0x86
VK_F24 = 0x87
VK_NUMLOCK = 0x90
VK_SCROLL = 0x91
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_NONE = 0xFF

# Message box flags
MB_OK = 0
MB_RETRYCANCEL = 5
MB_ICONERROR = 0x10
MB_SYSTEMMODAL = 0x1000
IDRETRY = 4
IDCANCEL = 3

# WinEvent constants kept for compatibility
CHILDID_SELF = 0
OBJID_CLIENT = -4
EVENT_OBJECT_STATECHANGE = 0x800A
EVENT_OBJECT_VALUECHANGE = 0x800E


def LOBYTE(word):
	return word & 0xFF


def HIBYTE(word):
	return word >> 8


def MAKEWORD(lo, hi):
	return (hi << 8) + lo


def LOWORD(long):
	return long & 0xFFFF


def HIWORD(long):
	return long >> 16


def GET_X_LPARAM(lp):
	return c_short(LOWORD(lp)).value


def GET_Y_LPARAM(lp):
	return c_short(HIWORD(lp)).value


def MAKELONG(lo, hi):
	return (hi << 16) + lo


def getKeyState(v):
	from linuxPlatform import inputHook, pointer

	if v in pointer.BUTTON_VKS:
		return pointer.keyState(v)
	return inputHook.getKeyState(v)


def keybd_event(*args):
	from linuxPlatform import inputHook

	return inputHook.keybdEvent(*args)


def mouse_event(*args):
	from linuxPlatform import pointer

	return pointer.mouseEvent(*args)


def setCursorPos(x, y):
	from linuxPlatform import pointer

	return pointer.moveTo(x, y)


def getCursorPos():
	from linuxPlatform import pointer

	return list(pointer.position())


def getKeyNameText(scanCode, extended):
	from linuxPlatform import inputHook

	return inputHook.getKeyNameText(scanCode, extended)
