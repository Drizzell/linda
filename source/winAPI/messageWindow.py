# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2022-2026 NV Access Limited, Linda contributors
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""System event message lifecycle for Linda on Linux."""

from enum import IntEnum

import extensionPoints

__all__ = ["WindowMessage", "_MessageWindow", "pre_handleWindowMessage"]

pre_handleWindowMessage = extensionPoints.Action()


class WindowMessage(IntEnum):
	DISPLAY_CHANGE = 0x7E
	POWER_BROADCAST = 0x0218
	WTS_SESSION_CHANGE = 0x02B1


class _MessageWindow:
	"""Starts and stops Linux system event monitors (such as UPower)."""

	handle: int | None = None

	def __init__(self, windowName: str | None = None):
		from linuxPlatform import power

		power.start()

	def destroy(self) -> None:
		from linuxPlatform import power

		power.stop()
