"""The one place NVDA's Linux object layer reads AT-SPI from.

Everything above this module asks for facts about a Node and never touches libatspi. A Node is an
accessible's identity, (unique bus name, object path), with a reference this client uses to reach it.
This client answers each question with libatspi through PyGObject, one D-Bus round trip at a time;
the engine's mirror can stand behind the same calls later and answer most of them from memory.

Every round trip goes through call, which keeps an application that stops answering from stalling NVDA
more than once: libatspi waits for an answer on NVDA's main thread, and a property read that times out
returns 0 instead of failing.
"""

import collections
import dataclasses
import functools
import inspect
import threading
import time
import warnings
from collections.abc import Callable
from typing import Self

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi, GLib

#: The registry's path for the desktop, which every application root shares with it.
ROOT_PATH = "/org/a11y/atspi/accessible/root"
#: libatspi's deadline for one call, in milliseconds, also for applications it met in the last 15 s,
#: which otherwise get 15 s each.
TIMEOUT_MS = 300
#: A call that takes this long is logged, for finding out which applications answer slowly and when.
SLOW_ANSWER_SECONDS = 0.05
#: A call that takes this long has met libatspi's deadline. What it returns then is libatspi's, not the
#: application's: zero for most reads, and the states it last saw for a state set. The application is
#: taken for hung.
TIMED_OUT_AFTER_SECONDS = TIMEOUT_MS / 1000 - 0.01
#: Waiting on one application that answers, summed over its slow answers of the last
#: BUDGET_WINDOW_SECONDS, after which it is not asked for a while either. A busy program answers late
#: now and then, which is no hang; one that answers everything late would hold NVDA up as surely as
#: one that never answers.
WAIT_BUDGET_SECONDS = 1.0
BUDGET_WINDOW_SECONDS = 2.0
#: How long a hung application that sends no event is left alone before one call may try it again.
PROBE_AFTER_SECONDS = 2.0
#: Shorter retry interval for the registry daemon itself so one slow reply does not blind window
#: discovery for two full seconds.
REGISTRY_PROBE_AFTER_SECONDS = 0.5
#: Consecutive hung marks without a clean answer after which incoming signals can no longer clear
#: _hungSince early, forcing full PROBE_AFTER_SECONDS backoff until a real probe answers.
HUNG_SIGNAL_LIMIT = 2
#: Children read from one accessible at most; one GetChildren on Caja's list view froze it 4 s.
CHILDREN_LIMIT = 200
#: Accessibles visited at most when walking for one that has a state, where Collection is missing.
WALK_LIMIT = 500
#: What Atspi.init returns when it cannot connect to the accessibility bus.
_INIT_NO_BUS = 2
#: The desktop's bus name, which libatspi gives the desktop it returns.
REGISTRY_BUS_NAME = "org.a11y.atspi.Registry"
#: Native GTK dialogs under a secondary AT-SPI application tree count as top-level windows.
_NATIVE_DIALOG_ROLES = frozenset({"alert", "dialog", "file chooser"})
#: Toolkits still asked for SCREEN positions in a Wayland session. Chromium's SCREEN is measured from
#: its window's corner there, and is the one space its objects, its text and its hit tests agree in:
#: its text's WINDOW is the page's, not the window's, and it answers -1 for the offset at any WINDOW
#: point (tests/linux/test_waylandCoordinates.py).
SCREEN_TOOLKITS = frozenset({"Chromium"})
#: Firefox keeps no positions of its pages' objects until a client asks for one, and none of their
#: characters until a client asks for a character's: it answers that first question of each kind with
#: nothing, and every one of that kind once it has worked them out for the whole page, which takes
#: longer the larger the page. Measured under rig Mutter on a busy machine, from the first question:
#: 0.05 s for objects and 0.07 s for characters on tests/linux/bench/makePage.py's normal page, of 4,100
#: objects, and up to 0.5 s for either on its large page, of 39,500. Only a Wayland session waits for
#: it, so that the X route stays as it was.
GECKO_FIRST_POSITION_SECONDS = 1.0
GECKO_FIRST_POSITION_GAP = 0.01
#: The kinds of position Firefox begins to keep separately: an object's, and a character's, which
#: offsetAtPoint needs as well.
OBJECT_POSITIONS = "object"
TEXT_POSITIONS = "text"
#: How far down its first children a document is walked for a character to ask the position of.
FIRST_LEAF_DEPTH = 16


class NodeGone(LookupError):
	"""The accessible no longer exists, or its application does not answer."""


class AppHung(NodeGone):
	"""The accessible's application has stopped answering, so it was not asked."""


@dataclasses.dataclass(frozen=True, eq=False)
class Node:
	busName: str
	path: str
	#: libatspi's proxy; the engine would hold its own handle here.
	ref: object = dataclasses.field(repr=False, compare=False)

	@property
	def key(self) -> tuple[str, str]:
		return (self.busName, self.path)

	def __eq__(self, other: object) -> bool:
		return isinstance(other, Node) and self.key == other.key

	def __hash__(self) -> int:
		return hash(self.key)


@dataclasses.dataclass
class Relation:
	type: str
	targets: list[Node]


@functools.cache
def windowCoordinates() -> bool:
	"""Whether positions are each top-level window's own, as in a Wayland session, where no program knows
	where its windows are and GTK 4 answers 0, 0 for every SCREEN position; on X they are the screen's."""
	from linuxPlatform import displayServer

	return displayServer.isWayland()


#: When each Firefox was last seen to begin keeping positions, by bus name and kind, in a Wayland
#: session: when Client.startPositions left one unanswered, or else when a question first was.
_positionsStarted: dict[tuple[str, str], float] = {}
#: Firefox documents Client.startPositions has asked, by node key.
_documentsStarted: set[tuple[str, str]] = set()


def firstPosition[T](node: Node, kind: str, ask: Callable[[], T], answered: Callable[[T], bool]) -> T:
	"""ask(), which asks node's application for a position of kind in a Wayland session. When a Firefox
	does not answer it, it is asked again until GECKO_FIRST_POSITION_SECONDS after that Firefox was last
	seen to begin keeping positions of kind, so that it is waited on that long at most once for each
	kind, and not at all when Client.startPositions began them long enough before."""
	result = ask()
	if answered(result) or _toolkits.get(node.busName) != "Gecko":
		return result
	since = _positionsStarted.setdefault((node.busName, kind), time.monotonic())
	deadline = since + GECKO_FIRST_POSITION_SECONDS
	while not answered(result) and time.monotonic() < deadline:
		time.sleep(GECKO_FIRST_POSITION_GAP)
		result = ask()
	return result


class WindowExtents(tuple):
	"""x, y, width and height measured in the space of window, the top-level the accessible is in, as
	every position is in a Wayland session: positions in two windows cannot be compared. window is
	found when first asked for, since most positions are compared only with others in one window."""

	def __new__(cls, box: tuple[int, int, int, int], node: Node) -> Self:
		self = super().__new__(cls, box)
		self.node = node
		return self

	@property
	def window(self) -> Node | None:
		"""None when the window is gone, or when it is asked for off the main thread, where AT-SPI is not
		read; it is then found the next time it is asked for on the main thread."""
		if "_window" not in self.__dict__:
			if threading.get_ident() != _mainThreadId:
				return None
			try:
				window = _instance().topLevel(self.node)
			except NodeGone:
				window = None
			self.__dict__["_window"] = window
		return self.__dict__["_window"]


#: Round trips made through call, and the seconds spent in them, for measurement.
callCount = 0
callSeconds = 0.0
#: When each application that stopped answering was last given up on, by bus name.
_hungSince: dict[str, float] = {}
#: Consecutive times each bus was marked hung without a clean call in between.
_consecutiveHangs: dict[str, int] = {}
#: Applications no longer asked anything, by bus name.
_refused: set[str] = set()
#: When each application last answered slowly, and how long it took, over the budget's window.
_slowAnswers: dict[str, collections.deque[tuple[float, float]]] = {}
#: When each application last answered slowly or not at all, kept when it is marked hung.
_lastSlowAnswerAt: dict[str, float] = {}
_mainThreadId = threading.main_thread().ident
#: Whether libatspi could not connect to the accessibility bus. It then ends the whole process with
#: abort() on the first call that needs the bus, so no call is made.
_hasNoBus = False
#: Nesting depth of synchronous AT-SPI calls in flight on the main thread. Signals delivered
#: re-entrantly by libatspi while this is non-zero must not clear _hungSince.
_inCall = 0


def _probeAfter(busName: str) -> float:
	return REGISTRY_PROBE_AFTER_SECONDS if busName == REGISTRY_BUS_NAME else PROBE_AFTER_SECONDS


def _isPlainCallable(func: Callable) -> bool:
	return inspect.isfunction(func) or inspect.ismethod(func)


def call[T](node: Node, func: Callable[..., T], *args) -> T:
	"""One round trip to node's application: func(node.ref, *args), or func(*args) when args already
	start with node.ref or func is a Python function or bound method.

	Main thread only: libatspi is not thread safe. A call to an application marked hung raises AppHung
	without asking it. A call that met libatspi's deadline marks it and raises AppHung, since what
	libatspi returns then cannot be told from a real answer, so an application that really hangs holds
	NVDA up for TIMEOUT_MS at a time. An answer before the deadline, however late, is kept: a busy
	application is not a hung one, until its slow answers add up to WAIT_BUDGET_SECONDS.

	:raise NodeGone: The accessible is gone, or this is not the main thread.
	:raise AppHung: Its application does not answer.
	"""
	global callCount, callSeconds, _inCall
	if threading.get_ident() != _mainThreadId:
		raise NodeGone("AT-SPI is only read on the main thread")
	if _hasNoBus:
		raise NodeGone("there is no accessibility bus")
	busName = node.busName
	if busName in _refused:
		raise NodeGone(busName)
	since = _hungSince.get(busName)
	if since is not None:
		now = time.monotonic()
		if now - since < _probeAfter(busName):
			raise AppHung(busName)
		# This call is the probe; until it answers, the application stays marked.
		_hungSince[busName] = now
	if not (args and args[0] is node.ref) and not _isPlainCallable(func):
		args = (node.ref, *args)
	callCount += 1
	start = time.monotonic()
	_inCall += 1
	try:
		result = func(*args)
	except GLib.Error as e:
		error: NodeGone = NodeGone(e.message)
		result = None
	else:
		error = None
	finally:
		_inCall -= 1
	elapsed = time.monotonic() - start
	callSeconds += elapsed
	if elapsed >= SLOW_ANSWER_SECONDS:
		_lastSlowAnswerAt[busName] = start + elapsed
	if elapsed >= TIMED_OUT_AFTER_SECONDS:
		_markHung(busName, f"did not answer within {TIMEOUT_MS} ms")
		raise AppHung(busName) from None
	if since is not None:
		_hungSince.pop(busName, None)
	if elapsed >= SLOW_ANSWER_SECONDS:
		_noteSlowAnswer(busName, elapsed, getattr(func, "__name__", ""))
	if busName not in _hungSince:
		_consecutiveHangs.pop(busName, None)
	if error is not None:
		raise error
	return result


def _markHung(busName: str, why: str) -> None:
	if busName not in _hungSince:
		from logHandler import log

		log.debugWarning(f"AT-SPI: {busName} {why}; not asking it for now")
	_hungSince[busName] = time.monotonic()
	_consecutiveHangs[busName] = _consecutiveHangs.get(busName, 0) + 1
	_slowAnswers.pop(busName, None)


def _noteSlowAnswer(busName: str, elapsed: float, funcName: str) -> None:
	from logHandler import log

	log.debug(f"AT-SPI: slow answer {elapsed * 1000:.0f} ms from {busName} to {funcName}")
	now = time.monotonic()
	answers = _slowAnswers.setdefault(busName, collections.deque())
	answers.append((now, elapsed))
	while answers and now - answers[0][0] > BUDGET_WINDOW_SECONDS:
		answers.popleft()
	waited = sum(seconds for _at, seconds in answers)
	if waited >= WAIT_BUDGET_SECONDS:
		_markHung(busName, f"kept NVDA waiting {waited * 1000:.0f} ms in {BUDGET_WINDOW_SECONDS:g} s")


def answeredSlowlyWithin(busName: str, seconds: float) -> bool:
	"""Whether busName took SLOW_ANSWER_SECONDS or more over a call in the last seconds, or did not
	answer one."""
	at = _lastSlowAnswerAt.get(busName)
	return at is not None and time.monotonic() - at < seconds


def knownToolkit(busName: str) -> str | None:
	"""The ToolkitName of busName's application if it has been asked already, without asking."""
	return _toolkits.get(busName)


def heardFrom(busName: str) -> None:
	"""An event came from busName, so it answers again unless we are inside a synchronous call
	(re-entrant signal dispatch) or busName already timed out consecutively despite signals."""
	if _inCall > 0 or _consecutiveHangs.get(busName, 0) >= HUNG_SIGNAL_LIMIT:
		return
	_hungSince.pop(busName, None)


def refuse(busName: str) -> None:
	"""Ask busName nothing more: every later call to it raises NodeGone."""
	_refused.add(busName)


def forgetApplications() -> None:
	_hungSince.clear()
	_consecutiveHangs.clear()
	_slowAnswers.clear()
	_lastSlowAnswerAt.clear()
	_toolkits.clear()
	_positionsStarted.clear()
	_documentsStarted.clear()


_toolkits: dict[str, str] = {}


class Client:
	"""Questions about nodes, each one round trip to the application in this implementation."""

	def __init__(self) -> None:
		global _hasNoBus
		self._listener = None
		if Atspi.init() == _INIT_NO_BUS:
			from logHandler import log

			log.warning("AT-SPI: cannot connect to the accessibility bus; no program can be read")
			_hasNoBus = True
			return
		Atspi.set_timeout(TIMEOUT_MS, TIMEOUT_MS)

	@property
	def hasBus(self) -> bool:
		"""Whether libatspi is connected to the accessibility bus. Without it every call on a node raises
		NodeGone, and the desktop has no children."""
		return not _hasNoBus

	def node(self, acc) -> Node | None:
		if acc is None:
			return None
		try:
			return Node(acc.app.bus_name if acc.app else "", acc.path, acc)
		except AttributeError:
			return None

	def desktop(self) -> Node:
		if _hasNoBus:
			return Node(REGISTRY_BUS_NAME, ROOT_PATH, None)
		return self.node(Atspi.get_desktop(0))

	def applications(self) -> list[Node]:
		desktop = self.desktop()
		apps = []
		for i in range(call(desktop, Atspi.Accessible.get_child_count)):
			app = self.node(call(desktop, Atspi.Accessible.get_child_at_index, i))
			if app:
				apps.append(app)
		return apps

	def isHung(self, busName: str) -> bool:
		"""Whether busName is not to be asked now: once PROBE_AFTER_SECONDS have passed, the next call is
		the one that tries it again, so an application that went quiet as it recovered is not waited on
		for ever."""
		since = _hungSince.get(busName)
		return since is not None and time.monotonic() - since < _probeAfter(busName)

	def toolkit(self, node: Node) -> str:
		"""The application's ToolkitName: "gtk" for GTK 3, "GTK" for GTK 4, "Qt", and so on."""
		name = _toolkits.get(node.busName)
		if name is None:
			# Qt answers ToolkitName only on its application object. Split into two calls so a hang
			# does not stack two TIMEOUT_MS waits inside a single call().
			appNode = self.node(call(node, Atspi.Accessible.get_application)) or node
			name = call(appNode, Atspi.Accessible.get_toolkit_name) or ""
			_toolkits[node.busName] = name
		return name

	def accessibleId(self, node: Node) -> str:
		"""The AccessibleId the toolkit gives the accessible, which names its widget class in GTK 4 and Qt."""
		return call(node, Atspi.Accessible.get_accessible_id) or ""

	def role(self, node: Node) -> str:
		# GTK 4 and Qt give their own names from GetRoleName; the number is AT-SPI's.
		role = call(node, Atspi.Accessible.get_role)
		if role == Atspi.Role.INVALID:
			# What libatspi answers, without asking, for an accessible it has seen go.
			raise NodeGone(node.path)
		return Atspi.role_get_name(role) or ""

	def localizedRoleName(self, node: Node) -> str:
		"""The toolkit's localized role name, carrying custom role descriptions on extended roles."""
		return call(node, Atspi.Accessible.get_localized_role_name) or ""

	def name(self, node: Node) -> str:
		return call(node, Atspi.Accessible.get_name) or ""

	def description(self, node: Node) -> str:
		return call(node, Atspi.Accessible.get_description) or ""

	def states(self, node: Node) -> frozenset[str]:
		stateSet = call(node, Atspi.Accessible.get_state_set)
		return frozenset(s.value_nick for s in stateSet.get_states())

	def attributes(self, node: Node) -> dict[str, str]:
		return dict(call(node, Atspi.Accessible.get_attributes) or {})

	def interfaces(self, node: Node) -> frozenset[str]:
		# libatspi's get_interfaces invokes all 14 is_* predicates sequentially. When GetInterfaces
		# times out on a hung app, ATSPI_CACHE_INTERFACES stays unset and libatspi skips its own
		# hung-process check while atspi_main_loop is NULL, blocking for 14 * TIMEOUT_MS (~4.2 s).
		# Probing one predicate first populates the cache on success (making get_interfaces purely
		# local) and raises AppHung after a single TIMEOUT_MS on failure.
		call(node, Atspi.Accessible.is_action)
		return frozenset(call(node, Atspi.Accessible.get_interfaces))

	def processID(self, node: Node) -> int:
		# libatspi asks the accessibility bus's daemon for it, GetConnectionUnixProcessID, and not the
		# application, so an application marked hung is known by its process all the same.
		if threading.get_ident() != _mainThreadId:
			raise NodeGone("AT-SPI is only read on the main thread")
		if _hasNoBus or node.busName in _refused:
			raise NodeGone(node.busName)
		try:
			return Atspi.Accessible.get_process_id(node.ref)
		except GLib.Error as e:
			raise NodeGone(e.message) from None

	def parent(self, node: Node) -> Node | None:
		return self.node(call(node, Atspi.Accessible.get_parent))

	def childCount(self, node: Node) -> int:
		return call(node, Atspi.Accessible.get_child_count)

	def childAt(self, node: Node, index: int) -> Node | None:
		return self.node(call(node, Atspi.Accessible.get_child_at_index, index))

	def children(self, node: Node, limit: int = CHILDREN_LIMIT) -> list[Node]:
		"""node's first limit children, one at a time; none for a container that manages its
		descendants, which may have thousands made on demand."""
		if "manages-descendants" in self.states(node):
			return []
		count = min(self.childCount(node), limit)
		return [c for c in (self.childAt(node, i) for i in range(count)) if c]

	def indexInParent(self, node: Node) -> int:
		return call(node, Atspi.Accessible.get_index_in_parent)

	def relations(self, node: Node) -> list[Relation]:
		result = []
		for rel in call(node, Atspi.Accessible.get_relation_set) or []:
			targets = [self.node(rel.get_target(i)) for i in range(rel.get_n_targets())]
			result.append(Relation(rel.get_relation_type().value_nick, [t for t in targets if t]))
		return result

	def topLevel(self, node: Node) -> Node | None:
		"""The top-level window node is in, node itself for one, or None for an application or a node
		with no window above it."""
		current = node
		for _ in range(64):
			parent = self.parent(current)
			if parent is None:
				return None
			if parent.path == ROOT_PATH:
				return None if current.path == ROOT_PATH else current
			if self.role(current) in _NATIVE_DIALOG_ROLES and self.role(parent) == "application":
				return current
			current = parent
		return None

	def extents(self, node: Node) -> tuple[int, int, int, int] | None:
		"""node's x, y, width and height: on the screen on X, and in a Wayland session a WindowExtents."""
		if windowCoordinates():
			return self._windowExtents(node)
		rect = call(node, Atspi.Component.get_extents, Atspi.CoordType.SCREEN)
		if rect.width <= 0 and rect.height <= 0:
			return None
		return (rect.x, rect.y, rect.width, rect.height)

	def coordinateType(self, node: Node) -> Atspi.CoordType:
		"""The space node's positions are asked in, in a Wayland session."""
		return Atspi.CoordType.SCREEN if self.toolkit(node) in SCREEN_TOOLKITS else Atspi.CoordType.WINDOW

	def _windowExtents(self, node: Node) -> WindowExtents | None:
		kind = self.coordinateType(node)
		rect = firstPosition(
			node,
			OBJECT_POSITIONS,
			lambda: call(node, Atspi.Component.get_extents, kind),
			lambda rect: rect.width > 0 or rect.height > 0,
		)
		if rect.width <= 0 and rect.height <= 0:
			return None
		return WindowExtents((rect.x, rect.y, rect.width, rect.height), node)

	def startPositions(self, document: Node) -> None:
		"""Have a Firefox begin keeping document's positions in a Wayland session, long before Linda
		needs one, by asking one object's position and one character's and not waiting for the answers.
		Asked once for each document rather than for each Firefox: it is a few round trips beside the
		thousands a buffer takes, and does not rest on whether the first document Linda met was one of
		the pages."""
		if not windowCoordinates() or document.key in _documentsStarted:
			return
		_documentsStarted.add(document.key)
		try:
			if self.toolkit(document) != "Gecko":
				return
			kind = self.coordinateType(document)
			rect = call(document, Atspi.Component.get_extents, kind)
			if rect.width <= 0 and rect.height <= 0:
				_positionsStarted[(document.busName, OBJECT_POSITIONS)] = time.monotonic()
			# The document's own first character is a child's, whose position Firefox keeps with the
			# objects'; a character of a leaf's text is one it keeps with the characters'.
			leaf = document
			for _ in range(FIRST_LEAF_DEPTH):
				child = self.childAt(leaf, 0) if self.childCount(leaf) > 0 else None
				if child is None:
					break
				leaf = child
			if leaf == document or "Text" not in self.interfaces(leaf):
				return
			rect = call(leaf, Atspi.Text.get_character_extents, 0, kind)
			if rect.width <= 0 and rect.height <= 0:
				_positionsStarted[(document.busName, TEXT_POSITIONS)] = time.monotonic()
		except NodeGone:
			pass

	def accessibleAtPoint(self, node: Node, x: int, y: int) -> Node | None:
		"""The child of node at x, y, taken in the space extents gives node's positions in."""
		if windowCoordinates():
			kind = self.coordinateType(node)
			return self.node(call(node, Atspi.Component.get_accessible_at_point, x, y, kind))
		return self.node(
			call(node, Atspi.Component.get_accessible_at_point, x, y, Atspi.CoordType.SCREEN),
		)

	def grabFocus(self, node: Node) -> bool:
		return call(node, Atspi.Component.grab_focus)

	def value(self, node: Node) -> tuple[float, float, float, str]:
		return (
			call(node, Atspi.Value.get_current_value),
			call(node, Atspi.Value.get_minimum_value),
			call(node, Atspi.Value.get_maximum_value),
			call(node, Atspi.Value.get_text) or "",
		)

	def linkUri(self, node: Node) -> str:
		"""The destination URI of an accessible that implements Hyperlink."""
		hyperlink = call(node, Atspi.Accessible.get_hyperlink)
		if hyperlink is None:
			return ""
		return call(node, lambda: hyperlink.get_uri(0)) or ""

	def actions(self, node: Node) -> list[tuple[str, str]]:
		return [
			(
				call(node, lambda i=i: _actionName(node.ref, i)),
				call(node, Atspi.Action.get_key_binding, i),
			)
			for i in range(call(node, Atspi.Action.get_n_actions))
		]

	def doAction(self, node: Node, index: int) -> bool:
		return call(node, Atspi.Action.do_action, index)

	def selectedChild(self, node: Node, index: int = 0) -> Node | None:
		return self.node(call(node, Atspi.Selection.get_selected_child, index))

	def selectedCount(self, node: Node) -> int:
		return call(node, Atspi.Selection.get_n_selected_children)

	def selectChild(self, node: Node, index: int) -> bool:
		"""Add the child at index to the selection of a container that has the Selection interface."""
		return call(node, Atspi.Selection.select_child, index)

	def clearSelection(self, node: Node) -> bool:
		return call(node, Atspi.Selection.clear_selection)

	def tableSize(self, node: Node) -> tuple[int, int]:
		return (call(node, Atspi.Table.get_n_rows), call(node, Atspi.Table.get_n_columns))

	def cellPosition(self, node: Node) -> tuple[int, int]:
		if "TableCell" not in self.interfaces(node):
			# ATK's own tables, Evolution's e-table among them, give their cells no TableCell; the table
			# finds a cell's row and column from its index, as ATK's table interface does.
			table = self.parent(node)
			if table is not None and "Table" in self.interfaces(table):
				index = self.indexInParent(node)
				return (
					call(table, Atspi.Table.get_row_at_index, index),
					call(table, Atspi.Table.get_column_at_index, index),
				)
		_ok, row, column = call(node, Atspi.TableCell.get_position)
		return (row, column)

	def cellTable(self, node: Node) -> Node | None:
		if "TableCell" not in self.interfaces(node):
			# As in cellPosition: a cell of ATK's own tables, Evolution's e-table among them, is the
			# table's child, and has no TableCell to name it.
			table = self.parent(node)
			return table if table is not None and "Table" in self.interfaces(table) else None
		return self.node(call(node, Atspi.TableCell.get_table))

	def selectedRows(self, table: Node) -> list[int]:
		return list(call(table, Atspi.Table.get_selected_rows) or [])

	def cellAt(self, table: Node, row: int, column: int) -> Node | None:
		return self.node(call(table, Atspi.Table.get_accessible_at, row, column))

	def columnHeader(self, table: Node, column: int) -> str:
		"""The text of a table's column header: its header object's name, or the column's description."""
		header = self.node(call(table, Atspi.Table.get_column_header, column))
		name = self.name(header) if header else ""
		return name or call(table, Atspi.Table.get_column_description, column) or ""

	def columnHeaderNames(self, node: Node) -> list[str]:
		headers = call(node, Atspi.TableCell.get_column_header_cells) or []
		return [self.name(header) for header in (self.node(h) for h in headers) if header is not None]

	def text(self, node: Node, start: int = 0, end: int = -1) -> str:
		return call(node, Atspi.Text.get_text, start, end) or ""

	def characterCount(self, node: Node) -> int:
		return call(node, Atspi.Text.get_character_count)

	def caretOffset(self, node: Node) -> int:
		return call(node, Atspi.Text.get_caret_offset)

	def setCaretOffset(self, node: Node, offset: int) -> bool:
		return call(node, Atspi.Text.set_caret_offset, offset)

	def selections(self, node: Node) -> list[tuple[int, int]]:
		count = call(node, Atspi.Text.get_n_selections)
		result = []
		for i in range(count):
			r = call(node, Atspi.Text.get_selection, i)
			result.append((r.start_offset, r.end_offset))
		return result

	def stringAtOffset(self, node: Node, offset: int, unit: str) -> tuple[int, int, str]:
		granularity = {
			"char": Atspi.TextGranularity.CHAR,
			"word": Atspi.TextGranularity.WORD,
			"sentence": Atspi.TextGranularity.SENTENCE,
			"line": Atspi.TextGranularity.LINE,
			"paragraph": Atspi.TextGranularity.PARAGRAPH,
		}[unit]
		r = call(node, Atspi.Text.get_string_at_offset, offset, granularity)
		return (r.start_offset, r.end_offset, r.content or "")

	def textLength(self, node: Node, text: str) -> int:
		"""How long text is as node's toolkit counts it: Qt in UTF-16 units, the others in characters."""
		try:
			toolkit = self.toolkit(node)
		except NodeGone:
			toolkit = ""
		if toolkit.lower().startswith("qt"):
			return len(text.encode("utf-16-le", "surrogatepass")) // 2
		return len(text)

	def insertText(self, node: Node, position: int, text: str) -> bool:
		"""Insert text at character offset position on an EditableText node.

		The length is given as the toolkit reads it: ATK's insert_text takes bytes of UTF-8, and Qt's
		bridge cuts the text to as many UTF-16 units, padding it with what was in memory past its end.
		"""
		try:
			isQt = self.toolkit(node).lower().startswith("qt")
		except NodeGone:
			isQt = False
		length = self.textLength(node, text) if isQt else len(text.encode("utf-8"))
		return bool(call(node, Atspi.EditableText.insert_text, position, text, length))

	def deleteText(self, node: Node, start: int, end: int) -> bool:
		"""Delete characters in [start, end) on an EditableText node."""
		return bool(call(node, Atspi.EditableText.delete_text, start, end))

	def _firstMatch(self, node: Node, rule) -> Node | None:
		matches = call(
			node,
			Atspi.Collection.get_matches,
			rule,
			Atspi.CollectionSortOrder.CANONICAL,
			1,
			True,
		)
		return self.node(matches[0]) if matches else None

	def firstMatchWithRole(self, node: Node, roleName: str) -> Node | None:
		"""The first descendant of node, in tree order, with the role libatspi names roleName."""
		role = next(
			r for r in (Atspi.Role(i) for i in range(Atspi.ROLE_COUNT)) if Atspi.role_get_name(r) == roleName
		)
		rule = Atspi.MatchRule.new(
			None,
			Atspi.CollectionMatchType.NONE,
			None,
			Atspi.CollectionMatchType.NONE,
			[role],
			Atspi.CollectionMatchType.ANY,
			None,
			Atspi.CollectionMatchType.NONE,
			False,
		)
		return self._firstMatch(node, rule)

	def firstMatchWithState(self, node: Node, state: str, limit: int = WALK_LIMIT) -> Node | None:
		"""The first descendant of node, in tree order, that has state and is showing: through
		Collection, or for GTK 4, which has none, by a walk of at most limit accessibles."""
		matches = self.matchesWithState(node, state, 1, limit)
		return matches[0] if matches else None

	def matchesWithState(self, node: Node, state: str, count: int, limit: int = WALK_LIMIT) -> list[Node]:
		"""The first count descendants of node, in tree order, that have state and are showing; for GTK 4,
		which has no Collection, only the first, found by a walk of at most limit accessibles."""
		# Showing too: Qt leaves a closed combo box's current item focused.
		if not call(node, Atspi.Accessible.is_collection):
			found = self._walkForState(node, state, limit)
			return [found] if found is not None else []
		stateSet = Atspi.StateSet.new(
			[getattr(Atspi.StateType, state.upper().replace("-", "_")), Atspi.StateType.SHOWING],
		)
		rule = Atspi.MatchRule.new(
			stateSet,
			Atspi.CollectionMatchType.ALL,
			None,
			Atspi.CollectionMatchType.NONE,
			None,
			Atspi.CollectionMatchType.NONE,
			None,
			Atspi.CollectionMatchType.NONE,
			False,
		)
		matches = call(
			node,
			Atspi.Collection.get_matches,
			rule,
			Atspi.CollectionSortOrder.CANONICAL,
			count,
			True,
		)
		return [found for found in (self.node(match) for match in matches or []) if found is not None]

	def _walkForState(self, node: Node, state: str, limit: int) -> Node | None:
		stack = list(reversed(self.children(node)))
		visited = 0
		while stack and visited < limit:
			current = stack.pop()
			visited += 1
			try:
				states = self.states(current)
			except AppHung:
				raise
			except NodeGone:
				continue
			if "showing" not in states:
				continue
			if state in states:
				return current
			if "manages-descendants" in states:
				continue
			try:
				count = min(self.childCount(current), CHILDREN_LIMIT)
				stack.extend(
					c for c in (self.childAt(current, i) for i in reversed(range(count))) if c is not None
				)
			except AppHung:
				raise
			except NodeGone:
				continue
		return None

	def listen(self, eventTypes: list[str], callback: Callable[..., None]) -> None:
		"""Call callback(type, node, detail1, detail2, anyData) for each event, on the main thread,
		whenever GLib's default context runs, which is inside wx's main loop and inside wx.Yield."""
		registered = tuple(eventTypes)

		def onEvent(event) -> None:
			eventType = event.type
			if not eventType or not _matchesEventTypes(eventType, registered):
				return
			anyData = None
			if _needsAnyData(eventType):
				try:
					anyData = event.any_data
				except TypeError:
					# An unset GValue (G_TYPE_INVALID) raises TypeError in PyGObject.
					anyData = None
				if isinstance(anyData, Atspi.Accessible):
					anyData = self.node(anyData)
			callback(eventType, self.node(event.source), event.detail1, event.detail2, anyData)

		if _hasNoBus:
			return
		self._listener = Atspi.EventListener.new(onEvent)
		for eventType in eventTypes:
			self._listener.register(eventType)

	def stopListening(self, eventTypes: list[str]) -> None:
		if self._listener:
			for eventType in eventTypes:
				try:
					self._listener.deregister(eventType)
				except GLib.Error:
					# A registry too busy to answer in time; the registration ends with NVDA's connection.
					break
			self._listener = None


#: Event types whose any_data GValue carries data NVDA uses. Reading event.any_data on every bus
#: event (at-spi2-core 2.62 delivers unregistered events such as children-changed and bounds-changed
#: as well) is unnecessary and exposes PyGObject to uninitialized or transient GValues (issue 70).
_ANY_DATA_EXACT = frozenset(
	{
		"object:active-descendant-changed",
		"object:property-change:accessible-name",
		"object:announcement",
	},
)


def _needsAnyData(eventType: str) -> bool:
	return eventType in _ANY_DATA_EXACT or eventType.startswith("object:text-changed:")


def _matchesEventTypes(eventType: str, registered: tuple[str, ...]) -> bool:
	return any(
		eventType == kind or eventType.startswith(kind if kind.endswith(":") else f"{kind}:")
		for kind in registered
	)


def _actionName(ref, index: int) -> str:
	try:
		return Atspi.Action.get_localized_name(ref, index)
	except GLib.Error:
		# Qt answers only GetName, which libatspi reaches through a deprecated function whose warning
		# would be logged.
		with warnings.catch_warnings():
			warnings.simplefilter("ignore", DeprecationWarning)
			return Atspi.Action.get_action_name(ref, index)


_client: Client | None = None


def _instance() -> Client:
	global _client
	if _client is None:
		_client = Client()
	return _client


def __getattr__(name: str) -> Client:
	# The client connects to the accessibility bus, which importing this module must not do.
	if name == "client":
		return _instance()
	raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
