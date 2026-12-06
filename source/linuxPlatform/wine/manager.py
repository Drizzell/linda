"""Linux-side Wine accessibility session manager, snapshot cache, and RPC/event dispatcher."""

from __future__ import annotations

import collections
import os
import threading
import time
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from logHandler import log

from . import protocol
from . import server as wineServer

if TYPE_CHECKING:
	from .server import WineSession

DEFAULT_RPC_TIMEOUT = 0.4
HUNG_COOLDOWN_SECONDS = 1.0
MAX_SNAPSHOT_CACHE = 2048

_ARCH_MAP = {
	"x86": "x86",
	"x64": "AMD64",
	"arm64": "ARM64",
}

_EVENT_NAME_MAP = {
	"nameChange": "nameChange",
	"stateChange": "stateChange",
	"valueChange": "valueChange",
	"descriptionChange": "descriptionChange",
	"selectionChange": "selection",
	"caretMove": "caret",
	"textInsert": "textInsert",
	"textRemove": "textRemove",
	"liveRegion": "liveRegionChange",
	"alert": "alert",
	"show": "show",
	"documentLoadComplete": "documentLoadComplete",
}

_COALESCIBLE_EVENTS = frozenset(
	{
		"nameChange",
		"stateChange",
		"valueChange",
		"descriptionChange",
		"selectionChange",
		"caretMove",
	}
)
_BATCH_CACHE_SECONDS = 0.02


@dataclass
class WineProcessRecord:
	processID: int
	sessionId: int
	winPid: int
	linuxPid: int | None
	exeName: str
	arch: str
	exePath: str | None = None
	alive: bool = True


@dataclass
class BridgeSessionState:
	sessionId: int
	session: WineSession
	bridgeLinuxPid: int | None = None
	focusedSnapshot: dict[str, Any] | None = None
	foregroundSnapshot: dict[str, Any] | None = None
	foregroundHwnd: int = 0
	foregroundWinPid: int = 0
	foregroundActive: bool = False
	initialFocusDelivered: bool = False
	consecutiveTimeouts: int = 0
	hungUntil: float = 0.0


_lock = threading.RLock()
_initialized = False
_sessions: dict[int, BridgeSessionState] = {}
_snapshots: collections.OrderedDict[tuple[int, str], dict[str, Any]] = collections.OrderedDict()
_liveObjects: weakref.WeakValueDictionary[tuple[int, str], Any] = weakref.WeakValueDictionary()

_procByProcessId: dict[int, WineProcessRecord] = {}
_procByKey: dict[tuple[int, int], WineProcessRecord] = {}
_procByLinuxPid: dict[int, WineProcessRecord] = {}
_knownWineLinuxPids: set[int] = set()
_sessionLinuxPids: dict[int, set[int]] = {}
#: Each Linux process ID taken for a Wine process, with its start time as it was registered: a process
#: of the same ID that started at another time is another program, as a native one the ID was given
#: to again once the Wine process ended while its bridge session went on.
_pidStartTimes: dict[int, bytes | None] = {}


def _startTime(pid: int) -> bytes | None:
	from linuxPlatform import processes

	return processes._readStartTime(pid)


def _isReusedLocked(pid: int) -> bool:
	"""Whether pid, known as a Wine process's, is now another process's, which forgets it if so."""
	if pid not in _pidStartTimes or _startTime(pid) == _pidStartTimes[pid]:
		return False
	_pidStartTimes.pop(pid, None)
	_knownWineLinuxPids.discard(pid)
	rec = _procByLinuxPid.pop(pid, None)
	if rec is not None and _procByProcessId.get(pid) is rec:
		del _procByProcessId[pid]
	for pids in _sessionLinuxPids.values():
		pids.discard(pid)
	return True


_lastActiveSessionId: int | None = None

_batchTs = 0.0
_batchArbVersion = -1
_batchFgAccepted: bool | None = None
_batchCoalescedKeys: set[tuple[int, str, str]] = set()


def _resetBatchCache() -> None:
	global _batchTs, _batchArbVersion, _batchFgAccepted
	_batchTs = 0.0
	_batchArbVersion = -1
	_batchFgAccepted = None
	_batchCoalescedKeys.clear()


def _mapArch(raw: str) -> str:
	return _ARCH_MAP.get(raw, raw or "unknown")


def registerWineLinuxPid(pid: int | None, sessionId: int | None = None) -> None:
	if not pid or pid <= 0 or pid == os.getpid():
		return
	with _lock:
		if pid not in _knownWineLinuxPids:
			_pidStartTimes[pid] = _startTime(pid)
		_knownWineLinuxPids.add(pid)
		if sessionId is not None:
			_sessionLinuxPids.setdefault(sessionId, set()).add(pid)


def isKnownWineLinuxPid(pid: int | None) -> bool:
	if not pid or pid <= 0 or pid == os.getpid():
		return False
	with _lock:
		if _isReusedLocked(pid):
			return False
		return pid in _knownWineLinuxPids or pid in _procByLinuxPid


def registerWineProcess(
	sessionId: int,
	winPid: int,
	linuxPid: int | None,
	exeName: str,
	arch: str,
) -> int:
	if linuxPid is not None and linuxPid <= 0:
		linuxPid = None
	if linuxPid is not None:
		registerWineLinuxPid(linuxPid, sessionId=sessionId)
	normArch = _mapArch(arch)
	normExe = exeName or "wine.exe"
	with _lock:
		key = (sessionId, winPid)
		rec = _procByKey.get(key)
		if rec is not None:
			if linuxPid is not None and rec.linuxPid is None:
				# Re-key from synthetic negative PID to real Linux PID if newly resolved
				_procByProcessId.pop(rec.processID, None)
				rec.linuxPid = linuxPid
				rec.processID = linuxPid
				_procByProcessId[rec.processID] = rec
				_procByLinuxPid[linuxPid] = rec
			if normExe:
				rec.exeName = normExe
			if normArch != "unknown":
				rec.arch = normArch
			rec.alive = True
			return rec.processID
		if linuxPid is not None:
			procId = linuxPid
		else:
			procId = -((sessionId * 1_000_000) + (winPid & 0xFFFFF) + 1)
			while procId in _procByProcessId:
				procId -= 1
		rec = WineProcessRecord(
			processID=procId,
			sessionId=sessionId,
			winPid=winPid,
			linuxPid=linuxPid,
			exeName=normExe,
			arch=normArch,
			alive=True,
		)
		_procByKey[key] = rec
		_procByProcessId[procId] = rec
		if linuxPid is not None:
			_procByLinuxPid[linuxPid] = rec
		return procId


def _isRecordAliveLocked(rec: WineProcessRecord) -> bool:
	if not rec.alive:
		return False
	state = _sessions.get(rec.sessionId)
	return state is None or not state.session.isClosed()


def getWineProcessInfo(processID: int | None) -> WineProcessRecord | None:
	if processID is None:
		return None
	with _lock:
		if _isReusedLocked(processID):
			return None
		rec = _procByProcessId.get(processID)
		if rec is not None and _isRecordAliveLocked(rec):
			return rec
		rec = _procByLinuxPid.get(processID)
		if rec is not None and _isRecordAliveLocked(rec):
			return rec
		return None


def isWineProcessAlive(processID: int | None) -> bool:
	if processID is None:
		return True
	with _lock:
		rec = _procByProcessId.get(processID)
		if rec is None:
			return False
		if not rec.alive:
			return False
		state = _sessions.get(rec.sessionId)
		return state is not None and not state.session.isClosed()


def _registerSnapshot(sessionId: int, snap: dict[str, Any] | None) -> dict[str, Any] | None:
	if not isinstance(snap, dict):
		return None
	objId = snap.get("id")
	if not isinstance(objId, str) or not objId:
		return None
	snap = dict(snap)
	snap["sessionId"] = sessionId
	winPid = snap.get("winPid")
	linuxPid = snap.get("linuxPid")
	exeName = snap.get("exeName")
	arch = snap.get("arch")
	if isinstance(winPid, int) and not isinstance(winPid, bool) and winPid > 0:
		procId = registerWineProcess(
			sessionId,
			winPid,
			linuxPid if isinstance(linuxPid, int) and not isinstance(linuxPid, bool) else None,
			exeName if isinstance(exeName, str) else "",
			arch if isinstance(arch, str) else "",
		)
		snap["processID"] = procId
	key = (sessionId, objId)
	with _lock:
		_snapshots[key] = snap
		_snapshots.move_to_end(key)
		while len(_snapshots) > MAX_SNAPSHOT_CACHE:
			_snapshots.popitem(last=False)
	return snap


def getCachedSnapshot(sessionId: int, objectId: str) -> dict[str, Any] | None:
	with _lock:
		key = (sessionId, objectId)
		snap = _snapshots.get(key)
		if snap is not None:
			_snapshots.move_to_end(key)
		return snap


def registerLiveObject(obj: Any) -> None:
	sessionId = getattr(obj, "sessionId", None)
	objectId = getattr(obj, "objectId", None)
	if isinstance(sessionId, int) and isinstance(objectId, str) and objectId:
		key = (sessionId, objectId)
		with _lock:
			if _liveObjects.get(key) is None:
				_liveObjects[key] = obj


def _findLiveObject(sessionId: int, objectId: str) -> Any | None:
	try:
		import api
		import eventHandler

		candidates = [
			eventHandler.lastQueuedFocusObject,
			api.getFocusObject(),
			api.getForegroundObject(),
			*api.getFocusAncestors(),
		]
		for cand in candidates:
			if (
				cand is not None
				and getattr(cand, "sessionId", None) == sessionId
				and getattr(cand, "objectId", None) == objectId
			):
				return cand
	except Exception:  # noqa: BLE001, S110
		pass
	with _lock:
		obj = _liveObjects.get((sessionId, objectId))
		if obj is not None:
			return obj
	return None


def _makeWineObject(sessionId: int, objectId: str, snap: dict[str, Any] | None = None) -> Any | None:
	from NVDAObjects.Wine import WineObject

	return WineObject(sessionId=sessionId, objectId=objectId, snapshot=snap)


def _getOrUpdateLiveObject(sessionId: int, objectId: str, snap: dict[str, Any]) -> Any | None:
	obj = _findLiveObject(sessionId, objectId)
	if obj is not None:
		obj._applySnapshot(snap)
		return obj
	return _makeWineObject(sessionId, objectId, snap)


def _ensureSession(session: WineSession) -> BridgeSessionState:
	with _lock:
		state = _sessions.get(session.sessionId)
		if state is None:
			state = BridgeSessionState(sessionId=session.sessionId, session=session)
			_sessions[session.sessionId] = state
		if session.winePid > 0:
			registerWineProcess(session.sessionId, session.winePid, None, session.exeName, session.arch)
		return state


def _pruneClosedSessions() -> None:
	activeIds = {s.sessionId for s in wineServer.getSessions() if not s.isClosed()}
	for s in wineServer.getSessions():
		if not s.isClosed():
			_ensureSession(s)
	with _lock:
		deadIds = [sid for sid, st in _sessions.items() if sid not in activeIds or st.session.isClosed()]
		deadIdSet = set(deadIds)
		deadPids: set[int] = set()
		for sid in deadIds:
			_sessions.pop(sid, None)
			deadPids.update(_sessionLinuxPids.pop(sid, set()))
			for key in [k for k in _snapshots if k[0] == sid]:
				_snapshots.pop(key, None)
			for pkey in [k for k in _procByKey if k[0] == sid]:
				rec = _procByKey.pop(pkey)
				rec.alive = False
				if _procByProcessId.get(rec.processID) is rec:
					_procByProcessId.pop(rec.processID, None)
				if rec.linuxPid:
					deadPids.add(rec.linuxPid)
		if deadIdSet:
			for pid, rec in list(_procByProcessId.items()):
				if rec.sessionId in deadIdSet:
					rec.alive = False
					_procByProcessId.pop(pid, None)
		if deadIds:
			if not _sessions:
				_knownWineLinuxPids.clear()
				_procByLinuxPid.clear()
				_sessionLinuxPids.clear()
				_pidStartTimes.clear()
			elif deadPids:
				stillActivePids: set[int] = set()
				for pids in _sessionLinuxPids.values():
					stillActivePids.update(pids)
				for rec in _procByKey.values():
					if rec.alive and rec.linuxPid:
						stillActivePids.add(rec.linuxPid)
				for lpid in deadPids:
					if lpid not in stillActivePids:
						_knownWineLinuxPids.discard(lpid)
						_pidStartTimes.pop(lpid, None)
						_procByLinuxPid.pop(lpid, None)
						_procByProcessId.pop(lpid, None)
					else:
						cur = _procByLinuxPid.get(lpid)
						if cur is not None and (cur.sessionId in deadIdSet or not cur.alive):
							repl = next(
								(r for r in _procByKey.values() if r.alive and r.linuxPid == lpid),
								None,
							)
							if repl is not None:
								_procByLinuxPid[lpid] = repl
								if _procByProcessId.get(lpid) is None and repl.processID == lpid:
									_procByProcessId[lpid] = repl
							else:
								_procByLinuxPid.pop(lpid, None)
	if deadIds:
		from . import arbitrator, vbuf

		for sid in deadIds:
			arbitrator.onSessionClosed(sid)
			vbuf.onSessionClosed(sid)


def hasActiveSessions() -> bool:
	_pruneClosedSessions()
	with _lock:
		return bool(_sessions)


def _selectSessionId(preferredSessionId: int | None = None) -> int | None:
	_pruneClosedSessions()
	with _lock:
		if preferredSessionId is not None and preferredSessionId in _sessions:
			return preferredSessionId
		if _lastActiveSessionId is not None and _lastActiveSessionId in _sessions:
			return _lastActiveSessionId
		for sid in _sessions:
			return sid
		return None


def _callSession(
	sessionId: int,
	method: str,
	params: dict[str, Any] | None = None,
	timeout: float = DEFAULT_RPC_TIMEOUT,
) -> Any:
	now = time.monotonic()
	with _lock:
		state = _sessions.get(sessionId)
		if state is None or state.session.isClosed():
			return None
		if state.hungUntil > now:
			return None
		session = state.session

	try:
		res = session.call(method, params=params, timeout=timeout)
	except TimeoutError:
		with _lock:
			st = _sessions.get(sessionId)
			if st is not None:
				st.consecutiveTimeouts += 1
				st.hungUntil = time.monotonic() + HUNG_COOLDOWN_SECONDS
		log.debugWarning(f"Wine RPC {method} timed out on session {sessionId}")
		return None
	except (ConnectionError, protocol.WineRpcError, OSError) as e:
		log.debugWarning(f"Wine RPC {method} failed on session {sessionId}: {e}")
		return None

	with _lock:
		st = _sessions.get(sessionId)
		if st is not None:
			st.consecutiveTimeouts = 0
			st.hungUntil = 0.0
	return res


def callSessionVBuf(
	sessionId: int,
	method: str,
	params: dict[str, Any] | None = None,
	timeout: float = 5.0,
) -> Any:
	"""Call a vbuf.* RPC on the dedicated Wine vbuf STA thread without triggering _hungSessions."""
	with _lock:
		state = _sessions.get(sessionId)
		if state is None or state.session.isClosed():
			return None
		session = state.session

	try:
		return session.call(method, params=params, timeout=timeout)
	except (TimeoutError, ConnectionError, protocol.WineRpcError, OSError) as e:
		log.debugWarning(f"Wine VBuf RPC {method} failed on session {sessionId}: {e}")
		return None


def sendEvent(sessionId: int, method: str, params: dict[str, Any] | None = None) -> bool:
	with _lock:
		state = _sessions.get(sessionId)
		if state is None or state.session.isClosed():
			return False
		session = state.session
	try:
		return session.sendEvent(method, params)
	except (ConnectionError, OSError):
		return False


def isSessionClosed(sessionId: int) -> bool:
	with _lock:
		state = _sessions.get(sessionId)
		return state is None or state.session.isClosed()


def hasSnapshotOrRoot(sessionId: int, objectId: str) -> bool:
	if isSessionClosed(sessionId):
		return False
	with _lock:
		if (sessionId, objectId) in _snapshots:
			return True
		st = _sessions.get(sessionId)
		if st is not None:
			if st.focusedSnapshot and st.focusedSnapshot.get("id") == objectId:
				return True
			if st.foregroundSnapshot and st.foregroundSnapshot.get("id") == objectId:
				return True
	return False


def objectFromSnapshot(sessionId: int, snapshot: dict[str, Any]) -> Any | None:
	snap = _registerSnapshot(sessionId, snapshot)
	if snap is None:
		return None
	objId = snap.get("id")
	if not isinstance(objId, str) or not objId:
		return None
	return _getOrUpdateLiveObject(sessionId, objId, snap)


def getFocusedSnapshot(sessionId: int | None = None) -> dict[str, Any] | None:
	sid = _selectSessionId(sessionId)
	if sid is None:
		return None
	res = _callSession(sid, "a11y.getFocused", {})
	if isinstance(res, dict):
		snap = _registerSnapshot(sid, res.get("snapshot"))
		if snap is not None and snap.get("windowClassName") != "#32769":
			with _lock:
				if sid in _sessions:
					_sessions[sid].focusedSnapshot = snap
			return snap
	with _lock:
		st = _sessions.get(sid)
		return st.focusedSnapshot if st is not None else None


def getForegroundHwnd(sessionId: int | None = None) -> int:
	if sessionId is not None:
		_pruneClosedSessions()
		with _lock:
			st = _sessions.get(sessionId)
			return st.foregroundHwnd if st is not None and not st.session.isClosed() else 0
	sid = _selectSessionId(None)
	if sid is None:
		return 0
	with _lock:
		st = _sessions.get(sid)
		return st.foregroundHwnd if st is not None else 0


def getRootSnapshot(sessionId: int | None = None, hwnd: int | None = None) -> dict[str, Any] | None:
	sid = _selectSessionId(sessionId)
	if sid is None:
		return None
	fgMode = hwnd is None
	if fgMode:
		with _lock:
			st = _sessions.get(sid)
			hwnd = st.foregroundHwnd if st is not None else 0
	params: dict[str, Any] = {"hwnd": int(hwnd or 0)}
	if fgMode:
		params["foreground"] = True
	elif not hwnd:
		return getFocusedSnapshot(sid)
	res = _callSession(sid, "a11y.getRoot", params)
	if isinstance(res, dict):
		snap = _registerSnapshot(sid, res.get("snapshot"))
		if snap is not None:
			fgHwnd = snap.get("hwnd")
			if fgMode and isinstance(fgHwnd, int) and fgHwnd > 0:
				with _lock:
					st = _sessions.get(sid)
					if st is not None:
						st.foregroundHwnd = fgHwnd
						st.foregroundSnapshot = snap
			return snap
	if fgMode and not hwnd:
		return getFocusedSnapshot(sid)
	return None


def getObjectProps(sessionId: int, objectId: str) -> dict[str, Any] | None:
	res = _callSession(sessionId, "a11y.getObjectProps", {"id": objectId})
	if isinstance(res, dict):
		return _registerSnapshot(sessionId, res.get("snapshot"))
	return getCachedSnapshot(sessionId, objectId)


def navigate(sessionId: int, objectId: str, direction: str) -> dict[str, Any] | None:
	res = _callSession(sessionId, "a11y.navigate", {"id": objectId, "direction": direction})
	if isinstance(res, dict):
		return _registerSnapshot(sessionId, res.get("snapshot"))
	return None


def doAction(
	sessionId: int,
	objectId: str,
	actionIndex: int = 0,
	actionName: str | None = None,
) -> bool:
	params: dict[str, Any] = {"id": objectId, "actionIndex": actionIndex}
	if actionName:
		params["actionName"] = actionName
	res = _callSession(sessionId, "a11y.doAction", params)
	return bool(isinstance(res, dict) and res.get("ok"))


def setValue(sessionId: int, objectId: str, value: str) -> bool:
	res = _callSession(sessionId, "a11y.setValue", {"id": objectId, "value": value})
	return bool(isinstance(res, dict) and res.get("ok"))


def setFocus(sessionId: int, objectId: str) -> bool:
	res = _callSession(sessionId, "a11y.setFocus", {"id": objectId})
	return bool(isinstance(res, dict) and res.get("ok"))


def hitTest(x: int, y: int, hwnd: int | None = None, sessionId: int | None = None) -> dict[str, Any] | None:
	sid = _selectSessionId(sessionId)
	if sid is None:
		return None
	params: dict[str, Any] = {"x": int(x), "y": int(y)}
	if hwnd is not None:
		params["hwnd"] = int(hwnd)
	res = _callSession(sid, "a11y.hitTest", params)
	if isinstance(res, dict):
		return _registerSnapshot(sid, res.get("snapshot"))
	return None


def textInfoOp(sessionId: int, objectId: str, op: str, **kwargs: Any) -> dict[str, Any] | None:
	params: dict[str, Any] = {"id": objectId, "op": op}
	params.update(kwargs)
	res = _callSession(sessionId, "a11y.textInfoOp", params)
	return res if isinstance(res, dict) else None


def getRelationKwargs(relation: Any) -> dict[str, Any] | None:
	if relation == "focus":
		snap = getFocusedSnapshot()
	elif relation == "foreground":
		snap = getRootSnapshot()
	elif isinstance(relation, tuple) and len(relation) == 2:
		snap = hitTest(int(relation[0]), int(relation[1]))
	else:
		return None
	if snap is None:
		return None
	return {
		"sessionId": snap["sessionId"],
		"objectId": snap["id"],
		"snapshot": snap,
	}


def _onFocusEvent(session: WineSession, method: str, params: dict[str, Any]) -> None:
	global _lastActiveSessionId
	_resetBatchCache()
	state = _ensureSession(session)
	snap = _registerSnapshot(session.sessionId, params.get("snapshot"))
	if snap is None:
		return
	with _lock:
		st = _sessions.get(session.sessionId)
		if st is not None:
			st.focusedSnapshot = snap
		_lastActiveSessionId = session.sessionId
		isInitialAttach = not state.initialFocusDelivered
	from . import arbitrator, controller

	if snap.get("windowClassName") == "#32769":
		return
	arbitrator.onWineFocus(session.sessionId, snap)
	if not arbitrator.shouldAcceptWineFocus(session.sessionId, snap):
		return

	def queueFocus() -> None:
		if isSessionClosed(session.sessionId):
			return
		with _lock:
			state.initialFocusDelivered = True
		import api
		import eventHandler
		from NVDAObjects.Wine import WineObject

		if arbitrator.recentlyClosedOwnGui():
			focus = api.getFocusObject()
			ti = getattr(focus, "treeInterceptor", None)
			if (
				isinstance(focus, WineObject)
				and focus.sessionId == session.sessionId
				and focus.objectId == snap["id"]
				and ti is not None
				and not getattr(ti, "passThrough", True)
			):
				return

		obj = _makeWineObject(session.sessionId, snap["id"], snap)
		if obj is not None:
			eventHandler.queueEvent("gainFocus", obj)

	if isInitialAttach and controller.runAfterSyncSsml(queueFocus):
		return
	queueFocus()


def _onForegroundWindowEvent(session: WineSession, method: str, params: dict[str, Any]) -> None:
	global _lastActiveSessionId
	_resetBatchCache()
	state = _ensureSession(session)
	hwnd = params.get("hwnd", 0)
	active = bool(params.get("active", False))
	winPid = params.get("winPid", 0)
	linuxPid = params.get("linuxPid")
	exeName = params.get("exeName", "")
	arch = params.get("arch", "")
	if isinstance(winPid, int) and winPid > 0:
		registerWineProcess(
			session.sessionId,
			winPid,
			linuxPid if isinstance(linuxPid, int) else None,
			exeName if isinstance(exeName, str) else "",
			arch if isinstance(arch, str) else "",
		)
	snap = _registerSnapshot(session.sessionId, params.get("snapshot"))
	with _lock:
		wasActive = state.foregroundActive
		prevHwnd = state.foregroundHwnd
		state.foregroundActive = active
		if isinstance(hwnd, int):
			state.foregroundHwnd = hwnd
		if isinstance(winPid, int):
			state.foregroundWinPid = winPid
		state.foregroundSnapshot = snap if active else None
		if active:
			_lastActiveSessionId = session.sessionId

	from . import arbitrator, controller

	arbitrator.onWineForegroundWindow(session.sessionId, params)
	if active and snap is not None and arbitrator.isWineForeground():
		if wasActive and isinstance(hwnd, int) and prevHwnd == hwnd:
			try:
				import api
				from NVDAObjects.Wine import WineObject

				curFg = api.getForegroundObject()
				if (
					isinstance(curFg, WineObject)
					and curFg.sessionId == session.sessionId
					and curFg.windowHandle == hwnd
				):
					return
			except Exception:  # noqa: BLE001, S110
				pass

		def queueForeground() -> None:
			if isSessionClosed(session.sessionId):
				return
			import eventHandler

			obj = _makeWineObject(session.sessionId, snap["id"], snap)
			if obj is not None:
				eventHandler.queueEvent("foreground", obj)

		with _lock:
			isInitialAttach = not state.initialFocusDelivered
		if isInitialAttach and controller.runAfterSyncSsml(queueForeground):
			return
		queueForeground()


def isForegroundProcessOrWindow(sessionId: int, snap: dict[str, Any] | None) -> bool:
	"""Return whether *snap* belongs to the currently active Wine foreground window/process."""
	with _lock:
		if _lastActiveSessionId is not None and sessionId != _lastActiveSessionId:
			return False
		state = _sessions.get(sessionId)
		if state is None:
			return True
		fgWinPid = state.foregroundWinPid
		fgHwnd = state.foregroundHwnd
	if not isinstance(snap, dict):
		return True
	snapWinPid = snap.get("winPid")
	if isinstance(snapWinPid, int) and not isinstance(snapWinPid, bool) and snapWinPid > 0 and fgWinPid > 0:
		return snapWinPid == fgWinPid
	snapHwnd = snap.get("hwnd")
	if isinstance(snapHwnd, int) and not isinstance(snapHwnd, bool) and snapHwnd > 0 and fgHwnd > 0:
		return snapHwnd == fgHwnd
	return True


def _onA11yEvent(session: WineSession, method: str, params: dict[str, Any]) -> None:
	global _batchTs, _batchArbVersion, _batchFgAccepted
	_ensureSession(session)
	kind = params.get("kind")
	if not isinstance(kind, str):
		return
	if kind == "bridgeReady":
		linuxPid = params.get("linuxPid")
		winPid = params.get("bridgeWinPid", session.winePid)
		if isinstance(linuxPid, int) and not isinstance(linuxPid, bool) and linuxPid > 0:
			registerWineLinuxPid(linuxPid, sessionId=session.sessionId)
			with _lock:
				if session.sessionId in _sessions:
					_sessions[session.sessionId].bridgeLinuxPid = linuxPid
			if isinstance(winPid, int) and not isinstance(winPid, bool) and winPid > 0:
				registerWineProcess(session.sessionId, winPid, linuxPid, session.exeName, session.arch)
		return

	if kind == "windowDestroy":
		_resetBatchCache()
		hwnd = params.get("hwnd")
		if isinstance(hwnd, int) and hwnd:
			with _lock:
				for k, v in list(_snapshots.items()):
					if k[0] == session.sessionId and v.get("hwnd") == hwnd:
						_snapshots.pop(k, None)
				st = _sessions.get(session.sessionId)
				if st is not None:
					if st.focusedSnapshot and st.focusedSnapshot.get("hwnd") == hwnd:
						st.focusedSnapshot = None
					if st.foregroundSnapshot and st.foregroundSnapshot.get("hwnd") == hwnd:
						st.foregroundSnapshot = None
			from . import arbitrator

			arbitrator.onWineWindowDestroyed(session.sessionId, hwnd)
		return

	snap = _registerSnapshot(session.sessionId, params.get("snapshot"))
	objId = params.get("id") or (snap.get("id") if snap else None)
	if not isinstance(objId, str) or not objId:
		return

	if snap is not None:
		live = _findLiveObject(session.sessionId, objId)
		if live is not None:
			live._applySnapshot(snap)
	else:
		snap = getCachedSnapshot(session.sessionId, objId)

	from . import arbitrator

	if kind in ("alert", "liveRegion"):
		if not arbitrator.shouldAcceptWineEvent(session.sessionId, kind, snap):
			return
	else:
		now = time.monotonic()
		arbVer = arbitrator.stateVersion()
		if now - _batchTs > _BATCH_CACHE_SECONDS or arbVer != _batchArbVersion:
			_batchCoalescedKeys.clear()
			_batchFgAccepted = None
			_batchTs = now
			_batchArbVersion = arbVer
		if _batchFgAccepted is None:
			_batchFgAccepted = arbitrator.shouldAcceptWineEvent(session.sessionId, kind, snap)
		if not _batchFgAccepted:
			return

	nvdaEvent = _EVENT_NAME_MAP.get(kind)
	if nvdaEvent is None:
		return

	if kind in _COALESCIBLE_EVENTS:
		ckey = (session.sessionId, objId, kind)
		if ckey in _batchCoalescedKeys:
			return

	import eventHandler

	obj = _getOrUpdateLiveObject(session.sessionId, objId, snap) if snap is not None else None
	if obj is not None:
		if kind in _COALESCIBLE_EVENTS:
			_batchCoalescedKeys.add((session.sessionId, objId, kind))
			if eventHandler.isPendingEvents(nvdaEvent, obj):
				return
		eventHandler.queueEvent(nvdaEvent, obj)


def _onVbufAllocShmRequest(
	session: WineSession,
	method: str,
	params: dict[str, Any],
	respond: wineServer.RespondCallback,
) -> None:
	del method
	minBytes = int(params.get("minBytes") or 0)
	if minBytes <= 0:
		respond(False, None, 400, "minBytes must be > 0")
		return
	docHandle = int(params.get("docHandle") or 0)
	shmPath = wineServer.getServer().createShmFile(minBytes, tag=f"vbuf-{session.sessionId}-{docHandle}")
	if not shmPath:
		respond(False, None, 500, "Failed to create SHM file")
		return
	respond(True, {"shmPath": shmPath, "shmBytes": minBytes}, 0, "")


def _onVbufUpdateEvent(session: WineSession, method: str, params: dict[str, Any]) -> None:
	del method
	from . import vbuf

	vbuf.handleVbufUpdate(session.sessionId, params)


def _onVbufDestroyEvent(session: WineSession, method: str, params: dict[str, Any]) -> None:
	del method
	from . import vbuf

	vbuf.handleVbufDestroy(session.sessionId, params)


def initialize() -> None:
	global _initialized
	with _lock:
		if _initialized:
			return
		_initialized = True
	wineServer.registerRequestHandler("vbuf.allocShm", _onVbufAllocShmRequest)
	wineServer.registerEventListener("a11y.focus", _onFocusEvent)
	wineServer.registerEventListener("a11y.foregroundWindow", _onForegroundWindowEvent)
	wineServer.registerEventListener("a11y.event", _onA11yEvent)
	wineServer.registerEventListener("vbuf.update", _onVbufUpdateEvent)
	wineServer.registerEventListener("vbuf.destroy", _onVbufDestroyEvent)


def terminate() -> None:
	global _initialized, _lastActiveSessionId
	wineServer.unregisterRequestHandler("vbuf.allocShm")
	wineServer.unregisterEventListener("a11y.focus", _onFocusEvent)
	wineServer.unregisterEventListener("a11y.foregroundWindow", _onForegroundWindowEvent)
	wineServer.unregisterEventListener("a11y.event", _onA11yEvent)
	wineServer.unregisterEventListener("vbuf.update", _onVbufUpdateEvent)
	wineServer.unregisterEventListener("vbuf.destroy", _onVbufDestroyEvent)
	from . import vbuf

	vbuf.terminateAll()
	with _lock:
		_initialized = False
		_sessions.clear()
		_snapshots.clear()
		_liveObjects.clear()
		_procByProcessId.clear()
		_procByKey.clear()
		_procByLinuxPid.clear()
		_knownWineLinuxPids.clear()
		_sessionLinuxPids.clear()
		_pidStartTimes.clear()
		_lastActiveSessionId = None
	_resetBatchCache()


def pumpAll() -> None:
	if not _initialized:
		return
	_resetBatchCache()
	_pruneClosedSessions()
