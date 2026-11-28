"""NVDAObject implementation for Windows applications bridged from Wine."""

from __future__ import annotations

from typing import Any

import api
import aria
import config
import controlTypes
import speech
from linuxPlatform.wine import arbitrator, manager
from locationHelper import RectLTWH

from NVDAObjects import NVDAObject, NVDAObjectTextInfo

from . import controls, msaa, uia
from .textInfo import PROTECTED_CHARACTER, WineOffsetsTextInfo, WineUIATextInfo

_NON_BROWSE_EDIT_CLASSES = frozenset(
	{
		"edit",
		"richedit",
		"richedit20w",
		"richedit20a",
		"richedit50w",
		"msftedit_class",
		"scintilla",
	}
)


class WineObjectTextInfo(NVDAObjectTextInfo):
	"""Default TextInfo for WineObjects without text pattern/offset support."""

	def activate(self) -> None:
		if getattr(self.obj, "actionCount", 0) > 0:
			raise NotImplementedError
		super().activate()


class WineObject(NVDAObject):
	"""An NVDAObject representing a UI element in a bridged Wine process."""

	sessionId: int
	objectId: str

	@classmethod
	def kwargsFromSuper(cls, kwargs: dict[str, Any], relation: Any = None) -> bool:
		if "sessionId" in kwargs and "objectId" in kwargs:
			return True
		resolved = arbitrator.resolveRelation(relation)
		if resolved is None:
			return False
		kwargs.update(resolved)
		return True

	def __init__(
		self,
		sessionId: int,
		objectId: str,
		snapshot: dict[str, Any] | None = None,
	) -> None:
		self.sessionId = int(sessionId)
		self.objectId = str(objectId)
		if snapshot is not None:
			self._snapshot: dict[str, Any] = dict(snapshot)
		else:
			cached = manager.getCachedSnapshot(self.sessionId, self.objectId)
			self._snapshot = dict(cached) if cached is not None else {}
		manager.registerLiveObject(self)
		super().__init__()

	def findOverlayClasses(self, clsList: list[type[NVDAObject]]) -> None:
		controls.applyControlOverlays(self, clsList)
		apiKind = self._snapshot.get("api")
		if apiKind == "uia":
			clsList.append(uia.WineUIA)
		elif apiKind == "ia2":
			clsList.append(msaa.WineIA2)
		clsList.append(WineObject)
		super().findOverlayClasses(clsList)

	def _applySnapshot(self, snap: dict[str, Any]) -> None:
		if isinstance(snap, dict):
			self._snapshot = dict(snap)
			self.invalidateCache()

	def _ensureSnapshot(self) -> dict[str, Any]:
		if not self._snapshot:
			fetched = manager.getObjectProps(self.sessionId, self.objectId)
			if isinstance(fetched, dict):
				self._snapshot = dict(fetched)
		return self._snapshot

	def _isEqual(self, other: Any) -> bool:
		return (
			isinstance(other, WineObject)
			and self.sessionId == other.sessionId
			and self.objectId == other.objectId
		)

	def _get_processID(self) -> int:
		snap = self._ensureSnapshot()
		procId = snap.get("processID")
		if isinstance(procId, int) and procId != 0:
			return procId
		winPid = snap.get("winPid")
		if isinstance(winPid, int) and winPid > 0:
			return manager.registerWineProcess(
				self.sessionId,
				winPid,
				snap.get("linuxPid") if isinstance(snap.get("linuxPid"), int) else None,
				str(snap.get("exeName") or ""),
				str(snap.get("arch") or ""),
			)
		return 0

	def _get_windowHandle(self) -> int:
		val = self._ensureSnapshot().get("hwnd", 0)
		return int(val) if isinstance(val, int) else 0

	def _get_windowClassName(self) -> str:
		val = self._ensureSnapshot().get("windowClassName", "")
		return str(val) if val is not None else ""

	def _get_windowControlID(self) -> int:
		val = self._ensureSnapshot().get("controlId", 0)
		return int(val) if isinstance(val, int) else 0

	def _get_windowStyle(self) -> int:
		val = self._ensureSnapshot().get("windowStyle", 0)
		return int(val) if isinstance(val, int) else 0

	def _get_extendedWindowStyle(self) -> int:
		val = self._ensureSnapshot().get("windowExStyle", 0)
		return int(val) if isinstance(val, int) else 0

	def _get_windowThreadID(self) -> int:
		val = self._ensureSnapshot().get("threadId", 0)
		return int(val) if isinstance(val, int) else 0

	def _get_role(self) -> controlTypes.Role:
		return msaa.mapRoleName(self._ensureSnapshot().get("role"))

	def _get_states(self) -> set[controlTypes.State]:
		snap = self._ensureSnapshot()
		states = msaa.mapStateNames(snap.get("states"))
		if snap.get("isPassword"):
			states.add(controlTypes.State.PROTECTED)
		return states

	def _get_isProtected(self) -> bool:
		snap = self._ensureSnapshot()
		if snap.get("isPassword"):
			self.isProtected = True
			return True
		return super()._get_isProtected()

	def _get_name(self) -> str | None:
		snap = self._ensureSnapshot()
		val = snap.get("name")
		if not isinstance(val, str) or not val:
			return None
		if self.isProtected:
			return PROTECTED_CHARACTER * len(val)
		return val

	def _get_value(self) -> str | None:
		snap = self._ensureSnapshot()
		val = snap.get("value")
		if not isinstance(val, str) or not val:
			return None
		if self.isProtected:
			return PROTECTED_CHARACTER * len(val)
		return val

	def _get_description(self) -> str | None:
		val = self._ensureSnapshot().get("description")
		return val if isinstance(val, str) and val else None

	def _get_keyboardShortcut(self) -> str | None:
		val = self._ensureSnapshot().get("keyboardShortcut")
		return val if isinstance(val, str) and val else None

	def _get_location(self) -> RectLTWH | None:
		loc = self._ensureSnapshot().get("location")
		if isinstance(loc, (list, tuple)) and len(loc) == 4:
			if any(isinstance(v, bool) for v in loc):
				return None
			try:
				return RectLTWH(int(loc[0]), int(loc[1]), int(loc[2]), int(loc[3]))
			except (TypeError, ValueError):
				return None
		return None

	def _get_positionInfo(self) -> dict[str, int]:
		info = self._ensureSnapshot().get("positionInfo")
		if isinstance(info, dict):
			return {k: int(v) for k, v in info.items() if isinstance(v, int)}
		return {}

	def _get_rowNumber(self) -> int:
		val = self._ensureSnapshot().get("rowNumber")
		if isinstance(val, int) and not isinstance(val, bool):
			return val
		raise NotImplementedError

	def _get_columnNumber(self) -> int:
		val = self._ensureSnapshot().get("columnNumber")
		if isinstance(val, int) and not isinstance(val, bool):
			return val
		raise NotImplementedError

	def _get_rowSpan(self) -> int:
		val = self._ensureSnapshot().get("rowSpan")
		if isinstance(val, int) and not isinstance(val, bool):
			return val
		raise NotImplementedError

	def _get_columnSpan(self) -> int:
		val = self._ensureSnapshot().get("columnSpan")
		if isinstance(val, int) and not isinstance(val, bool):
			return val
		raise NotImplementedError

	def _get_rowCount(self) -> int:
		val = self._ensureSnapshot().get("rowCount")
		if isinstance(val, int) and not isinstance(val, bool):
			return val
		raise NotImplementedError

	def _get_columnCount(self) -> int:
		val = self._ensureSnapshot().get("columnCount")
		if isinstance(val, int) and not isinstance(val, bool):
			return val
		raise NotImplementedError

	def _get_rowHeaderText(self) -> str:
		val = self._ensureSnapshot().get("rowHeaderText")
		if isinstance(val, str) and val:
			return val
		raise NotImplementedError

	def _get_columnHeaderText(self) -> str:
		val = self._ensureSnapshot().get("columnHeaderText")
		if isinstance(val, str) and val:
			return val
		raise NotImplementedError

	def _get_table(self):
		tid = self._ensureSnapshot().get("tableId")
		if isinstance(tid, str) and tid:
			return WineObject(sessionId=self.sessionId, objectId=tid)
		raise NotImplementedError

	def _get_tableID(self):
		tid = self._ensureSnapshot().get("tableId")
		if isinstance(tid, str) and tid:
			return (self.sessionId, tid)
		raise NotImplementedError

	def _get_actionCount(self) -> int:
		actions = self._ensureSnapshot().get("actions")
		if isinstance(actions, list):
			return sum(1 for a in actions if isinstance(a, str) and a)
		return 0

	def getActionName(self, index: int | None = None) -> str:
		actions = self._ensureSnapshot().get("actions")
		valid = [str(a) for a in actions if isinstance(a, str) and a] if isinstance(actions, list) else []
		if not valid:
			raise NotImplementedError
		idx = 0 if index is None else int(index)
		if idx < 0 or idx >= len(valid):
			raise IndexError(idx)
		return valid[idx]

	def _get_defaultActionName(self) -> str | None:
		actions = self._ensureSnapshot().get("actions")
		if isinstance(actions, list) and actions:
			first = actions[0]
			return str(first) if isinstance(first, str) and first else None
		raise NotImplementedError

	def _get_container(self):
		if self.role == controlTypes.Role.GROUPING:
			return super().container
		loc = self.location
		if loc is None or loc.width <= 0 or loc.height <= 0:
			return super().container
		cur = self.previous
		for _ in range(32):
			if cur is None:
				break
			if cur.role == controlTypes.Role.GROUPING:
				cloc = cur.location
				if (
					cloc is not None
					and cloc.width > 0
					and cloc.height > 0
					and loc.left >= cloc.left
					and loc.top >= cloc.top
					and (loc.left + loc.width) <= (cloc.left + cloc.width)
					and (loc.top + loc.height) <= (cloc.top + cloc.height)
				):
					return cur
			cur = cur.previous
		return super().container

	def doAction(self, index: int | None = None) -> None:
		idx = 0 if index is None else int(index)
		if not manager.doAction(self.sessionId, self.objectId, actionIndex=idx):
			raise NotImplementedError

	def setFocus(self) -> None:
		manager.setFocus(self.sessionId, self.objectId)

	def scrollIntoView(self) -> None:
		snap = self._snapshot if isinstance(getattr(self, "_snapshot", None), dict) else {}
		dh = snap.get("vbufDocHandle")
		nid = snap.get("vbufId")
		if (not isinstance(dh, int) or not isinstance(nid, int)) and self.objectId.startswith("vb:"):
			parts = self.objectId.split(":")
			if len(parts) == 3:
				try:
					dh = int(parts[1])
					nid = int(parts[2])
				except ValueError:
					dh = nid = None
		if isinstance(dh, int) and dh > 0 and isinstance(nid, int) and nid > 0:
			manager.callSessionVBuf(
				self.sessionId,
				"vbuf.scrollToNode",
				{"docHandle": dh, "nodeId": nid},
				timeout=2.0,
			)

	def _hasWineBufferAncestor(self) -> bool:
		from linuxPlatform.wine.vbuf import WineBuffer

		cur = getattr(self, "parent", None)
		for _ in range(4):
			if cur is None:
				break
			if isinstance(getattr(cur, "treeInterceptor", None), WineBuffer):
				return True
			cur = getattr(cur, "parent", None)
		return False

	def _get_treeInterceptorClass(self):
		from linuxPlatform.wine.vbuf import WineBuffer

		snap = self._ensureSnapshot()
		role = self.role
		if role == controlTypes.Role.DOCUMENT:
			if controlTypes.State.EDITABLE in self.states:
				raise NotImplementedError
			cls = (self.windowClassName or "").lower()
			if cls in _NON_BROWSE_EDIT_CLASSES and not snap.get("browseable"):
				raise NotImplementedError
			return WineBuffer
		if role == controlTypes.Role.DIALOG and self._hasWineBufferAncestor():
			return WineBuffer
		if role == controlTypes.Role.APPLICATION and (snap.get("browseable") or snap.get("isWebView")):
			return WineBuffer
		raise NotImplementedError

	def _get_shouldCreateTreeInterceptor(self) -> bool:
		snap = self._ensureSnapshot()
		role = self.role
		if role == controlTypes.Role.APPLICATION and (snap.get("browseable") or snap.get("isWebView")):
			return False
		if role == controlTypes.Role.DOCUMENT:
			if controlTypes.State.EDITABLE in self.states:
				return False
			cls = (self.windowClassName or "").lower()
			return not (cls in _NON_BROWSE_EDIT_CLASSES and not snap.get("browseable"))
		if role == controlTypes.Role.DIALOG:
			return self._hasWineBufferAncestor()
		return False

	def _get_liveRegionPoliteness(self) -> aria.AriaLivePoliteness:
		raw = (self._ensureSnapshot().get("livePoliteness") or "").lower().strip()
		if raw == "assertive":
			return aria.AriaLivePoliteness.ASSERTIVE
		if raw == "polite":
			return aria.AriaLivePoliteness.POLITE
		return aria.AriaLivePoliteness.OFF

	def event_liveRegionChange(self) -> None:
		if not config.conf["presentation"]["reportDynamicContentChanges"]:
			return
		politeness = self.liveRegionPoliteness
		if politeness == aria.AriaLivePoliteness.OFF:
			return
		snap = self._ensureSnapshot()
		text = (snap.get("liveText") or self.name or self.value or "").strip()
		if text:
			priority = (
				speech.priorities.Spri.NEXT
				if politeness == aria.AriaLivePoliteness.ASSERTIVE
				else speech.priorities.Spri.NORMAL
			)
			speech.speakText(text, priority=priority)

	def _get_TextInfo(self):
		snap = self._ensureSnapshot()
		if snap.get("hasText"):
			if snap.get("api") == "uia":
				return WineUIATextInfo
			return WineOffsetsTextInfo
		return WineObjectTextInfo

	def _get_isInForeground(self) -> bool:
		return arbitrator.isWineForeground()

	_WS_SYSMENU = 0x00080000

	def _isTopLevelPaneRoot(self) -> bool:
		snap = self._ensureSnapshot()
		if not snap.get("isTopLevel") or snap.get("parentId"):
			return False
		if self.role != controlTypes.Role.PANE:
			return False
		if controlTypes.State.INVISIBLE in self.states:
			return False
		name = self.name
		hasName = bool(isinstance(name, str) and name and not name.isspace())
		return hasName or bool(self.windowStyle & self._WS_SYSMENU)

	def _get_presentationType(self):
		presType = super()._get_presentationType()
		if presType == self.presType_layout and self._isTopLevelPaneRoot():
			return self.presType_content
		return presType

	def _get_isPresentableFocusAncestor(self) -> bool:
		if self._isTopLevelPaneRoot():
			return True
		return super()._get_isPresentableFocusAncestor()

	def event_foreground(self) -> None:
		if not arbitrator.isWineForeground():
			return
		fgHwnd = manager.getForegroundHwnd(self.sessionId)
		if fgHwnd and self.windowHandle and self.windowHandle != fgHwnd:
			return
		curFg = api.getForegroundObject()
		if curFg == self:
			return
		if (
			isinstance(curFg, WineObject)
			and curFg.sessionId == self.sessionId
			and curFg.windowHandle
			and curFg.windowHandle == self.windowHandle
		):
			api.setForegroundObject(self)
			return
		focus = api.getFocusObject()
		if (
			isinstance(focus, WineObject)
			and focus.sessionId == self.sessionId
			and self.windowHandle
			and focus.windowHandle == self.windowHandle
		):
			api.setForegroundObject(self)
			return
		if self.windowHandle and fgHwnd == self.windowHandle:
			api.setForegroundObject(self)
		super().event_foreground()

	def _navigateObject(self, direction: str) -> WineObject | None:
		snap = manager.navigate(self.sessionId, self.objectId, direction)
		if snap is None:
			return None
		return WineObject(sessionId=self.sessionId, objectId=snap["id"], snapshot=snap)

	def _get_parent(self) -> NVDAObject | None:
		snap = self._ensureSnapshot()
		if snap.get("isTopLevel") and not snap.get("parentId"):
			return api.getDesktopObject()
		par = self._navigateObject("parent")
		if par is not None:
			return par
		return api.getDesktopObject()

	def _get_firstChild(self) -> WineObject | None:
		return self._navigateObject("firstChild")

	def _get_lastChild(self) -> WineObject | None:
		return self._navigateObject("lastChild")

	def _get_next(self) -> WineObject | None:
		return self._navigateObject("next")

	def _get_previous(self) -> WineObject | None:
		return self._navigateObject("previous")

	def findStatusBar(self) -> NVDAObject | None:
		fg = api.getForegroundObject()
		root = fg if isinstance(fg, WineObject) else self
		visited: set[tuple[int, str]] = set()
		for _ in range(64):
			if root is None:
				break
			key = (root.sessionId, root.objectId)
			if key in visited:
				return None
			visited.add(key)
			if root._ensureSnapshot().get("isTopLevel"):
				break
			par = root.parent
			if not isinstance(par, WineObject):
				root = None
				break
			root = par
		else:
			return None
		if isinstance(root, WineObject):
			child = root.firstChild
			seenChildren: set[tuple[int, str]] = set()
			seen = 0
			while child is not None and seen < 64:
				ckey = (child.sessionId, child.objectId)
				if ckey in seenChildren:
					break
				seenChildren.add(ckey)
				if child.role == controlTypes.Role.STATUSBAR:
					return child
				child = child.next
				seen += 1
		return None

	def _get_statusBar(self) -> NVDAObject | None:
		return self.findStatusBar()
