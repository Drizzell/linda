# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2006-2026 NV Access Limited, Linda contributors
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Linux-backed compatibility subset of NVDA's winKernel module."""

from ctypes import Structure
from ctypes.wintypes import BYTE, DWORD

# Constants kept for cross-platform compatibility
INFINITE = 0xFFFFFFFF
LOCALE_USER_DEFAULT = 0x0400
LOCALE_NAME_USER_DEFAULT = None
DATE_LONGDATE = 0x00000002
TIME_NOSECONDS = 0x00000002

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 1
FILE_SHARE_WRITE = 2
FILE_SHARE_DELETE = 4
OPEN_EXISTING = 3

WAIT_ABANDONED = 0x00000080
WAIT_IO_COMPLETION = 0x000000C0
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
WAIT_FAILED = 0xFFFFFFFF

ERROR_INVALID_FUNCTION = 0x1
ERROR_ACCESS_DENIED = 0x5
ERROR_INVALID_HANDLE = 0x6
ERROR_ALREADY_EXISTS = 0xB7

ES_CONTINUOUS = 0x80000000
ES_DISPLAY_REQUIRED = 0x2
ES_SYSTEM_REQUIRED = 0x1


class SYSTEM_POWER_STATUS(Structure):
	_fields_ = (
		("ACLineStatus", BYTE),
		("BatteryFlag", BYTE),
		("BatteryLifePercent", BYTE),
		("Reserved1", BYTE),
		("BatteryLifeTime", DWORD),
		("BatteryFullLiveTime", DWORD),
	)


def GetSystemPowerStatus(sps: SYSTEM_POWER_STATUS) -> int:
	from linuxPlatform import power

	return power.getSystemPowerStatus(sps)


def GetDateFormatEx(Locale, dwFlags, date, lpFormat):
	from linuxPlatform import posixLocale

	return posixLocale.formatDate(Locale, date, lpFormat, long=bool((dwFlags or 0) & DATE_LONGDATE))


def GetTimeFormatEx(Locale, dwFlags, date, lpFormat):
	if dwFlags is None:
		dwFlags = 0
	from linuxPlatform import posixLocale

	return posixLocale.formatTime(Locale, date, lpFormat, seconds=not dwFlags & TIME_NOSECONDS)
