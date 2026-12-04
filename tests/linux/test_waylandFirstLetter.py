"""First-letter navigation in a GTK 3 list on the Wayland route (issue 130): the letter typed on an item
is Linda's, never reaches the compositor, and moves the focus to the item it begins; in a text field
after the list, the same letter reaches the program.

Under Mutter and sway, through tests/linux/wayland-gate SCRATCH, or one of them:

	LINDA_RIG_COMPOSITOR=mutter nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_waylandFirstLetter.py
"""

import time
from pathlib import Path

import desktopSession
import pytest
from keydStandIn import code
from test_firstLetterNavigation import NEW_SEARCH, TITLE, appState
from test_waylandKeys import STARTUP_BOUND, socketDir, waylandLinda  # noqa: F401

pytestmark = pytest.mark.rigSession("wayland")


def test_letterOnAListItemIsLindasOnTheWaylandRoute(tmp_path: Path, socketDir: Path):  # noqa: F811
	with waylandLinda(tmp_path, socketDir, probe=False) as linda:
		app = linda.desktop.startApp(linda.desktop.fixture("firstLetter"), title=TITLE)
		desktopSession.activate(TITLE)
		linda.start()
		linda.desktop.expect("Start button", since=0, timeout=STARTUP_BOUND)
		linda.step("Tab", "list", "Apples 1 of 7")
		passed = linda.passedMark()
		linda.step("p", "Pears 6 of 7")
		linda.step("p", "Plums 7 of 7")
		assert code("p") not in linda.pressesPassed(passed)
		state = appState(app)
		assert (state["tree"], state["treeSelected"], state["searchShowing"]) == (6, [6], False), state
		time.sleep(NEW_SEARCH)

		# Past the icon view and the list box, a text field gets the letter. GTK's list box moves Tab from
		# row to row under Mutter, as it may anywhere.
		for _ in range(8):
			mark = linda.step("Tab")
			if "edit blank" in linda.desktop.spokenSince(mark):
				break
		else:
			raise AssertionError("Tab never reached the text field")
		passed = linda.passedMark()
		linda.desktop.press("p")
		deadline = time.monotonic() + 5
		while appState(app)["entry"] != "p":
			assert time.monotonic() < deadline, appState(app)
			time.sleep(0.1)
		assert code("p") in linda.pressesPassed(passed)
		linda.quit()
