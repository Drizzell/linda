"""NVDA Controller Client v1-v3 dispatcher for Wine bridge sessions.

Handles ``controller.*`` RPC requests from Wine PE clients (both shim DLLs and
``linda_ncalrpc_host``) and dispatches speech/braille actions onto
``queueHandler.eventQueue``, matching upstream ``NVDAHelper/__init__.py`` semantics.
"""

from __future__ import annotations

import os
import queue
import sys
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from logHandler import log

from . import protocol

if TYPE_CHECKING:
	from .server import RespondCallback, WineBridgeServer, WineSession

# SystemErrorCodes constants matching source/winAPI/constants.py
_ERROR_SUCCESS = 0x0
_ERROR_ACCESS_DENIED = 0x5
_ERROR_INVALID_PARAMETER = 0x57
_ERROR_CANCELLED = 0x4C7

_METHODS = (
	"controller.testIfRunning",
	"controller.speakText",
	"controller.cancelSpeech",
	"controller.brailleMessage",
	"controller.speakSsml",
	"controller.isSpeaking",
	"controller.getProcessId",
)

_lock = threading.Lock()
_initialized = False
_boundServer: WineBridgeServer | None = None
_terminated = threading.Event()
_lifecycleGen = 0
_activeMarkQueues: set[queue.SimpleQueue[str | bool | None]] = set()
_activeWorkers: set[threading.Thread] = set()
_activeDoneOnlyCmds: dict[Any, Any] = {}
_activeSyncCalls: dict[int, dict[str, Any]] = {}
_pendingAbortedIndexSets: list[set[int]] = []
_postSyncCallbacks: list[Callable[[], None]] = []


def hasActiveSyncSsml() -> bool:
	"""Return True while at least one synchronous ``controller.speakSsml`` call is active."""
	with _lock:
		return bool(_activeSyncCalls)


def runAfterSyncSsml(callback: Callable[[], None]) -> bool:
	"""Defer *callback* until active synchronous ``speakSsml`` calls finish.

	Returns ``True`` if deferred, or ``False`` if no synchronous call is active.
	"""
	with _lock:
		if not _activeSyncCalls or _terminated.is_set():
			return False
		_postSyncCallbacks.append(callback)
		return True


def _isSleepFull() -> bool:
	try:
		import api
		import baseObject

		focus = api.getFocusObject()
		if focus is None:
			return False
		sleepFull = getattr(focus, "SLEEP_FULL", baseObject.ScriptableObject.SLEEP_FULL)
		return getattr(focus, "sleepMode", None) == sleepFull
	except Exception:  # noqa: BLE001
		return False


def _speechWillSkipForMode(speechMod: Any) -> bool:
	"""Return True if speech.speak() will return early without invoking SpeechManager."""
	try:
		state = speechMod.getState()
	except Exception:  # noqa: BLE001
		return False
	mode = getattr(state, "speechMode", None)
	if mode in (speechMod.SpeechMode.off, speechMod.SpeechMode.beeps):
		return True
	if mode == speechMod.SpeechMode.onDemand:
		try:
			import inputCore
			from scriptHandler import getCurrentScript
			from speech.sayAll import SayAllHandler

			if inputCore.manager is None:
				return True
			script = getCurrentScript()
			active = (
				(script and getattr(script, "speakOnDemand", False))
				or inputCore.manager.isInputHelpActive
				or (SayAllHandler.isRunning() and SayAllHandler.startedFromScript)
			)
			return not active
		except Exception:  # noqa: BLE001
			return True
	return False


def _synthSupportsCompletion(synthDriverHandlerMod: Any) -> tuple[bool, bool]:
	"""Return ``(supportsCompletion, supportsIndexReached)`` for the active synth."""
	getSynth = getattr(synthDriverHandlerMod, "getSynth", None)
	if getSynth is None:
		return (True, False)
	try:
		synth = getSynth()
	except Exception:  # noqa: BLE001
		return (False, False)
	if synth is None:
		return (False, False)
	notifs = getattr(synth, "supportedNotifications", None)
	if notifs is None:
		return (False, False)
	doneNotif = getattr(synthDriverHandlerMod, "synthDoneSpeaking", None)
	idxNotif = getattr(synthDriverHandlerMod, "synthIndexReached", None)
	hasDone = doneNotif is not None and doneNotif in notifs
	hasIdx = idxNotif is not None and idxNotif in notifs
	return (hasDone or hasIdx, hasIdx)


def _respondDisconnected(respond: RespondCallback) -> None:
	respond(False, None, protocol.ERR_DISCONNECTED, "Server stopping")


def _handleTestIfRunning(
	session: WineSession,
	method: str,
	params: dict[str, Any],
	respond: RespondCallback,
) -> None:
	if _terminated.is_set():
		_respondDisconnected(respond)
		return
	respond(True, {"running": True, "status": _ERROR_SUCCESS}, 0, "")


def _handleSpeakText(
	session: WineSession,
	method: str,
	params: dict[str, Any],
	respond: RespondCallback,
) -> None:
	if _terminated.is_set():
		_respondDisconnected(respond)
		return
	text = params.get("text")
	if not isinstance(text, str):
		respond(True, {"status": _ERROR_INVALID_PARAMETER}, 0, "")
		return
	if _isSleepFull():
		respond(True, {"status": -1}, 0, "")
		return
	import queueHandler
	import speech

	with _lock:
		if _terminated.is_set():
			_respondDisconnected(respond)
			return
		callGen = _lifecycleGen

	def runSpeakText() -> None:
		with _lock:
			if _terminated.is_set() or callGen != _lifecycleGen:
				return
		import synthDriverHandler

		try:
			speechMode = getattr(speech.getState(), "speechMode", None)
		except Exception:  # noqa: BLE001
			speechMode = None
		if speechMode == speech.SpeechMode.beeps or _synthSupportsCompletion(synthDriverHandler)[0]:
			speech.speakText(text)

	queueHandler.queueFunction(queueHandler.eventQueue, runSpeakText)
	respond(True, {"status": _ERROR_SUCCESS}, 0, "")


def _handleCancelSpeech(
	session: WineSession,
	method: str,
	params: dict[str, Any],
	respond: RespondCallback,
) -> None:
	if _terminated.is_set():
		_respondDisconnected(respond)
		return
	if _isSleepFull():
		respond(True, {"status": -1}, 0, "")
		return
	import queueHandler
	import speech

	queueHandler.queueFunction(queueHandler.eventQueue, speech.cancelSpeech, _immediate=True)
	respond(True, {"status": _ERROR_SUCCESS}, 0, "")


def _handleBrailleMessage(
	session: WineSession,
	method: str,
	params: dict[str, Any],
	respond: RespondCallback,
) -> None:
	if _terminated.is_set():
		_respondDisconnected(respond)
		return
	text = params.get("text")
	if text is None and "message" in params:
		text = params.get("message")
	if not isinstance(text, str):
		respond(True, {"status": _ERROR_INVALID_PARAMETER}, 0, "")
		return
	if _isSleepFull():
		respond(True, {"status": -1}, 0, "")
		return
	import config

	if config.conf["braille"]["reportLiveRegions"]:
		import braille
		import queueHandler

		if braille.handler is not None:
			queueHandler.queueFunction(queueHandler.eventQueue, braille.handler.message, text)
	respond(True, {"status": _ERROR_SUCCESS}, 0, "")


def _handleIsSpeaking(
	session: WineSession,
	method: str,
	params: dict[str, Any],
	respond: RespondCallback,
) -> None:
	if _terminated.is_set():
		_respondDisconnected(respond)
		return
	import speech

	try:
		speaking = bool(speech.isSpeaking())
	except Exception:  # noqa: BLE001
		speaking = False
	respond(True, {"isSpeaking": speaking, "status": _ERROR_SUCCESS}, 0, "")


def _handleGetProcessId(
	session: WineSession,
	method: str,
	params: dict[str, Any],
	respond: RespondCallback,
) -> None:
	if _terminated.is_set():
		_respondDisconnected(respond)
		return
	respond(True, {"pid": os.getpid(), "status": _ERROR_SUCCESS}, 0, "")


def _parseSsmlParams(params: dict[str, Any]) -> tuple[str, Any, Any, bool, Any] | None:
	from characterProcessing import SymbolLevel
	from speech.priorities import SpeechPriority

	ssml = params.get("ssml")
	symbolLevelRaw = params.get("symbolLevel", SymbolLevel.UNCHANGED.value)
	priorityRaw = params.get("priority", SpeechPriority.NORMAL.value)
	asynchronous = params.get("asynchronous", True)
	callId = params.get("callId")

	if not isinstance(ssml, str):
		return None
	if isinstance(symbolLevelRaw, bool) or not isinstance(symbolLevelRaw, int):
		return None
	if isinstance(priorityRaw, bool) or not isinstance(priorityRaw, int):
		return None
	if not isinstance(asynchronous, bool):
		return None
	try:
		symbolLevel = SymbolLevel(symbolLevelRaw)
		priority = SpeechPriority(priorityRaw)
	except ValueError:
		return None
	return (ssml, symbolLevel, priority, asynchronous, callId)


def _finishDoneOnlyUtterance(doneSynth: Any) -> None:
	import speech
	import synthDriverHandler

	getSynth = getattr(synthDriverHandler, "getSynth", None)
	if getSynth is not None and doneSynth is not None and getSynth() is not doneSynth:
		return
	supportsCompletion, supportsIndex = _synthSupportsCompletion(synthDriverHandler)
	if not supportsCompletion or supportsIndex:
		return
	with _lock:
		activeCmds = dict(_activeDoneOnlyCmds)
	if not activeCmds:
		return
	mgr = getattr(speech, "_manager", None)
	indexesSpeaking = getattr(mgr, "_indexesSpeaking", None)
	indexesToCallbacks = getattr(mgr, "_indexesToCallbacks", None)
	handleIndex = getattr(mgr, "_handleIndex", None)
	if isinstance(indexesSpeaking, list) and isinstance(indexesToCallbacks, dict) and callable(handleIndex):
		matching = [idx for idx in indexesSpeaking if indexesToCallbacks.get(idx) in activeCmds]
		if matching:
			handleIndex(matching[-1])
		elif indexesSpeaking:
			handleIndex(indexesSpeaking[-1])
		return
	for signalFn in activeCmds.values():
		signalFn()


def _getPreSpeechCanceledAction(speechMod: Any) -> Any:
	try:
		from speech.extensions import pre_speechCanceled

		return pre_speechCanceled
	except Exception:  # noqa: BLE001
		return getattr(speechMod, "pre_speechCanceled", None)


def _isSpeakPauseCancel(speechMod: Any) -> bool:
	"""Return True when ``cancelSpeech()`` was called directly by ``speech.speak()`` to clear pause."""
	try:
		getframe = sys._getframe
	except AttributeError:
		return False
	cancelCodes: set[Any] = set()
	speakCodes: set[Any] = set()
	for mod in (speechMod, sys.modules.get("speech.speech")):
		if mod is None:
			continue
		for attrName, codeSet in (("cancelSpeech", cancelCodes), ("speak", speakCodes)):
			fn = getattr(mod, attrName, None)
			while fn is not None:
				code = getattr(fn, "__code__", None)
				if code is not None:
					codeSet.add(code)
				fn = getattr(fn, "__wrapped__", None)
	if not cancelCodes or not speakCodes:
		return False
	frame = getframe(1)
	while frame is not None:
		if frame.f_code in cancelCodes:
			caller = frame.f_back
			while caller is not None and caller.f_code in cancelCodes:
				caller = caller.f_back
			return caller is not None and caller.f_code in speakCodes
		frame = frame.f_back
	return False


def _cleanupAbortedSpeechManager() -> None:
	import speech
	import synthDriverHandler

	getSynth = getattr(synthDriverHandler, "getSynth", None)
	try:
		currentSynth = getSynth() if getSynth is not None else None
	except Exception:  # noqa: BLE001
		currentSynth = None

	toAbort: list[Any] = []
	abortedSets: list[set[int]] = []
	with _lock:
		for cs in _activeSyncCalls.values():
			speakingSynth = cs["speakingSynth"]
			if speakingSynth is not None and speakingSynth is not currentSynth and not cs["aborted"]:
				cs["aborted"] = True
				abortedSets.append(set(cs["ourAllIndexes"]))
				abortFn = cs.get("abort")
				if abortFn is not None:
					toAbort.append(abortFn)
		if _pendingAbortedIndexSets:
			abortedSets.extend(_pendingAbortedIndexSets)
			_pendingAbortedIndexSets.clear()

	for abortFn in toAbort:
		abortFn(queueCleanup=False)

	allAbortedIndexes: set[int] = set()
	for idxSet in abortedSets:
		allAbortedIndexes.update(idxSet)
	if not allAbortedIndexes:
		return

	mgr = getattr(speech, "_manager", None)
	if mgr is None:
		return
	indexesSpeaking = getattr(mgr, "_indexesSpeaking", None)
	indexesToCallbacks = getattr(mgr, "_indexesToCallbacks", None)
	removeCompleted = getattr(mgr, "_removeCompletedFromQueue", None)
	pushNext = getattr(mgr, "_pushNextSpeech", None)
	if not (
		isinstance(indexesSpeaking, list)
		and isinstance(indexesToCallbacks, dict)
		and callable(removeCompleted)
		and callable(pushNext)
	):
		return

	ourSpeaking = [idx for idx in list(indexesSpeaking) if idx in allAbortedIndexes]
	if ourSpeaking:
		for idx in ourSpeaking:
			try:
				indexesSpeaking.remove(idx)
			except ValueError:
				pass
			indexesToCallbacks.pop(idx, None)
			removeCompleted(idx)

	priQueues = getattr(mgr, "_priQueues", None)
	if isinstance(priQueues, dict):
		from speech.commands import EndUtteranceCommand, IndexCommand

		for priQ in list(priQueues.values()):
			pending = getattr(priQ, "pendingSequences", None)
			if not isinstance(pending, list) or not pending:
				continue
			filtered: list[Any] = []
			skipEndUtterance = False
			for seq in pending:
				if (
					skipEndUtterance
					and isinstance(seq, list)
					and seq
					and isinstance(seq[0], EndUtteranceCommand)
				):
					skipEndUtterance = False
					continue
				skipEndUtterance = False
				lastCmd = seq[-1] if isinstance(seq, list) and seq else None
				if isinstance(lastCmd, IndexCommand) and lastCmd.index in allAbortedIndexes:
					skipEndUtterance = True
					continue
				filtered.append(seq)
			if len(filtered) != len(pending):
				priQ.pendingSequences[:] = filtered

	for idx in allAbortedIndexes:
		indexesToCallbacks.pop(idx, None)

	curPriQ = getattr(mgr, "_curPriQueue", None)
	if curPriQ is not None and not getattr(curPriQ, "pendingSequences", None):
		mgr._curPriQueue = None

	if not indexesSpeaking and _synthSupportsCompletion(synthDriverHandler)[0]:
		pushNext(False)


def _onDoneOnlySynthSpeaking(synth: Any = None) -> None:
	import queueHandler
	import synthDriverHandler

	getSynth = getattr(synthDriverHandler, "getSynth", None)
	if synth is not None and getSynth is not None and synth is not getSynth():
		return
	try:
		queueHandler.queueFunction(queueHandler.eventQueue, _finishDoneOnlyUtterance, synth)
	except Exception:  # noqa: BLE001
		with _lock:
			signalFns = list(_activeDoneOnlyCmds.values())
		for signalFn in signalFns:
			signalFn()


def _drainSyncSsmlMarks(
	session: WineSession,
	respond: RespondCallback,
	markQueue: queue.SimpleQueue[str | bool | None],
	callId: Any,
	onSpeechCanceled: Any,
	preSpeechCanceled: Any,
	onSynthChanged: Any,
	doneCmd: Any,
	checkMidFlightSynth: Any,
	callStateId: int,
) -> None:
	import speech
	import synthDriverHandler

	status = _ERROR_SUCCESS
	try:
		while True:
			if _terminated.is_set() or session.isClosed():
				status = _ERROR_CANCELLED
				break
			try:
				item = markQueue.get(timeout=0.05)
			except queue.Empty:
				checkMidFlightSynth()
				continue
			if item is None:
				break
			if item is False:
				status = _ERROR_CANCELLED
				break
			if isinstance(item, str) and callId is not None:
				session.sendEvent(
					"controller.ssmlMarkReached",
					{"callId": callId, "name": item},
				)
	finally:
		speech.speechCanceled.unregister(onSpeechCanceled)
		if preSpeechCanceled is not None and preSpeechCanceled is not speech.speechCanceled:
			preSpeechCanceled.unregister(onSpeechCanceled)
		synthChanged = getattr(synthDriverHandler, "synthChanged", None)
		if synthChanged is not None:
			synthChanged.unregister(onSynthChanged)
		with _lock:
			_activeDoneOnlyCmds.pop(doneCmd, None)
			if not _activeDoneOnlyCmds:
				synthDriverHandler.synthDoneSpeaking.unregister(_onDoneOnlySynthSpeaking)
			_activeMarkQueues.discard(markQueue)
			_activeWorkers.discard(threading.current_thread())
			_activeSyncCalls.pop(callStateId, None)
			deferred: list[Callable[[], None]] = []
			if not _activeSyncCalls and _postSyncCallbacks and not _terminated.is_set():
				deferred = list(_postSyncCallbacks)
				_postSyncCallbacks.clear()
		if deferred:
			try:
				import queueHandler

				for cb in deferred:
					queueHandler.queueFunction(queueHandler.eventQueue, cb)
			except Exception as exc:  # noqa: BLE001
				log.debugWarning(f"Wine controller post-sync callback queue failed: {exc}")
	if not session.isClosed():
		respond(True, {"status": status}, 0, "")


def _validateSsmlXml(ssml: str) -> None:
	from xml.parsers import expat

	parser = expat.ParserCreate("utf-8")
	parser.Parse(ssml, True)


def _handleSpeakSsml(
	session: WineSession,
	method: str,
	params: dict[str, Any],
	respond: RespondCallback,
) -> None:
	if _terminated.is_set():
		_respondDisconnected(respond)
		return
	if _isSleepFull():
		respond(True, {"status": _ERROR_ACCESS_DENIED}, 0, "")
		return

	parsed = _parseSsmlParams(params)
	if parsed is None:
		respond(True, {"status": _ERROR_INVALID_PARAMETER}, 0, "")
		return
	ssml, symbolLevel, priority, asynchronous, callId = parsed

	import queueHandler
	import speech
	from speech.speech import _getSpeakSsmlSpeech

	if asynchronous:
		try:
			_validateSsmlXml(ssml)
			sequence = _getSpeakSsmlSpeech(ssml, None, None)
		except Exception as exc:  # noqa: BLE001
			log.debugWarning(f"Error parsing SSML: {exc}")
			respond(True, {"status": _ERROR_INVALID_PARAMETER}, 0, "")
			return
		if sequence:
			with _lock:
				if _terminated.is_set():
					_respondDisconnected(respond)
					return
				callGen = _lifecycleGen

			def runAsyncSpeak() -> None:
				with _lock:
					if _terminated.is_set() or callGen != _lifecycleGen:
						return
				import synthDriverHandler

				try:
					speechMode = getattr(speech.getState(), "speechMode", None)
				except Exception:  # noqa: BLE001
					speechMode = None
				if speechMode == speech.SpeechMode.beeps or _synthSupportsCompletion(synthDriverHandler)[0]:
					speech.speak(
						speechSequence=sequence,
						symbolLevel=symbolLevel,
						priority=priority,
					)

			queueHandler.queueFunction(queueHandler.eventQueue, runAsyncSpeak)
		respond(True, {"status": _ERROR_SUCCESS}, 0, "")
		return

	import synthDriverHandler
	from speech.commands import CallbackCommand

	markQueue: queue.SimpleQueue[str | bool | None] = queue.SimpleQueue()
	doneOnce = threading.Event()
	canceledEvent = threading.Event()
	ourCallbacks: set[Any] = set()
	ourAllIndexes: set[int] = set()
	callState: dict[str, Any] = {
		"speakingSynth": None,
		"enteredSpeak": False,
		"inOwnSpeak": False,
		"speakThreadId": None,
		"aborted": False,
		"ourAllIndexes": ourAllIndexes,
		"abort": None,
	}

	def signalDone() -> None:
		if not doneOnce.is_set():
			doneOnce.set()
			markQueue.put_nowait(None)

	def abortForSynthChange(queueCleanup: bool = True) -> None:
		with _lock:
			alreadyAborted = callState["aborted"]
			callState["aborted"] = True
			if not alreadyAborted:
				_pendingAbortedIndexSets.append(set(ourAllIndexes))
		if not doneOnce.is_set():
			doneOnce.set()
			canceledEvent.set()
			markQueue.put_nowait(False)
		if queueCleanup and not alreadyAborted:
			try:
				queueHandler.queueFunction(queueHandler.eventQueue, _cleanupAbortedSpeechManager)
			except Exception as exc:  # noqa: BLE001
				log.debugWarning(f"Wine controller speakSsml cleanup queueFunction failed: {exc}")

	callState["abort"] = abortForSynthChange

	def checkMidFlightSynth() -> None:
		with _lock:
			speakingSynth = callState["speakingSynth"]
		if speakingSynth is None or doneOnce.is_set():
			return
		getSynth = getattr(synthDriverHandler, "getSynth", None)
		if getSynth is not None and getSynth() is not speakingSynth:
			abortForSynthChange()

	def onSynthChanged(synth: Any = None, **_kwargs: Any) -> None:
		with _lock:
			speakingSynth = callState["speakingSynth"]
		if speakingSynth is None or doneOnce.is_set():
			return
		if synth is not speakingSynth:
			abortForSynthChange()

	def onSpeechCanceled() -> None:
		if _isSpeakPauseCancel(speech):
			isOwnSpeak = callState["inOwnSpeak"] and callState["speakThreadId"] == threading.get_ident()
			if isOwnSpeak or not callState["enteredSpeak"]:
				return
		if not canceledEvent.is_set():
			canceledEvent.set()
			markQueue.put_nowait(False)

	def prefixCallback() -> None:
		pass

	def markCallable(name: str) -> None:
		markQueue.put_nowait(name)

	try:
		_validateSsmlXml(ssml)
		sequence = _getSpeakSsmlSpeech(ssml, markCallable, CallbackCommand(prefixCallback))
	except Exception as exc:  # noqa: BLE001
		log.debugWarning(f"Error parsing SSML: {exc}")
		respond(True, {"status": _ERROR_INVALID_PARAMETER}, 0, "")
		return

	if not sequence:
		respond(True, {"status": _ERROR_SUCCESS}, 0, "")
		return

	doneCmd = CallbackCommand(signalDone)
	sequence.append(doneCmd)
	for item in sequence:
		if isinstance(item, CallbackCommand) or hasattr(item, "run"):
			ourCallbacks.add(item)

	preSpeechCanceled = _getPreSpeechCanceledAction(speech)
	callGen = 0

	def runSpeak() -> None:
		try:
			if canceledEvent.is_set():
				return
			with _lock:
				if _terminated.is_set() or callGen != _lifecycleGen:
					return
			try:
				speechMode = getattr(speech.getState(), "speechMode", None)
			except Exception:  # noqa: BLE001
				speechMode = None
			if speechMode == speech.SpeechMode.beeps:
				speech.speak(
					speechSequence=sequence,
					symbolLevel=symbolLevel,
					priority=priority,
				)
				signalDone()
				return
			if _speechWillSkipForMode(speech):
				signalDone()
				return
			supportsCompletion, supportsIndex = _synthSupportsCompletion(synthDriverHandler)
			if not supportsCompletion:
				# Do not call speech.speak() on silence / None synth: it would append
				# IndexCommands to SpeechManager._indexesSpeaking that never complete.
				signalDone()
				return
			getSynth = getattr(synthDriverHandler, "getSynth", None)
			currentSynth = getSynth() if getSynth is not None else None
			with _lock:
				if _terminated.is_set() or callGen != _lifecycleGen or canceledEvent.is_set():
					return
				if not supportsIndex:
					_activeDoneOnlyCmds[doneCmd] = signalDone
					synthDriverHandler.synthDoneSpeaking.register(_onDoneOnlySynthSpeaking)
			callState["speakThreadId"] = threading.get_ident()
			callState["inOwnSpeak"] = True
			callState["enteredSpeak"] = True
			try:
				speech.speak(
					speechSequence=sequence,
					symbolLevel=symbolLevel,
					priority=priority,
				)
			finally:
				callState["inOwnSpeak"] = False
				callState["speakThreadId"] = None
			mgr = getattr(speech, "_manager", None)
			if mgr is not None:
				indexesToCallbacks = getattr(mgr, "_indexesToCallbacks", None)
				if isinstance(indexesToCallbacks, dict):
					matched = {idx for idx, cmd in list(indexesToCallbacks.items()) if cmd in ourCallbacks}
					if doneCmd not in indexesToCallbacks.values():
						signalDone()
						return
					ourAllIndexes.update(matched)
			if currentSynth is not None:
				with _lock:
					if _terminated.is_set() or callGen != _lifecycleGen or canceledEvent.is_set():
						return
					callState["speakingSynth"] = currentSynth
				if getSynth is not None and getSynth() is not currentSynth:
					abortForSynthChange()
		except Exception as exc:  # noqa: BLE001
			log.debugWarning(f"Wine controller speakSsml runSpeak failed: {exc}")
			signalDone()

	worker = threading.Thread(
		target=_drainSyncSsmlMarks,
		args=(
			session,
			respond,
			markQueue,
			callId,
			onSpeechCanceled,
			preSpeechCanceled,
			onSynthChanged,
			doneCmd,
			checkMidFlightSynth,
			id(callState),
		),
		name=f"lindaWineController.ssml.{session.sessionId}",
		daemon=True,
	)
	speech.speechCanceled.register(onSpeechCanceled)
	if preSpeechCanceled is not None and preSpeechCanceled is not speech.speechCanceled:
		preSpeechCanceled.register(onSpeechCanceled)
	synthChanged = getattr(synthDriverHandler, "synthChanged", None)
	if synthChanged is not None:
		synthChanged.register(onSynthChanged)
	with _lock:
		if _terminated.is_set():
			speech.speechCanceled.unregister(onSpeechCanceled)
			if preSpeechCanceled is not None and preSpeechCanceled is not speech.speechCanceled:
				preSpeechCanceled.unregister(onSpeechCanceled)
			if synthChanged is not None:
				synthChanged.unregister(onSynthChanged)
			_respondDisconnected(respond)
			return
		callGen = _lifecycleGen
		_activeMarkQueues.add(markQueue)
		_activeWorkers.add(worker)
		_activeSyncCalls[id(callState)] = callState
		worker.start()

	try:
		queueHandler.queueFunction(queueHandler.eventQueue, runSpeak)
	except Exception as exc:  # noqa: BLE001
		log.debugWarning(f"Wine controller speakSsml queueFunction failed: {exc}")
		signalDone()


_HANDLERS = {
	"controller.testIfRunning": _handleTestIfRunning,
	"controller.speakText": _handleSpeakText,
	"controller.cancelSpeech": _handleCancelSpeech,
	"controller.brailleMessage": _handleBrailleMessage,
	"controller.speakSsml": _handleSpeakSsml,
	"controller.isSpeaking": _handleIsSpeaking,
	"controller.getProcessId": _handleGetProcessId,
}


def initialize(srv: WineBridgeServer | None = None) -> None:
	"""Register ``controller.*`` RPC handlers on ``srv`` or the global Wine server."""
	global _initialized, _boundServer, _lifecycleGen
	while True:
		with _lock:
			if _initialized and _boundServer is srv:
				return
			if not _initialized:
				_terminated.clear()
				_lifecycleGen += 1
				_boundServer = srv
				_initialized = True
				break
		terminate()

	if srv is not None:
		for method, handler in _HANDLERS.items():
			srv.registerRequestHandler(method, handler)
	else:
		from . import server

		for method, handler in _HANDLERS.items():
			server.registerRequestHandler(method, handler)


def prepareStop() -> None:
	"""Reject new requests with ``ERR_DISCONNECTED`` and unblock active sync ``speakSsml`` workers."""
	global _lifecycleGen
	with _lock:
		_terminated.set()
		_lifecycleGen += 1
		queues = list(_activeMarkQueues)
		workers = list(_activeWorkers)

	for q in queues:
		q.put_nowait(False)

	cur = threading.current_thread()
	for worker in workers:
		if worker is not cur:
			worker.join(timeout=1.0)


def terminate() -> None:
	"""Unregister ``controller.*`` handlers and unblock any active synchronous ``speakSsml`` calls."""
	global _initialized, _boundServer, _lifecycleGen
	prepareStop()
	with _lock:
		wasInitialized = _initialized
		bound = _boundServer
		_initialized = False
		_boundServer = None
		_lifecycleGen += 1
		hadDoneOnly = bool(_activeDoneOnlyCmds)
		_activeDoneOnlyCmds.clear()
		_postSyncCallbacks.clear()
		if hadDoneOnly:
			synthDriverHandlerMod = sys.modules.get("synthDriverHandler")
			if synthDriverHandlerMod is not None:
				synthDriverHandlerMod.synthDoneSpeaking.unregister(_onDoneOnlySynthSpeaking)

	if wasInitialized:
		if bound is not None:
			for method in _METHODS:
				bound.unregisterRequestHandler(method)
		else:
			from . import server

			for method in _METHODS:
				server.unregisterRequestHandler(method)
