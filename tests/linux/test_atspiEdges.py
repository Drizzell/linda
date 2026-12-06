"""AT-SPI objects given what toolkits and pages can give, with stand-ins for the client, so that no program
is needed."""

from pathlib import Path

import harness

#: A cell of a table with no TableCell interface, as ATK's own tables and Evolution's message list have.
CELL_TABLE_CHILD = """
from linuxPlatform.atspi.client import Client, Node

table = Node(":1.5", "/table", None)
cell = Node(":1.5", "/table/cell", None)


class StandIn(Client):
	def __init__(self):
		pass

	def interfaces(self, node):
		return frozenset({"Accessible", "Table"} if node == table else {"Accessible"})

	def parent(self, node):
		return table if node == cell else None


result = StandIn().cellTable(cell) == table
"""


def test_aCellWithoutTableCellNamesItsTable(tmp_path: Path):
	"""The table of a cell with no TableCell is its parent, as cellPosition has it, so that a row of
	Evolution's message list is given its place among the rows."""
	done = harness.runChild(tmp_path, CELL_TABLE_CHILD, prepare="config", timeout=60)
	done.assertClean()
	assert done.value is True


#: The keyboard shortcut of objects whose aria-keyshortcuts is given, or is nothing but spaces.
SHORTCUT_CHILD = """
# First, which settles the import cycle that api's own imports enter.
import eventHandler  # noqa: F401
from NVDAObjects.AtSpi import AtSpi

result = {}
for name, given in (("one", "Alt+N Control+N"), ("spaces", "  ")):
	# Made without NVDAObject's construction, which would ask the bus about it.
	obj = object.__new__(AtSpi)
	obj.atspiAttributes = {"keyshortcuts": given}
	obj.atspiInterfaces = frozenset()
	result[name] = obj._get_keyboardShortcut()
"""


def test_aShortcutOfSpacesIsNoShortcut(tmp_path: Path):
	"""aria-keyshortcuts of nothing but spaces gives no shortcut, rather than raising IndexError each time
	the object is spoken; the first of several is still given."""
	done = harness.runChild(tmp_path, SHORTCUT_CHILD, prepare="config", timeout=60)
	done.assertClean()
	assert done.value["spaces"] is None, done.value
	assert done.value["one"], done.value


#: A Chromium editor's text with a child whose text reaches the limit of what is read, and more after it.
EDITOR_LIMIT_CHILD = """
# First, which settles the import cycle that api's own imports enter.
import eventHandler  # noqa: F401
from linuxPlatform.atspi.client import Node, NodeGone
from NVDAObjects.AtSpi import chromium

root, first, second = (Node(":1.5", path, None) for path in ("/editor", "/editor/1", "/editor/2"))
texts = {root: "abc\\ufffcdef\\ufffcghi", first: "0123456789xyz", second: "second"}


class StandIn:
	def text(self, node):
		return texts[node]

	def children(self, node):
		return [first, second] if node == root else []

	def interfaces(self, node):
		return frozenset({"Text"})

	def attributes(self, node):
		return {"display": "inline"}

	def role(self, node):
		return "paragraph"

	def childCount(self, node):
		return 0


def refused(*args):
	raise NodeGone("no hypertext")


chromium.handler.client = StandIn
chromium.call = refused
chromium.MAX_CHARACTERS = 10
result = chromium.EditorText(root).text
"""


def test_anEditorIsReadUpToTheLimitAndNoFurther(tmp_path: Path):
	"""Past the characters an editor is read to, nothing more is added, rather than the rest of each
	text as it is, with the embedded object characters that stand for paragraphs."""
	done = harness.runChild(tmp_path, EDITOR_LIMIT_CHILD, prepare="config", timeout=60)
	done.assertClean()
	assert done.value == "abc0123456789xyz", done.value


#: A program that draws its own cursor, whose typed-in row was cleared by a key NVDA does not follow, as
#: Control+U, while NVDA's column for its cursor is still where typing left it.
DRAWN_ROW_CHILD = """
import types

# First, which settles the import cycle that api's own imports enter.
import eventHandler  # noqa: F401
import speech
import textInfos
from NVDAObjects.AtSpi.terminal import VteTerminal

speech.speakMessage = speech.speakSpelling = lambda *args, **kwargs: None
# Made without NVDAObject's construction, which would ask the bus about it.
term = object.__new__(VteTerminal)
term._rawRows = ["\\u203a "]
term._tracker = types.SimpleNamespace(inputColumn=19)
term._inputRowNow = lambda: 0
term._cursorIsDrawn = lambda: True
columns = []
term._setDrawnColumn = columns.append
sent = []
result = {}
for name, key, modifiers in (("wordLeft", "leftArrow", ["control"]), ("wordRight", "rightArrow", ["control"])):
	gesture = types.SimpleNamespace(mainKeyName=key, modifierNames=modifiers, send=lambda: sent.append(key))
	result[name] = term._drawnMove(gesture)
gesture = types.SimpleNamespace(mainKeyName="backspace", modifierNames=["control"], send=lambda: sent.append("bs"))
term._backspaceScriptHelper(textInfos.UNIT_WORD, gesture)
result["columns"] = columns
result["sent"] = sent
"""


def test_aDrawnCursorPastItsClearedRowStaysOnIt(tmp_path: Path):
	"""Word moves and Control+Backspace in a row the program cleared, which NVDA's column for its drawn
	cursor did not follow, take the cursor as on the row rather than raising IndexError."""
	done = harness.runChild(tmp_path, DRAWN_ROW_CHILD, prepare="config", timeout=60)
	done.assertClean()
	assert done.value == {"wordLeft": True, "wordRight": True, "columns": [2, 2], "sent": ["bs"]}, done.value


#: The process of an application marked hung, and text inserted into a Qt field and into a GTK one,
#: with stand-ins for libatspi's calls.
CLIENT_CHILD = """
import time

from linuxPlatform.atspi import client as atspiClient
from linuxPlatform.atspi import handler
from linuxPlatform.atspi.client import Client, Node

node = Node(":1.30", "/field", None)
# Made without its construction, which would connect to the accessibility bus.
c = object.__new__(Client)
atspiClient.Atspi.Accessible.get_process_id = lambda ref: 4321
atspiClient._hungSince[node.busName] = time.monotonic()
result = {"hungProcess": c.processID(node)}
atspiClient._hungSince.clear()

asked = []
atspiClient.call = lambda node, func, *args: asked.append(args[-1]) or True
for toolkit in ("Qt", "GTK"):
	c.toolkit = lambda node, toolkit=toolkit: toolkit
	c.insertText(node, 0, "\\u00e9\\U0001f600")
result["lengths"] = asked

handler.processIDOf = lambda node: 0
before = dict(handler._evolutionBuses)
handler._isEvolution(node)
result["evolutionCached"] = node.busName in handler._evolutionBuses
"""


def test_whatTheClientAsksOfAHungOrAnotherToolkit(tmp_path: Path):
	"""The process of an application marked hung is still known, as the bus says it and not the
	application; text inserted is measured as each toolkit measures it, UTF-16 units for Qt, whose bridge
	cuts the text to it, and UTF-8 bytes for ATK; and a process that cannot be known is not taken for
	Evolution's absence for good."""
	done = harness.runChild(tmp_path, CLIENT_CHILD, prepare="config", timeout=60)
	done.assertClean()
	assert done.value == {"hungProcess": 4321, "lengths": [3, 6], "evolutionCached": False}, done.value
