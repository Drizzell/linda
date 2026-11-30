"""App module for Chromium on Linux, and the base of those for programs built on it, Electron's among
them.

Chromium's AT-SPI overlays (rich text editor, landmarks, foreground accessibility wakeup, and
wrapped-line diagnostics) now live in NVDAObjects.AtSpi.chromium and apply automatically to every
application whose AT-SPI toolkit is "Chromium", regardless of executable name. This module keeps
the public names re-exported for compatibility with app modules that inherit from it.
"""

import appModuleHandler
from NVDAObjects.AtSpi.chromium import (  # noqa: F401
	DOCUMENT_DEPTH,
	EMBEDDED_OBJECT,
	INSIDE_DEPTH,
	MAX_CHARACTERS,
	MAX_DEPTH,
	NO_WIDTH,
	SHOWN_TEXT_LIMIT,
	UNSHOWN_LINES_DELAY_MS,
	ChromiumObject,
	ChromiumRichTextEditor,
	EditorText,
	EditorTextInfo,
	RichTextEditor,
	Run,
	WebLandmark,
	_documentHolding,
	_editorHolding,
	_embeddedChild,
	_firstSeen,
	_isBlock,
	_linesLookedAt,
	_logUnshownLines,
	_lookForUnshownLinesSoon,
	_shownCharacter,
)


class AppModule(appModuleHandler.AppModule):
	pass
