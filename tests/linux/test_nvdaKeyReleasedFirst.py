"""A key NVDA kept under the NVDA key stays NVDA's to its release, even when the NVDA key goes up first.

The X server ends a passive grab as the key that made it active goes up: with only that, the release of
a key NVDA took under it, let go of a moment after the NVDA key, reached the application alone, a
release of a press it never had. A video player acts on the release of Space, so NVDA+Space paused a
video now and then, whenever the NVDA key happened to go up first. Run under the rig:

	nix develop . -c tests/linux/rig python3 -m pytest tests/linux/test_nvdaKeyReleasedFirst.py
"""

import time
from collections.abc import Iterator
from pathlib import Path

import desktopSession
import pytest
from desktopSession import DesktopSession
from test_keys import LAYOUTS, Keyboard, KeySession, entryState, waitForEntry
from Xlib import XK, display
from Xlib.ext import xinput


class Listener:
	"""Every key press and release of the master keyboard the window with the focus is given, as an
	application selecting them there has them."""

	def __init__(self) -> None:
		self._display = display.Display()
		self._window = self._display.get_input_focus().focus
		self._window.xinput_select_events(
			[(xinput.AllMasterDevices, xinput.KeyPressMask | xinput.KeyReleaseMask)]
		)
		self._display.sync()
		self._events: list[tuple[str, int]] = []

	def keycode(self, key: str) -> int:
		return self._display.keysym_to_keycode(XK.string_to_keysym(key))

	def events(self) -> list[tuple[str, int]]:
		"""("press" or "release", key code) of each event given so far, in order."""
		self._display.sync()
		while self._display.pending_events():
			event = self._display.next_event()
			if getattr(event, "extension", None) is None:
				continue
			if event.evtype == xinput.KeyPress:
				self._events.append(("press", event.data.detail))
			elif event.evtype == xinput.KeyRelease:
				self._events.append(("release", event.data.detail))
		return list(self._events)

	def close(self) -> None:
		self._display.close()


@pytest.fixture
def desktop(tmp_path: Path) -> Iterator[DesktopSession]:
	with DesktopSession(tmp_path / "desktop") as session:
		yield session


@pytest.fixture
def keyboard() -> Iterator[Keyboard]:
	board = Keyboard()
	yield board
	board.close()


@pytest.mark.parametrize("layoutName", LAYOUTS)
def test_releaseOfAKeptKeyAfterTheNVDAKeyStaysNVDAs(
	desktop: DesktopSession, keyboard: Keyboard, tmp_path: Path, layoutName: str
):
	keys = KeySession(desktop, tmp_path, layoutName)
	listener = Listener()
	try:
		t = listener.keycode("t")
		for _ in range(3):
			mark = desktop.mark()
			keyboard.down(keys.nvda)
			keyboard.down("t")
			time.sleep(0.2)
			# The NVDA key goes up first, as a person's fingers often let go of it.
			keyboard.up(keys.nvda)
			time.sleep(0.05)
			keyboard.up("t")
			desktop.expect("Fixture window", since=mark)
			time.sleep(0.2)
		assert ("release", t) not in listener.events(), "the release of t reached the application"
		assert ("press", t) not in listener.events()
		assert entryState()[0] == "Alice"
		assert not desktopSession.capsLockIsOn()
		# The keyboard is the application's again: a letter types, and NVDA's chord is NVDA's.
		keyboard.press("a")
		waitForEntry("a")
		assert ("release", listener.keycode("a")) in listener.events()
		mark = desktop.mark()
		keyboard.press(keys.chord("t"))
		desktop.expect("Fixture window", since=mark)
		time.sleep(0.3)
		assert entryState()[0] == "a"
	finally:
		listener.close()
	launch = keys.quit()
	launch.assertClean(logNames=("nvda.log",))
