# A part of NonVisual Desktop Access (NVDA)
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.
# Copyright (C) 2015-2026 NV Access Limited, Babbage B.V., Linda contributors


"""Raw input/output for braille displays via serial, HID, and BLE.
See the L{Serial} and L{Hid} classes.
Braille display drivers must be thread-safe to use this, as it utilises a background thread.
See L{braille.BrailleDisplayDriver.isThreadSafe}.
"""

from . import ble
from .base import (  # noqa: F401
	Bulk,
	IoBase,
	Serial,
	boolToByte,
	getByte,
	intToByte,
)
from .hid import Hid  # noqa: F401
from .ioThread import IoThread

bgThread: IoThread | None


def initialize():
	global bgThread
	bgThread = IoThread()
	bgThread.start()
	ble.initialize()


def terminate():
	ble.terminate()
	global bgThread
	bgThread.stop()
	bgThread = None
