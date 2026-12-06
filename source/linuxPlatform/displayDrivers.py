"""Which braille display drivers Linda offers to choose from.

NVDA's own drivers, but for BRLTTY's, reach their displays through serial, USB and Bluetooth ports of their own,
which they find and open as Windows does, so none of them can work here: BRLTTY drives those displays on Linux.
A driver from an add-on or the Developer Scratchpad was written for wherever it runs, and is offered whenever its
check says it can run, as NVDA offers every driver.
"""

import sys
from pathlib import Path

import brailleDisplayDrivers

#: NVDA's drivers that reach their displays other than through ports of their own: BRLTTY through its daemon, and
#: no braille display at all.
PORTLESS_DISPLAY_DRIVERS = ("brltty", "noBraille")


def _isLindasOwn(name: str) -> bool:
	"""Whether a driver, already imported, is one of those that come with Linda rather than an add-on's."""
	module = sys.modules.get(f"{brailleDisplayDrivers.__name__}.{name}")
	path = getattr(module, "__file__", None)
	if path is None:
		return True
	ownDir = Path(brailleDisplayDrivers.__file__).resolve().parent
	return Path(path).resolve().is_relative_to(ownDir)


def isOffered(name: str) -> bool:
	"""Whether the display dialog offers a driver that getDisplayList found: one of Linda's own that needs no port
	of its own, or any from an add-on or the scratchpad."""
	return name in PORTLESS_DISPLAY_DRIVERS or not _isLindasOwn(name)
