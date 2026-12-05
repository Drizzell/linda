"""A PDF in Atril, MATE's document viewer, read in browse mode (issue 142).

Atril's document view, as Evince's, is a document frame with a child for each page, each holding its
page's text. Linda said "document" and nothing more; the view now has a buffer, as NVDA reads a PDF on
Windows, in which each page begins a line of its own.

The dev shell names Atril as LINDA_ATRIL, and a MIME database for it to know a PDF by as
LINDA_MIME_DATA. Atril registers each document with its daemon, which the rig's session bus does not
start by itself, so the test starts it.

	LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_atril.py
"""

import os
import subprocess
import time
from pathlib import Path

import cairo
import webSession
from desktopSession import DesktopSession

PAGES = (
	("Chapter one", "The first page holds this sentence."),
	("Chapter two", "The second page says something else."),
)
#: Seconds from Atril's start to the document read from its top.
READ_BOUND = 30.0
SETTLE = 1.0


def writePdf(path: Path) -> None:
	"""A PDF with a page for each of PAGES, a line of text for each of its strings."""
	surface = cairo.PDFSurface(str(path), 595, 842)
	context = cairo.Context(surface)
	context.select_font_face("Sans")
	context.set_font_size(20)
	for lines in PAGES:
		for index, line in enumerate(lines):
			context.move_to(72, 100 + 40 * index)
			context.show_text(line)
		context.show_page()
	surface.finish()


def test_aPdfIsReadInBrowseModePageByPage(tmp_path: Path):
	webSession.requireBrowseLibraries()
	atril = Path(os.environ["LINDA_ATRIL"])
	pdf = tmp_path / "Two pages.pdf"
	writePdf(pdf)
	with DesktopSession(tmp_path / "desktop") as desktop:
		daemon = subprocess.Popen([str(atril / "libexec" / "atrild")], stdout=subprocess.DEVNULL)
		desktop._apps.append(daemon)
		nvda = desktop.startNVDA(webSession.BROWSE_CONFIG)
		nvda.waitForLog("NVDA initialized", 60)
		env = dict(
			os.environ,
			XDG_DATA_DIRS=f"{os.environ['LINDA_MIME_DATA']}:{atril / 'share'}:{os.environ.get('XDG_DATA_DIRS', '')}",
		)
		with open(tmp_path / "atril.log", "w") as log:
			viewer = subprocess.Popen(
				[str(atril / "bin" / "atril"), str(pdf)], env=env, stdout=log, stderr=log
			)
		desktop._apps.append(viewer)
		# The document is read from its top as it opens, each page a line of its own.
		desktop.expect(" ".join(PAGES[0]), " ".join(PAGES[1]), since=0, timeout=READ_BOUND)
		time.sleep(SETTLE)
		desktop.press("Control_L")
		time.sleep(SETTLE)
		mark = desktop.mark()
		desktop.press("control+Home")
		desktop.expect(PAGES[0][0], since=mark)
		for line in (PAGES[0][1], PAGES[1][0], PAGES[1][1]):
			mark = desktop.mark()
			desktop.press("Down")
			desktop.expect(line, since=mark)
		desktop.close()
		nvda.assertClean(logNames=("nvda.log",))
