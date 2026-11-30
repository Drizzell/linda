"""Focus resolution in Chromium and Electron windows that host several WebContentsViews.

nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_chromiumMultiViewFocus.py

An Electron window hosting sibling WebContentsViews (such as an app shell with an embedded browser
pane and an empty overlay view) leaves the focused state set in every view simultaneously, and
reorders sibling views in tree order. Activation and startup must ignore empty overlay documents,
prefer a focused control over a bare document, return to whichever view last held the keyboard on
Alt+Tab, and honor an explicit focus event arriving in the same batch before window:activate.
"""

from pathlib import Path

import harness

HARNESS = """
	import types

	import core
	import eventHandler
	from linuxPlatform.atspi import client as atspiClient
	from linuxPlatform.atspi import handler
	from linuxPlatform.atspi.client import ROOT_PATH, Node

	core.callLater = lambda *args, **kwargs: None
	core.requestPump = lambda *args, **kwargs: None
	handler.liveRegions.handle = lambda event: False
	BUS = ":1.88"
	atspiClient._toolkits[BUS] = "Chromium"
	application = Node(BUS, ROOT_PATH, None)
	otherBus = ":1.99"
	otherWindow = Node(otherBus, "/other/frame", None)

	parents = {}
	roles = {}
	names = {}
	childCounts = {}
	states = {}
	focusedOrder = []


	class Client:
		def parent(self, n):
			return parents.get(n.key)

		def role(self, n):
			return roles[n.key]

		def name(self, n):
			return names.get(n.key, "")

		def childCount(self, n):
			return childCounts.get(n.key, 0)

		def states(self, n):
			return frozenset(states.get(n.key, ()))

		def toolkit(self, n):
			return "Chromium" if n.busName == BUS else "gtk"

		def interfaces(self, n):
			return frozenset({"Accessible", "Collection"})

		def matchesWithState(self, window, state, count):
			assert state == "focused"
			return [
				n for n in focusedOrder
				if n.busName == window.busName
				and "focused" in states.get(n.key, ())
				and "showing" in states.get(n.key, ())
			][:count]

		def firstMatchWithState(self, window, state):
			matches = self.matchesWithState(window, state, 1)
			return matches[0] if matches else None

		def applications(self):
			return [application]

		def processID(self, n):
			return 4242

		def isHung(self, busName):
			return False


	atspiClient._client = Client()


	def node(path, parent, role, name="", childCount=0, *nodeStates):
		made = Node(BUS, path, None)
		parents[made.key] = parent
		roles[made.key] = role
		names[made.key] = name
		childCounts[made.key] = childCount
		states[made.key] = set(nodeStates)
		return made


	frame = node("/frame", application, "frame", "Electron App", 1, "active", "showing")
	emptyDoc = node("/doc/empty", frame, "document web", "", 0, "focused", "showing")
	appDoc = node("/doc/app", frame, "document web", "Main UI", 1, "showing")
	addContext = node("/doc/app/add", appDoc, "push button", "Add context", 0, "focused", "showing")
	messageInput = node("/doc/app/input", appDoc, "combo box", "Message input", 0, "showing")
	discordDoc = node("/doc/browser", frame, "document web", "Discord", 3, "focused", "showing")
	viewPassword = node("/doc/browser/view", discordDoc, "push button", "View Password", 0, "showing")
	listbox = node("/doc/app/list", appDoc, "list box", "Options", 2, "showing")
	option = node("/doc/app/list/opt1", listbox, "list item", "First", 0, "showing")

	queued = []


	def queueEvent(name, obj):
		queued.append((name, obj.node.path))
		if name == "gainFocus":
			eventHandler.lastQueuedFocusObject = obj


	eventHandler.queueEvent = queueEvent
	handler.eventObject = lambda n: types.SimpleNamespace(
		node=n, role=None, name=names.get(n.key, ""), states=set(), value=None, description=None,
		keyboardShortcut=None, positionInfo={}, atspiRole=roles.get(n.key, "unknown"),
	)


	def pump(*events):
		queued.clear()
		with handler._queueLock:
			handler._queue.extend(events)
		handler.pumpAll()
		return list(queued)
"""


def test_chromiumStartupSkipsEmptyDocumentAndPrefersFocusedControl(tmp_path: Path) -> None:
	code = (
		HARNESS
		+ """
	handler._windowFocus.clear()

	# Empty overlay doc first, then real focused button, then sibling browser doc.
	focusedOrder[:] = [emptyDoc, addContext, discordDoc]
	controlPick = handler._focusIn(frame)

	# Only documents focused: empty overlay doc first, populated browser doc second.
	focusedOrder[:] = [emptyDoc, discordDoc]
	docPick = handler._focusIn(frame)

	# Single empty document alone (e.g. about:blank) is still returned.
	focusedOrder[:] = [emptyDoc]
	alonePick = handler._focusIn(frame)

	result = {
		"controlPick": controlPick.path if controlPick else None,
		"docPick": docPick.path if docPick else None,
		"alonePick": alonePick.path if alonePick else None,
	}
"""
	)
	done = harness.runChild(tmp_path, code, prepare="config", timeout=120)
	done.assertClean()
	assert done.value == {
		"controlPick": "/doc/app/add",
		"docPick": "/doc/browser",
		"alonePick": "/doc/empty",
	}, done.value


def test_chromiumActivationRestoresLastFocusedWebContentsView(tmp_path: Path) -> None:
	code = (
		HARNESS
		+ """
	handler._waylandRules = False
	handler._windowFocus.clear()
	handler._setForeground(frame)

	# Both views carry focused controls simultaneously, plus the empty overlay doc at index 0.
	states[messageInput.key] = {"focused", "showing"}
	states[viewPassword.key] = {"focused", "showing"}
	states[discordDoc.key] = {"showing"}
	focusedOrder[:] = [emptyDoc, messageInput, viewPassword]

	# User focuses View Password inside the embedded browser pane, Alt+Tabs away, and returns.
	pump(("object:state-changed:focused", viewPassword, 1, 0, None))
	handler._setForeground(otherWindow)
	eventHandler.lastQueuedFocusObject = types.SimpleNamespace(node=otherWindow)
	backToBrowser = pump(("window:activate", frame, 0, 0, None))

	# User focuses bare Discord document while Main UI still has Message input focused.
	states[viewPassword.key] = {"showing"}
	states[discordDoc.key] = {"focused", "showing"}
	focusedOrder[:] = [emptyDoc, messageInput, discordDoc]
	pump(("object:state-changed:focused", discordDoc, 1, 0, None))
	handler._setForeground(otherWindow)
	eventHandler.lastQueuedFocusObject = types.SimpleNamespace(node=otherWindow)
	backToBrowserDoc = pump(("window:activate", frame, 0, 0, None))

	# User focuses Message input, Electron reorders sibling views, user Alt+Tabs away and back.
	pump(("object:state-changed:focused", messageInput, 1, 0, None))
	focusedOrder[:] = [discordDoc, emptyDoc, messageInput]
	handler._setForeground(otherWindow)
	eventHandler.lastQueuedFocusObject = types.SimpleNamespace(node=otherWindow)
	backToApp = pump(("window:activate", frame, 0, 0, None))

	# Remembered control hides/loses focus: falls back to the remaining focused view cleanly.
	states[messageInput.key] = {"showing"}
	handler._setForeground(otherWindow)
	eventHandler.lastQueuedFocusObject = types.SimpleNamespace(node=otherWindow)
	fallbackAfterGone = pump(("window:activate", frame, 0, 0, None))

	result = {
		"backToBrowser": backToBrowser,
		"backToBrowserDoc": backToBrowserDoc,
		"backToApp": backToApp,
		"fallbackAfterGone": fallbackAfterGone,
	}
"""
	)
	done = harness.runChild(tmp_path, code, prepare="config", timeout=120)
	done.assertClean()
	assert done.value == {
		"backToBrowser": [["gainFocus", "/doc/browser/view"]],
		"backToBrowserDoc": [["gainFocus", "/doc/browser"]],
		"backToApp": [["gainFocus", "/doc/app/input"]],
		"fallbackAfterGone": [["gainFocus", "/doc/browser"]],
	}, done.value


def test_chromiumFocusBeforeActivationWinsOnX11AndTracksActiveDescendant(tmp_path: Path) -> None:
	code = (
		HARNESS
		+ """
	handler._waylandRules = False
	handler._windowFocus.clear()
	handler._setForeground(frame)

	# Window previously focused Message input, then became inactive.
	states[messageInput.key] = {"focused", "showing"}
	states[viewPassword.key] = {"focused", "showing"}
	focusedOrder[:] = [emptyDoc, messageInput, viewPassword]
	pump(("object:state-changed:focused", messageInput, 1, 0, None))
	handler._setForeground(otherWindow)
	eventHandler.lastQueuedFocusObject = types.SimpleNamespace(node=otherWindow)

	# User clicks View Password in the inactive window: focused arrives right before window:activate.
	clickedOtherView = pump(
		("object:state-changed:focused", viewPassword, 1, 0, None),
		("window:activate", frame, 0, 0, None),
	)

	# Active descendant inside a listbox is also restored on activation.
	states[listbox.key] = {"focused", "showing"}
	states[option.key] = {"focused", "showing"}
	focusedOrder[:] = [emptyDoc, viewPassword, listbox]
	pump(("object:active-descendant-changed", listbox, 0, 0, option))
	handler._setForeground(otherWindow)
	eventHandler.lastQueuedFocusObject = types.SimpleNamespace(node=otherWindow)
	backToOption = pump(("window:activate", frame, 0, 0, None))

	result = {
		"clickedOtherView": clickedOtherView,
		"backToOption": backToOption,
	}
"""
	)
	done = harness.runChild(tmp_path, code, prepare="config", timeout=120)
	done.assertClean()
	assert done.value == {
		"clickedOtherView": [["gainFocus", "/doc/browser/view"]],
		"backToOption": [["gainFocus", "/doc/app/list/opt1"]],
	}, done.value
