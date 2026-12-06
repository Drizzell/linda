"""Wire protocol framing and message constructors for the Wine <-> Linda IPC bridge."""

from __future__ import annotations

import json
import socket
import struct
import time
from typing import Any

PROTOCOL_VERSION = 1
MAX_FRAME_SIZE = 16 * 1024 * 1024
HEADER_STRUCT = struct.Struct("<I")

ERR_BAD_FRAME = 400
ERR_BAD_VERSION = 400
ERR_AUTH_FAILED = 401
ERR_METHOD_NOT_FOUND = 404
ERR_TIMEOUT = 408
ERR_INVALID_PARAMS = 422
ERR_INTERNAL = 500
ERR_DISCONNECTED = 503


class ProtocolError(Exception):
	"""Raised when a received frame violates framing or JSON schema rules."""


class WineRpcError(Exception):
	"""Raised when an RPC call receives an error response from the peer."""

	def __init__(self, code: int, message: str) -> None:
		super().__init__(f"[{code}] {message}")
		self.code = code
		self.message = message


def _rejectJsonConstant(token: str) -> Any:
	raise ProtocolError(f"Non-standard JSON constant {token!r} is not allowed")


def encodeFrame(message: dict[str, Any]) -> bytes:
	"""Serialize a JSON message into a length-prefixed (uint32 LE) wire frame."""
	try:
		payload = json.dumps(
			message,
			ensure_ascii=False,
			separators=(",", ":"),
			allow_nan=False,
		).encode("utf-8")
	except (ValueError, RecursionError) as e:
		raise ProtocolError(f"Cannot JSON-encode frame: {e}") from e
	size = len(payload)
	if size == 0 or size > MAX_FRAME_SIZE:
		raise ProtocolError(f"Frame size {size} out of bounds (1..{MAX_FRAME_SIZE})")
	return HEADER_STRUCT.pack(size) + payload


def readExact(sock: socket.socket, size: int, deadline: float | None = None) -> bytes:
	"""Read exactly size bytes, returning b'' only on clean EOF before the first byte."""
	if size == 0:
		return b""
	chunks: list[bytes] = []
	received = 0
	while received < size:
		if deadline is not None:
			remaining = deadline - time.monotonic()
			if remaining <= 0:
				raise TimeoutError("Timed out reading frame")
			sock.settimeout(max(0.001, remaining))
		try:
			chunk = sock.recv(size - received)
		except InterruptedError:
			continue
		if not chunk:
			if received == 0:
				return b""
			raise ProtocolError(f"Truncated frame: expected {size} bytes, got {received}")
		chunks.append(chunk)
		received += len(chunk)
	return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def readFrame(
	sock: socket.socket, deadline: float | None = None, maxSize: int = MAX_FRAME_SIZE
) -> dict[str, Any] | None:
	"""Read and decode the next frame from sock, or return None on clean EOF.

	:param maxSize: The largest payload taken; a larger one is refused before any of it is read.
	"""
	header = readExact(sock, HEADER_STRUCT.size, deadline=deadline)
	if not header:
		return None
	(size,) = HEADER_STRUCT.unpack(header)
	if size == 0 or size > maxSize:
		raise ProtocolError(f"Invalid frame size {size}")
	payload = readExact(sock, size, deadline=deadline)
	if len(payload) != size:
		raise ProtocolError(f"Truncated payload: expected {size}, got {len(payload)}")
	try:
		obj = json.loads(payload.decode("utf-8"), parse_constant=_rejectJsonConstant)
	except (UnicodeDecodeError, ValueError, RecursionError) as e:
		raise ProtocolError(f"Invalid UTF-8 JSON payload: {e}") from e
	if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
		raise ProtocolError("Frame must be a JSON object with a string 'type'")
	return obj


def makeHelloResponse(requestId: int, sessionId: int) -> dict[str, Any]:
	return {
		"type": "response",
		"id": requestId,
		"ok": True,
		"result": {
			"protocolVersion": PROTOCOL_VERSION,
			"sessionId": sessionId,
		},
	}


def makeRequest(requestId: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
	return {
		"type": "request",
		"id": requestId,
		"method": method,
		"params": {} if params is None else params,
	}


def makeResponse(requestId: int, result: Any = None) -> dict[str, Any]:
	return {
		"type": "response",
		"id": requestId,
		"ok": True,
		"result": result,
	}


def makeErrorResponse(requestId: int, code: int, message: str) -> dict[str, Any]:
	return {
		"type": "response",
		"id": requestId,
		"ok": False,
		"error": {
			"code": code,
			"message": message,
		},
	}


def makeEvent(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
	return {
		"type": "event",
		"method": method,
		"params": {} if params is None else params,
	}
