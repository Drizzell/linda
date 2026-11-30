# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2025 NV Access Limited
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Audio output device enumeration."""

from collections.abc import Generator
from enum import IntFlag
from typing import NamedTuple, cast

import config
from linuxPlatform import audioOutput as _linuxAudioOutput


class DEVICE_STATE(IntFlag):
	ACTIVE = 0x00000001
	DISABLED = 0x00000002
	NOTPRESENT = 0x00000004
	UNPLUGGED = 0x00000008
	MASK_ALL = 0x0000000F


class AudioOutputDevice(NamedTuple):
	"""An audio output device."""

	id: str
	"""The unique identifier of the audio endpoint."""

	friendlyName: str
	"""The user-friendly name of the audio endpoint."""


def getOutputDevices(
	*,
	includeDefault: bool = False,
	stateMask: DEVICE_STATE = DEVICE_STATE.ACTIVE,
) -> Generator[AudioOutputDevice]:
	"""Generator, yielding device ID and device Name."""
	if includeDefault:
		yield AudioOutputDevice(
			id=cast(str, config.conf.getConfigValidation(("audio", "outputDevice")).default),
			# Translators: Value to show when choosing to use the default audio output device.
			friendlyName=_("Default output device"),
		)
	# The audio sink lists only devices that are present and usable, which are ACTIVE ones.
	if DEVICE_STATE.ACTIVE in stateMask:
		for deviceId, friendlyName in _linuxAudioOutput.getSink().devices():
			yield AudioOutputDevice(deviceId, friendlyName)
