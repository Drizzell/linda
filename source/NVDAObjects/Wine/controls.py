"""Win32 control overlay classes for Wine objects."""

from __future__ import annotations

import time
from typing import Any

import api
import braille
import controlTypes
import eventHandler
import speech
import textInfos
import textUtils
from editableText import isScriptWaiting
from linuxPlatform.wine import manager

from NVDAObjects import NVDAObject, NVDAObjectTextInfo
from NVDAObjects.behaviors import Dialog, EditableTextWithoutAutoSelectDetection, ProgressBar

from .textInfo import PROTECTED_CHARACTER, WineOffsetsTextInfo, WineUIATextInfo


class WineEditableText(EditableTextWithoutAutoSelectDetection):
	"""Editable text control (Edit / RichEdit / UIA Edit) bridged from Wine."""

	_caretMovementTimeoutMultiplier = 2.5

	def _get_caretMovementDetectionUsesEvents(self) -> bool:
		# Stale caret WinEvents from prior moves or formatting probes can arrive after
		# an X11/Wayland keystroke is pressed; require bookmark/word verification.
		return False

	def _recordWineEditState(self, info=None, typedChar: str | None = None) -> None:
		try:
			selInfo = self.makeTextInfo(textInfos.POSITION_SELECTION)
		except Exception:  # noqa: BLE001
			selInfo = None
		self._wineLastSel = selInfo
		caretInfo = info
		if caretInfo is None:
			try:
				caretInfo = self.makeTextInfo(textInfos.POSITION_CARET)
			except Exception:  # noqa: BLE001
				caretInfo = None
		try:
			self._wineLastCaretBookmark = caretInfo.bookmark if caretInfo is not None else None
		except Exception:  # noqa: BLE001
			self._wineLastCaretBookmark = None
		if typedChar is not None:
			# What Backspace then says it removed: a password field's own character is never kept.
			self._wineLastCharBefore = PROTECTED_CHARACTER if self.isProtected else typedChar
		elif caretInfo is not None:
			try:
				probe = caretInfo.copy()
				if probe.move(textInfos.UNIT_CHARACTER, -1) < 0:
					probe.expand(textInfos.UNIT_CHARACTER)
					self._wineLastCharBefore = probe.text
				else:
					self._wineLastCharBefore = ""
			except Exception:  # noqa: BLE001
				self._wineLastCharBefore = None

	def event_gainFocus(self):
		super().event_gainFocus()
		self._recordWineEditState()

	def event_typedCharacter(self, ch: str):
		super().event_typedCharacter(ch)
		if isScriptWaiting() or eventHandler.isPendingEvents("gainFocus"):
			return
		typed = ch if (ch and ch >= " " and ch != "\x7f") else None
		self._recordWineEditState(typedChar=typed)

	def _snapMidSurrogateCaret(self, gesture, info=None):
		if info is None:
			try:
				info = self.makeTextInfo(textInfos.POSITION_CARET)
			except Exception:  # noqa: BLE001
				return None
		if not isinstance(info, WineOffsetsTextInfo) or not info.isCollapsed:
			return info
		if info.encoding != textUtils.WCHAR_ENCODING:
			return info
		try:
			newOffset = info._startOffset
			lineStart, lineEnd = info._getLineOffsets(newOffset)
			rel = newOffset - lineStart
			if rel <= 0 or newOffset >= lineEnd:
				return info
			lineText = info._getTextRange(lineStart, lineEnd)
			if not lineText:
				return info
			converter = textUtils.WideStringOffsetConverter(lineText)
			if not (0 < rel < converter.encodedStringLength):
				return info
			strStart, strEnd = converter.encodedToStrOffsets(rel, rel + 1)
			encStart, encEnd = converter.strToEncodedOffsets(strStart, strEnd)
			if encStart < rel < encEnd:
				keyName = getattr(gesture, "mainKeyName", "") if gesture is not None else ""
				moveForward = keyName in ("rightArrow", "numpad6")
				snapped = lineStart + encEnd if moveForward else lineStart + encStart
				info._startOffset = info._endOffset = snapped
				try:
					info.updateCaret()
				except Exception:  # noqa: BLE001, S110
					pass
		except Exception:  # noqa: BLE001, S110
			pass
		return info

	def _caretScriptPostMovedHelper(self, speakUnit, gesture, info=None):
		if isScriptWaiting():
			return
		info = self._snapMidSurrogateCaret(gesture, info)
		super()._caretScriptPostMovedHelper(speakUnit, gesture, info)
		if isScriptWaiting() or eventHandler.isPendingEvents("gainFocus"):
			return
		self._recordWineEditState(info=info)

	@staticmethod
	def _gestureReachedApp(gesture) -> bool:
		return bool(getattr(getattr(gesture, "_linuxKeyEvent", None), "reachedApplication", False))

	def _caretMovementScriptHelper(self, gesture, unit):
		if not self._gestureReachedApp(gesture):
			super()._caretMovementScriptHelper(gesture, unit)
			return
		try:
			curInfo = self.makeTextInfo(textInfos.POSITION_CARET)
		except Exception:  # noqa: BLE001
			gesture.send()
			return
		curBookmark = curInfo.bookmark
		oldBookmark = getattr(self, "_wineLastCaretBookmark", None)
		if oldBookmark is not None and oldBookmark != curBookmark:
			self._caretScriptPostMovedHelper(unit, gesture, curInfo)
			return
		caretMoved, newInfo = self._hasCaretMoved(curBookmark)
		if not caretMoved and self.shouldFireCaretMovementFailedEvents:
			eventHandler.executeEvent("caretMovementFailed", self, gesture=gesture)
		self._caretScriptPostMovedHelper(unit, gesture, newInfo)

	def _backspaceScriptHelper(self, unit, gesture):
		if not self._gestureReachedApp(gesture):
			super()._backspaceScriptHelper(unit, gesture)
			return
		try:
			curSel = self.makeTextInfo(textInfos.POSITION_SELECTION)
			curCaret = self.makeTextInfo(textInfos.POSITION_CARET)
		except Exception:  # noqa: BLE001
			gesture.send()
			return
		oldSel = getattr(self, "_wineLastSel", None)
		if oldSel is not None and (
			curSel.compareEndPoints(oldSel, "startToStart") != 0
			or curSel.compareEndPoints(oldSel, "endToEnd") != 0
		):
			# Wine already processed BackSpace before this script ran.
			if oldSel.isCollapsed:
				delChunk = getattr(self, "_wineLastCharBefore", None) or ""
				if delChunk and self.isProtected:
					delChunk = PROTECTED_CHARACTER
				delChunk = delChunk.replace("\r\n", "\n")
				if len(delChunk) > 1:
					speech.speakMessage(delChunk)
				elif delChunk:
					speech.speakSpelling(delChunk)
			self._caretScriptPostMovedHelper(None, gesture, curCaret)
			return
		oldBookmark = curCaret.bookmark
		testInfo = curCaret.copy()
		try:
			res = testInfo.move(textInfos.UNIT_CHARACTER, -1)
		except Exception:  # noqa: BLE001
			gesture.send()
			return
		if res < 0:
			testInfo.expand(unit)
			delChunk = testInfo.text
		else:
			delChunk = ""
		caretMoved, newInfo = self._hasCaretMoved(oldBookmark)
		if not caretMoved:
			return
		delChunk = delChunk.replace("\r\n", "\n")
		if len(delChunk) > 1:
			speech.speakMessage(delChunk)
		else:
			speech.speakSpelling(delChunk)
		self._caretScriptPostMovedHelper(None, gesture, newInfo)

	def _deleteScriptHelper(self, unit, gesture):
		if not self._gestureReachedApp(gesture):
			super()._deleteScriptHelper(unit, gesture)
			return
		try:
			info = self.makeTextInfo(textInfos.POSITION_CARET)
		except Exception:  # noqa: BLE001
			gesture.send()
			return
		bookmark = info.bookmark
		info.expand(textInfos.UNIT_WORD)
		word = info.text
		_caretMoved, newInfo = self._hasCaretMoved(bookmark, origWord=word)
		self._caretScriptPostMovedHelper(unit, gesture, newInfo)
		braille.handler.handleCaretMove(self)

	def script_caret_changeSelection(self, gesture):
		reached = self._gestureReachedApp(gesture)
		oldInfo = getattr(self, "_wineLastSel", None) if reached else None
		if oldInfo is None:
			try:
				oldInfo = self.makeTextInfo(textInfos.POSITION_SELECTION)
			except Exception:  # noqa: BLE001
				gesture.send()
				return
		gesture.send()
		if isScriptWaiting() or eventHandler.isPendingEvents("gainFocus"):
			return
		try:
			self.reportSelectionChange(oldInfo)
		except Exception:  # noqa: BLE001
			return

	def reportSelectionChange(self, oldTextInfo):
		deadline = time.monotonic() + 0.2
		newInfo = oldTextInfo
		while True:
			api.processPendingEvents(processEventQueue=False)
			newInfo = self.makeTextInfo(textInfos.POSITION_SELECTION)
			if (
				newInfo.compareEndPoints(oldTextInfo, "startToStart") != 0
				or newInfo.compareEndPoints(oldTextInfo, "endToEnd") != 0
			):
				break
			if isScriptWaiting() or eventHandler.isPendingEvents("gainFocus") or time.monotonic() >= deadline:
				break
			time.sleep(0.01)
		self._recordWineEditState()
		self._wineLastSel = newInfo
		self._updateSelectionAnchor(oldTextInfo, newInfo)
		speech.speakSelectionChange(oldTextInfo, newInfo)
		braille.handler.handleCaretMove(self)

	_WIN32_EDIT_CLASSES = frozenset(
		{
			"edit",
			"richedit50w",
			"richedit20w",
			"richedit20a",
			"richedit",
		}
	)

	def _hasWin32EditBacking(self) -> bool:
		return (self._snapshot.get("windowClassName") or "").lower() in self._WIN32_EDIT_CLASSES

	def _get_TextInfo(self):
		if self._snapshot.get("api") == "uia":
			if self._snapshot.get("hasText"):
				return WineUIATextInfo
			if self._hasWin32EditBacking():
				return WineOffsetsTextInfo
			return NVDAObjectTextInfo
		return WineOffsetsTextInfo

	def _get_value(self) -> str | None:
		# Editable controls read content through TextInfo rather than repeating value in speech.
		if (
			self._snapshot.get("api") == "uia"
			and not self._snapshot.get("hasText")
			and not self._hasWin32EditBacking()
		):
			return super()._get_value()
		return None


class WineDialog(Dialog):
	"""Win32 #32770 / UIA dialog overlay using NVDA's Dialog.getDialogText."""


class WineProgressBar(ProgressBar):
	"""Progress bar overlay announcing percentage updates."""


class WineMenuItem(NVDAObject):
	"""Win32 menu item overlay."""

	def _get_isPresentableFocusAncestor(self) -> bool:
		return False

	def _get_container(self):
		return None


class WineTrackBar(NVDAObject):
	"""Win32 trackbar overlay syncing valueChange when Wine omits NotifyWinEvent."""

	_NAV_GESTURES = (
		"kb:leftArrow",
		"kb:rightArrow",
		"kb:upArrow",
		"kb:downArrow",
		"kb:pageUp",
		"kb:pageDown",
		"kb:home",
		"kb:end",
	)

	def initOverlayClass(self) -> None:
		for g in self._NAV_GESTURES:
			self.bindGesture(g, "trackbarMove")

	def script_trackbarMove(self, gesture) -> None:
		oldVal = self.value
		gesture.send()
		deadline = time.monotonic() + 0.15
		while time.monotonic() < deadline:
			api.processPendingEvents(processEventQueue=False)
			if eventHandler.isPendingEvents("valueChange", self) or eventHandler.isPendingEvents("gainFocus"):
				return
			snap = manager.getObjectProps(self.sessionId, self.objectId)
			if isinstance(snap, dict) and snap.get("value") != oldVal:
				self._applySnapshot(snap)
				self.event_valueChange()
				return
			time.sleep(0.015)


class WineComboBox(NVDAObject):
	"""Win32 ComboBox overlay syncing valueChange and stateChange when Wine omits WinEvents."""

	_NAV_GESTURES = (
		"kb:upArrow",
		"kb:downArrow",
		"kb:leftArrow",
		"kb:rightArrow",
		"kb:pageUp",
		"kb:pageDown",
		"kb:home",
		"kb:end",
		"kb:alt+downArrow",
		"kb:alt+upArrow",
		"kb:f4",
		"kb:escape",
		"kb:enter",
	)

	def initOverlayClass(self) -> None:
		for g in self._NAV_GESTURES:
			self.bindGesture(g, "comboMove")

	def script_comboMove(self, gesture) -> None:
		oldVal = self.value
		oldExpanded = controlTypes.State.EXPANDED in self.states
		gesture.send()
		keyName = getattr(gesture, "mainKeyName", "")
		if not oldExpanded and keyName in ("enter", "numpadEnter", "escape"):
			return
		deadline = time.monotonic() + 0.18
		while time.monotonic() < deadline:
			api.processPendingEvents(processEventQueue=False)
			if eventHandler.isPendingEvents("gainFocus"):
				return
			valPending = eventHandler.isPendingEvents("valueChange", self)
			statePending = eventHandler.isPendingEvents("stateChange", self)
			snap = manager.getObjectProps(self.sessionId, self.objectId)
			if isinstance(snap, dict):
				newVal = snap.get("value")
				newExpanded = "EXPANDED" in (snap.get("states") or ())
				valChanged = newVal != oldVal
				expChanged = newExpanded != oldExpanded
				if valChanged or expChanged:
					self._applySnapshot(snap)
					if expChanged and not statePending:
						self.event_stateChange()
					if valChanged and not valPending:
						self.event_valueChange()
					return
			time.sleep(0.015)


class WineComctlItem(NVDAObject):
	"""Win32 SysListView32/SysTreeView32 item overlay syncing item moves when Wine omits WinEvents."""

	_NAV_GESTURES = (
		"kb:upArrow",
		"kb:downArrow",
		"kb:leftArrow",
		"kb:rightArrow",
		"kb:home",
		"kb:end",
		"kb:pageUp",
		"kb:pageDown",
	)

	def initOverlayClass(self) -> None:
		for g in self._NAV_GESTURES:
			self.bindGesture(g, "comctlNav")

	def script_comctlNav(self, gesture) -> None:
		oldId = self.objectId
		oldStates = set(self._snapshot.get("states") or ())
		gesture.send()
		deadline = time.monotonic() + 0.15
		while time.monotonic() < deadline:
			api.processPendingEvents(processEventQueue=False)
			if eventHandler.isPendingEvents("gainFocus"):
				return
			snap = manager.getFocusedSnapshot(self.sessionId)
			if isinstance(snap, dict):
				newId = snap.get("id")
				if isinstance(newId, str) and newId and newId != oldId:
					obj = manager.objectFromSnapshot(self.sessionId, snap)
					if obj is not None:
						eventHandler.queueEvent("gainFocus", obj)
					return
				newStates = set(snap.get("states") or ())
				if newId == oldId and newStates != oldStates:
					self._applySnapshot(snap)
					if not eventHandler.isPendingEvents("stateChange", self):
						eventHandler.queueEvent("stateChange", self)
					return
			time.sleep(0.015)


def applyControlOverlays(obj: Any, clsList: list[type[NVDAObject]]) -> None:
	snap = getattr(obj, "_snapshot", None) or {}
	clsName = (snap.get("windowClassName") or "").lower()
	roleName = snap.get("role") or ""

	if roleName == "EDITABLETEXT" or clsName in (
		"edit",
		"richedit50w",
		"richedit20w",
		"richedit20a",
		"richedit",
	):
		clsList.append(WineEditableText)
	elif roleName == "DIALOG" or clsName == "#32770":
		clsList.append(WineDialog)
	elif roleName == "PROGRESSBAR" or clsName == "msctls_progress32":
		clsList.append(WineProgressBar)
	elif clsName == "msctls_trackbar32" and snap.get("api") != "uia":
		clsList.append(WineTrackBar)
	elif clsName == "combobox" and snap.get("api") != "uia":
		clsList.append(WineComboBox)
	elif (
		clsName in ("syslistview32", "systreeview32", "listbox")
		and roleName in ("TABLEROW", "LISTITEM", "TREEVIEWITEM")
		and snap.get("api") != "uia"
	):
		clsList.append(WineComctlItem)
	elif roleName in (
		"MENUITEM",
		"CHECKMENUITEM",
		"RADIOMENUITEM",
	) or (
		getattr(obj, "role", None)
		in (
			controlTypes.Role.MENUITEM,
			controlTypes.Role.CHECKMENUITEM,
			controlTypes.Role.RADIOMENUITEM,
		)
	):
		clsList.append(WineMenuItem)
