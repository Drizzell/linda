"""Virtual Review through Linda's keyboard capture, speech and the clipboard, on the X display and under
the rig's compositors. Under a compositor Linda takes its keys from the stand-in for linda-keyd, as it
would from linda-keyd itself, and what the dialog copies is read back with wl-paste:

	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_virtualReview.py
	LINDA_RIG_SESSION=wayland nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_virtualReview.py
"""

import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import desktopSession
import harness
import keydStandIn
import pytest
from desktopSession import DesktopSession
from keydStandIn import StandIn

WINDOW = "Virtual Review fixture"
REVIEW = f"Virtual review: {WINDOW}"
TOGGLE = "Insert+control+w"
CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
#: Seconds a window has to get the keyboard back from the one wl-paste maps for a moment under Mutter.
KEYBOARD_BACK_BOUND = 5.0
FIXTURE = r"""
import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

window = Gtk.Window(title="Virtual Review fixture")
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
window.add(box)
box.pack_start(Gtk.Label(label="First label."), False, False, 0)
text = Gtk.TextView()
text.get_buffer().set_text("Alpha line.\n\nOmega line.")
box.pack_start(text, True, True, 0)
password = Gtk.Entry(visibility=False, text="Hidden password")
box.pack_start(password, False, False, 0)
window.show_all()
text.grab_focus()
Gtk.main()
"""


@pytest.fixture
def desktop(tmp_path: Path) -> Iterator[DesktopSession]:
	"""The rig's display, its keys pressed through xdotool; or under a compositor, the stand-in for
	linda-keyd, which puts what Linda passes on the session's keyboard."""
	if desktopSession.compositor() is None:
		with DesktopSession(tmp_path / "desktop") as session:
			yield session
		return
	# The pytest directory's path is too long for a socket's.
	directory = Path(tempfile.mkdtemp(prefix="keyd", dir="/tmp"))
	try:
		with (
			StandIn(directory / "socket", sink=keydStandIn.compositorSink()) as standIn,
			DesktopSession(tmp_path / "desktop", standIn=standIn) as session,
		):
			yield session
	finally:
		shutil.rmtree(directory, ignore_errors=True)


def clipboardText() -> str:
	if desktopSession.compositor() is None:
		return subprocess.check_output(
			["xclip", "-selection", "clipboard", "-o", "-t", "UTF8_STRING"],
			encoding="utf-8",
			timeout=5,
		)
	done = subprocess.run(["wl-paste", "--no-newline"], capture_output=True, timeout=5, check=False)
	assert done.returncode == 0, done
	return done.stdout.decode("utf-8")


def waitUntilActive(title: str) -> None:
	"""Wait until title has the keyboard back from the window wl-paste maps for a moment under Mutter."""
	deadline = time.monotonic() + KEYBOARD_BACK_BOUND
	while title not in desktopSession.activeTopLevelNames():
		assert time.monotonic() < deadline, desktopSession.activeTopLevelNames()
		time.sleep(0.05)
	time.sleep(0.3)


def test_reviewSpeaksTextCopiesSelectionAndCloses(desktop: DesktopSession):
	standIn = desktop.standIn
	desktop.startApp([sys.executable, "-c", FIXTURE], title=WINDOW)
	desktopSession.activate(WINDOW)
	env = None
	if standIn is not None:
		env = {"LINDA_TEST_KEYD_SOCKET": standIn.path, "XKB_DEFAULT_LAYOUT": "pl"}
	nvda = desktop.startNVDA(CONFIG, env=env)
	desktop.expect(f"{WINDOW}…", since=0, timeout=60)
	if standIn is not None:
		standIn.waitFor(lambda: standIn.capturing, 10)
		nvda.waitForLog("Keys come from the kernel through linda-keyd", 10)

	def pressAndExpect(chord: str, text: str):
		mark = desktop.mark()
		desktop.press(chord)
		desktop.expect(text, since=mark, timeout=10)

	def copiedText(*chords: str) -> str:
		desktop.press(*chords, "control+c")
		text = clipboardText()
		waitUntilActive(REVIEW)
		return text

	pressAndExpect(TOGGLE, "Window text edit read only…")
	assert REVIEW in desktopSession.activeTopLevelNames()
	pressAndExpect("Down", "Alpha line.")
	desktop.press("Down")
	pressAndExpect("Down", "Omega line.")
	assert copiedText("control+Home", "shift+End") == "First label."
	assert copiedText("control+a") == "First label.\nAlpha line.\n\nOmega line."

	pressAndExpect("Escape", f"{WINDOW}…")
	assert REVIEW not in desktopSession.topLevelNames()
	assert desktopSession.activeTopLevelNames() == [WINDOW]
	pressAndExpect(TOGGLE, "Window text edit read only…")
	pressAndExpect(TOGGLE, f"{WINDOW}…")
	assert REVIEW not in desktopSession.topLevelNames()
	assert desktopSession.activeTopLevelNames() == [WINDOW]
	# What was copied outlives the dialog.
	assert clipboardText() == "First label.\nAlpha line.\n\nOmega line."


def test_browseBufferDoesNotCopyProtectedText(tmp_path: Path):
	done = harness.runChild(
		tmp_path,
		"""
		from types import SimpleNamespace
		from unittest.mock import Mock

		import appModuleHandler
		import textInfos
		from controlTypes import Role, State
		from linuxPlatform.virtualReview import _windowText
		from NVDAObjects import NVDAObjectTextInfo

		def node(role, text="", children=(), states=()):
			return SimpleNamespace(
				role=role,
				states=states,
				name="",
				basicText=text,
				children=children,
				TextInfo=NVDAObjectTextInfo,
				treeInterceptor=None,
				presentationType="content",
				presType_content="content",
				presType_unavailable="unavailable",
			)

		doc = node(
			Role.DOCUMENT,
			children=(
				node(Role.STATICTEXT, "Visible text"),
				node(Role.EDITABLETEXT, "Hidden text", states={State.PROTECTED}),
			),
		)
		info = Mock()
		info.clipboardText = "First paragraph.\\r\\nSecond paragraph."
		info.getTextWithFields.return_value = []
		doc.treeInterceptor = Mock(rootNVDAObject=doc, isReady=True)
		doc.treeInterceptor.makeTextInfo.return_value = info
		assert _windowText(doc) == "First paragraph.\\nSecond paragraph."

		info.clipboardText = "Visible text Hidden text"
		info.getTextWithFields.return_value = [
			textInfos.FieldCommand(
				"controlStart", textInfos.ControlField(role=Role.EDITABLETEXT, states={State.PROTECTED})
			),
		]
		assert _windowText(doc) == "Visible text"
		""",
	)
	done.assertClean()


def test_titleBarDrawnInTheWindowIsLeftOut(tmp_path: Path):
	"""The title bar GTK 3 and GTK 4 draw inside a window under Wayland, as AT-SPI shows them, gives
	neither its title nor its buttons; content with more than the title and buttons, or deeper in the
	window, stays."""
	done = harness.runChild(
		tmp_path,
		"""
		from types import SimpleNamespace

		from controlTypes import Role
		from linuxPlatform.virtualReview import _windowText
		from NVDAObjects import NVDAObjectTextInfo

		def node(role, name="", children=(), text=None):
			return SimpleNamespace(
				role=role,
				name=name,
				states=(),
				basicText=name if text is None else text,
				children=children,
				TextInfo=NVDAObjectTextInfo,
				treeInterceptor=None,
				presentationType="content",
				presType_content="content",
				presType_unavailable="unavailable",
			)

		def window(*children):
			return node(Role.FRAME, "Fixture", children)

		content = node(Role.FILLER, children=(node(Role.STATICTEXT, "First label."),))
		gtk3 = node(
			Role.PANEL,
			children=(
				node(Role.FILLER, children=(node(Role.SEPARATOR), node(Role.BUTTON, "Close"))),
				node(Role.FILLER, children=(node(Role.STATICTEXT, "Fixture"), node(Role.STATICTEXT))),
			),
		)
		gtk4 = node(
			Role.GROUPING,
			children=(
				node(
					Role.PANEL,
					children=(
						node(
							Role.PANEL,
							children=(
								node(Role.PANEL),
								node(Role.STATICTEXT, "Fixture"),
								node(
									Role.PANEL,
									children=(
										node(
											Role.GROUPING,
											children=(
												node(Role.BUTTON, "Minimize"),
												node(Role.BUTTON, "Maximize"),
												node(Role.BUTTON, "Close"),
											),
										),
									),
								),
							),
						),
					),
				),
			),
		)
		assert _windowText(window(gtk3, content)) == "First label."
		assert _windowText(window(content, gtk4)) == "First label."
		# Buttons cannot be told from the window's own by name, which GTK translates: a header bar of
		# the application's with only buttons beside the title goes too, one with any other control stays.
		custom = node(Role.PANEL, children=(node(Role.STATICTEXT, "Fixture"), node(Role.BUTTON, "Open")))
		assert _windowText(window(custom, content)) == "First label."
		withEntry = node(
			Role.PANEL, children=(node(Role.STATICTEXT, "Fixture"), node(Role.EDITABLETEXT, "Search"))
		)
		assert _windowText(window(withEntry, content)) == "Fixture\\nSearch\\nFirst label."
		# Buttons with no title are not a title bar, nor is the title deeper in the content.
		buttons = node(Role.PANEL, children=(node(Role.BUTTON, "OK"), node(Role.BUTTON, "Cancel")))
		assert _windowText(window(content, buttons)) == "First label.\\nOK\\nCancel"
		nested = node(Role.FILLER, children=(node(Role.FILLER, children=(gtk3,)), content))
		assert _windowText(window(nested)) == "Close\\nFixture\\nFirst label."
		# A leaf with no name but text of its own, from its value or description, is content.
		unnamed = node(
			Role.PANEL,
			children=(node(Role.STATICTEXT, "Fixture"), node(Role.STATICTEXT, "", text="Status: ready")),
		)
		assert _windowText(window(unnamed, content)) == "Fixture\\nStatus: ready\\nFirst label."
		""",
	)
	done.assertClean()
