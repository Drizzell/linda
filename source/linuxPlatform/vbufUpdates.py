"""The thread that applies the engine's update batches to NVDA's buffer storage.

The engine watches every document it rendered and hands out a batch whenever one changes
(linuxPlatform.vbufEngine.next). One thread waits for those batches and queues each on NVDA's event
queue, where the main thread applies it to its buffer's storage, through the buffer's applyUpdate or
linuxPlatform.vbufLib.update, and then calls the buffer's onEngineEvents, which so reads the storage
as already changed. Nothing waits on the browser there: the batch is already rendered. The rest of a
large page replaces the whole document, which costs as much as building it, so this thread builds it
first and the main thread only swaps it in, leaving the old fields to this thread to free. On
Windows the backend applied updates inside the browser and told NVDA through vbufChangeNotify.
"""

import atexit
import threading
import time
from typing import TYPE_CHECKING

import queueHandler
from logHandler import log

from linuxPlatform import vbufEngine, vbufLib

if TYPE_CHECKING:
	from virtualBuffers.atspi import AtSpiBuffer

#: Milliseconds each wait for a batch may take, which bounds how long the thread takes to stop.
WAIT_MS = 500
#: Seconds terminate() waits for the update thread to exit after stopping the engine.
TERMINATE_TIMEOUT = WAIT_MS / 1000 * 4
#: Seconds the rest of a large page, and the end of a document's load, are kept for a buffer not yet
#: registered. Either can come before the thread that rendered the document has built the buffer
#: and registered it; the rest replaces the whole document, so nothing older than it is lost by
#: applying it late, and the end of the load is what the buffer waits for before reading a page
#: that was still loading. Other batches for a document no buffer has are dropped: the buffer's own
#: render is newer than they are.
HOLD_SECONDS = 10.0
#: The events that make a batch worth keeping for a buffer not yet registered.
_HELD_EVENTS = ("complete", "loadComplete")
#: Events whose stream replaces the whole document so an earlier dropped update is already superseded.
_FULL_REPLACE_EVENTS = ("complete", "resync")

_buffers: dict[tuple[str, str], "AtSpiBuffer"] = {}
#: The rest of each large page that came before its buffer registered, with when it came.
_held: dict[tuple[str, str], list[tuple[float, object]]] = {}
#: When an incremental stream batch arrived for (busName, docPath) before its buffer registered and
#: had to be dropped; register() asks the engine for a resync when recent.
_dropped: dict[tuple[str, str], float] = {}
#: Batches whose buffer registered after they came, for the thread to apply before it waits again.
_ready: list[object] = []
#: Storage handles holding a document's old fields, swapped out on the main thread, to free here.
_spent: list[int] = []
#: Minimum seconds between automatic resync requests for the same document.
RESYNC_COOLDOWN_SECONDS = 1.0
#: Last time.monotonic() when a resync was requested for (busName, docPath).
_lastResync: dict[tuple[str, str], float] = {}
#: Held while a batch is applied, so that once unregister returns no update touches that buffer.
_lock = threading.Lock()
_thread: threading.Thread | None = None
_stop = threading.Event()
_atexitRegistered = False


def _engineNext():
	"""The engine's next, or None for an engine that cannot watch documents."""
	nextBatch = getattr(vbufEngine, "next", None)
	return nextBatch if callable(nextBatch) else None


def register(buffer: "AtSpiBuffer") -> None:
	"""Apply the engine's updates for buffer's document to its storage from now on.

	The buffer needs busName, docPath and VBufHandle, and is told of each batch through
	onEngineEvents(events, info) on the main thread, after the batch is in its storage.
	"""
	key = (buffer.busName, buffer.docPath)
	now = time.monotonic()
	needResync = False
	with _lock:
		_buffers[key] = buffer
		held = _held.pop(key, ())
		_ready.extend(batch for _came, batch in held)
		droppedAt = _dropped.pop(key, None)
		if droppedAt is not None and now - droppedAt <= HOLD_SECONDS:
			# Only a replacement that came after the last update dropped has it: one before it, as the
			# rest of a large page followed by the changes made while it was walked, is older.
			hasFullReplacement = any(
				came > droppedAt and any(event in batch.events for event in _FULL_REPLACE_EVENTS)
				for came, batch in held
			)
			needResync = not hasFullReplacement
	_start()
	if needResync:
		_requestResync(buffer.busName, buffer.docPath)


def unregister(buffer: "AtSpiBuffer") -> None:
	"""Stop applying updates to buffer. Call it before the buffer's storage is destroyed: once it
	returns, no update is being applied to that storage, and none will be."""
	key = (buffer.busName, buffer.docPath)
	with _lock:
		if _buffers.get(key) is buffer:
			del _buffers[key]
		_lastResync.pop(key, None)
		_dropped.pop(key, None)
		held = _held.pop(key, ())
	for _came, batch in held:
		if batch.stream is not None:
			try:
				_release(batch.stream)
			except Exception:
				log.exception("Could not free a held update stream")


def _start() -> None:
	global _thread, _stop, _atexitRegistered
	nextBatch = _engineNext()
	if nextBatch is None:
		return
	with _lock:
		if _thread is not None and _thread.is_alive():
			return
		stop = threading.Event()
		_stop = stop
		_thread = threading.Thread(
			name=f"{__name__}.updates",
			target=_run,
			args=(nextBatch, stop),
			daemon=True,
		)
		_thread.start()
		if not _atexitRegistered:
			atexit.register(terminate)
			_atexitRegistered = True


def terminate(timeout: float | None = None) -> None:
	"""Stop the thread and the engine's watching, as NVDA exits."""
	global _thread
	joinTimeout = TERMINATE_TIMEOUT if timeout is None else max(0.0, timeout)
	with _lock:
		_stop.set()
		thread = _thread
		_thread = None
		_buffers.clear()
		_lastResync.clear()
		_dropped.clear()
		pendingBatches = [batch for entries in _held.values() for _came, batch in entries]
		_held.clear()
		pendingBatches.extend(_ready)
		_ready.clear()
	shutdown = getattr(vbufEngine, "shutdown", None)
	if callable(shutdown):
		try:
			shutdown()
		except Exception:
			log.exception("The engine did not shut down")
	if thread is not None and thread is not threading.current_thread():
		thread.join(timeout=joinTimeout)
		if thread.is_alive():
			log.debugWarning("The update thread is still waiting on the engine")
	for batch in pendingBatches:
		if batch.stream is not None:
			try:
				_release(batch.stream)
			except Exception:
				log.exception("Could not free a pending update stream")
	_freeSpent()


def _release(stream, *, onMainThread: bool = False) -> None:
	"""Free stream and the storage built from it, which holds the old fields once update took the
	new. On the main thread that storage is left to the update thread, as freeing a whole document
	takes as long as building one."""
	replacement = getattr(stream, "replacement", None)
	stream.replacement = None
	try:
		stream.free()
	finally:
		if replacement is not None:
			deferred = False
			if onMainThread:
				with _lock:
					if _thread is not None and _thread.is_alive() and not _stop.is_set():
						_spent.append(replacement[0])
						deferred = True
			if not deferred:
				vbufLib.destroy(replacement[0])


def _freeSpent() -> None:
	with _lock:
		spent = _spent[:]
		_spent.clear()
	for handle in spent:
		try:
			vbufLib.destroy(handle)
		except Exception:
			log.exception("Could not free spent virtual buffer storage")


def _drainReady(stop: threading.Event | None) -> bool:
	"""Apply all held batches promoted to _ready by register(), in FIFO order.
	Returns False if stop was set while draining."""
	while True:
		with _lock:
			if stop is not None and stop.is_set():
				return False
			if not _ready:
				return True
			ready = _ready[:]
			_ready.clear()
		for index, pending in enumerate(ready):
			if stop is not None and stop.is_set():
				for leftover in ready[index:]:
					if leftover.stream is not None:
						try:
							_release(leftover.stream)
						except Exception:
							log.exception("Could not free a pending update stream")
				return False
			try:
				_apply(pending, hold=False, stop=stop)
			except Exception:
				log.exception("An update from the engine could not be applied")


def _run(nextBatch, stop: threading.Event) -> None:
	while not stop.is_set():
		_freeSpent()
		if not _drainReady(stop):
			return
		try:
			batch = nextBatch(WAIT_MS)
		except Exception:
			log.exception("The engine's updates stopped")
			return
		if batch is None:
			continue
		if stop.is_set():
			if batch.stream is not None:
				try:
					_release(batch.stream)
				except Exception:
					log.exception("Could not free a pending update stream")
			return
		try:
			vbufEngine.logTransport(log, batch.busName, batch.info)
		except Exception:
			log.exception("Could not log engine transport info")
		if not _drainReady(stop):
			if batch.stream is not None:
				try:
					_release(batch.stream)
				except Exception:
					log.exception("Could not free a pending update stream")
			return
		try:
			_apply(batch, stop=stop)
		except Exception:
			log.exception("An update from the engine could not be applied")


def _dropExpiredHeld(now: float) -> list[object]:
	"""Remove batches held longer than HOLD_SECONDS and return them to release outside _lock.
	Call it holding _lock."""
	expired: list[object] = []
	for key in list(_held):
		kept = []
		for came, batch in _held[key]:
			if now - came <= HOLD_SECONDS:
				kept.append((came, batch))
			else:
				expired.append(batch)
		if kept:
			_held[key] = kept
		else:
			del _held[key]
	for key in list(_dropped):
		if now - _dropped[key] > HOLD_SECONDS:
			del _dropped[key]
	return expired


def _apply(batch, *, hold: bool = True, stop: threading.Event | None = None) -> None:
	kept = False
	expired: list[object] = []
	try:
		while True:
			ready: list[object] = []
			with _lock:
				if stop is not None and stop.is_set():
					return
				# If register() promoted held batches to _ready while this newer batch waited to enter
				# _apply, apply those earlier held batches first to preserve strict FIFO order.
				if hold and _ready:
					ready = _ready[:]
					_ready.clear()
				else:
					key = (batch.busName, batch.docPath)
					buffer = _buffers.get(key)
					if buffer is None:
						now = time.monotonic()
						expired = _dropExpiredHeld(now)
						if hold and any(event in batch.events for event in _HELD_EVENTS):
							_held.setdefault(key, []).append((now, batch))
							kept = True
						elif hold and batch.stream is not None:
							_dropped[key] = now
						return
					break
			for index, pending in enumerate(ready):
				if stop is not None and stop.is_set():
					for leftover in ready[index:]:
						if leftover.stream is not None:
							try:
								_release(leftover.stream)
							except Exception:
								log.exception("Could not free a pending update stream")
					return
				try:
					_apply(pending, hold=False, stop=stop)
				except Exception:
					log.exception("An update from the engine could not be applied")
		if batch.stream is not None and any(
			event in batch.events for event in ("complete", "loadComplete", "urlChanged", "resync")
		):
			# The rest of a large page, or a whole document walked again on loadComplete, SPA route
			# change, or resync: built here, not on the main thread.
			batch.stream.replacement = vbufLib.buildReplacement(batch.stream)
		if stop is not None and stop.is_set():
			return
		log.debug(f"Update for {batch.busName} {batch.docPath}: {batch.events} {batch.info}")
		queueHandler.queueFunction(queueHandler.eventQueue, _applyToBuffer, buffer, batch)
		kept = True
	finally:
		for old in expired:
			if old.stream is not None:
				try:
					_release(old.stream)
				except Exception:
					log.exception("Could not free an expired update stream")
		if batch.stream is not None and not kept:
			_release(batch.stream)


def _requestResync(busName: str, docPath: str) -> None:
	"""Ask the engine for a full replacement stream when an incremental update batch did not apply."""
	resync = getattr(vbufEngine, "resync", None)
	if not callable(resync):
		return
	key = (busName, docPath)
	now = time.monotonic()
	with _lock:
		if key not in _buffers:
			return
		last = _lastResync.get(key)
		if last is not None and now - last < RESYNC_COOLDOWN_SECONDS:
			return
		_lastResync[key] = now
	try:
		resync(busName, docPath)
	except Exception:
		log.exception("Could not request virtual buffer resync")


def _applyToBuffer(buffer: "AtSpiBuffer", batch) -> None:
	"""On the main thread, in the order the batches came: apply batch to buffer's storage, then tell
	the buffer. NVDA keeps positions in a buffer outside its storage, say all's among them, and only
	the main thread can keep them on their text while the storage changes under them."""
	try:
		with _lock:
			registered = _buffers.get((batch.busName, batch.docPath)) is buffer
		if not registered:
			return
		if batch.stream is not None and buffer.VBufHandle:
			applyUpdate = getattr(buffer, "applyUpdate", None)
			if applyUpdate is not None:
				applied = applyUpdate(batch.stream)
			else:
				applied = vbufLib.update(buffer.VBufHandle, batch.stream)
			if not applied:
				log.debugWarning(
					f"Update for {batch.busName} {batch.docPath} not wholly applied: {batch.info}",
				)
				if "resync" not in batch.events:
					_requestResync(batch.busName, batch.docPath)
	finally:
		if batch.stream is not None:
			_release(batch.stream, onMainThread=True)
	onEngineEvents = getattr(buffer, "onEngineEvents", None)
	if onEngineEvents is not None:
		onEngineEvents(batch.events, batch.info)
