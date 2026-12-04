"""An X11 window that says nothing of itself through AT-SPI, such as mpv's or a game's.

NVDA on Windows gives the focus to a window whose application exposes nothing, and says its title; this
is that window here: the window _NET_ACTIVE_WINDOW names, its name its title, its process the one it
says it belongs to, with nothing inside it.
"""

import api
from controlTypes import Role
from linuxPlatform import x11Windows
from linuxPlatform.atspi import handler
from locationHelper import RectLTWH

from NVDAObjects import NVDAObject


class X11Window(NVDAObject):
	"""A top-level X11 window with no accessible of its own."""

	@classmethod
	def kwargsFromSuper(cls, kwargs: dict, relation=None) -> bool:
		if relation not in ("focus", "foreground"):
			return False
		windowId = handler.inaccessibleActiveWindow()
		if windowId is None:
			return False
		kwargs["windowId"] = windowId
		return True

	def __init__(self, windowId: int) -> None:
		self.windowId = windowId
		self._processID = x11Windows.processID(windowId)
		super().__init__()

	def _isEqual(self, other) -> bool:
		return self.windowId == other.windowId

	role = Role.FRAME
	isFocusable = True

	def _get_name(self) -> str:
		return x11Windows.title(self.windowId)

	def _get_processID(self) -> int | None:
		return self._processID

	def _get_windowClassName(self) -> str:
		classes = x11Windows.windowClass(self.windowId)
		return classes[-1] if classes else ""

	def _get_states(self) -> set:
		return set()

	def _get_location(self) -> RectLTWH | None:
		location = x11Windows.location(self.windowId)
		return RectLTWH(*location) if location is not None else None

	def _get_parent(self):
		return api.getDesktopObject()

	def _get_next(self):
		return None

	def _get_previous(self):
		return None

	def _get_firstChild(self):
		return None

	def _get_lastChild(self):
		return None

	def _get_children(self) -> list:
		return []

	def _get_childCount(self) -> int:
		return 0

	def _get_indexInParent(self):
		return None
