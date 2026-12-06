"""Browse mode for web documents read over AT-SPI: Firefox now, Chromium later.

NVDA's own buffer storage holds the document (linuxPlatform.vbufLib), and the engine's renderer fills
it (linuxPlatform.vbufEngine), walking the document over its own connection on a thread. Nothing is
injected into the browser, so there is no binding handle: prepare does not ask for one. The engine
watches each rendered document; its changes reach the buffer through linuxPlatform.vbufUpdates, and
its document events through onEngineEvents.
"""

import ctypes
import threading
import time

import api
import aria
import browseMode
import config
import mouseHandler
import NVDAHelper
import queueHandler
import textInfos
import tones
import treeInterceptorHandler
import ui
import winUser
import XMLFormatting
from controlTypes import IsCurrent, OutputReason, Role, State
from linuxPlatform import pointer, vbufEngine, vbufLib
from linuxPlatform.atspi import accessibleFor, handler
from linuxPlatform.atspi.client import AppHung, Node, NodeGone
from linuxPlatform.atspi.textSource import TextSource, toolkitOf, unitFor
from logHandler import log
from NVDAObjects.AtSpi.textInfo import DEFAULT_ATTRIBUTES_KEPT, _defaultLanguages, formatField

from . import (
	VBufRemote_nodeHandle_t,
	VBufStorage_findMatch_notEmpty,
	VBufStorage_findMatch_word,
	VirtualBuffer,
	VirtualBufferTextInfo,
)

try:
	from linuxPlatform import vbufUpdates
except ImportError:
	# Without the update thread a buffer keeps the page as it was rendered, until NVDA+F5.
	vbufUpdates = None

#: The object path every accessible of the ATK bridge and of Qt has, with a number at its end.
_PATH_PREFIX = "/org/a11y/atspi/accessible/"

#: Firefox focuses a new document as soon as it exists, often holding no more than the page's first
#: lines, and say all would stop after them. So the first reading of a document still loading waits
#: until the load ends, or until the page has stopped changing for LOAD_QUIET_SECONDS, but never longer
#: than LOAD_HOLD_SECONDS; the rest reaches the buffer as updates meanwhile.
LOAD_QUIET_SECONDS = 0.4
LOAD_HOLD_SECONDS = 2.0

_EMBEDDED_OBJECT = "\ufffc"


class Identifiers:
	"""docHandle and ID for AT-SPI identities: a small number per bus name, and the number at the end
	of an object path cast to signed 32 bits. The ATK bridge counts up from 1 and never reuses a
	number, and Qt counts from 2^31; the engine's renderer applies the same rule."""

	def __init__(self) -> None:
		self._docHandles: dict[str, int] = {}
		self._busNames: dict[int, str] = {}
		self._lock = threading.Lock()

	def docHandle(self, busName: str) -> int:
		with self._lock:
			handle = self._docHandles.get(busName)
			if handle is None:
				handle = self._docHandles[busName] = len(self._docHandles) + 1
				self._busNames[handle] = busName
			return handle

	def busName(self, docHandle: int) -> str | None:
		return self._busNames.get(docHandle)

	@staticmethod
	def id(path: str) -> int:
		"""The ID for path; 0, which no accessible has, for an application's root. A path ending in
		something other than a number, as WebKitGTK's do, has the ID the engine gave it."""
		tail = path.rpartition("/")[2]
		if tail.isdecimal() and int(tail) < 2**32:
			return ctypes.c_int32(int(tail)).value
		if tail.isdecimal() or tail in ("", "root") or not vbufEngine.isAvailable():
			return 0
		return vbufEngine.namedId(path)

	@staticmethod
	def path(ID: int) -> str:
		if ID < 0 and vbufEngine.isAvailable() and (named := vbufEngine.namedPath(ID)) is not None:
			return named
		return f"{_PATH_PREFIX}{ID & 0xFFFFFFFF}"

	def of(self, node: Node) -> tuple[int, int]:
		return self.docHandle(node.busName), self.id(node.path)


#: One numbering of bus names for every document, so that an identifier in one buffer means the same in
#: another.
identifiers = Identifiers()

#: Applications whose actions the buffer has asked for once. Firefox fills each part of its
#: accessibility cache only when a client first asks for it, and until then answers that an object has
#: no actions and drops DoAction, so the first Enter on a link would do nothing.
_actionsPrimed: set[str] = set()

#: Documents the engine could not render, by bus name and path, which are given no buffer again.
_unrenderable: set[tuple[str, str]] = set()

#: Role.LIST is left out: the renderer gives it to HTML lists as well as to list boxes.
_FORM_FIELD_ROLES = (
	Role.BUTTON,
	Role.CHECKBOX,
	Role.COMBOBOX,
	Role.TREEVIEW,
	Role.RADIOBUTTON,
	Role.TAB,
	Role.TOGGLEBUTTON,
	Role.MENUBUTTON,
	Role.SLIDER,
	Role.SPINBUTTON,
)

#: Firefox's AT-SPI roles that linuxPlatform.atspi.roles leaves out, as Gecko's IAccessible2 role
#: presents them on Windows.
_EXTRA_ROLES = {
	"panel": Role.GROUPING,
	"label": Role.LABEL,
	"menu": Role.POPUPMENU,
}

#: The states of a column or row header that the page says is sorted, by its sort object attribute.
_SORT_STATES = {
	"ascending": State.SORTED_ASCENDING,
	"descending": State.SORTED_DESCENDING,
	"other": State.SORTED,
}

#: The roles NVDA treats as an application inside a document, whose content browse mode leaves alone.
_APPLICATION_ROLES = (Role.APPLICATION, Role.DIALOG)

#: Formatting options that are off by default; only when at least one is enabled (such as
#: by NVDA+F) does AtSpiBufferTextInfo query AT-SPI for text attributes.
_FORMAT_CONFIG_KEYS = (
	"reportFontName",
	"reportFontSize",
	"fontAttributeReporting",
	"reportColor",
	"reportStyle",
	"reportSuperscriptsAndSubscripts",
)


def _role(*roles: Role) -> list[str]:
	return [str(r.value) for r in roles]


def _state(state: State) -> str:
	return f"state_{state.value}"


def _localRole(obj) -> Role | None:
	"""obj's role from local state only, without calling into the application."""
	d = obj.__dict__
	if "_cachedRole" in d:
		return d["_cachedRole"]
	cache = d.get("_propertyCache")
	if isinstance(cache, dict) and "role" in cache:
		return cache["role"]
	if not hasattr(obj, "atspiRole"):
		return getattr(obj, "role", None)
	return None


def _localParent(obj, busName: str, focusAncestors: list | None = None, focusObj=None):
	"""obj's parent from local caches (container, cached parent, or focus ancestry) on busName."""
	d = obj.__dict__
	parent = d.get("container")
	if parent is None:
		cache = d.get("_propertyCache")
		if isinstance(cache, dict):
			parent = cache.get("parent")
	if parent is None and focusAncestors is not None:
		node = getattr(obj, "node", None)
		if focusObj is not None and (
			obj is focusObj or (node is not None and getattr(focusObj, "node", None) == node)
		):
			parent = focusAncestors[-1] if focusAncestors else None
		elif node is not None:
			for i in range(len(focusAncestors) - 1, -1, -1):
				if getattr(focusAncestors[i], "node", None) == node:
					parent = focusAncestors[i - 1] if i > 0 else None
					break
	if parent is None:
		return None
	parentNode = getattr(parent, "node", None)
	if not isinstance(parentNode, Node) or parentNode.busName != busName:
		return None
	return parent


class AtSpiBufferTextInfo(VirtualBufferTextInfo):
	def _normalizeControlField(self, attrs: textInfos.ControlField):
		role = Role(int(attrs.get("role", Role.UNKNOWN.value)))
		atspiRole = attrs.get("atspi::role", "")
		states = {State(int(key[6:])) for key in attrs if key.startswith("state_")}
		xmlRoles = attrs.get("xml-roles", "").split(" ")
		tag = attrs.get("tag", "").lower()
		if role == Role.UNKNOWN:
			role = _EXTRA_ROLES.get(atspiRole, Role.UNKNOWN)
		if tag == "img" and role == Role.STATICTEXT:
			# Firefox gives an image with alt text the static role, where IAccessible2 says graphic.
			role = Role.GRAPHIC
		elif tag == "blockquote":
			role = Role.BLOCKQUOTE
		elif xmlRoles[0] == "application":
			# Gecko's ATK mapping makes an ARIA application an embedded object.
			role = Role.APPLICATION
		elif role == Role.DOCUMENT and xmlRoles[0] == "article":
			role = Role.ARTICLE
		elif role in (Role.GROUPING, Role.SECTION) and xmlRoles[0] == "figure":
			role = Role.FIGURE
		elif role in (Role.LANDMARK, Role.SECTION) and xmlRoles[0] == "region":
			role = Role.REGION
		elif xmlRoles[0] == "switch":
			role = Role.SWITCH
			states.discard(State.PRESSED)
			states.discard(State.CHECKABLE)
			if State.CHECKED in states:
				states.discard(State.CHECKED)
				states.add(State.ON)
		elif role == Role.EDITABLETEXT and not states & {State.EDITABLE, State.FOCUSABLE, State.UNAVAILABLE}:
			role = Role.STATICTEXT
		if atspiRole == "password text":
			states.add(State.PROTECTED)
		if atspiRole in ("list", "list item"):
			# Gecko marks an HTML list read-only through IAccessible2, which tells it from a list box: one
			# without it is spoken on every line inside it.
			states.add(State.READONLY)
		popupState = aria.ariaHaspopupValuesToNVDAStates.get(attrs.get("haspopup"))
		if popupState:
			states.discard(State.HASPOPUP)
			states.add(popupState)
		if sortState := _SORT_STATES.get(attrs.get("sort")):
			states.add(sortState)
		if "atspi::action_click" in attrs:
			# The renderer marks an object whose first action is click, as IAccessibleAction_click.
			states.add(State.CLICKABLE)
		landmark = next((r for r in xmlRoles if r in aria.landmarkRoles), None)
		if landmark and role != Role.LANDMARK and landmark != xmlRoles[0]:
			landmark = None
		if landmark:
			attrs["landmark"] = landmark
		if roleText := attrs.get("roledescription"):
			attrs["roleText"] = roleText
		placeholder = self._getPlaceholderAttribute(attrs, "placeholder-text")
		if placeholder is not None:
			attrs["placeholder"] = placeholder
		current = attrs.get("current", "false")
		try:
			isCurrent = IsCurrent(current)
		except ValueError:
			isCurrent = IsCurrent.YES
		if isCurrent != IsCurrent.NO:
			attrs["current"] = isCurrent
		if role == Role.TABLE:
			self._addTableFacts(attrs)
		attrs["role"] = role
		attrs["states"] = states
		return super()._normalizeControlField(attrs)

	def _addTableFacts(self, attrs: textInfos.ControlField) -> None:
		"""Row and column counts and the layout guess for a table field that the renderer left them out
		of, asked of the table itself on the main thread."""
		# The renderer gives the counts, and table-layout only to a table Firefox guesses is for layout.
		if "table-rowcount" in attrs:
			return
		try:
			facts = self.obj._tableFacts(
				int(attrs["controlIdentifier_docHandle"]), int(attrs["controlIdentifier_ID"])
			)
		except (KeyError, ValueError):
			return
		if facts is None:
			return
		rows, columns, isLayout = facts
		attrs.setdefault("table-rowcount", str(rows))
		attrs.setdefault("table-columncount", str(columns))
		attrs.setdefault("table-layout", "1" if isLayout else "0")

	def _get_location(self):
		obj = self._getNVDAObjectFromOffset(self._startOffset)
		return obj.location if obj else None

	def _atspiTextOffset(self, fieldStart: int, offset: int, docHandle: int, ID: int) -> int:
		"""Map a virtual-buffer offset inside the control field (docHandle, ID) starting at
		fieldStart to its offset in that control's AT-SPI Text, counting each direct child
		control as one embedded-object character."""
		if offset <= fieldStart:
			return 0
		xml = NVDAHelper.localLib.VBuf_getTextInRange(self.obj.VBufHandle, fieldStart, offset, True)
		if not xml:
			return offset - fieldStart
		depth = 0
		targetDepth: int | None = None
		atspiOffset = 0
		targetDocHandle = str(docHandle)
		targetID = str(ID)
		for cmd in XMLFormatting.XMLTextParser().parse(xml):
			if isinstance(cmd, textInfos.FieldCommand):
				if cmd.command == "controlStart":
					if targetDepth is None:
						if (
							cmd.field.get("controlIdentifier_docHandle") == targetDocHandle
							and cmd.field.get("controlIdentifier_ID") == targetID
						):
							targetDepth = depth + 1
					elif depth == targetDepth:
						atspiOffset += 1
					depth += 1
				elif cmd.command == "controlEnd":
					depth -= 1
					if targetDepth is not None and depth < targetDepth:
						break
			elif isinstance(cmd, str) and targetDepth is not None and depth == targetDepth:
				atspiOffset += len(cmd)
		return atspiOffset

	def _locateControlAtOffset(self, offset: int) -> tuple[int, int, int] | None:
		startOffset = ctypes.c_int()
		endOffset = ctypes.c_int()
		docHandle = ctypes.c_int()
		ID = ctypes.c_int()
		node = VBufRemote_nodeHandle_t()
		NVDAHelper.localLib.VBuf_locateControlFieldNodeAtOffset(
			self.obj.VBufHandle,
			offset,
			ctypes.byref(startOffset),
			ctypes.byref(endOffset),
			ctypes.byref(docHandle),
			ctypes.byref(ID),
			ctypes.byref(node),
		)
		if not any((docHandle.value, ID.value)):
			return None
		return docHandle.value, ID.value, startOffset.value

	def _resolveTextTarget(
		self,
		offset: int,
		controlField: textInfos.ControlField | None,
	) -> tuple[object, int, int, int, TextSource] | None:
		docHandle: int | None = None
		ID: int | None = None
		fieldStart: int | None = None
		if controlField is not None:
			rawDoc = controlField.get("controlIdentifier_docHandle")
			rawID = controlField.get("controlIdentifier_ID")
			if rawDoc is not None and rawID is not None:
				docHandle = int(rawDoc)
				ID = int(rawID)
		if docHandle is None or ID is None:
			located = self._locateControlAtOffset(offset)
			if located is None:
				return None
			docHandle, ID, fieldStart = located
		obj = self.obj.getNVDAObjectFromIdentifier(docHandle, ID)
		walkedUp = False
		root = self.obj.rootNVDAObject
		while obj is not None and "Text" not in obj.atspiInterfaces:
			if obj == root:
				return None
			obj = obj.parent
			walkedUp = True
		if obj is None or "Text" not in obj.atspiInterfaces:
			return None
		targetDocHandle, targetID = docHandle, ID
		if walkedUp:
			targetDocHandle, targetID = self.obj.getIdentifierFromNVDAObject(obj)
			fieldStart = None
		if fieldStart is None:
			try:
				fieldStart = self._getOffsetsFromFieldIdentifier(targetDocHandle, targetID)[0]
			except LookupError:
				fieldStart = offset
		toolkit = toolkitOf(obj.node)
		source = TextSource(obj.node, unitFor(toolkit), toolkit)
		return obj, targetDocHandle, targetID, fieldStart, source

	def _formatFieldForAttributes(
		self,
		obj,
		source: TextSource,
		attributes: dict[str, str],
	) -> textInfos.FormatField:
		language = attributes.get("language")
		defaultLanguage = None
		if language and language.lower() not in ("c", "posix"):
			key = obj.node.key
			if key not in _defaultLanguages:
				if len(_defaultLanguages) >= DEFAULT_ATTRIBUTES_KEPT:
					_defaultLanguages.clear()
				try:
					_defaultLanguages[key] = source.defaultAttributes().get("language")
				except NodeGone:
					pass
			defaultLanguage = _defaultLanguages.get(key)
		return formatField(attributes, defaultLanguage)

	def _splitFormattedText(
		self,
		text: str,
		bufOffset: int,
		controlField: textInfos.ControlField | None,
		baseFormatField: textInfos.FormatField | None,
		cache: dict,
	) -> list[textInfos.FieldCommand | str]:
		cacheKey = None
		if controlField is not None:
			rawDoc = controlField.get("controlIdentifier_docHandle")
			rawID = controlField.get("controlIdentifier_ID")
			if rawDoc is not None and rawID is not None:
				cacheKey = (int(rawDoc), int(rawID))
		if cacheKey is not None and cacheKey in cache:
			target = cache[cacheKey]
		else:
			target = self._resolveTextTarget(bufOffset, controlField)
			if cacheKey is not None:
				cache[cacheKey] = target
		if target is None:
			return (
				[textInfos.FieldCommand("formatChange", baseFormatField), text] if baseFormatField else [text]
			)
		obj, targetDocHandle, targetID, fieldStart, source = target
		localOffset = self._atspiTextOffset(fieldStart, bufOffset, targetDocHandle, targetID)
		out: list[textInfos.FieldCommand | str] = []
		pos = 0
		textLen = len(text)
		while pos < textLen:
			try:
				attributes, _runStart, runEnd = source.attributeRun(localOffset)
			except NodeGone:
				if baseFormatField:
					out.append(textInfos.FieldCommand("formatChange", baseFormatField))
				out.append(text[pos:])
				break
			atspiField = self._formatFieldForAttributes(obj, source, attributes)
			merged = textInfos.FormatField(baseFormatField) if baseFormatField else textInfos.FormatField()
			merged.update(atspiField)
			chunkLen = textLen - pos if runEnd <= localOffset else min(textLen - pos, runEnd - localOffset)
			if merged:
				out.append(textInfos.FieldCommand("formatChange", merged))
			out.append(text[pos : pos + chunkLen])
			pos += chunkLen
			localOffset += chunkLen
		return out

	def getTextWithFields(self, formatConfig: dict | None = None) -> textInfos.TextInfo.TextWithFieldsT:
		commands = super().getTextWithFields(formatConfig)
		if (
			not formatConfig
			or not isinstance(commands, list)
			or self._startOffset == self._endOffset
			or not any(formatConfig.get(k) for k in _FORMAT_CONFIG_KEYS)
		):
			return commands
		result: textInfos.TextInfo.TextWithFieldsT = []
		controlStack: list[textInfos.ControlField] = []
		pendingFormatField: textInfos.FormatField | None = None
		cache: dict = {}
		bufOffset = self._startOffset
		for item in commands:
			if isinstance(item, textInfos.FieldCommand):
				if item.command == "formatChange":
					if pendingFormatField is not None:
						result.append(textInfos.FieldCommand("formatChange", pendingFormatField))
					pendingFormatField = item.field
					continue
				if pendingFormatField is not None:
					result.append(textInfos.FieldCommand("formatChange", pendingFormatField))
					pendingFormatField = None
				if item.command == "controlStart":
					controlStack.append(item.field)
				elif item.command == "controlEnd" and controlStack:
					controlStack.pop()
				result.append(item)
			elif isinstance(item, str):
				if not item:
					if pendingFormatField is not None:
						result.append(textInfos.FieldCommand("formatChange", pendingFormatField))
						pendingFormatField = None
					result.append(item)
					continue
				result.extend(
					self._splitFormattedText(
						item,
						bufOffset,
						controlStack[-1] if controlStack else None,
						pendingFormatField,
						cache,
					),
				)
				pendingFormatField = None
				bufOffset += sum(2 if ord(ch) > 0xFFFF else 1 for ch in item)
			else:
				if pendingFormatField is not None:
					result.append(textInfos.FieldCommand("formatChange", pendingFormatField))
					pendingFormatField = None
				result.append(item)
		if pendingFormatField is not None:
			result.append(textInfos.FieldCommand("formatChange", pendingFormatField))
		return result

	def _getOffsetsFromNVDAObject(self, obj):
		while True:
			try:
				return self._getOffsetsFromNVDAObjectInBuffer(obj)
			except LookupError:
				pass
			# Interactive list/combo box/tree view descendants aren't rendered into the buffer, even though
			# they are still considered part of it. Chromium exposes ARIA role="group" inside a tree as a
			# panel with xml-roles="group", so walk past it alongside Role.GROUPING.
			obj = obj.parent
			if not obj:
				break
			if obj.role not in (
				Role.LIST,
				Role.COMBOBOX,
				Role.GROUPING,
				Role.TREEVIEW,
				Role.TREEVIEWITEM,
			) and not (
				obj.role == Role.PANEL and obj.atspiAttributes.get("xml-roles", "").split(" ")[0] == "group"
			):
				break
		raise LookupError


#: focusEntered events a buffer holds back at most, against a page that keeps moving the focus in
#: browse mode.
MAX_HELD_FOCUS_ENTERED = 64


class AtSpiBuffer(VirtualBuffer):
	TextInfo = AtSpiBufferTextInfo

	def __init__(self, rootNVDAObject):
		root = rootNVDAObject.node
		self.busName: str = root.busName
		self.docPath: str = root.path
		#: Whether the whole document is in the buffer; a large one arrives in parts.
		self.complete = False
		self._docURL: str | None = None
		#: Set when the engine says the document was reloaded or replaced; nothing brings it back.
		self._gone = False
		self._terminated = False
		#: (rows, columns, layout) of each table, by (docHandle, ID), or None when it could not be asked.
		self._tables: dict[tuple[int, int], tuple[int, int, bool] | None] = {}
		#: Ends the wait for a document still loading when it was rendered; None when not waiting.
		self._loadHold = None
		#: time.monotonic() by which that wait ends whatever the page does.
		self._loadHoldUntil = 0.0
		#: Whether the document said last that it was busy, as it does when it is being left.
		self._busy = False
		#: Focused object that entered this buffer before its field arrived in VBufHandle.
		self._unplacedFocus = None
		#: (monotonic timestamp, dead Node) armed when activation hits a gone object so the following
		#: resync batch can retry activating the replacement object at the caret once.
		self._pendingActivateRetry: tuple[float, Node] | None = None
		#: True when the user explicitly forced browse mode (e.g. NVDA+Space inside role="application")
		#: so the initial gainFocus after async load does not immediately bounce back to focus mode.
		self._forcedBrowseMode = (
			not rootNVDAObject.shouldCreateTreeInterceptor
			or not config.conf["virtualBuffers"]["enableOnPageLoad"]
			or getattr(rootNVDAObject.appModule, "disableBrowseModeByDefault", False)
		)
		super().__init__(rootNVDAObject, backendName="atspi")

	def prepare(self):
		# No helper is injected into the browser, so there is no binding handle to wait for.
		self.shouldPrepare = False
		self.loadBuffer()

	def loadBuffer(self):
		import wx

		self.isLoading = True
		self._loadProgressCallLater = wx.CallLater(1000, self._loadProgress)
		threading.Thread(
			name=f"{self.__class__.__module__}.{self.loadBuffer.__qualname__}",
			target=self._loadWithEngine,
			args=(self.busName, self.docPath, identifiers.docHandle(self.busName)),
			daemon=True,
		).start()

	def _loadWithEngine(self, busName: str, path: str, docHandle: int) -> None:
		start = time.perf_counter()
		handle = None
		try:
			rendered = vbufEngine.render(busName, path, docHandle, progressive=True)
			renderedAt = time.perf_counter()
			vbufEngine.logTransport(log, busName, rendered.info)
			try:
				handle = vbufLib.create()
				vbufLib.build(handle, rendered.stream)
			finally:
				rendered.stream.free()
		except RuntimeError as e:
			# The engine's own refusal, which names the application and the call that failed.
			log.warning(f"The engine could not render the document, which is read without browse mode: {e}")
			self._loadFailed(handle)
			return
		except Exception:
			log.exception("The engine could not render the document")
			self._loadFailed(handle)
			return
		log.info(
			f"Buffer rendered by the engine in {renderedAt - start:.3f} s, built in "
			f"{time.perf_counter() - renderedAt:.4f} s, {vbufLib.lib().VBuf_getTextLength(handle)} "
			f"code units: {rendered.info}",
		)
		queueHandler.queueFunction(queueHandler.eventQueue, self._engineLoadDone, handle, rendered.info)

	def _loadFailed(self, handle: int | None) -> None:
		if handle:
			vbufLib.destroy(handle)
		queueHandler.queueFunction(queueHandler.eventQueue, self._engineLoadDone, None, {})

	def _engineLoadDone(self, handle: int | None, info: dict) -> None:
		"""On the main thread: take the built buffer, unless this interceptor died while it rendered."""
		if self._terminated:
			self._loadProgressCallLater.Stop()
			if handle:
				vbufLib.destroy(handle)
			self._unwatch()
			return
		if not handle:
			# A buffer left without content held the document in focus mode with nothing behind it, so
			# NVDA+space and the review cursor met an empty buffer. Without one, focus and review read
			# the document's own objects. The engine, which rendered it if the buffer could not be built
			# from what it gave, watches it no more: terminate, with no buffer, would not tell it.
			self._unwatch()
			self._loadBufferDone(success=False)
			_unrenderable.add((self.busName, self.docPath))
			treeInterceptorHandler.killTreeInterceptor(self)
			# Translators: Reported when a document cannot be read in browse mode, only through its objects.
			ui.message(_("No browse mode for this document"))
			return
		self.VBufHandle = ctypes.c_void_p(handle)
		self._docURL = info.get("docURL") or self._docURL
		self.complete = bool(info.get("complete"))
		self._tables.clear()
		if vbufUpdates is not None:
			vbufUpdates.register(self)
		self._takeFocus()
		if info.get("busy") and vbufUpdates is not None:
			import wx

			self._loadHoldUntil = time.monotonic() + LOAD_HOLD_SECONDS
			self._loadHold = wx.CallLater(int(LOAD_QUIET_SECONDS * 1000), self._endLoadHold)
			return
		self._loadBufferDone()
		self._primeActions()

	def _extendLoadHold(self) -> None:
		"""The page changed while its first reading waits: wait until it is quiet again."""
		left = self._loadHoldUntil - time.monotonic()
		if left <= 0:
			self._endLoadHold()
		else:
			self._loadHold.Start(int(min(left, LOAD_QUIET_SECONDS) * 1000))

	def _endLoadHold(self) -> None:
		"""On the main thread: report the document, now that it has loaded or waiting for it is over."""
		hold = self._loadHold
		if hold is None:
			return
		self._loadHold = None
		hold.Stop()
		if self._terminated:
			return
		# The page may have focused one of its fields while it loaded.
		self._takeFocus()
		self._loadBufferDone()
		self._primeActions()

	def _takeFocus(self) -> None:
		"""Make this buffer the focus's tree interceptor when the focus is in it but came before it,
		as when Firefox restores the focus to a link on going back or a page focuses its search box
		as it loads."""
		focus = api.getFocusObject()
		if focus.treeInterceptor is None and focus in self:
			focus.treeInterceptor = self
			treeInterceptorHandler.post_browseModeStateChange.notify(browseMode=not self.passThrough)

	def onEngineEvents(self, events: tuple[str, ...], info: dict) -> None:
		"""On the main thread, after the update that came with events, if any, was applied."""
		if self._terminated:
			return
		self._tables.clear()
		if "urlChanged" in events or info.get("docURL"):
			self._docURL = info.get("docURL") or self._docURL
		if "complete" in events:
			self.complete = True
		if "reload" in events or "gone" in events:
			# Firefox makes a new document object for a reload and for every page followed, and
			# that one gets a buffer of its own when it takes the focus.
			self._gone = True
			if self._loadHold is not None:
				self._loadHold.Stop()
				self._loadHold = None
			# What Firefox takes from the page's objects as they go may be told only after this buffer,
			# which says nothing of it, is gone. NVDA speaks such a change of the focus and of what
			# holds it, so those are told that their page went.
			for obj in (*api.getFocusAncestors(), api.getFocusObject()):
				if obj in self:
					obj.wentWithItsPage = True
			treeInterceptorHandler.killTreeInterceptor(self)
			return
		if self._loadHold is not None:
			if "loadComplete" in events:
				self._endLoadHold()
			else:
				self._extendLoadHold()
			return
		if self.VBufHandle:
			self._handleUpdate()
			self._adoptFocus()
			if "resync" in events and self._pendingActivateRetry is not None:
				self._retryPendingActivate()
		if "loadComplete" in events:
			self.event_documentLoadComplete(self.rootNVDAObject, lambda: None)

	def _retryPendingActivate(self) -> None:
		pending, self._pendingActivateRetry = self._pendingActivateRetry, None
		if pending is None or time.monotonic() - pending[0] > 3.0:
			return
		oldNode = pending[1]
		newObj = self.currentNVDAObject
		if (
			newObj is None
			or newObj == self.rootNVDAObject
			or newObj == api.getDesktopObject()
			or getattr(newObj, "node", None) == oldNode
		):
			return
		self._activateNVDAObject(newObj, _retried=True)

	def _adoptFocus(self) -> None:
		"""Take the focus as this document's when its focus event came before the update that brought
		it into the buffer, or place the virtual caret on a focused object once its field arrives."""
		focus = api.getFocusObject()
		if focus.treeInterceptor is self:
			if focus is self._unplacedFocus and self._inVBuf(focus):
				self._unplacedFocus = None
				try:
					self.makeTextInfo(focus).updateCaret()
				except LookupError:
					pass
			return
		if focus.treeInterceptor is not None or focus not in self:
			return
		focus.treeInterceptor = self
		treeInterceptorHandler.post_browseModeStateChange.notify(browseMode=not self.passThrough)
		try:
			self._set_selection(self.makeTextInfo(focus), reason=OutputReason.FOCUS)
		except LookupError:
			self._unplacedFocus = focus
		if not self.passThrough and self.shouldPassThrough(focus, reason=OutputReason.FOCUS):
			self.passThrough = True
			browseMode.reportPassThrough(self)

	def applyUpdate(self, stream: "vbufEngine.Stream") -> bool:
		"""On the main thread: apply an update batch to the storage. The storage keeps the caret on its
		text; the text say all reads next is kept on its text here, or reading would go on from the old
		offsets, now in other words, as a page changes above the reader.

		:return: Whether the whole batch was applied.
		"""
		handle = self.VBufHandle.value
		reader = self._sayAllReader()
		anchors = None
		if reader is not None:
			anchors = [vbufLib.anchor(handle, offset) for offset in (reader._startOffset, reader._endOffset)]
		applied = vbufLib.update(handle, stream)
		if anchors is not None and None not in anchors:
			start, end = (vbufLib.place(handle, where) for where in anchors)
			if start is not None and end is not None and start <= end:
				reader._startOffset, reader._endOffset = start, end
		return applied

	def _sayAllReader(self) -> textInfos.offsets.OffsetsTextInfo | None:
		"""The text say all reads next, while it reads this buffer."""
		from speech import sayAll

		handler = sayAll.SayAllHandler
		active = handler._getActiveSayAll() if handler is not None else None
		reader = getattr(active, "reader", None)
		if isinstance(reader, textInfos.offsets.OffsetsTextInfo) and reader.obj is self:
			return reader
		return None

	def _activateNVDAObject(self, obj, *, _retried: bool = False):
		self._pendingActivateRetry = None
		canClick = pointer.isAvailable()
		desktop = api.getDesktopObject()
		cur = obj
		tried = bool(cur and cur != self.rootNVDAObject and cur != desktop)
		activated = False
		while cur and cur != self.rootNVDAObject and cur != desktop:
			curNode = getattr(cur, "node", None)
			if isinstance(curNode, Node) and curNode.busName != self.busName:
				break
			try:
				cur.doAction()
				activated = True
				break
			except NotImplementedError as exc:
				cause = exc.__cause__
				if isinstance(cause, AppHung):
					log.debugWarning("doAction failed because application is hung")
					return
				if isinstance(cause, NodeGone):
					log.debugWarning("doAction failed because object is gone")
					if cur is obj and not _retried and isinstance(curNode, Node):
						resync = getattr(vbufEngine, "resync", None)
						if callable(resync):
							self._pendingActivateRetry = (time.monotonic(), curNode)
							resync(self.busName, self.docPath)
					return
				log.debugWarning("doAction failed")
			if cur.hasIrrelevantLocation:
				log.debugWarning("No relevant location for object")
				cur = cur.parent
				continue
			location = cur.location
			if not location.width or not location.height:
				cur = cur.parent
				continue
			if not canClick:
				browseMode._sayCannotClick()
				return
			log.debugWarning("Clicking with mouse")
			oldX, oldY = winUser.getCursorPos()
			winUser.setCursorPos(*location.center)
			mouseHandler.doPrimaryClick()
			winUser.setCursorPos(oldX, oldY)
			activated = True
			break
		else:
			if tried and not canClick:
				browseMode._sayCannotClick()
		if activated:
			reconcile = getattr(vbufEngine, "reconcile", None)
			if callable(reconcile):
				reconcile(self.busName, self.docPath)

	def _unwatch(self) -> None:
		unwatch = getattr(vbufEngine, "unwatch", None)
		# An engine that does not watch documents has nothing to forget.
		if unwatch is not None:
			try:
				unwatch(self.busName, self.docPath)
			except Exception:
				log.exception("The engine could not stop watching the document")

	def unloadBuffer(self):
		self._pendingActivateRetry = None
		if vbufUpdates is not None:
			vbufUpdates.unregister(self)
		self._unwatch()
		if self.VBufHandle:
			vbufLib.destroy(self.VBufHandle.value)
		self.VBufHandle = None
		self._tables.clear()

	def terminate(self):
		self._terminated = True
		self._pendingActivateRetry = None
		if self._loadHold is not None:
			self._loadHold.Stop()
			self._loadHold = None
			# Held, it had not been told the load was done, and would say "Loading document..." for a page
			# already gone.
			progress = getattr(self, "_loadProgressCallLater", None)
			if progress is not None:
				progress.Stop()
		super().terminate()

	def _primeActions(self) -> None:
		if self.busName in _actionsPrimed:
			return
		_actionsPrimed.add(self.busName)
		try:
			link = next(self._iterNodesByType("link"), None)
			obj = link.obj if link is not None else None
			if obj is not None:
				handler.client().actions(obj.node)
		except (NodeGone, LookupError):
			pass

	def _tableFacts(self, docHandle: int, ID: int) -> tuple[int, int, bool] | None:
		key = (docHandle, ID)
		if key not in self._tables:
			self._tables[key] = None
			try:
				obj = self.getNVDAObjectFromIdentifier(docHandle, ID)
				if obj is not None:
					rows, columns = handler.client().tableSize(obj.node)
					isLayout = obj.atspiAttributes.get("layout-guess") == "true"
					self._tables[key] = (rows, columns, isLayout)
			except NodeGone:
				pass
		return self._tables[key]

	def _vbufFieldNode(self, node: Node) -> ctypes.c_uint64 | None:
		if not self.VBufHandle:
			return None
		docHandle, ID = identifiers.of(node)
		found = ctypes.c_uint64()
		vbufLib.lib().VBuf_getControlFieldNodeWithIdentifier(
			self.VBufHandle,
			docHandle,
			ID,
			ctypes.byref(found),
		)
		return found if found else None

	def _inVBuf(self, obj) -> bool:
		node = getattr(obj, "node", None)
		return (
			isinstance(node, Node) and node.busName == self.busName and self._vbufFieldNode(node) is not None
		)

	def _otherBufferRoots(self) -> set[Node]:
		return {
			ti.rootNVDAObject.node
			for ti in list(treeInterceptorHandler.runningTable)
			if ti is not self and isinstance(ti, AtSpiBuffer) and ti.isAlive
		}

	def _enclosedByAnyInVBuf(self, nodes: set[Node], start: int, end: int) -> bool:
		lib = vbufLib.lib()
		otherStart = ctypes.c_int()
		otherEnd = ctypes.c_int()
		for otherNode in nodes:
			if otherNode.busName != self.busName:
				continue
			otherField = self._vbufFieldNode(otherNode)
			if otherField is None:
				continue
			if (
				lib.VBuf_getFieldNodeOffsets(
					self.VBufHandle,
					otherField,
					ctypes.byref(otherStart),
					ctypes.byref(otherEnd),
				)
				and otherStart.value <= start
				and end <= otherEnd.value
				and (start < end or otherStart.value < otherEnd.value)
			):
				return True
		return False

	def _containsByAncestors(self, obj, otherRoots: set[Node]) -> bool:
		"""Whether obj descends from this buffer's root using local caches only, without crossing an
		application/dialog boundary, a non-editable combo box child, or another live buffer's root."""
		rootNode = self.rootNVDAObject.node
		focusObj = api.getFocusObject()
		focusAncestors = list(api.getFocusAncestors())
		cur = obj
		seen: set[int] = set()
		while cur is not None and id(cur) not in seen and len(seen) < 256:
			seen.add(id(cur))
			curNode = getattr(cur, "node", None)
			if not isinstance(curNode, Node) or curNode.busName != self.busName:
				return False
			if curNode == rootNode:
				return True
			if curNode in otherRoots:
				return False
			role = _localRole(cur)
			if role in _APPLICATION_ROLES:
				return False
			parent = _localParent(cur, self.busName, focusAncestors, focusObj)
			if parent is not None and role != Role.EDITABLETEXT and _localRole(parent) == Role.COMBOBOX:
				return False
			cur = parent
		return False

	def __contains__(self, obj):
		# Local state only: a browser that hangs must not stall every event NVDA handles.
		node = getattr(obj, "node", None)
		if not isinstance(node, Node) or node.busName != self.busName:
			return False
		if node == self.rootNVDAObject.node:
			return True
		role = _localRole(obj)
		if role in _APPLICATION_ROLES:
			return False
		parent = _localParent(obj, self.busName)
		if parent is not None and role != Role.EDITABLETEXT and _localRole(parent) == Role.COMBOBOX:
			return False
		otherRoots = self._otherBufferRoots()
		if node in otherRoots:
			return False
		found = self._vbufFieldNode(node)
		if found is not None:
			start = ctypes.c_int()
			end = ctypes.c_int()
			if not vbufLib.lib().VBuf_getFieldNodeOffsets(
				self.VBufHandle,
				found,
				ctypes.byref(start),
				ctypes.byref(end),
			):
				return False
			if otherRoots and self._enclosedByAnyInVBuf(otherRoots, start.value, end.value):
				return False
			pos = self.makeTextInfo(textInfos.offsets.Offsets(start.value, start.value))
			application = next(
				self._iterNodesByAttribs({"role": _role(*_APPLICATION_ROLES)}, "up", pos), None
			)
			if application is None:
				return True
			# A dialog's or application's own buffer has it as its root, which is not an application inside it.
			return application.vbufFieldIdentifier == identifiers.of(self.rootNVDAObject.node)
		return self._containsByAncestors(obj, otherRoots)

	def _get_isAlive(self):
		# Never a call into the browser (#7818). A hung browser keeps its buffer, as on Windows.
		return not self._gone

	def getNVDAObjectFromIdentifier(self, docHandle, ID):
		busName = identifiers.busName(docHandle)
		if not busName or not ID:
			return None
		node = accessibleFor.nodeFor(busName, identifiers.path(ID))
		if node is None:
			return None
		return handler.getObject(node)

	def getIdentifierFromNVDAObject(self, obj):
		return identifiers.of(obj.node)

	def _get_documentConstantIdentifier(self):
		return self._docURL

	def _get_documentURL(self) -> str | None:
		return self._docURL

	def _shouldIgnoreFocus(self, obj):
		if obj.role == Role.DOCUMENT and State.EDITABLE not in obj.states:
			return True
		return super()._shouldIgnoreFocus(obj)

	def _set_selection(self, info, reason=OutputReason.CARET):
		if reason != OutputReason.FOCUS:
			self._unplacedFocus = None
			self._pendingActivateRetry = None
		return super()._set_selection(info, reason=reason)

	def event_gainFocus(self, obj, nextHandler):
		self._unplacedFocus = None
		# The handler read obj's states to judge the focus before the browser's state changes for the
		# same click had arrived; browse mode caches them now as what the next change is spoken against.
		obj.invalidateCache()
		if self.isReady and obj != self.rootNVDAObject and not self._inVBuf(obj):
			self._unplacedFocus = obj
		try:
			return super().event_gainFocus(obj, nextHandler)
		finally:
			# What this focus change entered is now replayed or left unsaid for good.
			self._heldFocusEntered = ()

	event_gainFocus.ignoreIsReady = True

	#: The objects whose focusEntered event browse mode held back, as it does every one that reaches
	#: it, until a focus event in focus mode says them.
	_heldFocusEntered: tuple = ()

	def event_focusEntered(self, obj, nextHandler):
		if len(self._heldFocusEntered) < MAX_HELD_FOCUS_ENTERED:
			self._heldFocusEntered = (*self._heldFocusEntered, obj)
		return super().event_focusEntered(obj, nextHandler)

	def _replayFocusEnteredEvents(self):
		"""Say the focus's new ancestors whose focusEntered this buffer held back, and no others.

		Browse mode replays every new ancestor as a focus in focus mode comes. But only those inside a
		ready buffer reach it: the browser's window, outside the page, has said itself already as it was
		entered, and so has every ancestor entered while the buffer was still loading, as a web dialog
		whose buffer is made as the focus goes into it. Each was said twice: "Friends - Discord" as
		Discord's window came back with the focus in its page, and a dialog as the focus went into it.
		"""
		held, self._heldFocusEntered = self._heldFocusEntered, ()
		for parent in api.getFocusAncestors()[api.getFocusDifferenceLevel() :]:
			if parent not in held:
				continue
			try:
				parent.event_focusEntered()
			except Exception:
				log.exception(f"Error executing focusEntered event: {parent}")

	#: Where the browser put its caret while the focus was outside the page, as Firefox's find bar
	#: selects each match it finds.
	_caretWhileAway = None

	def event_treeInterceptor_gainFocus(self):
		caretWhileAway, self._caretWhileAway = self._caretWhileAway, None
		if caretWhileAway is not None and self._hadFirstGainFocus and not self.passThrough:
			try:
				info = self.makeTextInfo(caretWhileAway)
			except (LookupError, NotImplementedError, RuntimeError):
				info = None
			if info is not None:
				info.collapse()
				# What the page says as it takes the focus back is then read from the match.
				self.selection = info
		forced = self._forcedBrowseMode and not self._hadFirstGainFocus and not self.passThrough
		self._forcedBrowseMode = False
		if forced:
			savedDisable = self._disableAutoPassThrough
			self._disableAutoPassThrough = True
			try:
				super().event_treeInterceptor_gainFocus()
			finally:
				self._disableAutoPassThrough = savedDisable
		else:
			super().event_treeInterceptor_gainFocus()
		treeInterceptorHandler.post_browseModeStateChange.notify(browseMode=not self.passThrough)

	def event_caret(self, obj, nextHandler):
		if self.passThrough:
			return nextHandler()
		if api.getFocusObject().treeInterceptor is not self:
			# The page is not read while the focus is in the find bar; the caret goes to the match
			# once the find bar closes.
			self._caretWhileAway = obj
			return nextHandler()
		# Firefox moves its caret, and sends no scrolling event, when a same-page link is followed or
		# a script moves the focus; the virtual caret follows it there.
		if obj != self.rootNVDAObject and obj in self:
			self._handleScrollTo(obj)

	def event_typedCharacter(self, obj, nextHandler, ch):
		# Firefox writes an embedded object character into a loading document's text for each object
		# the page adds, which the echo of text inserted into the focus would read as typed. Nothing is
		# typed into a document that is not editable.
		if obj == self.rootNVDAObject or ch == _EMBEDDED_OBJECT:
			return
		nextHandler()

	# The document has the focus while it loads, before the buffer is ready.
	event_typedCharacter.ignoreIsReady = True

	def script_trapNonCommandGesture(self, gesture):
		tones.beep(500, 30)

	def _quickNavScript(self, gesture, itemType, direction, errorMessage, readUnit):
		if not self.complete:
			# Translators: Reported when a browse mode search finds nothing in the part of a page loaded
			# so far.
			errorMessage = _("Loading")
		return super()._quickNavScript(gesture, itemType, direction, errorMessage, readUnit)

	def _iterNodesByType(self, nodeType, direction="next", pos=None):
		items = super()._iterNodesByType(nodeType, direction, pos)
		if nodeType != "table" or config.conf["documentFormatting"]["includeLayoutTables"]:
			return items
		return (item for item in items if not self._isLayoutTable(item))

	def _isLayoutTable(self, item) -> bool:
		docHandle, ID = item.vbufFieldIdentifier
		facts = self._tableFacts(docHandle, ID)
		return bool(facts and facts[2])

	def _searchableAttribsForNodeType(self, nodeType):
		if nodeType.startswith("heading") and nodeType[7:].isdigit():
			return {"role": _role(Role.HEADING), "level": [nodeType[7:]]}
		simple = {
			"heading": _role(Role.HEADING),
			"list": _role(Role.LIST),
			"listItem": _role(Role.LISTITEM),
			"separator": _role(Role.SEPARATOR),
			"radioButton": _role(Role.RADIOBUTTON),
			"comboBox": _role(Role.COMBOBOX),
			"button": _role(Role.BUTTON, Role.TOGGLEBUTTON, Role.MENUBUTTON),
			"frame": _role(Role.INTERNALFRAME),
			"tab": _role(Role.TAB),
			"progressBar": _role(Role.PROGRESSBAR),
			"toggleButton": _role(Role.TOGGLEBUTTON),
			"menuItem": _role(Role.MENUITEM, Role.CHECKMENUITEM, Role.RADIOMENUITEM, Role.MENUBUTTON),
			"math": _role(Role.MATH),
		}
		if nodeType in simple:
			return {"role": simple[nodeType]}
		if nodeType == "link":
			return {"role": _role(Role.LINK), _state(State.LINKED): ["1"]}
		if nodeType == "visitedLink":
			return {"role": _role(Role.LINK), _state(State.VISITED): ["1"]}
		if nodeType == "unvisitedLink":
			return {"role": _role(Role.LINK), _state(State.LINKED): ["1"], _state(State.VISITED): [None]}
		if nodeType == "table":
			attrs = {"role": _role(Role.TABLE)}
			if not config.conf["documentFormatting"]["includeLayoutTables"]:
				attrs["table-layout"] = [None]
			return attrs
		if nodeType == "graphic":
			return [{"role": _role(Role.GRAPHIC)}, {"tag": ["img"]}]
		if nodeType == "blockQuote":
			return [{"role": _role(Role.BLOCKQUOTE)}, {"tag": ["blockquote"]}]
		if nodeType == "checkBox":
			return [
				{"role": _role(Role.CHECKBOX, Role.SWITCH)},
				{"xml-roles": [VBufStorage_findMatch_word("switch")]},
			]
		if nodeType == "slider":
			return [{"role": _role(Role.SLIDER)}, {"xml-roles": [VBufStorage_findMatch_word("slider")]}]
		if nodeType == "formField":
			return [
				{"role": _role(*_FORM_FIELD_ROLES), _state(State.READONLY): [None]},
				{"atspi::role": ["list box"], _state(State.READONLY): [None]},
				{"role": _role(Role.EDITABLETEXT, Role.COMBOBOX), _state(State.EDITABLE): ["1"]},
				{_state(State.EDITABLE): ["1"], f"parent::{_state(State.EDITABLE)}": [None]},
			]
		if nodeType == "edit":
			return [
				{"role": _role(Role.EDITABLETEXT), _state(State.EDITABLE): ["1"]},
				{_state(State.EDITABLE): ["1"], f"parent::{_state(State.EDITABLE)}": [None]},
			]
		if nodeType == "focusable":
			return {_state(State.FOCUSABLE): ["1"]}
		if nodeType == "landmark":
			return [
				{"role": _role(Role.LANDMARK)},
				{"xml-roles": [VBufStorage_findMatch_word(r) for r in aria.landmarkRoles]},
				{
					"xml-roles": [VBufStorage_findMatch_word("region")],
					"name": [VBufStorage_findMatch_notEmpty],
				},
			]
		if nodeType == "article":
			return {"xml-roles": [VBufStorage_findMatch_word("article")]}
		if nodeType == "grouping":
			return [
				{
					"xml-roles": [VBufStorage_findMatch_word(r) for r in ("group", "radiogroup")],
					"name": [VBufStorage_findMatch_notEmpty],
				},
				{"tag": ["fieldset"], "name": [VBufStorage_findMatch_notEmpty]},
			]
		if nodeType == "embeddedObject":
			return [
				{"tag": ["embed", "object", "applet", "audio", "video"]},
				{"role": _role(Role.EMBEDDEDOBJECT, *_APPLICATION_ROLES)},
			]
		if nodeType == "figure":
			return [{"xml-roles": [VBufStorage_findMatch_word("figure")]}, {"tag": ["figure"]}]
		return None

	def event_stateChange(self, obj, nextHandler):
		if not self.isAlive:
			return treeInterceptorHandler.killTreeInterceptor(self)
		states = obj.states
		isRoot = obj == self.rootNVDAObject
		if isRoot:
			self._busy = State.BUSY in states
		# The page and the link followed go away: while the page is left, Firefox takes from what it
		# holds the states that make it available, and an object that is gone has none of them. Firefox
		# on Windows tells nothing of either.
		if State.DEFUNCT in states or (self._busy and not isRoot and State.UNAVAILABLE in states):
			return
		return nextHandler()


def _holdsPages(node: Node) -> bool:
	"""Whether a document frame holds pages, as the document view of Atril and Evince does."""
	c = handler.client()
	if c.childCount(node) < 1:
		return False
	first = c.childAt(node, 0)
	return first is not None and c.role(first) == "page"


def treeInterceptorClassFor(obj) -> type | None:
	"""The buffer class for a web document, web ARIA application, web dialog, or a document view of
	pages, as Atril's and Evince's, or None: non-editable
	web documents, non-editable ARIA role="application" regions (which stay out of browse mode until
	NVDA+Space forces a buffer, as ia2Web.Application on Windows), and non-editable web dialogs (which
	auto-create a buffer when their parent has one, as behaviors.WebDialog on Windows)."""
	if not (vbufLib.isAvailable() and vbufEngine.isAvailable()):
		return None
	try:
		if (obj.node.busName, obj.node.path) in _unrenderable:
			return None
		if "editable" in obj.atspiStates:
			return None
		raw = obj.atspiRole
		attrs = obj.atspiAttributes
		xmlRole = attrs.get("xml-roles", "").split(" ")[0]
		if raw == "document web" and xmlRole != "article":
			return AtSpiBuffer
		if raw == "document frame" and _holdsPages(obj.node):
			# Atril's and Evince's document view, each page a child with the page's text: read in browse
			# mode, as NVDA reads a PDF on Windows.
			return AtSpiBuffer
		if raw == "embedded" and xmlRole == "application":
			return AtSpiBuffer
		if (
			raw == "application"
			and not handler.isApplication(obj.node)
			and ("tag" in attrs or xmlRole == "application")
		):
			return AtSpiBuffer
		if (
			raw == "dialog"
			and obj.atspiParentRole != "application"
			and ("tag" in attrs or "xml-roles" in attrs)
		):
			return AtSpiBuffer
	except NodeGone:
		pass
	return None
