"""Evolution's message list, its own e-table widget, is read as a GTK 3 tree view is, and Tab in its
Preferences window's section list goes to the section's page.

The list never carries the focused state, its cells have no TableCell interface, and it names no toolkit, so
its cursor moves were dropped as stale and its rows read as empty.

Run under the rig:

	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_eTable.py
"""

from pathlib import Path

import harness

SCRIPT = """
from linuxPlatform import processes
from linuxPlatform.atspi import client as atspiClient
from linuxPlatform.atspi import handler
from linuxPlatform.atspi.client import Node

COLUMNS = 6
LIST = Node(":1.70", "/org/a11y/atspi/accessible/765", None)
# Row 2, column 4: a message's subject cell.
CELL = Node(":1.70", "/org/a11y/atspi/accessible/1010", None)
CELL_INDEX = COLUMNS * 2 + 4


class FakeClient:
	def __init__(self, listAttributes):
		self.listAttributes = listAttributes

	def role(self, node):
		return "tree table" if node == LIST else "table cell"

	def states(self, node):
		if node == LIST:
			return frozenset({"manages-descendants", "showing"})
		return frozenset({"focusable", "selectable", "showing", "transient"})

	def attributes(self, node):
		return self.listAttributes if node == LIST else {}

	def interfaces(self, node):
		if node == LIST:
			return frozenset({"Accessible", "Component", "Selection", "Table"})
		return frozenset({"Accessible", "Action", "Component", "Text"})

	def toolkit(self, node):
		return "gtk"

	def parent(self, node):
		return LIST if node == CELL else None

	def indexInParent(self, node):
		return CELL_INDEX


def use(listAttributes, appName):
	fake = FakeClient(listAttributes)
	handler.client = lambda: fake
	handler.processIDOf = lambda node: 4242
	processes.getAppName = lambda processID: appName
	handler._eTables.clear()
	handler._evolutionBuses.clear()
	handler._eTablesNear.clear()
	return fake


cursorMoved = ("object:active-descendant-changed", LIST, 0, 0, CELL)
result = {}

use({}, "evolution")
result["evolutionIsETable"] = handler.isETable(LIST)
result["evolutionFocus"] = handler._focusCandidate(cursorMoved) == CELL

use({}, "caja")
result["cajaIsETable"] = handler.isETable(LIST)
result["cajaFocusDropped"] = handler._focusCandidate(cursorMoved) is None

use({"toolkit": "gtk"}, "evolution")
result["treeViewIsETable"] = handler.isETable(LIST)

fake = use({}, "evolution")
Table = atspiClient.Atspi.Table


def fakeCall(node, func, *args):
	assert node == LIST
	if func is Table.get_row_at_index:
		return args[0] // COLUMNS
	if func is Table.get_column_at_index:
		return args[0] % COLUMNS
	raise AssertionError(func)


atspiClient.call = fakeCall
result["cellPosition"] = list(atspiClient.Client.cellPosition(fake, CELL))
"""


ROW_TEXT = """
import NVDAHelper  # noqa: F401
import config
import nvwave  # noqa: F401
import speech  # noqa: F401
from linuxPlatform.atspi.client import Node
from NVDAObjects import AtSpi as atspiObjects

TABLE = Node(":1.70", "/table", None)
HEADERS = ["Status", "Attachment", "Flagged", "From", "Subject"]
TEXTS = ["Seen", "Attachment", "Flagged", "Lively <hi@lively.fm>", "Get Lucky"]

class FakeClient:
	def cellAt(self, table, row, column):
		return Node(":1.70", f"/cell{column}", None)
	def columnHeader(self, table, column):
		return HEADERS[column]
	def name(self, node):
		return TEXTS[int(node.path.removeprefix("/cell"))]
	def childCount(self, node):
		return 0

atspiObjects._client = lambda: FakeClient()
row = atspiObjects.TableRowItem.__new__(atspiObjects.TableRowItem)
row.node = Node(":1.70", "/cell3", None)
result = {}
config.conf["documentFormatting"]["reportTableHeaders"] = config.configFlags.ReportTableHeaders.COLUMNS
result["withHeaders"] = row._rowText(TABLE, 0, 3, len(HEADERS))
config.conf["documentFormatting"]["reportTableHeaders"] = config.configFlags.ReportTableHeaders.OFF
result["withoutHeaders"] = row._rowText(TABLE, 0, 3, len(HEADERS))
"""

PREFERENCES = """
import NVDAHelper  # noqa: F401
import nvwave  # noqa: F401
import speech  # noqa: F401
import inputCore
import languageHandler
from baseObject import ScriptableObject
from linuxPlatform import inputHook, processes
from linuxPlatform.atspi import handler
from linuxPlatform.atspi.client import Node
import NVDAObjects.AtSpi as atspiObjects

languageHandler.setLanguage("en")
inputCore.initialize()


def node(name):
	return Node(":1.79", "/" + name, None)


# Evolution's Preferences window: a list of sections in a scroll pane, and beside it the page, whose
# first control is in a scroll pane of its own.
TREE = {
	"container": ["scroll", "pages"],
	"scroll": ["viewport"],
	"viewport": ["list"],
	"list": ["mail", "contacts"],
	"pages": ["pageScroll"],
	"pageScroll": ["pageBox"],
	"pageBox": ["hidden", "label", "check"],
}
ROLES = {
	"container": "filler",
	"scroll": "scroll pane",
	"viewport": "viewport",
	"list": "list box",
	"mail": "list item",
	"contacts": "list item",
	"pages": "panel",
	"pageScroll": "scroll pane",
	"pageBox": "panel",
	"hidden": "check box",
	"label": "label",
	"check": "check box",
}
PARENTS = {child: parent for parent, children in TREE.items() for child in children}
STATES = {
	"pageScroll": {"focusable", "sensitive", "showing"},
	"hidden": {"focusable", "sensitive"},
	"check": {"focusable", "sensitive", "showing"},
}


class FakeClient:
	def parent(self, n):
		name = PARENTS.get(n.path[1:])
		return node(name) if name else None

	def role(self, n):
		return ROLES[n.path[1:]]

	def childCount(self, n):
		return len(TREE.get(n.path[1:], []))

	def children(self, n):
		return [node(name) for name in TREE.get(n.path[1:], [])]

	def states(self, n):
		return frozenset(STATES.get(n.path[1:], {"showing"}))


atspiObjects._client = lambda: FakeClient()
handler.processIDOf = lambda n: 4242
result = {}
processes.getAppName = lambda processID: "evolution"
page = atspiObjects._evolutionPreferencesPage(node("contacts"))
result["page"] = page.path if page else None
first = atspiObjects._firstControlIn(page)
result["firstControl"] = first.path if first else None
processes.getAppName = lambda processID: "caja"
result["otherProgramPage"] = atspiObjects._evolutionPreferencesPage(node("contacts"))


class Keeping(ScriptableObject):
	keepsGesturesFromApplication = True

	def script_toPage(self, gesture):
		pass

	__gestures = {"kb:tab": "toPage", "kb:shift+tab": "toPage"}


class Leaving(Keeping):
	keepsGesturesFromApplication = False


result["kept"] = len(inputHook._keptByFocus(Keeping()))
result["left"] = len(inputHook._keptByFocus(Leaving()))
result["sectionKeeps"] = atspiObjects.EvolutionPreferencesSection.keepsGesturesFromApplication
"""


def test_preferencesSectionTabGoesToItsPage(tmp_path: Path):
	done = harness.runChild(tmp_path, PREFERENCES, timeout=30)
	done.assertClean()
	v = done.value
	# A section's page is the scroll pane's sibling, and Tab lands on its first control that shows,
	# not on the scroll pane around it.
	assert v["page"] == "/pages", v
	assert v["firstControl"] == "/check", v
	assert v["otherProgramPage"] is None, v
	# Tab and Shift+Tab are kept from Evolution there, as a global plugin's keys are, and only for an
	# object that asks.
	assert v["kept"] == 2, v
	assert v["left"] == 0, v
	assert v["sectionKeeps"] is True, v


ALT_TAB = """
import NVDAHelper  # noqa: F401
import nvwave  # noqa: F401
import speech  # noqa: F401
import inputCore  # noqa: F401
from linuxPlatform import processes
from linuxPlatform.atspi import handler
from linuxPlatform.atspi.client import Node
import NVDAObjects.AtSpi as atspiObjects


def node(name):
	return Node(":1.79", "/" + name, None)


# Evolution's main window: the message list in a panel, and beside it, five levels up and three down,
# the canvas that has the keyboard as the window comes back.
TREE = {
	"window": ["split"],
	"split": ["listSide", "canvasSide"],
	"listSide": ["panel"],
	"panel": ["list"],
	"canvasSide": ["a"],
	"a": ["b"],
	"b": ["c"],
	"c": ["canvas"],
}
ROLES = {"window": "frame", "list": "tree table", "canvas": "layered pane", "panel": "panel"}
PARENTS = {child: parent for parent, children in TREE.items() for child in children}
state = {"windowActive": True, "searches": 0}


class FakeClient:
	def parent(self, n):
		name = PARENTS.get(n.path[1:])
		return node(name) if name else None

	def role(self, n):
		return ROLES.get(n.path[1:], "filler")

	def states(self, n):
		name = n.path[1:]
		if name == "list":
			return frozenset({"manages-descendants", "showing"})
		if name == "window":
			return frozenset({"active", "showing"} if state["windowActive"] else {"showing"})
		if name == "canvas":
			return frozenset({"focused", "focusable", "showing"} if state["windowActive"] else {"focusable"})
		return frozenset({"showing"})

	def attributes(self, n):
		return {}

	def interfaces(self, n):
		return frozenset({"Accessible", "Table"} if n.path == "/list" else {"Accessible"})

	def toolkit(self, n):
		return "gtk"

	def childCount(self, n):
		return len(TREE.get(n.path[1:], []))

	def children(self, n):
		return [node(name) for name in TREE.get(n.path[1:], [])]

	def firstMatchWithState(self, n, stateName):
		state["searches"] += 1
		return node("canvas") if state["windowActive"] else None

	def selectedRows(self, table):
		return [7]

	def cellAt(self, table, row, column):
		return node(f"cell{row}x{column}")


fake = FakeClient()
handler.client = lambda: fake
atspiObjects._client = lambda: fake
handler.processIDOf = lambda n: 4242
processes.getAppName = lambda processID: "evolution"
window = node("window")
result = {}

state["windowActive"] = False
result["inactive"] = handler._focusIn(window)
result["searchesWhileInactive"] = state["searches"]

state["windowActive"] = True
canvas = handler._focusIn(window)
result["firstFocus"] = canvas.path if canvas else None
handler._focusIn(window)
result["searchesAfterTwo"] = state["searches"]

activated = handler._focusCandidate(("window:activate", window, 0, 0, None))
result["activatedFocus"] = activated.path if activated else None
focused = handler._focusCandidate(("object:state-changed:focused", node("canvas"), 1, 0, None))
result["canvasFocus"] = focused.path if focused else None
"""


def test_altTabIntoEvolutionGoesToTheSelectedMessage(tmp_path: Path):
	done = harness.runChild(tmp_path, ALT_TAB, timeout=30)
	done.assertClean()
	v = done.value
	# A window that is not active yet is not searched: nothing in it has the focus.
	assert v["inactive"] is None, v
	assert v["searchesWhileInactive"] == 0, v
	# The first look searches; the next asks the object that held the focus.
	assert v["firstFocus"] == "/canvas", v
	assert v["searchesAfterTwo"] == 1, v
	# The canvas the keyboard is on is taken, by the window's activation or by its own focus event, to
	# the row of the selected message.
	assert v["activatedFocus"] == "/cell7x0", v
	assert v["canvasFocus"] == "/cell7x0", v


def test_evolutionsListIsReadAsATreeView(tmp_path: Path):
	done = harness.runChild(tmp_path, SCRIPT, timeout=30)
	done.assertClean()
	v = done.value
	# Its cursor moving is the focus, though it never says it has the focus.
	assert v["evolutionIsETable"] is True, v
	assert v["evolutionFocus"] is True, v
	# An unfocused list of any other program is still taken for a stale event.
	assert v["cajaIsETable"] is False, v
	assert v["cajaFocusDropped"] is True, v
	# A GTK 3 tree view names its toolkit and is no e-table.
	assert v["treeViewIsETable"] is False, v
	# A cell without TableCell finds its row and column through its table.
	assert v["cellPosition"] == [2, 4], v


def test_aColumnThatOnlyNamesItselfIsNotRead(tmp_path: Path):
	done = harness.runChild(tmp_path, ROW_TEXT, timeout=30)
	done.assertClean()
	v = done.value
	# Evolution's attachment and flag columns say their own names on every message.
	assert v["withHeaders"] == "Seen; From: Lively <hi@lively.fm>; Subject: Get Lucky", v
	assert v["withoutHeaders"] == "Seen; Lively <hi@lively.fm>; Get Lucky", v


QT_TREE_COLUMNS = """
import NVDAHelper  # noqa: F401
import config
import nvwave  # noqa: F401
import speech  # noqa: F401
from linuxPlatform.atspi.client import Node
from NVDAObjects import AtSpi as atspiObjects

TABLE = Node(":1.70", "/tree", None)
HEADERS = ["1", "2", "3"]
TEXTS = ["Lobby", "Voice transmission allowed: Yes", "3"]


class FakeClient:
	def cellAt(self, table, row, column):
		return Node(":1.70", f"/cell{column}", None)

	def cellPosition(self, cell):
		return 0, int(cell.path.removeprefix("/cell"))

	def columnHeader(self, table, column):
		return HEADERS[column]

	def name(self, node):
		return TEXTS[int(node.path.removeprefix("/cell"))]

	def childCount(self, node):
		return 0


atspiObjects._client = lambda: FakeClient()


def readCell(column, tableRole, toolkit, reportHeaders):
	config.conf["documentFormatting"]["reportTableHeaders"] = reportHeaders
	row = atspiObjects.TableRowItem.__new__(atspiObjects.TableRowItem)
	row.node = Node(":1.70", f"/cell{column}", None)
	row._rowTable = (TABLE, tableRole, len(HEADERS))
	row.toolkit = toolkit
	return row.name


COLS = config.configFlags.ReportTableHeaders.COLUMNS
OFF = config.configFlags.ReportTableHeaders.OFF

result = {
	"qtCol0": readCell(0, "tree", atspiObjects.QT, COLS),
	"qtCol1WithHeader": readCell(1, "tree", atspiObjects.QT, COLS),
	"qtCol1NoHeader": readCell(1, "tree", atspiObjects.QT, OFF),
	"qtColSelfNamed": readCell(2, "tree", atspiObjects.QT, COLS),
	"gtkCol1": readCell(1, "tree table", "gtk", COLS),
}
"""


def test_qtTreeWithCellNavigationSpeaksFocusedColumnAfterFirst(tmp_path: Path):
	done = harness.runChild(tmp_path, QT_TREE_COLUMNS, timeout=30)
	done.assertClean()
	v = done.value
	assert v["qtCol0"] == "Lobby; 2: Voice transmission allowed: Yes", v
	assert v["qtCol1WithHeader"] == "2: Voice transmission allowed: Yes", v
	assert v["qtCol1NoHeader"] == "Voice transmission allowed: Yes", v
	assert v["qtColSelfNamed"] == "3", v
	assert v["gtkCol1"] == "Lobby; 2: Voice transmission allowed: Yes", v
