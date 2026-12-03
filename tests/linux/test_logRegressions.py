"""Regression tests for bugs identified from Linda runtime logs.

Run under the rig:
	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_logRegressions.py
"""

from pathlib import Path

import harness

PRELUDE = r"""
import time
import types
import NVDAHelper  # noqa: F401
import languageHandler

languageHandler.setLanguage("en")
"""


def _run(tmp_path: Path, body: str):
	done = harness.runChild(tmp_path, PRELUDE + body, timeout=60)
	assert done.error is None, f"{done.error}\n{done.stderr[-4000:]}"
	return done.value


def test_chromiumToolkitOverlaysAndWebDocumentTextInfo(tmp_path: Path):
	"""Chromium overlays apply by toolkit regardless of appName, MonacoEditor keeps precedence,
	Desktop never queries toolkit, and non-editable document web skips AtspiTextInfo."""
	value = _run(
		tmp_path,
		r"""
import NVDAObjects
from NVDAObjects.AtSpi import AtSpi, Desktop, MonacoEditor
from NVDAObjects.AtSpi.chromium import ChromiumObject, ChromiumRichTextEditor, EditorTextInfo, WebLandmark
from NVDAObjects.AtSpi.textInfo import AtspiTextInfo
from NVDAObjects.behaviors import EditableTextWithAutoSelectDetection
from controlTypes import Role, State
from linuxPlatform.atspi.client import Node

def fakeObj(cls, **attrs):
	obj = object.__new__(cls)
	obj._propertyCache = {}
	obj.__dict__.setdefault("atspiParentRole", None)
	obj.__dict__.setdefault("_comboBoxAbove", None)
	obj.__dict__.setdefault("_isSpreadsheetCell", False)
	for k, v in attrs.items():
		obj.__dict__[k] = v
	return obj

# 1. Arbitrary Chromium/Electron appName gets ChromiumObject ahead of EditableText and ChromiumRichTextEditor.
editor = fakeObj(
	AtSpi,
	node=Node(":1.70", "/editor", None),
	toolkit="Chromium",
	role=Role.EDITABLETEXT,
	atspiRole="entry",
	atspiStates=frozenset({"editable", "focusable", "multi-line"}),
	states={State.EDITABLE, State.FOCUSABLE, State.MULTILINE},
	atspiInterfaces=frozenset({"Accessible", "Text", "Hypertext"}),
	atspiAttributes={"tag": "div"},
	appModule=types.SimpleNamespace(appName="antigravity"),
)
editorCls = []
editor.findOverlayClasses(editorCls)

# 2. MonacoEditor takes precedence over ChromiumRichTextEditor.
monaco = fakeObj(
	AtSpi,
	node=Node(":1.70", "/monaco", None),
	toolkit="Chromium",
	role=Role.EDITABLETEXT,
	atspiRole="entry",
	atspiStates=frozenset({"editable", "focusable", "multi-line"}),
	states={State.EDITABLE, State.FOCUSABLE, State.MULTILINE},
	atspiInterfaces=frozenset({"Accessible", "Text"}),
	atspiAttributes={"class": "inputarea monaco-mouse-cursor-text", "tag": "textarea"},
	appModule=types.SimpleNamespace(appName="antigravity"),
)
monacoCls = []
monaco.findOverlayClasses(monacoCls)

# 3. Chromium landmark gets WebLandmark and ChromiumObject, and exposes its ARIA landmark role.
landmark = fakeObj(
	AtSpi,
	node=Node(":1.70", "/nav", None),
	toolkit="Chromium",
	role=Role.LANDMARK,
	atspiRole="landmark",
	atspiStates=frozenset(),
	states=set(),
	atspiInterfaces=frozenset({"Accessible"}),
	atspiAttributes={"tag": "nav", "xml-roles": "navigation"},
	appModule=types.SimpleNamespace(appName="antigravity"),
)
landmarkCls = []
landmark.findOverlayClasses(landmarkCls)
editor.__class__ = type("DynEditor", tuple(editorCls), {})
landmark.__class__ = type("DynLandmark", tuple(landmarkCls), {})

# 4. Non-Chromium GTK editable gets neither ChromiumObject nor ChromiumRichTextEditor.
gtkEdit = fakeObj(
	AtSpi,
	node=Node(":1.71", "/gtk", None),
	toolkit="gtk",
	role=Role.EDITABLETEXT,
	atspiRole="text",
	atspiStates=frozenset({"editable", "focusable", "multi-line"}),
	states={State.EDITABLE, State.FOCUSABLE, State.MULTILINE},
	atspiInterfaces=frozenset({"Accessible", "Text"}),
	atspiAttributes={},
	appModule=types.SimpleNamespace(appName="pluma"),
)
gtkCls = []
gtkEdit.findOverlayClasses(gtkCls)

# 5. Desktop never queries toolkit in findOverlayClasses.
toolkitQueried = []
desktop = fakeObj(
	Desktop,
	node=Node("org.a11y.atspi.Registry", "/org/a11y/atspi/accessible/root", None),
	atspiRole="desktop frame",
	atspiStates=frozenset(),
	atspiInterfaces=frozenset({"Accessible"}),
)
desktop._get_toolkit = lambda: toolkitQueried.append(True) or ""
desktopCls = []
desktop.findOverlayClasses(desktopCls)

# 6. Non-editable document web does not expose AtspiTextInfo; editable document web and non-web document do.
webDoc = fakeObj(
	AtSpi,
	node=Node(":1.70", "/doc", None),
	role=Role.DOCUMENT,
	atspiRole="document web",
	atspiStates=frozenset({"focusable"}),
	states={State.FOCUSABLE},
	atspiInterfaces=frozenset({"Accessible", "Document", "Text"}),
	atspiAttributes={},
)
editableWebDoc = fakeObj(
	AtSpi,
	node=Node(":1.70", "/editdoc", None),
	role=Role.DOCUMENT,
	atspiRole="document web",
	atspiStates=frozenset({"editable", "focusable"}),
	states={State.EDITABLE, State.FOCUSABLE},
	atspiInterfaces=frozenset({"Accessible", "Document", "Text"}),
	atspiAttributes={},
)
officeDoc = fakeObj(
	AtSpi,
	node=Node(":1.72", "/writer", None),
	role=Role.DOCUMENT,
	atspiRole="document text",
	atspiStates=frozenset({"focusable"}),
	states={State.FOCUSABLE},
	atspiInterfaces=frozenset({"Accessible", "Text"}),
	atspiAttributes={},
)

result = {
	"editorHasChromium": ChromiumObject in editorCls,
	"editorHasRichText": ChromiumRichTextEditor in editorCls,
	"editorTextInfoIsEditor": editor.TextInfo is EditorTextInfo,
	"chromiumBeforeEditable": editorCls.index(ChromiumObject)
	< editorCls.index(EditableTextWithAutoSelectDetection),
	"monacoHasMonaco": MonacoEditor in monacoCls,
	"monacoHasRichText": ChromiumRichTextEditor in monacoCls,
	"landmarkHasWebLandmark": WebLandmark in landmarkCls,
	"landmarkValue": landmark.landmark,
	"gtkHasChromium": ChromiumObject in gtkCls or ChromiumRichTextEditor in gtkCls,
	"desktopToolkitQueried": toolkitQueried,
	"webDocTextInfo": webDoc.TextInfo.__name__,
	"editableWebDocTextInfo": editableWebDoc.TextInfo.__name__,
	"officeDocTextInfo": officeDoc.TextInfo.__name__,
}
""",
	)
	assert value["editorHasChromium"]
	assert value["editorHasRichText"]
	assert value["editorTextInfoIsEditor"]
	assert value["chromiumBeforeEditable"]
	assert value["monacoHasMonaco"]
	assert not value["monacoHasRichText"]
	assert value["landmarkHasWebLandmark"]
	assert value["landmarkValue"] == "navigation"
	assert not value["gtkHasChromium"]
	assert value["desktopToolkitQueried"] == []
	assert value["webDocTextInfo"] == "NVDAObjectTextInfo"
	assert value["editableWebDocTextInfo"] == "AtspiTextInfo"
	assert value["officeDocTextInfo"] == "AtspiTextInfo"


def test_backspaceEmbeddedObjectNotEchoed(tmp_path: Path):
	"""DeletionEcho and typedChars ignore bare U+FFFC embedded-object placeholders on Backspace."""
	value = _run(
		tmp_path,
		r"""
import api
import eventHandler
import speech
from NVDAObjects.AtSpi.deletion import DeletionEcho
from linuxPlatform.atspi import typedChars
from linuxPlatform.atspi.client import Node

spoken = []
speech.speakSpelling = lambda text, *a, **kw: spoken.append(("spelling", text))
speech.speakMessage = lambda text, *a, **kw: spoken.append(("message", text))

class FakeEcho(DeletionEcho):
	isProtected = False

obj = FakeEcho()
obj.echoDeletion(True, "\ufffc")
obj.echoDeletion(True, "\ufffc\ufffc")
afterBlank = list(spoken)
obj.echoDeletion(True, "\ufffca")
afterChar = list(spoken)

# typedChars.handleTextChange leaves the Backspace key unclaimed when only U+FFFC is removed.
focusNode = Node(":1.80", "/editor", None)
childNode = Node(":1.80", "/editor/p", None)
echoCalls = []
queuedEvents = []
focus = types.SimpleNamespace(
	node=focusNode,
	isProtected=False,
	echoesDeletion=True,
	echoDeletion=lambda bs, txt: echoCalls.append([bs, txt]),
)
childObj = types.SimpleNamespace(node=childNode)
api.getFocusObject = lambda: focus
eventHandler.lastQueuedFocusObject = focus
eventHandler.queueEvent = lambda name, target, **kw: queuedEvents.append([name, kw.get("ch")])

now = time.monotonic()
key = types.SimpleNamespace(vkCode=typedChars.VK_BACK, time=now, text="\b", typing=False)
typedChars._lastKeyDown = lambda: key
typedChars._keepsText = lambda f: False
typedChars._isInsideFocus = lambda n, f: True
typedChars._queueEcho = lambda interrupt, fn: fn()

typedChars.handleTextChange(focus, "delete", 0, 1, "\ufffc")
typedChars.handleTextChange(childObj, "delete", 0, 1, "\ufffc")
afterPlaceholder = [list(queuedEvents), list(echoCalls)]

typedChars.handleTextChange(childObj, "delete", 0, 1, "z")
afterReal = [list(queuedEvents), list(echoCalls)]

result = {
	"afterBlank": afterBlank,
	"afterChar": afterChar,
	"afterPlaceholder": afterPlaceholder,
	"afterReal": afterReal,
}
""",
	)
	assert value["afterBlank"] == []
	assert value["afterChar"] == [["spelling", "a"]]
	assert value["afterPlaceholder"] == [[], []]
	assert value["afterReal"] == [[["typedCharacter", "\b"]], [[True, "z"]]]


def test_liveRegionDeduplicatesImmediateRepeat(tmp_path: Path):
	"""Identical live-region text from the same bus within LIVE_REPEAT_SECONDS is spoken once."""
	value = _run(
		tmp_path,
		r"""
import config
from linuxPlatform.atspi import client as atspiClient
from linuxPlatform.atspi import liveRegions
from linuxPlatform.atspi.client import Node

liveRegions.forget()
config.conf = {"presentation": {"reportDynamicContentChanges": True}}

reported = []
liveRegions._report = lambda text, politeness: reported.append((text, politeness))
liveRegions._isInForegroundPage = lambda node: True

now = [500.0]
liveRegions.time.monotonic = lambda: now[0]

class FakeClient:
	def attributes(self, node):
		return {
			"container-live": "polite",
			"container-relevant": "additions text",
			"container-atomic": "false",
			"container-busy": "false",
		}

	def role(self, node):
		return "section"

	def name(self, node):
		return ""

	def description(self, node):
		return ""

	def states(self, node):
		return frozenset()

atspiClient.client = FakeClient()

parentNode = Node(":1.40", "/live/container", None)
childNode = Node(":1.40", "/live/child", None)
otherBusNode = Node(":1.41", "/live/child", None)

# Chromium emits text-changed:insert on both child and container for the same update.
liveRegions._textInserted(("object:text-changed:insert", childNode, 0, 5, "Saved"))
now[0] += 0.05
liveRegions._textInserted(("object:text-changed:insert", parentNode, 0, 5, "Saved"))
afterDup = list(reported)

# Different bus with same text is not suppressed.
liveRegions._textInserted(("object:text-changed:insert", otherBusNode, 0, 5, "Saved"))
afterOtherBus = list(reported)

# Same bus after LIVE_REPEAT_SECONDS speaks again.
now[0] += liveRegions.LIVE_REPEAT_SECONDS + 0.05
liveRegions._textInserted(("object:text-changed:insert", childNode, 0, 5, "Saved"))
afterWindow = list(reported)

# Different text within window speaks immediately.
now[0] += 0.02
liveRegions._textInserted(("object:text-changed:insert", childNode, 0, 4, "Done"))
afterDiff = list(reported)

result = {
	"afterDup": afterDup,
	"afterOtherBus": afterOtherBus,
	"afterWindow": afterWindow,
	"afterDiff": afterDiff,
}
""",
	)
	assert value["afterDup"] == [["Saved", "polite"]]
	assert value["afterOtherBus"] == [["Saved", "polite"], ["Saved", "polite"]]
	assert value["afterWindow"] == [["Saved", "polite"], ["Saved", "polite"], ["Saved", "polite"]]
	assert value["afterDiff"] == [
		["Saved", "polite"],
		["Saved", "polite"],
		["Saved", "polite"],
		["Done", "polite"],
	]


def test_focusFloodAndDuplicateWindowEventsCoalesced(tmp_path: Path):
	"""pumpAll coalesces interleaved focus+selected floods to one _processFocus, flushes before
	text-changed, and _coalesced collapses consecutive identical window activation events."""
	value = _run(
		tmp_path,
		r"""
from linuxPlatform.atspi import handler
from linuxPlatform.atspi.client import Node

winA = Node(":1.50", "/win/a", None)
winB = Node(":1.50", "/win/b", None)
collapsed = handler._coalesced([
	("window:activate", winA, 0, 0, None),
	("window:activate", winA, 0, 0, None),
	("window:activate", winA, 0, 0, None),
	("window:activate", winB, 0, 0, None),
	("window:activate", winA, 0, 0, None),
])

# Focus flood: 100 interleaved focused=1 + selected=1 pairs must invoke _processFocus only once.
processedFocus = []
handler.liveRegions.handle = lambda event: False
handler._processFocus = lambda event, mayRetry=True: (processedFocus.append(event[1].path), True)[1]
handler._nvdaEvents = lambda event: []
handler._isWithheldWhileLocked = lambda node: False
handler._isMenuItemSelection = lambda event: False
handler._pumpShown = lambda: None
handler._retries.clear()
handler._rescans.clear()

items = [Node(":1.50", f"/item/{i}", None) for i in range(100)]
handler._queue.clear()
for item in items:
	handler._queue.append(("object:state-changed:focused", item, 1, 0, None))
	handler._queue.append(("object:state-changed:selected", item, 1, 0, None))
handler.pumpAll()
floodFocus = list(processedFocus)

# Focus followed by text-changed:insert must still flush focus BEFORE handling text-changed.
order = []
handler._processFocus = lambda event, mayRetry=True: (order.append(["focus", event[1].path]), True)[1]
handler._nvdaEvents = lambda event: (order.append([event[0], event[1].path]), [])[1]
item0, item1 = items[0], items[1]
handler._queue.clear()
handler._queue.extend([
	("object:state-changed:focused", item0, 1, 0, None),
	("object:text-changed:insert", item0, 0, 1, "a"),
	("object:state-changed:focused", item1, 1, 0, None),
])
handler.pumpAll()

result = {
	"collapsed": [[e[0], e[1].path] for e in collapsed],
	"floodFocus": floodFocus,
	"order": order,
}
""",
	)
	assert value["collapsed"] == [
		["window:activate", "/win/a"],
		["window:activate", "/win/b"],
		["window:activate", "/win/a"],
	]
	assert value["floodFocus"] == ["/item/99"]
	assert value["order"] == [
		["focus", "/item/0"],
		["object:text-changed:insert", "/item/0"],
		["focus", "/item/1"],
	]


def test_desktopForegroundAvoidsApplicationScan(tmp_path: Path):
	"""_focusDesktop marks desktop foreground so Desktop.objectInForeground avoids scanning the bus."""
	value = _run(
		tmp_path,
		r"""
import api
import eventHandler
from NVDAObjects.AtSpi import Desktop
from linuxPlatform.atspi import handler
from linuxPlatform.atspi.client import Node

desktop = object.__new__(Desktop)
desktop.node = Node("org.a11y.atspi.Registry", "/org/a11y/atspi/accessible/root", None)
prevFocus = types.SimpleNamespace(node=None)
currentFocus = [prevFocus]
api.getDesktopObject = lambda: desktop
api.getFocusObject = lambda: currentFocus[0]
queued = []
eventHandler.queueEvent = lambda name, obj: queued.append((name, obj is desktop))

scanCalled = []
handler._scanForActiveWindow = lambda: scanCalled.append(True) or None

handler._focusDesktop()
isDesktopAfterFocus = handler.isDesktopForeground()
# Simulate doPreGainFocus setting focus to desktop before querying objectInForeground().
currentFocus[0] = desktop
fg = desktop.objectInForeground()

win = Node(":1.60", "/win/1", None)
handler._setForeground(win)
isDesktopAfterWindow = handler.isDesktopForeground()

result = {
	"queued": queued,
	"isDesktopAfterFocus": isDesktopAfterFocus,
	"fgIsDesktop": fg is desktop,
	"scanCalled": scanCalled,
	"isDesktopAfterWindow": isDesktopAfterWindow,
}
""",
	)
	assert value["queued"] == [["gainFocus", True]]
	assert value["isDesktopAfterFocus"]
	assert value["fgIsDesktop"]
	assert value["scanCalled"] == []
	assert not value["isDesktopAfterWindow"]


def test_sessionClientRetriesOnceOnAlreadyRegistered(tmp_path: Path):
	"""_Client._onRegistered retries once with empty startupId on AlreadyRegistered and never loops."""
	value = _run(
		tmp_path,
		r"""
from gi.repository import GLib
from linuxPlatform import sessionClient

warnings = []
infos = []
sessionClient.log.warning = lambda msg, *a, **kw: warnings.append(msg)
sessionClient.log.info = lambda msg, *a, **kw: infos.append(msg)

client = sessionClient._Client("stale-autostart-id")
registeredWith = []
client._register = lambda sid: registeredWith.append(sid)

class FailConn:
	def call_finish(self, result):
		raise GLib.Error("GDBus.Error:org.gnome.SessionManager.AlreadyRegistered: Client already registered")

class OkConn:
	def call_finish(self, result):
		return GLib.Variant("(o)", ("/org/gnome/SessionManager/Client9",))

# First AlreadyRegistered retries once with empty startupId and emits no warning.
client._onRegistered(FailConn(), object())
afterFirst = (list(registeredWith), list(warnings), client.clientPath)

# Retry succeeds.
client._onRegistered(OkConn(), object())
afterSecond = (list(registeredWith), list(warnings), client.clientPath, list(infos))

# If retry also hits AlreadyRegistered, it warns and does not retry a second time.
client2 = sessionClient._Client("stale-2")
reg2 = []
client2._register = lambda sid: reg2.append(sid)
client2._onRegistered(FailConn(), object())
client2._onRegistered(FailConn(), object())
afterDoubleFail = (list(reg2), len(warnings))

result = {
	"afterFirst": afterFirst,
	"afterSecond": afterSecond,
	"afterDoubleFail": afterDoubleFail,
}
""",
	)
	assert value["afterFirst"] == [[""], [], None]
	assert value["afterSecond"][:3] == [[""], [], "/org/gnome/SessionManager/Client9"]
	assert any("Client9" in msg for msg in value["afterSecond"][3])
	assert value["afterDoubleFail"] == [[""], 1]


def test_configSaveSkipsUnchangedProfileWrite(tmp_path: Path):
	"""_writeProfileToFile skips rewriting and fsyncing when serialized config bytes are unchanged."""
	value = _run(
		tmp_path,
		f"""
import os
import config
from configobj import ConfigObj

target = {str(tmp_path / "nvda.ini")!r}
profile = ConfigObj()
profile["general"] = {{"language": "en"}}

mgr = object.__new__(config.ConfigManager)
fsyncs = []
realFsync = os.fsync
os.fsync = lambda fd: (fsyncs.append(fd), realFsync(fd))[1]

mgr._writeProfileToFile(target, profile)
firstCount = len(fsyncs)
firstInode = os.stat(target).st_ino

# Second save with identical contents must skip FaultTolerantFile and fsync.
mgr._writeProfileToFile(target, profile)
secondCount = len(fsyncs)
secondInode = os.stat(target).st_ino

# Modifying a setting writes again.
profile["general"]["language"] = "pl"
mgr._writeProfileToFile(target, profile)
thirdCount = len(fsyncs)
saved = ConfigObj(target)["general"]["language"]

result = {{
	"firstCount": firstCount,
	"secondCount": secondCount,
	"thirdCount": thirdCount,
	"sameInode": firstInode == secondInode,
	"saved": saved,
}}
""",
	)
	# FaultTolerantFile fsyncs both the temp file and parent directory (2 calls per write).
	assert value["firstCount"] > 0
	assert value["secondCount"] == value["firstCount"]
	assert value["sameInode"]
	assert value["thirdCount"] == value["firstCount"] * 2
	assert value["saved"] == "pl"


def test_vbufUpdatesBuildsReplacementOnUrlChanged(tmp_path: Path):
	"""vbufUpdates._apply builds the replacement off the main thread for urlChanged batches."""
	value = _run(
		tmp_path,
		r"""
import queueHandler
from linuxPlatform import vbufLib, vbufUpdates

built = []
queued = []
fakeReplacement = object()
vbufLib.buildReplacement = lambda stream: built.append(stream) or fakeReplacement
queueHandler.queueFunction = lambda q, fn, *args: queued.append((fn.__name__, args))

buf = types.SimpleNamespace(busName=":1.90", docPath="/doc/spa")
stream = types.SimpleNamespace(replacement=None)
batch = types.SimpleNamespace(
	busName=":1.90",
	docPath="/doc/spa",
	events=("urlChanged",),
	stream=stream,
	info={"docURL": "https://example.com/next"},
)
vbufUpdates._buffers[(":1.90", "/doc/spa")] = buf
try:
	vbufUpdates._apply(batch)
finally:
	vbufUpdates._buffers.pop((":1.90", "/doc/spa"), None)

result = {
	"builtCount": len(built),
	"replacementSet": stream.replacement is fakeReplacement,
	"queued": [name for name, _args in queued],
}
""",
	)
	assert value["builtCount"] == 1
	assert value["replacementSet"]
	assert value["queued"] == ["_applyToBuffer"]


def test_gtk414FocusRetriesAndX11ActiveWindowFallback(tmp_path: Path):
	"""Progressive NodeGone retries and X11 _NET_ACTIVE_WINDOW PID fallback focus GTK 4.14 dialogs
	that emit focus before becoming readable and never mark themselves active (issue #115)."""
	value = _run(
		tmp_path,
		r"""
import time
import eventHandler
from linuxPlatform import displayServer
from linuxPlatform.atspi import handler
from linuxPlatform.atspi.client import Node, NodeGone
from linuxPlatform.wine import arbitrator as wineArbitrator

app = Node(":1.52", handler.ROOT_PATH, None)
dialog = Node(":1.52", "/org/gnome/Zenity/a11y/dialog", None)
entry = Node(":1.52", "/org/gnome/Zenity/a11y/entry", None)

reads = {"n": 0}
x11Calls = {"n": 0}
queued = []

class FakeClient:
	def parent(self, node):
		if node == entry:
			if reads["n"] < 2:
				reads["n"] += 1
				raise NodeGone(node.path)
			return dialog
		if node == dialog:
			return app
		return None

	def states(self, node):
		if node == dialog:
			return frozenset({"showing"})
		if node == entry:
			return frozenset({"focused", "focusable", "showing", "editable"})
		return frozenset()

	def role(self, node):
		if node == dialog:
			return "dialog"
		if node == entry:
			return "text"
		if node == app:
			return "application"
		return "unknown"

	def children(self, node):
		if node == app:
			return [dialog]
		if node == dialog:
			return [entry]
		return []

	def matchesWithState(self, node, state, limit):
		if node == dialog and state == "focused":
			return [entry]
		return []

	def toolkit(self, node):
		return "GTK"

	def interfaces(self, node):
		return frozenset({"Text"})

	def isHung(self, busName):
		return False

	def processID(self, node):
		return 4242

fakeObj = types.SimpleNamespace(
	node=entry,
	role=None,
	name="Type something:",
	states=set(),
	value="",
	description="",
	keyboardShortcut="",
	positionInfo={},
	atspiRole="text",
)

handler.client = lambda: FakeClient()
handler.applications = lambda: [app]
handler.eventObject = lambda node: fakeObj
handler._processIDs[":1.52"] = 4242
handler._applicationNames[":1.52"] = "zenity"
eventHandler.lastQueuedFocusObject = None
eventHandler.queueEvent = lambda name, obj: queued.append((name, obj.node.path))
wineArbitrator.shouldSuppressAtspiNode = lambda node: False
wineArbitrator.isWineLinuxPid = lambda pid: False
wineArbitrator.onAtspiNativeFocus = lambda pid: None

# 1. Wayland never queries X11 even when no AT-SPI window carries "active".
displayServer.kind = lambda: "wayland"
wineArbitrator._x11ActiveWindowInfo = lambda: (x11Calls.__setitem__("n", x11Calls["n"] + 1) or (4242, ("zenity",)))
waylandScan = handler._scanForActiveWindow()
waylandX11Calls = x11Calls["n"]

# 2. X11: progressive NodeGone retries succeed on the 3rd attempt (after two NodeGone failures),
# and _ownsActiveWindow accepts the showing dialog via _NET_ACTIVE_WINDOW PID.
displayServer.kind = lambda: "x11"
handler._setForeground(None)
handler._retries.clear()
handler._retryCounts.clear()
ev = ("object:state-changed:focused", entry, 1, 0, None)
handler._firstSeen[entry.key] = time.monotonic()

ok1 = handler._processFocus(ev)
retriesAfter1 = len(handler._retries)
handler._retries.clear()
ok2 = handler._processFocus(ev)
retriesAfter2 = len(handler._retries)
handler._retries.clear()
ok3 = handler._processFocus(ev)
retriesAfter3 = len(handler._retries)

# 3. X11 _scanForActiveWindow falls back to showing dialog matching _NET_ACTIVE_WINDOW PID
# when no window carries "active".
handler._setForeground(None)
x11Scan = handler._scanForActiveWindow()

# 4. NodeGone retries are strictly bounded by RETRY_DELAYS_SECONDS.
dead = Node(":1.52", "/org/gnome/Zenity/a11y/dead", None)
handler._firstSeen[dead.key] = time.monotonic()
deadEv = ("object:state-changed:focused", dead, 1, 0, None)
origParent = FakeClient.parent
def alwaysGone(self, node):
	if node == dead:
		raise NodeGone(node.path)
	return origParent(self, node)
FakeClient.parent = alwaysGone
attempts = 0
for _ in range(len(handler.RETRY_DELAYS_SECONDS) + 3):
	handler._retries.clear()
	handler._processFocus(deadEv)
	if handler._retries:
		attempts += 1
	else:
		break

result = {
	"waylandScan": waylandScan,
	"waylandX11Calls": waylandX11Calls,
	"ok": [ok1, ok2, ok3],
	"retries": [retriesAfter1, retriesAfter2, retriesAfter3],
	"queued": queued,
	"x11ScanPath": x11Scan.path if x11Scan else None,
	"boundedAttempts": attempts,
	"maxRetries": len(handler.RETRY_DELAYS_SECONDS),
}
""",
	)
	assert value["waylandScan"] is None
	assert value["waylandX11Calls"] == 0
	assert value["ok"] == [False, False, True]
	assert value["retries"] == [1, 1, 0]
	assert value["queued"] == [["gainFocus", "/org/gnome/Zenity/a11y/entry"]]
	assert value["x11ScanPath"] == "/org/gnome/Zenity/a11y/dialog"
	assert value["boundedAttempts"] == value["maxRetries"]


def test_extendedRoleUsesLocalizedRoleName(tmp_path: Path):
	"""AccessKit nodes with AT-SPI role 'extended' report their localized role name as roleText (issue #115)."""
	value = _run(
		tmp_path,
		r"""
import NVDAObjects.AtSpi as atspiMod
from linuxPlatform.atspi import handler
from linuxPlatform.atspi.client import Node, NodeGone

nodeCustom = Node(":1.70", "/accesskit/knob", None)
nodeEmpty = Node(":1.70", "/accesskit/empty", None)
nodeGone = Node(":1.70", "/accesskit/gone", None)

class FakeClient:
	def role(self, node):
		return "extended"

	def localizedRoleName(self, node):
		if node == nodeCustom:
			return "rotary knob"
		if node == nodeGone:
			raise NodeGone(node.path)
		return "extended"

	def states(self, node):
		return frozenset()

	def attributes(self, node):
		return {}

	def interfaces(self, node):
		return frozenset()

	def parent(self, node):
		return None

	def toolkit(self, node):
		return ""

	def processID(self, node):
		return 9999

fakeClient = FakeClient()
atspiMod._client = lambda: fakeClient
handler.client = lambda: fakeClient
handler._processIDs[":1.70"] = 9999

objCustom = atspiMod.AtSpi(node=nodeCustom)
objEmpty = atspiMod.AtSpi(node=nodeEmpty)
objGone = atspiMod.AtSpi(node=nodeGone)

result = {
	"custom": objCustom.roleText,
	"empty": objEmpty.roleText,
	"gone": objGone.roleText,
}
""",
	)
	assert value["custom"] == "rotary knob"
	assert value["empty"] == "extended"
	assert value["gone"] == "extended"
