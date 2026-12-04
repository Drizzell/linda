"""What the focus has entered is said once, also as browse mode gives way to focus mode.

From a user's log: "Friends - Discord" was said twice as Discord's window came back with the focus in
its message box, as was a Firefox window's title, and a T3 Code dialog twice as the focus went into
it. Browse mode replayed every new ancestor as a focus in focus mode came, though only those inside a
ready buffer had been held back: the window, outside the page, and a web dialog entered while its own
buffer was still loading had each been said already.

fixtures/web/dialogFocus.html opens a dialog that puts the focus in a combo box, as T3 Code's model
picker does.

	LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_focusAncestorsOnce.py
"""

import time
from pathlib import Path

import desktopSession
import webSession
from desktopSession import DesktopSession

GTK3 = "Fixture window"
TITLE = "Dialog focus — Mozilla Firefox"
DIALOG = "Reasoning dialog"
COMBO = "Search models... combo box expanded…"
SETTLE = 1.5


def test_dialogAndWindowAreSaidOnce(tmp_path: Path):
	webSession.requireBrowseLibraries()
	with DesktopSession(tmp_path / "desktop") as desktop:
		gtk3 = desktop.startApp(desktop.fixture("gtkFixture"), title=GTK3)
		assert gtk3.stdout.readline() == "ready\n"
		nvda = desktop.startNVDA(webSession.BROWSE_CONFIG)
		nvda.waitForLog("NVDA initialized", 60)
		firefox = webSession.startFirefox(desktop, "dialogFocus.html")
		nvda.waitForLog("Buffer rendered", 15)
		time.sleep(SETTLE)

		mark = desktop.mark()
		desktop.press("control+Home", "b")
		desktop.expect("Pick model button", since=mark)
		mark = desktop.mark()
		desktop.press("Return")
		desktop.expect(DIALOG, COMBO, since=mark)
		time.sleep(SETTLE)
		spoken = desktop.spokenSince(mark)
		assert spoken.count(DIALOG) == 1, spoken

		desktopSession.activate(GTK3)
		time.sleep(SETTLE)
		mark = desktop.mark()
		desktopSession.activate(firefox.window)
		desktop.expect(TITLE, COMBO, since=mark)
		time.sleep(SETTLE)
		spoken = desktop.spokenSince(mark)
		assert spoken.count(TITLE) == 1, spoken
		assert spoken.count(DIALOG) <= 1, spoken

		desktop.close()
		nvda.assertClean(logNames=("nvda.log",))
