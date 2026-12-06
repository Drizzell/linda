"""Wine bridge TCP IPC server and Linda CorePump integration.

Listens on 127.0.0.1:<port> with an authenticated hello handshake and writes an
atomic 0600 discovery descriptor at $XDG_RUNTIME_DIR/linda/wine-bridge.json
(overridable via LINDA_WINE_BRIDGE_INFO, bind port via LINDA_WINE_BRIDGE_SOCKET,
and disabled with LINDA_WINE_BRIDGE=off).
"""

from __future__ import annotations

import collections
import hmac
import json
import math
import os
import re
import secrets
import selectors
import socket
import stat
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from logHandler import log

from . import protocol

SWITCH_VARIABLE = "LINDA_WINE_BRIDGE"
INFO_ENV_VARIABLE = "LINDA_WINE_BRIDGE_INFO"
SOCKET_ENV_VARIABLE = "LINDA_WINE_BRIDGE_SOCKET"

AUTH_TIMEOUT = 5.0
STOP_TIMEOUT = 2.0
MAX_CLIENTS = 64
#: Connections not yet past their hello taken at once: any local process can connect, and one holding
#: every slot without saying hello would keep each bridge out until the handshake's time ran out.
MAX_PENDING_CLIENTS = 8
#: The largest hello frame taken, well above a real one's few hundred bytes: a connection not yet
#: known to be a bridge is not given MAX_FRAME_SIZE to fill.
MAX_HELLO_SIZE = 64 * 1024
#: Seconds a shared-memory file the bridge asked for is kept for the update it carries: one that never
#: came, as when the bridge failed to write it, crashed, or the update was dropped, is removed after it.
SHM_MAX_AGE = 120.0
MAX_EVENT_QUEUE = 5000
MAX_WRITE_QUEUE = 1024

URGENT_EVENTS = frozenset(
	{
		"a11y.focus",
		"a11y.foregroundWindow",
		"controller.speakText",
		"controller.cancelSpeech",
		"vbuf.destroy",
	}
)

RespondCallback = Callable[[bool, Any, int, str], bool]
RequestHandler = Callable[["WineSession", str, dict[str, Any], RespondCallback], None]
EventListener = Callable[["WineSession", str, dict[str, Any]], None]
PumpCallback = Callable[[bool], None]


_SHM_TAG_RE = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)


def _safeStr(value: Any) -> str:
	"""Convert any value to str safely even if __str__ raises."""
	try:
		return str(value)
	except Exception:  # noqa: BLE001
		return type(value).__name__


def _sanitizeErrorText(text: str, maxChars: int = 512) -> str:
	"""Bound and UTF-8-sanitize error text so fallback frames always encode cleanly."""
	if len(text) > maxChars:
		text = text[:maxChars] + "..."
	return text.encode("utf-8", errors="replace").decode("utf-8")


def _tokensMatch(candidate: Any, expected: str) -> bool:
	"""Compare auth tokens in constant time without crashing on non-ASCII or surrogates."""
	if not isinstance(candidate, str) or not isinstance(expected, str):
		return False
	try:
		return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))
	except UnicodeEncodeError:
		return False


def _runtimeDir() -> str:
	path = os.environ.get("XDG_RUNTIME_DIR", "")
	if os.path.isabs(path):
		return path
	cacheHome = os.environ.get("XDG_CACHE_HOME", "")
	if not os.path.isabs(cacheHome):
		cacheHome = os.path.join(os.path.expanduser("~"), ".cache")
	fallback = os.path.join(cacheHome, "linda-runtime")
	os.makedirs(fallback, mode=0o700, exist_ok=True)
	return fallback


def _checkPrivateDirectory(path: str) -> None:
	info = os.lstat(path)
	if info.st_uid != os.getuid() or not stat.S_ISDIR(info.st_mode) or (info.st_mode & 0o077):
		raise PermissionError(f"{path} is not a private 0700 directory owned by this user")


def lindaRuntimeDir() -> str:
	path = os.path.join(_runtimeDir(), "linda")
	os.makedirs(path, mode=0o700, exist_ok=True)
	info = os.lstat(path)
	if info.st_uid == os.getuid() and stat.S_ISDIR(info.st_mode) and (info.st_mode & 0o077):
		os.chmod(path, 0o700)
	_checkPrivateDirectory(path)
	return path


def resolveInfoPath(explicitPath: str | None = None) -> tuple[str, bool]:
	"""Return (discovery_file_path, require_private_parent_dir)."""
	override = explicitPath if explicitPath else os.environ.get(INFO_ENV_VARIABLE, "").strip()
	if override:
		return os.path.abspath(override), False
	return os.path.join(lindaRuntimeDir(), "wine-bridge.json"), True


def parseBindOverride(spec: str | None = None) -> tuple[str, int]:
	raw = spec if spec is not None else os.environ.get(SOCKET_ENV_VARIABLE, "").strip()
	if not raw:
		return ("127.0.0.1", 0)
	if ":" in raw:
		host, portStr = raw.rsplit(":", 1)
		if host not in ("127.0.0.1", "localhost"):
			raise ValueError(f"{SOCKET_ENV_VARIABLE} must bind loopback only, got {host!r}")
	else:
		portStr = raw
	port = int(portStr)
	if port < 0 or port > 65535:
		raise ValueError(f"Invalid port in {SOCKET_ENV_VARIABLE}: {port}")
	return ("127.0.0.1", port)


def _defaultRequestPump(immediate: bool = False) -> None:
	core = sys.modules.get("core")
	if core is None:
		return
	if getattr(core, "_hasShutdownBeenTriggered", False) or getattr(core, "_pump", None) is None:
		return
	try:
		core.requestPump(immediate=immediate)
	except RuntimeError:
		pass


def _isShuttingDown() -> bool:
	core = sys.modules.get("core")
	if core is None:
		return False
	return bool(getattr(core, "_hasShutdownBeenTriggered", False))


@dataclass
class _PendingCall:
	event: threading.Event
	done: bool = False
	ok: bool = False
	result: Any = None
	errorCode: int = 0
	errorMessage: str = ""


class WineSession:
	"""Represents one authenticated Wine client TCP connection."""

	def __init__(self, server: WineBridgeServer, sock: socket.socket, sessionId: int) -> None:
		self.server = server
		self.sessionId = sessionId
		self._sock = sock
		self.prefixId = ""
		self.arch = ""
		self.winePid = 0
		self.exeName = ""
		self.desktopNamespace = ""

		self._stateLock = threading.Lock()
		self._closed = False
		self._nextRequestId = 1
		self._pendingCalls: dict[int, _PendingCall] = {}

		self._writeQueue: collections.deque[bytes | None] = collections.deque()
		self._writeCond = threading.Condition()

		self.readerThread = threading.Thread(
			target=self._readLoop,
			name=f"lindaWineBridge.read.{sessionId}",
			daemon=True,
		)
		self.writerThread = threading.Thread(
			target=self._writeLoop,
			name=f"lindaWineBridge.write.{sessionId}",
			daemon=True,
		)

	def start(self) -> None:
		self.readerThread.start()

	def _startWriter(self) -> None:
		with self._stateLock:
			if self._closed:
				return
			self.writerThread.start()

	def isClosed(self) -> bool:
		with self._stateLock:
			return self._closed

	def sendFrameBytes(self, data: bytes) -> bool:
		with self._writeCond:
			if self._closed or len(self._writeQueue) >= MAX_WRITE_QUEUE:
				return False
			self._writeQueue.append(data)
			self._writeCond.notify()
			return True

	def sendResponse(self, requestId: int, ok: bool, result: Any, errorCode: int, errorMessage: str) -> bool:
		try:
			if isinstance(requestId, bool) or not isinstance(requestId, int) or requestId <= 0:
				raise TypeError(f"requestId must be a positive int, got {type(requestId).__name__}")
			if ok:
				msg = protocol.makeResponse(requestId, result)
			else:
				if isinstance(errorCode, bool) or not isinstance(errorCode, int):
					raise TypeError(f"errorCode must be int, got {type(errorCode).__name__}")
				if not isinstance(errorMessage, str):
					raise TypeError(f"errorMessage must be str, got {type(errorMessage).__name__}")
				msg = protocol.makeErrorResponse(requestId, errorCode, errorMessage)
			frame = protocol.encodeFrame(msg)
		except (protocol.ProtocolError, TypeError, RecursionError) as e:
			errDetail = _safeStr(e)
			log.debugWarning(f"Wine bridge session {self.sessionId}: failed to encode response: {errDetail}")
			if isinstance(requestId, bool) or not isinstance(requestId, int) or requestId <= 0:
				return False
			fallbackText = _sanitizeErrorText(f"Failed to encode response: {errDetail}")
			try:
				frame = protocol.encodeFrame(
					protocol.makeErrorResponse(requestId, protocol.ERR_INTERNAL, fallbackText)
				)
			except (protocol.ProtocolError, TypeError, RecursionError):
				return False
		sent = self.sendFrameBytes(frame)
		if not sent and not self.isClosed():
			log.debugWarning(
				f"Wine bridge session {self.sessionId}: failed to queue response for request {_safeStr(requestId)}"
			)
		return sent

	def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 5.0) -> Any:
		with self._stateLock:
			if self._closed:
				raise ConnectionError(f"Wine session {self.sessionId} is closed")
			reqId = self._nextRequestId
			self._nextRequestId += 1
			pending = _PendingCall(event=threading.Event())
			self._pendingCalls[reqId] = pending

		try:
			frame = protocol.encodeFrame(protocol.makeRequest(reqId, method, params))
			if not self.sendFrameBytes(frame):
				raise ConnectionError(f"Wine session {self.sessionId} write queue unavailable")
			if not pending.event.wait(timeout):
				raise TimeoutError(f"Wine RPC {method} timed out after {timeout}s")
		except BaseException:
			with self._stateLock:
				self._pendingCalls.pop(reqId, None)
			raise

		if not pending.ok:
			if pending.errorCode == protocol.ERR_DISCONNECTED:
				raise ConnectionError(pending.errorMessage)
			raise protocol.WineRpcError(pending.errorCode, pending.errorMessage)
		return pending.result

	def sendEvent(self, method: str, params: dict[str, Any] | None = None) -> bool:
		frame = protocol.encodeFrame(protocol.makeEvent(method, params))
		return self.sendFrameBytes(frame)

	def close(self) -> None:
		with self._stateLock:
			if self._closed:
				return
			self._closed = True
			pending = list(self._pendingCalls.values())
			self._pendingCalls.clear()
		for call in pending:
			call.done = True
			call.ok = False
			call.errorCode = protocol.ERR_DISCONNECTED
			call.errorMessage = "Session closed"
			call.event.set()
		with self._writeCond:
			self._writeQueue.append(None)
			self._writeCond.notify_all()
		try:
			self._sock.shutdown(socket.SHUT_RDWR)
		except OSError:
			pass
		try:
			self._sock.close()
		except OSError:
			pass

	def _authenticate(self) -> bool:
		if self.isClosed():
			return False
		deadline = time.monotonic() + self.server._authTimeout
		try:
			msg = protocol.readFrame(self._sock, deadline=deadline, maxSize=MAX_HELLO_SIZE)
		except (OSError, protocol.ProtocolError) as e:
			log.debugWarning(f"Wine bridge handshake read failed (session {self.sessionId}): {_safeStr(e)}")
			return False
		if msg is None or msg.get("type") != "hello":
			log.debugWarning(f"Wine bridge session {self.sessionId}: expected hello frame")
			return False

		try:
			self._sock.settimeout(max(0.05, deadline - time.monotonic()))
		except OSError:
			return False

		reqId = msg.get("id")
		if isinstance(reqId, bool):
			self._sendImmediateError(1, protocol.ERR_INVALID_PARAMS, "Invalid hello id")
			return False
		if reqId is None:
			reqId = 1
		elif not isinstance(reqId, int) or reqId <= 0:
			self._sendImmediateError(1, protocol.ERR_INVALID_PARAMS, "Invalid hello id")
			return False
		ver = msg.get("protocolVersion")
		if isinstance(ver, bool) or not isinstance(ver, int) or ver != protocol.PROTOCOL_VERSION:
			self._sendImmediateError(reqId, protocol.ERR_BAD_VERSION, "Unsupported protocolVersion")
			return False
		token = msg.get("token")
		if not isinstance(token, str) or not _tokensMatch(token, self.server._token):
			log.debugWarning(f"Wine bridge session {self.sessionId}: invalid authentication token")
			self._sendImmediateError(reqId, protocol.ERR_AUTH_FAILED, "Authentication failed")
			return False

		arch = msg.get("arch")
		winePid = msg.get("winePid")
		exeName = msg.get("exeName")
		prefixId = msg.get("prefixId")
		desktopNs = msg.get("desktopNamespace")
		if (
			arch not in ("x86", "x64")
			or not isinstance(winePid, int)
			or isinstance(winePid, bool)
			or winePid <= 0
			or not isinstance(exeName, str)
			or not isinstance(prefixId, str)
			or not isinstance(desktopNs, str)
		):
			self._sendImmediateError(reqId, protocol.ERR_INVALID_PARAMS, "Invalid hello metadata")
			return False

		self.arch = arch
		self.winePid = winePid
		self.exeName = exeName
		self.prefixId = prefixId
		self.desktopNamespace = desktopNs

		if not self.server._registerSession(self):
			if not self.server._stopping and not self.isClosed():
				self._sendImmediateError(reqId, protocol.ERR_DISCONNECTED, "Server at capacity")
			return False

		try:
			ack = protocol.encodeFrame(protocol.makeHelloResponse(reqId, self.sessionId))
			self._sock.sendall(ack)
		except (OSError, protocol.ProtocolError, TypeError) as e:
			log.debugWarning(f"Wine bridge session {self.sessionId}: failed sending hello ack: {_safeStr(e)}")
			return False

		# Clear core.py's socket.setdefaulttimeout(10) so idle connections stay open cleanly.
		try:
			self._sock.settimeout(None)
		except OSError:
			return False
		return True

	def _sendImmediateError(self, reqId: int, code: int, message: str) -> None:
		try:
			safeReqId = reqId if isinstance(reqId, int) and not isinstance(reqId, bool) and reqId > 0 else 1
			safeCode = code if isinstance(code, int) and not isinstance(code, bool) else protocol.ERR_INTERNAL
			safeMsg = _sanitizeErrorText(message if isinstance(message, str) else _safeStr(message))
			self._sock.sendall(protocol.encodeFrame(protocol.makeErrorResponse(safeReqId, safeCode, safeMsg)))
		except (OSError, protocol.ProtocolError, TypeError):
			pass

	def _readLoop(self) -> None:
		try:
			if self.isClosed():
				return
			if not self._authenticate():
				return
			self._startWriter()
			log.debug(
				f"Wine bridge connected: session={self.sessionId} arch={self.arch} "
				f"pid={self.winePid} exe={self.exeName!r}"
			)
			while not self.isClosed():
				try:
					msg = protocol.readFrame(self._sock)
				except (OSError, protocol.ProtocolError) as e:
					if not self.isClosed():
						log.debug(f"Wine bridge session {self.sessionId} read ended: {_safeStr(e)}")
					break
				if msg is None:
					break
				self._dispatchFrame(msg)
		except Exception as e:  # noqa: BLE001
			log.debugWarning(f"Wine bridge session {self.sessionId} reader error: {_safeStr(e)}")
		finally:
			self.server._unregisterSession(self)
			self.close()

	def _dispatchFrame(self, msg: dict[str, Any]) -> None:
		msgType = msg.get("type")
		if msgType == "response":
			self._handleResponse(msg)
		elif msgType == "event":
			method = msg.get("method")
			params = msg.get("params")
			if isinstance(method, str) and method:
				self.server._enqueueEvent(self, method, params if isinstance(params, dict) else {})
		elif msgType == "request":
			self._handleRequest(msg)
		else:
			log.debugWarning(f"Wine bridge session {self.sessionId}: ignoring unknown frame type {msgType!r}")

	def _handleResponse(self, msg: dict[str, Any]) -> None:
		reqId = msg.get("id")
		ok = msg.get("ok")
		if isinstance(reqId, bool) or not isinstance(reqId, int) or reqId <= 0 or not isinstance(ok, bool):
			return
		with self._stateLock:
			pending = self._pendingCalls.pop(reqId, None)
		if pending is None:
			return
		if ok:
			pending.ok = True
			pending.result = msg.get("result")
		else:
			err = msg.get("error")
			pending.ok = False
			if isinstance(err, dict):
				code = err.get("code", protocol.ERR_INTERNAL)
				pending.errorCode = (
					code if isinstance(code, int) and not isinstance(code, bool) else protocol.ERR_INTERNAL
				)
				pending.errorMessage = str(err.get("message", "Remote error"))
			else:
				pending.errorCode = protocol.ERR_INTERNAL
				pending.errorMessage = "Remote error"
		pending.done = True
		pending.event.set()

	def _handleRequest(self, msg: dict[str, Any]) -> None:
		reqId = msg.get("id")
		method = msg.get("method")
		params = msg.get("params")
		if (
			isinstance(reqId, bool)
			or not isinstance(reqId, int)
			or reqId <= 0
			or not isinstance(method, str)
			or not method
		):
			return
		paramsDict = params if isinstance(params, dict) else {}
		self.server._dispatchRequest(self, reqId, method, paramsDict)

	def _writeLoop(self) -> None:
		try:
			while True:
				with self._writeCond:
					while not self._writeQueue and not self._closed:
						self._writeCond.wait()
					if not self._writeQueue and self._closed:
						break
					frame = self._writeQueue.popleft()
				if frame is None:
					break
				try:
					self._sock.sendall(frame)
				except OSError as e:
					if not self.isClosed():
						log.debug(f"Wine bridge session {self.sessionId} write ended: {_safeStr(e)}")
					break
		except Exception as e:  # noqa: BLE001
			log.debugWarning(f"Wine bridge session {self.sessionId} writer error: {_safeStr(e)}")
		finally:
			self.close()


class WineBridgeServer:
	"""TCP 127.0.0.1 Wine bridge server with atomic 0600 discovery file."""

	def __init__(
		self,
		infoPath: str | None = None,
		bindPort: int | None = None,
		requestPump: PumpCallback | None = None,
		authTimeout: float = AUTH_TIMEOUT,
		maxClients: int = MAX_CLIENTS,
	) -> None:
		if (
			isinstance(authTimeout, bool)
			or not isinstance(authTimeout, (int, float))
			or not math.isfinite(authTimeout)
			or authTimeout <= 0
		):
			raise ValueError(f"authTimeout must be a finite positive number, got {authTimeout!r}")
		if bindPort is not None and (
			isinstance(bindPort, bool) or not isinstance(bindPort, int) or bindPort < 0 or bindPort > 65535
		):
			raise ValueError(f"bindPort must be an integer in 0..65535, got {bindPort!r}")
		if isinstance(maxClients, bool) or not isinstance(maxClients, int) or maxClients <= 0:
			raise ValueError(f"maxClients must be a positive integer, got {maxClients!r}")
		resolvedPath, requirePrivate = resolveInfoPath(infoPath)
		self._infoPath = resolvedPath
		self._requirePrivateDir = requirePrivate
		self._bindPortOverride = bindPort
		self._requestPump = requestPump or _defaultRequestPump
		self._authTimeout = float(authTimeout)
		self._maxClients = maxClients

		self._stateOpLock = threading.Lock()
		self._lifecycleLock = threading.Lock()
		self._running = False
		self._stopping = False
		self._token = ""
		self._port = 0
		self._listenSock: socket.socket | None = None
		self._stopFd: int | None = None
		self._selector: selectors.BaseSelector | None = None
		self._acceptThread: threading.Thread | None = None

		self._sessionsLock = threading.Lock()
		self._pendingSessions: dict[int, WineSession] = {}
		self._sessions: dict[int, WineSession] = {}
		self._allSessionThreads: list[threading.Thread] = []
		self._nextSessionId = 1

		self._handlersLock = threading.Lock()
		self._requestHandlers: dict[str, RequestHandler] = {"ping": self._handlePing}
		self._eventListeners: dict[str | None, list[EventListener]] = {}

		self._eventLock = threading.Lock()
		self._eventQueue: collections.deque[tuple[WineSession, str, dict[str, Any]]] = collections.deque(
			maxlen=MAX_EVENT_QUEUE
		)

		self._shmLock = threading.Lock()
		self._shmSeq = 0
		#: Each shared-memory file made, with when.
		self._shmPaths: dict[str, float] = {}

	@property
	def port(self) -> int:
		return self._port

	@property
	def infoPath(self) -> str:
		return self._infoPath

	@property
	def token(self) -> str:
		return self._token

	def start(self) -> None:
		with self._stateOpLock, self._lifecycleLock:
			if self._running:
				return
			self._stopping = False
			host, port = (
				("127.0.0.1", self._bindPortOverride)
				if self._bindPortOverride is not None
				else parseBindOverride()
			)

			parent = os.path.dirname(self._infoPath)
			os.makedirs(parent, mode=0o700, exist_ok=True)
			if self._requirePrivateDir:
				_checkPrivateDirectory(parent)

			self._token = secrets.token_hex(32)

			sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
			stopFd: int | None = None
			selector: selectors.BaseSelector | None = None
			try:
				# Override core.py:800's socket.setdefaulttimeout(10).
				sock.settimeout(None)
				sock.setblocking(False)
				if port != 0:
					sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
				sock.bind((host, port))
				sock.listen(16)
				self._port = sock.getsockname()[1]

				stopFd = os.eventfd(0, os.EFD_NONBLOCK | os.EFD_CLOEXEC)
				selector = selectors.DefaultSelector()
				selector.register(sock, selectors.EVENT_READ, data="accept")
				selector.register(stopFd, selectors.EVENT_READ, data="stop")
			except BaseException:
				self._closeAcceptResources(selector, sock, stopFd)
				self._port = 0
				self._token = ""
				raise

			self._listenSock = sock
			self._stopFd = stopFd
			self._selector = selector

			try:
				self._writeDiscoveryFile()
			except BaseException:
				self._cleanupAcceptResources()
				self._port = 0
				self._token = ""
				raise

			self._running = True
			self._acceptThread = threading.Thread(
				target=self._acceptLoop,
				name="lindaWineBridge.accept",
				daemon=True,
			)
			self._acceptThread.start()
			log.debug(f"Wine bridge listening on 127.0.0.1:{self._port}")

	def _writeDiscoveryFile(self) -> None:
		payload = json.dumps(
			{
				"port": self._port,
				"token": self._token,
				"pid": os.getpid(),
				"protocolVersion": protocol.PROTOCOL_VERSION,
			},
			separators=(",", ":"),
		).encode("utf-8")
		flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
		if hasattr(os, "O_NOFOLLOW"):
			flags |= os.O_NOFOLLOW
		tmpPath = f"{self._infoPath}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
		fd = os.open(tmpPath, flags, 0o600)
		try:
			try:
				os.fchmod(fd, 0o600)
				view = memoryview(payload)
				written = 0
				while written < len(payload):
					written += os.write(fd, view[written:])
				try:
					os.fsync(fd)
				except OSError:
					pass
			finally:
				os.close(fd)
			os.replace(tmpPath, self._infoPath)
		except BaseException:
			try:
				os.unlink(tmpPath)
			except OSError:
				pass
			raise

	def _removeDiscoveryFile(self, expectedToken: str | None = None) -> None:
		tokenToMatch = self._token if expectedToken is None else expectedToken
		if not tokenToMatch:
			return
		try:
			with open(self._infoPath, encoding="utf-8") as f:
				data = json.load(f)
			if not isinstance(data, dict):
				return
			pid = data.get("pid")
			token = data.get("token")
			if (
				isinstance(pid, bool)
				or pid != os.getpid()
				or not isinstance(token, str)
				or not _tokensMatch(token, tokenToMatch)
			):
				return
		except FileNotFoundError:
			return
		except (OSError, ValueError, TypeError):
			return
		try:
			os.unlink(self._infoPath)
		except OSError:
			pass

	@staticmethod
	def _closeAcceptResources(
		selector: selectors.BaseSelector | None,
		listenSock: socket.socket | None,
		stopFd: int | None,
	) -> None:
		if selector is not None:
			try:
				selector.close()
			except OSError:
				pass
		if listenSock is not None:
			try:
				listenSock.close()
			except OSError:
				pass
		if stopFd is not None:
			try:
				os.close(stopFd)
			except OSError:
				pass

	def _cleanupAcceptResources(self) -> None:
		selector = self._selector
		listenSock = self._listenSock
		stopFd = self._stopFd
		self._selector = None
		self._listenSock = None
		self._stopFd = None
		self._closeAcceptResources(selector, listenSock, stopFd)

	def stop(self, timeout: float = STOP_TIMEOUT) -> None:
		with self._stateOpLock:
			with self._lifecycleLock:
				if not self._running:
					return
				self._stopping = True
				self._running = False
				token = self._token
				acceptThread = self._acceptThread
				self._acceptThread = None
				stopFd = self._stopFd
				self._stopFd = None
				listenSock = self._listenSock
				self._listenSock = None
				selector = self._selector
				self._selector = None

			self._removeDiscoveryFile(token)
			self._cleanupShmFiles()

			if stopFd is not None:
				try:
					os.write(stopFd, (1).to_bytes(8, "little"))
				except OSError:
					pass
			if listenSock is not None:
				try:
					listenSock.close()
				except OSError:
					pass

			with self._sessionsLock:
				sessions = list(self._pendingSessions.values()) + list(self._sessions.values())
				self._pendingSessions.clear()
				self._sessions.clear()
				allThreads = list(self._allSessionThreads)
				self._allSessionThreads.clear()

			for session in sessions:
				session.close()

			threads = [t for t in allThreads if t.is_alive()]

			deadline = time.monotonic() + timeout
			if acceptThread is not None:
				acceptThread.join(max(0.0, deadline - time.monotonic()))
				if acceptThread.is_alive():
					log.debugWarning("Wine bridge: accept thread did not end in time")

			if acceptThread is None or not acceptThread.is_alive():
				self._closeAcceptResources(selector, None, stopFd)

			for thr in threads:
				rem = deadline - time.monotonic()
				if rem > 0:
					thr.join(rem)
				if thr.is_alive():
					log.debugWarning(f"Wine bridge: thread {thr.name} did not end in time")
			# Again, for any a session asked for as it was being closed.
			self._cleanupShmFiles()

			with self._lifecycleLock:
				self._port = 0
				self._token = ""

			with self._eventLock:
				self._eventQueue.clear()

	def _acceptLoop(self) -> None:
		selector = self._selector
		listenSock = self._listenSock
		stopFd = self._stopFd
		if selector is None or listenSock is None or stopFd is None:
			return
		while not self._stopping:
			try:
				events = selector.select()
			except OSError:
				break
			shouldStop = False
			for key, _mask in events:
				if key.data == "stop":
					try:
						os.read(stopFd, 8)
					except OSError:
						pass
					shouldStop = True
					break
				if key.data == "accept":
					self._acceptPending(listenSock)
			if shouldStop:
				break

	def _acceptPending(self, listenSock: socket.socket) -> None:
		while not self._stopping:
			try:
				clientSock, _addr = listenSock.accept()
			except BlockingIOError:
				break
			except OSError:
				break
			try:
				clientSock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
			except OSError:
				pass
			with self._sessionsLock:
				if (
					self._stopping
					or len(self._pendingSessions) >= MAX_PENDING_CLIENTS
					or (len(self._sessions) + len(self._pendingSessions)) >= self._maxClients
				):
					clientSock.close()
					continue
				sessionId = self._nextSessionId
				self._nextSessionId += 1
				session = WineSession(self, clientSock, sessionId)
				self._pendingSessions[sessionId] = session
				self._allSessionThreads = [t for t in self._allSessionThreads if t.is_alive()]
				self._allSessionThreads.extend((session.readerThread, session.writerThread))
				session.start()

	def _registerSession(self, session: WineSession) -> bool:
		with self._sessionsLock:
			self._pendingSessions.pop(session.sessionId, None)
			if self._stopping or session.isClosed() or len(self._sessions) >= self._maxClients:
				return False
			self._sessions[session.sessionId] = session
			return True

	def _unregisterSession(self, session: WineSession) -> None:
		with self._sessionsLock:
			self._pendingSessions.pop(session.sessionId, None)
			self._sessions.pop(session.sessionId, None)

	def getSessions(self) -> list[WineSession]:
		with self._sessionsLock:
			return list(self._sessions.values())

	def getSession(self, sessionId: int) -> WineSession | None:
		with self._sessionsLock:
			return self._sessions.get(sessionId)

	def registerRequestHandler(self, method: str, handler: RequestHandler) -> None:
		with self._handlersLock:
			self._requestHandlers[method] = handler

	def unregisterRequestHandler(self, method: str) -> None:
		with self._handlersLock:
			self._requestHandlers.pop(method, None)

	def registerEventListener(self, method: str | None, listener: EventListener) -> None:
		with self._handlersLock:
			listeners = self._eventListeners.setdefault(method, [])
			if listener not in listeners:
				listeners.append(listener)

	def unregisterEventListener(self, method: str | None, listener: EventListener) -> None:
		with self._handlersLock:
			listeners = self._eventListeners.get(method)
			if listeners and listener in listeners:
				listeners.remove(listener)

	def _handlePing(
		self,
		session: WineSession,
		method: str,
		params: dict[str, Any],
		respond: RespondCallback,
	) -> None:
		respond(True, {"pong": True, "sessionId": session.sessionId}, 0, "")

	def _dispatchRequest(
		self,
		session: WineSession,
		reqId: int,
		method: str,
		params: dict[str, Any],
	) -> None:
		with self._handlersLock:
			handler = self._requestHandlers.get(method)

		responded = threading.Event()
		respondLock = threading.Lock()

		def respond(ok: bool, result: Any = None, errorCode: int = 500, errorMessage: str = "Error") -> bool:
			with respondLock:
				if responded.is_set():
					return False
				responded.set()
			try:
				return session.sendResponse(reqId, ok, result, errorCode, errorMessage)
			except Exception as exc:  # noqa: BLE001
				errDetail = _safeStr(exc)
				log.debugWarning(
					f"Wine bridge session {session.sessionId}: "
					f"unexpected error sending response for {method}: {errDetail}"
				)
				try:
					fallbackText = _sanitizeErrorText(f"Failed to encode response: {errDetail}")
					frame = protocol.encodeFrame(
						protocol.makeErrorResponse(reqId, protocol.ERR_INTERNAL, fallbackText)
					)
					return session.sendFrameBytes(frame)
				except Exception:  # noqa: BLE001
					return False

		if handler is None:
			if self._stopping:
				respond(False, None, protocol.ERR_DISCONNECTED, "Server stopping")
			else:
				respond(False, None, protocol.ERR_METHOD_NOT_FOUND, f"Unknown method: {method}")
			return
		try:
			handler(session, method, params, respond)
		except Exception as e:  # noqa: BLE001
			errDetail = _safeStr(e)
			log.debugWarning(f"Wine bridge handler for {method} failed: {errDetail}")
			respond(False, None, protocol.ERR_INTERNAL, errDetail)

	def _enqueueEvent(self, session: WineSession, method: str, params: dict[str, Any]) -> None:
		if self._stopping or _isShuttingDown():
			return
		with self._eventLock:
			self._eventQueue.append((session, method, params))
		self._requestPump(method in URGENT_EVENTS)

	def pumpAll(self) -> None:
		if self._stopping or _isShuttingDown():
			return
		with self._eventLock:
			if not self._eventQueue:
				return
			batch = list(self._eventQueue)
			self._eventQueue.clear()

		for session, method, params in batch:
			with self._handlersLock:
				listeners = list(self._eventListeners.get(method, ()))
				listeners.extend(self._eventListeners.get(None, ()))
			for listener in listeners:
				try:
					listener(session, method, params)
				except Exception as e:  # noqa: BLE001
					log.debugWarning(f"Wine bridge event listener for {method} failed: {_safeStr(e)}")

	def createShmFile(self, size: int, tag: str = "vbuf") -> str:
		if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
			raise ValueError(f"SHM size must be a positive integer, got {size!r}")
		if not isinstance(tag, str) or not _SHM_TAG_RE.fullmatch(tag):
			raise ValueError(f"Invalid SHM tag: {tag!r}")
		if self._stopping:
			# Its files are being removed, and one made now would outlive the server.
			return ""
		self._removeOldShmFiles()
		directory = lindaRuntimeDir()
		flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
		if hasattr(os, "O_NOFOLLOW"):
			flags |= os.O_NOFOLLOW
		with self._shmLock:
			self._shmSeq += 1
			seq = self._shmSeq
			path = os.path.join(
				directory,
				f"wine-shm-{os.getpid()}-{seq}-{secrets.token_hex(8)}-{tag}.bin",
			)
			fd = os.open(path, flags, 0o600)
			try:
				os.fchmod(fd, 0o600)
				os.ftruncate(fd, size)
			except BaseException:
				os.close(fd)
				try:
					os.unlink(path)
				except OSError:
					pass
				raise
			os.close(fd)
			self._shmPaths[path] = time.monotonic()
			return path

	def _removeOldShmFiles(self) -> None:
		now = time.monotonic()
		with self._shmLock:
			old = [path for path, made in self._shmPaths.items() if now - made > SHM_MAX_AGE]
			for path in old:
				del self._shmPaths[path]
		for path in old:
			try:
				os.unlink(path)
			except OSError:
				pass

	def hasShmFile(self, path: str) -> bool:
		if not isinstance(path, str) or not path:
			return False
		real = os.path.realpath(path)
		with self._shmLock:
			return path in self._shmPaths or real in self._shmPaths

	def removeShmFile(self, path: str) -> None:
		if not isinstance(path, str):
			return
		real = os.path.realpath(path)
		with self._shmLock:
			removed = False
			if path in self._shmPaths:
				del self._shmPaths[path]
				removed = True
			if real in self._shmPaths:
				del self._shmPaths[real]
				removed = True
			if not removed:
				return
		try:
			os.unlink(real)
		except OSError:
			pass

	def _cleanupShmFiles(self) -> None:
		with self._shmLock:
			paths = list(self._shmPaths)
			self._shmPaths.clear()
		for path in paths:
			try:
				os.unlink(path)
			except OSError:
				pass


_moduleOpLock = threading.Lock()
_moduleLock = threading.Lock()
_server: WineBridgeServer | None = None
_globalRequestHandlers: dict[str, RequestHandler] = {}
_globalEventListeners: dict[str | None, list[EventListener]] = {}


def _isSecureMode() -> bool:
	try:
		import globalVars

		return bool(getattr(getattr(globalVars, "appArgs", None), "secure", False))
	except Exception:  # noqa: BLE001
		return False


def start() -> None:
	"""Start the global Wine bridge server unless disabled by environment or secure mode."""
	global _server
	if os.environ.get(SWITCH_VARIABLE, "").strip().lower() == "off":
		log.debug(f"Wine bridge: off, as {SWITCH_VARIABLE} says")
		return
	if _isSecureMode():
		log.debug("Wine bridge: skipped in secure mode")
		return
	with _moduleOpLock:
		with _moduleLock:
			if _server is not None:
				return
		from . import controller

		controller.initialize()
		try:
			with _moduleLock:
				if _server is not None:
					return
				srv = WineBridgeServer()
				for method, handler in _globalRequestHandlers.items():
					srv.registerRequestHandler(method, handler)
				for method, listeners in _globalEventListeners.items():
					for listener in listeners:
						srv.registerEventListener(method, listener)
				srv.start()
				_server = srv
		except Exception:
			controller.terminate()
			raise
		from . import discovery, setup

		try:
			discovery.start(srv)
		except Exception as e:  # noqa: BLE001
			log.debugWarning(f"Wine discovery failed to start: {_safeStr(e)}")
		try:
			setup.syncRegisteredPrefixes(srv.infoPath)
		except Exception as e:  # noqa: BLE001
			log.debugWarning(f"Wine setup: failed syncing registered prefixes: {_safeStr(e)}")


def stop(timeout: float = STOP_TIMEOUT) -> None:
	"""Stop the global Wine bridge server if running."""
	global _server
	with _moduleOpLock:
		from . import controller, discovery, setup

		try:
			discovery.stop(timeout=min(1.0, timeout))
		except Exception as e:  # noqa: BLE001
			log.debugWarning(f"Wine discovery stop warning: {_safeStr(e)}")
		controller.prepareStop()
		with _moduleLock:
			srv = _server
			_server = None
		try:
			if srv is not None:
				srv.stop(timeout=timeout)
		finally:
			try:
				discovery.terminate(timeout=0.5)
			except Exception as e:  # noqa: BLE001
				log.debugWarning(f"Wine discovery terminate warning: {_safeStr(e)}")
			try:
				setup.cleanupMirroredBridgeInfo()
			except Exception as e:  # noqa: BLE001
				log.debugWarning(f"Wine setup cleanup warning: {_safeStr(e)}")
			controller.terminate()


terminate = stop


def getServer() -> WineBridgeServer | None:
	with _moduleLock:
		return _server


def isRunning() -> bool:
	with _moduleLock:
		return _server is not None


def getSessions() -> list[WineSession]:
	with _moduleLock:
		srv = _server
	return srv.getSessions() if srv is not None else []


def pumpAll() -> None:
	with _moduleLock:
		srv = _server
	if srv is not None:
		srv.pumpAll()


def registerRequestHandler(method: str, handler: RequestHandler) -> None:
	with _moduleLock:
		_globalRequestHandlers[method] = handler
		srv = _server
	if srv is not None:
		srv.registerRequestHandler(method, handler)


def unregisterRequestHandler(method: str) -> None:
	with _moduleLock:
		_globalRequestHandlers.pop(method, None)
		srv = _server
	if srv is not None:
		srv.unregisterRequestHandler(method)


def registerEventListener(method: str | None, listener: EventListener) -> None:
	with _moduleLock:
		listeners = _globalEventListeners.setdefault(method, [])
		if listener not in listeners:
			listeners.append(listener)
		srv = _server
	if srv is not None:
		srv.registerEventListener(method, listener)


def unregisterEventListener(method: str | None, listener: EventListener) -> None:
	with _moduleLock:
		listeners = _globalEventListeners.get(method)
		if listeners and listener in listeners:
			listeners.remove(listener)
		srv = _server
	if srv is not None:
		srv.unregisterEventListener(method, listener)
