# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2026 NV Access Limited, Linda contributors
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Wine VirtualBuffer implementation for Linda (Milestone M4 F13)."""

from __future__ import annotations

import base64
import ctypes
import os
import stat
import threading
from collections.abc import Generator
from typing import Any

import api
import aria
import browseMode
import config
import languageHandler
import queueHandler
import speech
import textInfos
import treeInterceptorHandler
from controlTypes import IsCurrent, OutputReason, Role, State
from logHandler import log
from virtualBuffers import (
	VBufStorage_findMatch_notEmpty,
	VBufStorage_findMatch_word,
	VirtualBuffer,
	VirtualBufferTextInfo,
)

from linuxPlatform import vbufLib

from . import manager as wineManager
from . import server as wineServer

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

_APPLICATION_ROLES = (Role.APPLICATION, Role.DIALOG)

_SORT_STATES = {
	"ascending": State.SORTED_ASCENDING,
	"descending": State.SORTED_DESCENDING,
	"other": State.SORTED,
}

_BUFFER_CACHE_MAX = 512


def _role(*roles: Role) -> list[str]:
	return [str(r.value) for r in roles]


def _state(state: State) -> str:
	return f"state_{state.value}"


class WineStream:
	"""UTF-16LE virtual buffer stream compatible with ``linuxPlatform.vbufLib``."""

	def __init__(self, rawBytes: bytes) -> None:
		unitCount = len(rawBytes) // 2
		if unitCount > 0:
			self._buf = (ctypes.c_uint16 * unitCount).from_buffer_copy(rawBytes[: unitCount * 2])
			self.pointer = ctypes.cast(self._buf, ctypes.c_void_p)
		else:
			self._buf = None
			self.pointer = ctypes.c_void_p(0)
		self.length = unitCount
		self.replacement: tuple[int, int, int] | None = None
		self.generation: int | None = None


class WineVBufIdentifiers:
	"""Allocates unique positive document handles for active Wine virtual buffers."""

	def __init__(self) -> None:
		self._lock = threading.Lock()
		self._nextDocHandle = 1

	def allocate(self) -> int:
		with self._lock:
			dh = self._nextDocHandle
			self._nextDocHandle += 1
			return dh


identifiers = WineVBufIdentifiers()

_lock = threading.Lock()
_buffersByKey: dict[tuple[int, int], WineBuffer] = {}


def _resolveLinuxShmPath(shmPath: str) -> str:
	if not isinstance(shmPath, str) or not shmPath or "\x00" in shmPath:
		raise ValueError(f"Invalid SHM path: {shmPath!r}")
	if len(shmPath) >= 3 and shmPath[:3].lower() in ("z:\\", "z:/"):
		linuxPath = "/" + shmPath[3:].replace("\\", "/")
	elif "\\" in shmPath:
		raise ValueError(f"Invalid SHM path: {shmPath!r}")
	else:
		linuxPath = shmPath
	if not os.path.isabs(linuxPath):
		raise ValueError(f"SHM path must be absolute: {shmPath!r}")
	if ".." in linuxPath.split("/"):
		raise ValueError(f"SHM path traversal rejected: {shmPath!r}")
	return linuxPath


def decodeStreamPayload(payload: dict[str, Any]) -> WineStream:
	"""Decode either inline ``streamB64`` or file-backed ``shmPath`` and unlink SHM."""
	shmPath = payload.get("shmPath")
	shmBytes = int(payload.get("shmBytes") or 0)
	if isinstance(shmPath, str) and shmPath:
		linuxPath = _resolveLinuxShmPath(shmPath)
		if os.path.islink(linuxPath):
			raise ValueError(f"SHM path must not be a symlink: {linuxPath!r}")
		rtDir = os.path.realpath(wineServer.lindaRuntimeDir())
		realPath = os.path.realpath(linuxPath)
		if os.path.commonpath([rtDir, realPath]) != rtDir or realPath == rtDir:
			raise ValueError(f"SHM path outside runtime directory: {linuxPath!r}")
		srv = wineServer.getServer()
		if srv is not None and not (srv.hasShmFile(linuxPath) or srv.hasShmFile(realPath)):
			raise ValueError(f"SHM path not registered with active WineBridgeServer: {linuxPath!r}")
		flags = os.O_RDONLY | os.O_CLOEXEC
		if hasattr(os, "O_NOFOLLOW"):
			flags |= os.O_NOFOLLOW
		fd = -1
		try:
			fd = os.open(realPath, flags)
			st = os.fstat(fd)
			if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
				raise ValueError(f"SHM path is not a user-owned regular file: {linuxPath!r}")
			with os.fdopen(fd, "rb") as f:
				fd = -1
				raw = f.read(shmBytes) if shmBytes > 0 else f.read()
		finally:
			if fd >= 0:
				try:
					os.close(fd)
				except OSError:
					pass
			if srv is not None:
				srv.removeShmFile(linuxPath)
				srv.removeShmFile(realPath)
			else:
				try:
					os.unlink(realPath)
				except OSError:
					pass
		return WineStream(raw)
	b64 = payload.get("streamB64") or ""
	if not isinstance(b64, str) or not b64:
		return WineStream(b"")
	return WineStream(base64.b64decode(b64))


def _registerBuffer(sessionId: int, docHandle: int, buf: WineBuffer) -> None:
	with _lock:
		_buffersByKey[(sessionId, docHandle)] = buf


def _unregisterBuffer(sessionId: int, docHandle: int, buf: WineBuffer) -> None:
	with _lock:
		if _buffersByKey.get((sessionId, docHandle)) is buf:
			_buffersByKey.pop((sessionId, docHandle), None)


def handleVbufUpdate(sessionId: int, params: dict[str, Any]) -> None:
	"""Apply an incremental ``vbuf.update`` batch received from ``bridge64``."""
	docHandle = int(params.get("docHandle") or 0)
	stream = decodeStreamPayload(params)
	if docHandle <= 0 or stream.length <= 0:
		return
	with _lock:
		buf = _buffersByKey.get((sessionId, docHandle))
	if buf is None or buf._terminated or getattr(buf, "_unloaded", False) or buf._bridgeDestroyed:
		return
	rawGen = params.get("generation")
	if isinstance(rawGen, int) and not isinstance(rawGen, bool):
		with buf._getHandleLock():
			lastGen = getattr(buf, "_lastGeneration", 0)
			if rawGen <= 0 or rawGen <= lastGen:
				return
			buf._lastGeneration = rawGen
			stream.generation = rawGen
	if stream.replacement is None:
		stream.replacement = vbufLib.buildReplacement(stream)
	queueHandler.queueFunction(queueHandler.eventQueue, _applyUpdateOnMain, buf, stream)


def _applyUpdateOnMain(buf: WineBuffer, stream: WineStream) -> None:
	try:
		if buf._terminated or getattr(buf, "_unloaded", False) or buf._bridgeDestroyed or not buf.VBufHandle:
			return
		buf.applyUpdate(stream)
	finally:
		if stream.replacement is not None:
			vbufLib.destroy(stream.replacement[0])
			stream.replacement = None


def handleVbufDestroy(sessionId: int, params: dict[str, Any]) -> None:
	"""Tear down a Wine buffer when its document window closes."""
	docHandle = int(params.get("docHandle") or 0)
	if docHandle <= 0:
		return
	with _lock:
		buf = _buffersByKey.pop((sessionId, docHandle), None)
	if buf is None:
		return
	buf._bridgeDestroyed = True
	buf._objCache.clear()
	try:
		treeInterceptorHandler.killTreeInterceptor(buf)
	except Exception:  # noqa: BLE001
		log.debugWarning("Failed to kill WineBuffer on vbuf.destroy", exc_info=True)


def onSessionClosed(sessionId: int) -> None:
	"""Mark all buffers belonging to a disconnected Wine session dead."""
	with _lock:
		keys = [k for k in _buffersByKey if k[0] == sessionId]
		bufs = [_buffersByKey.pop(k) for k in keys]
	for buf in bufs:
		buf._bridgeDestroyed = True
		buf._objCache.clear()


def terminateAll() -> None:
	"""Cleanly destroy all registered Wine virtual buffers on shutdown."""
	with _lock:
		bufs = list(_buffersByKey.values())
		_buffersByKey.clear()
	for buf in bufs:
		try:
			buf._terminated = True
			buf.unloadBuffer()
		except Exception:  # noqa: BLE001
			log.debugWarning("Failed to terminate WineBuffer", exc_info=True)


class WineBufferTextInfo(VirtualBufferTextInfo):
	def _normalizeControlField(self, attrs: textInfos.ControlField):
		try:
			role = Role(int(attrs.get("role", Role.UNKNOWN.value)))
		except (TypeError, ValueError):
			role = Role.UNKNOWN

		states: set[State] = set()
		for key, val in attrs.items():
			if key.startswith("state_") and val == "1":
				try:
					states.add(State(int(key[6:])))
				except ValueError:
					pass

		xmlRoles = [r for r in attrs.get("xml-roles", "").split(" ") if r]
		tag = attrs.get("tag", "").lower()
		if tag == "img" and role == Role.STATICTEXT:
			role = Role.GRAPHIC
		elif tag == "blockquote":
			role = Role.BLOCKQUOTE
		elif xmlRoles[:1] == ["application"]:
			role = Role.APPLICATION
		elif role == Role.DOCUMENT and xmlRoles[:1] == ["article"]:
			role = Role.ARTICLE
		elif role in (Role.GROUPING, Role.SECTION) and xmlRoles[:1] == ["figure"]:
			role = Role.FIGURE
		elif role in (Role.LANDMARK, Role.SECTION) and xmlRoles[:1] == ["region"]:
			role = Role.REGION
		elif xmlRoles[:1] == ["switch"]:
			role = Role.SWITCH
			states.discard(State.PRESSED)
			states.discard(State.CHECKABLE)
			if State.CHECKED in states:
				states.discard(State.CHECKED)
				states.add(State.ON)
		elif role == Role.EDITABLETEXT and not (
			states & {State.EDITABLE, State.FOCUSABLE, State.UNAVAILABLE}
		):
			role = Role.STATICTEXT

		popupState = aria.ariaHaspopupValuesToNVDAStates.get(attrs.get("haspopup"))
		if popupState:
			states.discard(State.HASPOPUP)
			states.add(popupState)
		if sortState := _SORT_STATES.get(attrs.get("sort")):
			states.add(sortState)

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

		if "table-rowcount" in attrs:
			attrs["table-rowcount"] = str(attrs["table-rowcount"])
		if "table-columncount" in attrs:
			attrs["table-columncount"] = str(attrs["table-columncount"])

		attrs["role"] = role
		attrs["states"] = states
		return super()._normalizeControlField(attrs)

	def _normalizeFormatField(self, attrs: textInfos.FormatField):
		lang = attrs.get("language")
		if isinstance(lang, str) and lang:
			attrs["language"] = languageHandler.normalizeLanguage(lang)
		return super()._normalizeFormatField(attrs)

	def _get_location(self):
		obj = self._getNVDAObjectFromOffset(self._startOffset)
		return obj.location if obj else None


class WineBuffer(VirtualBuffer):
	TextInfo = WineBufferTextInfo

	def __init__(self, rootNVDAObject: Any) -> None:
		self._sessionId = int(rootNVDAObject.sessionId)
		self._hwnd = int(rootNVDAObject.windowHandle or 0)
		self._docHandle = identifiers.allocate()
		self._backend = "uia"
		self._terminated = False
		self._unloaded = False
		self._bridgeDestroyed = False
		self._exitedToApplication = False
		self._lastGeneration = 0
		self._appliedGeneration = 0
		self._handleLock = threading.RLock()
		self._objCache: dict[tuple[int, int], Any] = {}
		snap = getattr(rootNVDAObject, "_snapshot", None)
		if isinstance(snap, dict):
			snap["vbufDocHandle"] = self._docHandle
			snap["vbufId"] = 1
		super().__init__(rootNVDAObject, backendName="wine")
		_registerBuffer(self._sessionId, self._docHandle, self)

	def _getHandleLock(self):
		lock = getattr(self, "_handleLock", None)
		if lock is None:
			lock = threading.RLock()
			self._handleLock = lock
		return lock

	def _get_isAlive(self) -> bool:
		if self._terminated or getattr(self, "_unloaded", False) or self._bridgeDestroyed:
			return False
		if wineManager.isSessionClosed(self._sessionId):
			return False
		return wineManager.hasSnapshotOrRoot(self._sessionId, self.rootNVDAObject.objectId)

	def _get_isRootDoc(self) -> bool:
		if self.rootNVDAObject.role == Role.DOCUMENT:
			parent = getattr(self.rootNVDAObject, "parent", None)
			return not isinstance(getattr(parent, "treeInterceptor", None), WineBuffer)
		return False

	def __contains__(self, obj: Any) -> bool:
		from NVDAObjects.Wine import WineObject

		if not isinstance(obj, WineObject) or obj.sessionId != self._sessionId:
			return False
		if obj == self.rootNVDAObject or obj.objectId == self.rootNVDAObject.objectId:
			return True
		if obj.role in self.APPLICATION_ROLES:
			return False
		snap = getattr(obj, "_snapshot", None)
		if isinstance(snap, dict) and snap.get("vbufDocHandle") == self._docHandle:
			return True
		inDoc = False
		if self._hwnd and obj.windowHandle == self._hwnd:
			inDoc = obj.role != Role.DOCUMENT
		else:
			# Walk cached parent chain (zero IPC) to see if obj sits inside rootNVDAObject.
			curSnap = snap if isinstance(snap, dict) else None
			seen: set[str] = set()
			for _ in range(12):
				if not isinstance(curSnap, dict):
					break
				pid = curSnap.get("parentId")
				if not isinstance(pid, str) or not pid or pid in seen:
					break
				seen.add(pid)
				if pid == self.rootNVDAObject.objectId or (
					self._hwnd and pid.startswith(f"w:{self._hwnd:x}:")
				):
					inDoc = True
					break
				curSnap = wineManager.getCachedSnapshot(self._sessionId, pid)
				if isinstance(curSnap, dict) and (
					curSnap.get("vbufDocHandle") == self._docHandle
					or (self._hwnd and curSnap.get("hwnd") == self._hwnd)
				):
					inDoc = True
					break
		if not inDoc:
			return False
		return not (self.VBufHandle and self._isNVDAObjectInApplication(obj))

	def prepare(self) -> None:
		self.shouldPrepare = False
		self.loadBuffer()

	def loadBuffer(self) -> None:
		with self._getHandleLock():
			if self._terminated or self._bridgeDestroyed:
				return
			if self._unloaded:
				self._renewDocHandle()
			self._unloaded = False
		super().loadBuffer()

	def _renewDocHandle(self) -> None:
		"""Take a handle of its own for a buffer loaded again after it was unloaded, as NVDA+F5 does, and
		register it for the bridge's updates under it: unloading unregistered the old one, whose updates
		would otherwise be dropped from then on, and asked the bridge to destroy it, which can still be
		doing so as the new render begins."""
		self._docHandle = identifiers.allocate()
		self._lastGeneration = 0
		self._appliedGeneration = 0
		snap = getattr(self.rootNVDAObject, "_snapshot", None)
		if isinstance(snap, dict):
			snap["vbufDocHandle"] = self._docHandle
			snap["vbufId"] = 1
		_registerBuffer(self._sessionId, self._docHandle, self)

	def _loadBuffer(self) -> None:
		handle = 0
		try:
			with self._getHandleLock():
				if self._terminated or getattr(self, "_unloaded", False) or self._bridgeDestroyed:
					queueHandler.queueFunction(queueHandler.eventQueue, self._loadBufferDone, success=False)
					return
			res = wineManager.callSessionVBuf(
				self._sessionId,
				"vbuf.render",
				{
					"hwnd": self._hwnd,
					"objectId": self.rootNVDAObject.objectId,
					"docHandle": self._docHandle,
				},
				timeout=15.0,
			)
			if not isinstance(res, dict) or not res.get("ok"):
				raise RuntimeError("Wine bridge vbuf.render failed")
			self._backend = str(res.get("backend") or "uia")
			needBytes = int(res.get("needsShmBytes") or 0)
			if needBytes > 0:
				srv = wineServer.getServer()
				shmPath = (
					srv.createShmFile(needBytes, tag=f"vbuf-{self._sessionId}-{self._docHandle}")
					if srv is not None
					else ""
				)
				if not shmPath:
					raise RuntimeError("Failed to allocate SHM for Wine vbuf stream")
				fetchRes = wineManager.callSessionVBuf(
					self._sessionId,
					"vbuf.fetchStream",
					{"docHandle": self._docHandle, "shmPath": shmPath, "shmBytes": needBytes},
					timeout=5.0,
				)
				if not isinstance(fetchRes, dict) or not fetchRes.get("ok"):
					if srv is not None:
						srv.removeShmFile(shmPath)
					raise RuntimeError("Wine bridge vbuf.fetchStream failed")
				stream = decodeStreamPayload(
					{"shmPath": shmPath, "shmBytes": int(fetchRes.get("shmBytes") or needBytes)}
				)
			else:
				stream = decodeStreamPayload(res)
			if stream.length <= 0:
				raise RuntimeError("Wine bridge returned empty vbuf stream")
			handle = vbufLib.create()
			if not handle:
				raise RuntimeError("VBufLinux_create returned NULL")
			vbufLib.build(handle, stream)
			with self._getHandleLock():
				if self._terminated or getattr(self, "_unloaded", False) or self._bridgeDestroyed:
					vbufLib.destroy(handle)
					handle = 0
					queueHandler.queueFunction(queueHandler.eventQueue, self._loadBufferDone, success=False)
					return
				self.VBufHandle = ctypes.c_void_p(handle)
				handle = 0
		except Exception:  # noqa: BLE001
			if handle:
				try:
					vbufLib.destroy(handle)
				except Exception:  # noqa: BLE001
					log.debugWarning("Failed to destroy partial WineBuffer handle", exc_info=True)
			log.debugWarning("WineBuffer._loadBuffer failed", exc_info=True)
			queueHandler.queueFunction(queueHandler.eventQueue, self._loadBufferDone, success=False)
			return
		queueHandler.queueFunction(queueHandler.eventQueue, self._loadBufferDone, success=True)

	def _loadBufferDone(self, success: bool = True) -> None:
		with self._getHandleLock():
			if (
				self._terminated
				or getattr(self, "_unloaded", False)
				or self._bridgeDestroyed
				or not self.VBufHandle
			):
				success = False
		super()._loadBufferDone(success=success)
		if success and self.VBufHandle:
			self._adoptFocus()

	def unloadBuffer(self) -> None:
		with self._getHandleLock():
			alreadyUnloaded = getattr(self, "_unloaded", False)
			self._unloaded = True
			handle = self.VBufHandle
			self.VBufHandle = None
		_unregisterBuffer(self._sessionId, self._docHandle, self)
		self._objCache.clear()
		if (
			not alreadyUnloaded
			and not self._bridgeDestroyed
			and not wineManager.isSessionClosed(self._sessionId)
		):
			wineManager.sendEvent(self._sessionId, "vbuf.destroy", {"docHandle": self._docHandle})
		if handle:
			vbufLib.destroy(handle.value)

	def terminate(self) -> None:
		with self._getHandleLock():
			self._terminated = True
		self.unloadBuffer()
		super().terminate()

	def applyUpdate(self, stream: WineStream) -> bool:
		try:
			with self._getHandleLock():
				if (
					self._terminated
					or getattr(self, "_unloaded", False)
					or self._bridgeDestroyed
					or not self.VBufHandle
				):
					return False
				gen = getattr(stream, "generation", None)
				if isinstance(gen, int) and not isinstance(gen, bool):
					if gen <= 0 or gen <= getattr(self, "_appliedGeneration", 0):
						return False
					self._appliedGeneration = gen
					if gen > getattr(self, "_lastGeneration", 0):
						self._lastGeneration = gen
				if stream.replacement is None:
					stream.replacement = vbufLib.buildReplacement(stream)
				handle = self.VBufHandle.value
				reader = self._sayAllReader()
				anchors = None
				if reader is not None:
					textLen = vbufLib.lib().VBuf_getTextLength(handle)
					anchors = []
					for offset in (reader._startOffset, reader._endOffset):
						if textLen > 0 and offset >= textLen:
							anc = vbufLib.anchor(handle, textLen - 1)
							if anc is not None:
								anc = (anc[0], anc[1], anc[2] + (offset - (textLen - 1)))
						else:
							anc = vbufLib.anchor(handle, offset)
						anchors.append(anc)
				applied = vbufLib.update(handle, stream)
				self._objCache.clear()
				if anchors is not None and None not in anchors:
					start, end = (vbufLib.place(handle, where) for where in anchors)
					if start is not None and end is not None and start <= end:
						reader._startOffset, reader._endOffset = start, end
			if applied:
				self._adoptFocus()
			return applied
		finally:
			if stream.replacement is not None:
				vbufLib.destroy(stream.replacement[0])
				stream.replacement = None

	def _sayAllReader(self) -> textInfos.offsets.OffsetsTextInfo | None:
		from speech import sayAll

		handler = sayAll.SayAllHandler
		active = handler._getActiveSayAll() if handler is not None else None
		reader = getattr(active, "reader", None)
		if isinstance(reader, textInfos.offsets.OffsetsTextInfo) and reader.obj is self:
			return reader
		return None

	def _adoptFocus(self) -> None:
		focus = api.getFocusObject()
		if focus is None or focus.treeInterceptor is not None or focus not in self:
			return
		focus.treeInterceptor = self
		try:
			self._set_selection(self.makeTextInfo(focus), reason=OutputReason.FOCUS)
		except LookupError:
			pass
		if not self.passThrough and self.shouldPassThrough(focus, reason=OutputReason.FOCUS):
			self.passThrough = True
			browseMode.reportPassThrough(self)

	def getIdentifierFromNVDAObject(self, obj: Any) -> tuple[int, int]:
		if obj == self.rootNVDAObject or getattr(obj, "objectId", None) == self.rootNVDAObject.objectId:
			return self._docHandle, 1
		snap = getattr(obj, "_snapshot", None)
		if isinstance(snap, dict):
			dh = snap.get("vbufDocHandle")
			nid = snap.get("vbufId")
			if isinstance(dh, int) and dh == self._docHandle and isinstance(nid, int) and nid > 0:
				return dh, nid
		res = wineManager.callSessionVBuf(
			self._sessionId,
			"vbuf.getNodeId",
			{
				"docHandle": self._docHandle,
				"hwnd": int(getattr(obj, "windowHandle", 0) or self._hwnd),
				"objectId": getattr(obj, "objectId", ""),
			},
			timeout=3.0,
		)
		if isinstance(res, dict) and res.get("ok") and int(res.get("nodeId") or 0) > 0:
			nid = int(res["nodeId"])
			if isinstance(snap, dict):
				snap["vbufDocHandle"] = self._docHandle
				snap["vbufId"] = nid
			return self._docHandle, nid
		return self._docHandle, 0

	def getNVDAObjectFromIdentifier(self, docHandle: int, ID: int) -> Any:
		key = (int(docHandle), int(ID))
		if key == (self._docHandle, 1):
			return self.rootNVDAObject
		cached = self._objCache.get(key)
		if cached is not None:
			return cached
		res = wineManager.callSessionVBuf(
			self._sessionId,
			"vbuf.getObject",
			{"docHandle": key[0], "nodeId": key[1]},
			timeout=3.0,
		)
		if not isinstance(res, dict) or not res.get("ok") or not isinstance(res.get("snapshot"), dict):
			return self.rootNVDAObject
		snap = res["snapshot"]
		snap.setdefault("vbufDocHandle", key[0])
		snap.setdefault("vbufId", key[1])
		obj = wineManager.objectFromSnapshot(self._sessionId, snap)
		if obj is None:
			return self.rootNVDAObject
		if len(self._objCache) >= _BUFFER_CACHE_MAX:
			self._objCache.clear()
		self._objCache[key] = obj
		return obj

	def _activateNVDAObject(self, obj: Any) -> None:
		dh, nid = self.getIdentifierFromNVDAObject(obj)
		if dh == self._docHandle and nid > 0:
			res = wineManager.callSessionVBuf(
				self._sessionId,
				"vbuf.activateNode",
				{"docHandle": dh, "nodeId": nid},
				timeout=3.0,
			)
			if isinstance(res, dict) and res.get("ok"):
				if (
					obj.role in (Role.CHECKBOX, Role.TOGGLEBUTTON, Role.SWITCH, Role.RADIOBUTTON)
					and obj is not api.getFocusObject()
				):
					objRes = wineManager.callSessionVBuf(
						self._sessionId,
						"vbuf.getObject",
						{"docHandle": dh, "nodeId": nid},
						timeout=2.0,
					)
					if isinstance(objRes, dict) and isinstance(objRes.get("snapshot"), dict):
						snap = objRes["snapshot"]
						snap.setdefault("vbufDocHandle", dh)
						snap.setdefault("vbufId", nid)
						obj._applySnapshot(snap)
					speech.speakObjectProperties(obj, states=True, reason=OutputReason.CHANGE)
				return
		super()._activateNVDAObject(obj)

	def event_documentLoadComplete(self, obj: Any, nextHandler: Any) -> None:
		if not self.VBufHandle and not self.isLoading:
			self.loadBuffer()
			return
		super().event_documentLoadComplete(obj, nextHandler)

	def _shouldIgnoreFocus(self, obj: Any) -> bool:
		return False

	def event_treeInterceptor_loseFocus(self) -> None:
		focus = api.getFocusObject()
		self._exitedToApplication = bool(
			focus is not None
			and getattr(focus, "sessionId", None) == self._sessionId
			and self._hwnd
			and getattr(focus, "windowHandle", 0) == self._hwnd
			and self._isNVDAObjectInApplication(focus)
		)

	def event_treeInterceptor_gainFocus(self) -> None:
		exitedApp = getattr(self, "_exitedToApplication", False)
		self._exitedToApplication = False
		self._enteringFromOutside = True
		super().event_treeInterceptor_gainFocus()
		if exitedApp and not self.passThrough:
			browseMode.reportPassThrough(self, onlyIfChanged=False)

	def event_gainFocus(self, obj: Any, nextHandler: Any) -> None:
		if not self._hadFirstGainFocus:
			self._hadFirstGainFocus = True
		if (
			not self.passThrough
			and obj != self.rootNVDAObject
			and self._lastFocusObj == obj
			and api.getFocusObject() == obj
		):
			self._enteringFromOutside = False
			self._postGainFocus(obj)
			return
		wasEntering = self._enteringFromOutside
		super().event_gainFocus(obj, nextHandler)
		if obj == self.rootNVDAObject and not self.passThrough and wasEntering:
			self._enteringFromOutside = True

	def event_caret(self, obj: Any, nextHandler: Any) -> None:
		if self.passThrough:
			nextHandler()
			return
		super().event_caret(obj, nextHandler)

	def _isLayoutTable(self, item: Any) -> bool:
		try:
			docHandle, ID = item.vbufFieldIdentifier
			info = item.textInfo.copy()
			info._endOffset = min(info._endOffset, info._startOffset + 1)
			for cmd in info.getTextWithFields():
				if (
					isinstance(cmd, textInfos.FieldCommand)
					and cmd.command == "controlStart"
					and cmd.field.get("controlIdentifier_docHandle") == str(docHandle)
					and cmd.field.get("controlIdentifier_ID") == str(ID)
				):
					return cmd.field.get("table-layout") in (True, "1")
		except Exception:  # noqa: BLE001
			log.debugWarning("WineBuffer._isLayoutTable inspection failed", exc_info=True)
		return False

	def _iterNodesByType(
		self,
		nodeType: str,
		direction: str = "next",
		pos: textInfos.TextInfo | None = None,
	) -> Generator[Any]:
		items = super()._iterNodesByType(nodeType, direction, pos)
		if nodeType != "table" or config.conf["documentFormatting"]["includeLayoutTables"]:
			return items
		return (item for item in items if not self._isLayoutTable(item))

	def _searchableAttribsForNodeType(self, nodeType: str):
		if nodeType.startswith("heading") and nodeType[7:].isdigit():
			return {"role": _role(Role.HEADING), "level": [nodeType[7:]]}
		simple = {
			"heading": _role(Role.HEADING),
			"list": _role(Role.LIST),
			"listItem": _role(Role.LISTITEM),
			"separator": _role(Role.SEPARATOR),
			"radioButton": _role(Role.RADIOBUTTON),
			"comboBox": _role(Role.COMBOBOX),
			"button": _role(Role.BUTTON, Role.TOGGLEBUTTON, Role.MENUBUTTON, Role.SPLITBUTTON),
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
			attrs: dict[str, Any] = {"role": _role(Role.TABLE)}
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
				{
					"role": _role(Role.EDITABLETEXT, Role.PASSWORDEDIT, Role.COMBOBOX),
					_state(State.EDITABLE): ["1"],
				},
				{_state(State.EDITABLE): ["1"], f"parent::{_state(State.EDITABLE)}": [None]},
			]
		if nodeType == "edit":
			return [
				{"role": _role(Role.EDITABLETEXT, Role.PASSWORDEDIT), _state(State.EDITABLE): ["1"]},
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
		if nodeType == "region":
			return {"role": _role(Role.REGION)}
		if nodeType == "annotation":
			return {
				"role": _role(Role.COMMENT, Role.MARKED_CONTENT, Role.INSERTED_CONTENT, Role.DELETED_CONTENT)
			}
		return super()._searchableAttribsForNodeType(nodeType)
