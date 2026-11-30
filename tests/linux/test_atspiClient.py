"""AT-SPI event filtering and lazy any_data decoding in Client.listen (issue 70).

Run under the rig:

	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_atspiClient.py
"""

import sys
import types

import harness
import pytest

if str(harness.SOURCE) not in sys.path:
	sys.path.insert(0, str(harness.SOURCE))

from linuxPlatform.atspi import client as atspiClient


class _FakeAccessible:
	def __init__(self, busName: str, path: str) -> None:
		self.app = types.SimpleNamespace(bus_name=busName)
		self.path = path


class _FakeEvent:
	def __init__(
		self,
		eventType: str,
		source: object,
		detail1: int = 0,
		detail2: int = 0,
		*,
		anyData: object = None,
		forbidAnyData: bool = False,
		forbidSource: bool = False,
		anyDataError: Exception | None = None,
	) -> None:
		self.type = eventType
		self._source = source
		self.detail1 = detail1
		self.detail2 = detail2
		self._anyData = anyData
		self._forbidAnyData = forbidAnyData
		self._forbidSource = forbidSource
		self._anyDataError = anyDataError
		self.anyDataRead = False
		self.sourceRead = False

	@property
	def source(self):
		self.sourceRead = True
		if self._forbidSource:
			raise AssertionError(f"source should not be read for {self.type!r}")
		return self._source

	@property
	def any_data(self):
		self.anyDataRead = True
		if self._forbidAnyData:
			raise AssertionError(f"any_data should not be read for {self.type!r}")
		if self._anyDataError is not None:
			raise self._anyDataError
		return self._anyData


def _captureListener(eventTypes: list[str], monkeypatch: pytest.MonkeyPatch):
	captured = {}

	class _FakeListener:
		def __init__(self) -> None:
			self.registered: list[str] = []

		def register(self, eventType: str) -> None:
			self.registered.append(eventType)

	def _newListener(callback):
		captured["onEvent"] = callback
		listener = _FakeListener()
		captured["listener"] = listener
		return listener

	monkeypatch.setattr(atspiClient, "_hasNoBus", False)
	monkeypatch.setattr(atspiClient.Atspi.EventListener, "new", staticmethod(_newListener))
	client = object.__new__(atspiClient.Client)
	client._listener = None
	received: list[tuple] = []
	client.listen(eventTypes, lambda *args: received.append(args))
	return captured["onEvent"], received, captured["listener"]


@pytest.mark.parametrize(
	("eventType", "registered", "expected"),
	[
		("object:state-changed:focused", ("object:state-changed",), True),
		("object:state-changed", ("object:state-changed",), True),
		("object:state-changed-extra", ("object:state-changed",), False),
		("object:children-changed:add", ("object:state-changed", "object:text-changed"), False),
		("object:bounds-changed", ("object:state-changed", "window:activate"), False),
		("focus:", ("focus:",), True),
		("focus:detail", ("focus:",), True),
		("window:activate", ("window:activate",), True),
	],
)
def test_matchesEventTypes(eventType: str, registered: tuple[str, ...], expected: bool) -> None:
	assert atspiClient._matchesEventTypes(eventType, registered) is expected


def test_unregisteredEventsDoNotReadAnyDataOrSource(monkeypatch: pytest.MonkeyPatch) -> None:
	onEvent, received, _listener = _captureListener(["object:state-changed", "window:activate"], monkeypatch)
	source = _FakeAccessible(":1.42", "/org/a11y/atspi/accessible/1")
	for eventType in (
		"object:children-changed:add",
		"object:children-changed:remove",
		"object:bounds-changed",
		"document:load-complete",
		"",
	):
		event = _FakeEvent(eventType, source, forbidAnyData=True, forbidSource=True)
		onEvent(event)
		assert not event.anyDataRead
		assert not event.sourceRead
	assert received == []


def test_registeredEventsWithoutAnyDataNeverTouchAnyData(monkeypatch: pytest.MonkeyPatch) -> None:
	onEvent, received, _listener = _captureListener(
		[
			"object:state-changed",
			"object:text-caret-moved",
			"window:activate",
			"focus:",
		],
		monkeypatch,
	)
	source = _FakeAccessible(":1.42", "/org/a11y/atspi/accessible/2")
	for eventType in (
		"object:state-changed:focused",
		"object:state-changed:defunct",
		"object:text-caret-moved",
		"window:activate",
		"focus:",
	):
		event = _FakeEvent(eventType, source, detail1=1, detail2=2, forbidAnyData=True)
		onEvent(event)
		assert not event.anyDataRead
	assert len(received) == 5
	assert all(item[4] is None for item in received)


def test_registeredEventsWithAnyDataDecodeStringsNodesAndInvalidGValues(
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	onEvent, received, _listener = _captureListener(
		[
			"object:active-descendant-changed",
			"object:property-change:accessible-name",
			"object:announcement",
			"object:text-changed",
		],
		monkeypatch,
	)
	source = _FakeAccessible(":1.42", "/org/a11y/atspi/accessible/10")
	child = _FakeAccessible(":1.42", "/org/a11y/atspi/accessible/11")

	monkeypatch.setattr(atspiClient.Atspi, "Accessible", _FakeAccessible)
	onEvent(_FakeEvent("object:active-descendant-changed", source, anyData=child))
	onEvent(_FakeEvent("object:property-change:accessible-name", source, anyData="OK"))
	onEvent(_FakeEvent("object:announcement", source, anyData="Build finished"))
	onEvent(_FakeEvent("object:text-changed:insert:system", source, detail1=0, detail2=1, anyData="x"))
	onEvent(
		_FakeEvent(
			"object:active-descendant-changed",
			source,
			anyDataError=TypeError("Invalid type"),
		),
	)

	assert len(received) == 5
	assert isinstance(received[0][4], atspiClient.Node)
	assert received[0][4].key == (":1.42", "/org/a11y/atspi/accessible/11")
	assert received[1][4] == "OK"
	assert received[2][4] == "Build finished"
	assert received[3][4] == "x"
	assert received[4][4] is None


class _FakeGiCallable:
	"""Callable object (not a plain function) so client.call() prepends node.ref like a GI method."""

	def __init__(self, impl) -> None:
		self._impl = impl

	def __call__(self, *args):
		return self._impl(*args)


def test_interfacesProbesActionBeforeGetInterfaces(monkeypatch: pytest.MonkeyPatch) -> None:
	busName = ":1.hang-iface"
	node = atspiClient.Node(busName, "/org/a11y/atspi/accessible/1", object())
	now = [100.0]
	calls: list[str] = []

	def fakeMonotonic() -> float:
		return now[0]

	def fakeIsAction(ref) -> bool:
		assert ref is node.ref
		calls.append("is_action")
		now[0] += atspiClient.TIMEOUT_MS / 1000.0
		return False

	def fakeGetInterfaces(ref) -> list[str]:
		calls.append("get_interfaces")
		return ["Action", "Text"]

	monkeypatch.setattr(atspiClient.time, "monotonic", fakeMonotonic)
	monkeypatch.setattr(atspiClient, "_hasNoBus", False)
	monkeypatch.setattr(atspiClient.Atspi.Accessible, "is_action", _FakeGiCallable(fakeIsAction))
	monkeypatch.setattr(atspiClient.Atspi.Accessible, "get_interfaces", _FakeGiCallable(fakeGetInterfaces))
	atspiClient._hungSince.pop(busName, None)
	atspiClient._slowAnswers.pop(busName, None)
	try:
		client = object.__new__(atspiClient.Client)
		with pytest.raises(atspiClient.AppHung):
			client.interfaces(node)
		# A timeout on is_action marks the bus hung and aborts before get_interfaces's 14x loop.
		assert calls == ["is_action"]
		assert client.isHung(busName)

		# Once healthy, is_action succeeds and get_interfaces returns the cached interfaces.
		atspiClient._hungSince.pop(busName, None)
		calls.clear()
		monkeypatch.setattr(
			atspiClient.Atspi.Accessible,
			"is_action",
			_FakeGiCallable(lambda ref: calls.append("is_action") or True),
		)
		assert client.interfaces(node) == frozenset({"Action", "Text"})
		assert calls == ["is_action", "get_interfaces"]
	finally:
		atspiClient._hungSince.pop(busName, None)
		atspiClient._consecutiveHangs.pop(busName, None)
		atspiClient._slowAnswers.pop(busName, None)
		atspiClient._lastSlowAnswerAt.pop(busName, None)


def test_matchesWithStateUsesIsCollectionInsteadOfGetInterfaces(monkeypatch: pytest.MonkeyPatch) -> None:
	busName = ":1.col"
	node = atspiClient.Node(busName, "/org/a11y/atspi/accessible/1", object())
	walked: list[tuple[atspiClient.Node, str, int]] = []
	isCollectionCalls: list[object] = []

	monkeypatch.setattr(atspiClient, "_hasNoBus", False)
	monkeypatch.setattr(
		atspiClient.Atspi.Accessible,
		"is_collection",
		_FakeGiCallable(lambda ref: isCollectionCalls.append(ref) or False),
	)
	client = object.__new__(atspiClient.Client)
	monkeypatch.setattr(
		client,
		"interfaces",
		lambda _node: (_ for _ in ()).throw(AssertionError("interfaces() should not be called")),
	)
	monkeypatch.setattr(
		client,
		"_walkForState",
		lambda target, state, limit: walked.append((target, state, limit)) or None,
	)
	assert client.matchesWithState(node, "focused", 1, limit=25) == []
	assert isCollectionCalls == [node.ref]
	assert walked == [(node, "focused", 25)]


def test_toolkitAndColumnHeaderNamesSplitCalls(monkeypatch: pytest.MonkeyPatch) -> None:
	busName = ":1.split"
	appRef = _FakeAccessible(busName, atspiClient.ROOT_PATH)
	node = atspiClient.Node(busName, "/org/a11y/atspi/accessible/5", object())
	headerRef1 = _FakeAccessible(busName, "/org/a11y/atspi/accessible/6")
	headerRef2 = _FakeAccessible(busName, "/org/a11y/atspi/accessible/7")
	recorded: list[tuple[atspiClient.Node, object]] = []

	def fakeCall(target: atspiClient.Node, func, *args):
		recorded.append((target, func))
		if func is atspiClient.Atspi.Accessible.get_application:
			return appRef
		if func is atspiClient.Atspi.Accessible.get_toolkit_name:
			return "Chromium"
		if func is atspiClient.Atspi.TableCell.get_column_header_cells:
			return [headerRef1, headerRef2]
		if func is atspiClient.Atspi.Accessible.get_name:
			return "Col1" if target.path.endswith("/6") else "Col2"
		raise AssertionError(f"Unexpected call: {func}")

	monkeypatch.setattr(atspiClient, "call", fakeCall)
	atspiClient._toolkits.pop(busName, None)
	try:
		client = object.__new__(atspiClient.Client)
		assert client.toolkit(node) == "Chromium"
		assert [fn for _t, fn in recorded] == [
			atspiClient.Atspi.Accessible.get_application,
			atspiClient.Atspi.Accessible.get_toolkit_name,
		]
		assert recorded[1][0].path == atspiClient.ROOT_PATH

		recorded.clear()
		assert client.columnHeaderNames(node) == ["Col1", "Col2"]
		assert [fn for _t, fn in recorded] == [
			atspiClient.Atspi.TableCell.get_column_header_cells,
			atspiClient.Atspi.Accessible.get_name,
			atspiClient.Atspi.Accessible.get_name,
		]
	finally:
		atspiClient._toolkits.pop(busName, None)


def test_heardFromRespectsInCallAndConsecutiveHangs(monkeypatch: pytest.MonkeyPatch) -> None:
	busName = ":1.cooldown"
	now = [200.0]
	monkeypatch.setattr(atspiClient.time, "monotonic", lambda: now[0])
	atspiClient._hungSince[busName] = now[0]
	atspiClient._consecutiveHangs[busName] = 1
	try:
		# Re-entrant signal during an in-flight call must not clear hung state.
		monkeypatch.setattr(atspiClient, "_inCall", 1)
		atspiClient.heardFrom(busName)
		assert busName in atspiClient._hungSince

		# After a single transient timeout, a real event with no call in flight allows recovery.
		monkeypatch.setattr(atspiClient, "_inCall", 0)
		atspiClient.heardFrom(busName)
		assert busName not in atspiClient._hungSince

		# After HUNG_SIGNAL_LIMIT consecutive hangs without a clean answer, signals cannot clear
		# hung state; only a real probe after PROBE_AFTER_SECONDS can.
		atspiClient._hungSince[busName] = now[0]
		atspiClient._consecutiveHangs[busName] = atspiClient.HUNG_SIGNAL_LIMIT
		atspiClient.heardFrom(busName)
		assert busName in atspiClient._hungSince
	finally:
		atspiClient._hungSince.pop(busName, None)
		atspiClient._consecutiveHangs.pop(busName, None)


def test_registryBusUsesShorterProbeInterval(monkeypatch: pytest.MonkeyPatch) -> None:
	now = [300.0]
	monkeypatch.setattr(atspiClient.time, "monotonic", lambda: now[0])
	appBus = ":1.normal-app"
	atspiClient._hungSince[atspiClient.REGISTRY_BUS_NAME] = now[0]
	atspiClient._hungSince[appBus] = now[0]
	try:
		client = object.__new__(atspiClient.Client)
		now[0] = 300.0 + atspiClient.REGISTRY_PROBE_AFTER_SECONDS + 0.05
		assert not client.isHung(atspiClient.REGISTRY_BUS_NAME)
		assert client.isHung(appBus)
	finally:
		atspiClient._hungSince.pop(atspiClient.REGISTRY_BUS_NAME, None)
		atspiClient._hungSince.pop(appBus, None)
