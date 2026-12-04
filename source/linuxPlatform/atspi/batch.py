"""Many calls to the accessibles of an application at once, each sent without waiting for the one before.

Through libatspi every call waits for its answer before the next is sent, so reading the names of
three thousand files in Caja's view took three seconds of round trips while the application itself
answered in a fraction of that. Here the calls go out together on a connection to the accessibility bus
of this module's own, IN_FLIGHT at a time, and their replies are read as they come, on a main context
of the batch's own, so that nothing else NVDA's main thread would run is run meanwhile.

The accessibility bus's daemon refuses a connection more replies pending than its limit, 128 by the
daemon's own default, which the accessibility bus's configuration keeps; IN_FLIGHT stays below it.
"""

import time
from collections.abc import Sequence

from gi.repository import Gio, GLib
from logHandler import log

LAUNCHER = "org.a11y.Bus"
LAUNCHER_PATH = "/org/a11y/bus"
ACCESSIBLE = "org.a11y.atspi.Accessible"
PROPERTIES = "org.freedesktop.DBus.Properties"
TABLE = "org.a11y.atspi.Table"
TEXT = "org.a11y.atspi.Text"
#: Calls sent and not yet answered at most.
IN_FLIGHT = 64
#: Milliseconds any one call may take.
CALL_TIMEOUT_MS = 1000

#: (bus name, object path, interface, method, parameters, reply signature) of one call.
Call = tuple[str, str, str, str, GLib.Variant | None, str]

_connection: Gio.DBusConnection | None = None


def _bus() -> Gio.DBusConnection | None:
	"""This module's connection to the accessibility bus, made again once closed."""
	global _connection
	if _connection is not None and not _connection.is_closed():
		return _connection
	try:
		session = Gio.bus_get_sync(Gio.BusType.SESSION, None)
		(address,) = session.call_sync(
			LAUNCHER,
			LAUNCHER_PATH,
			LAUNCHER,
			"GetAddress",
			None,
			GLib.VariantType("(s)"),
			Gio.DBusCallFlags.NONE,
			CALL_TIMEOUT_MS,
			None,
		).unpack()
		_connection = Gio.DBusConnection.new_for_address_sync(
			address,
			Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
			None,
			None,
		)
	except GLib.Error as e:
		log.debugWarning(f"AT-SPI batch: no accessibility bus: {e.message}")
		_connection = None
	return _connection


def available() -> bool:
	"""Whether there is a connection to make calls on."""
	return _bus() is not None


def run(calls: Sequence[Call], timeout: float) -> list[tuple | None]:
	"""Make every call, and return each one's reply, unpacked, in the calls' order: None for a call that
	failed, or was not answered within timeout seconds of the start, when those still unanswered are
	cancelled."""
	results: list[tuple | None] = [None] * len(calls)
	connection = _bus()
	if connection is None or not calls:
		return results
	context = GLib.MainContext.new()
	cancellable = Gio.Cancellable()
	pending = 0
	sent = 0

	def finished(source, result, index) -> None:
		nonlocal pending
		pending -= 1
		try:
			results[index] = source.call_finish(result).unpack()
		except GLib.Error:
			pass

	deadline = time.monotonic() + timeout
	context.push_thread_default()
	try:
		while sent < len(calls) or pending:
			while sent < len(calls) and pending < IN_FLIGHT and not cancellable.is_cancelled():
				busName, path, interface, method, parameters, replyType = calls[sent]
				connection.call(
					busName,
					path,
					interface,
					method,
					parameters,
					GLib.VariantType(replyType),
					Gio.DBusCallFlags.NONE,
					CALL_TIMEOUT_MS,
					cancellable,
					finished,
					sent,
				)
				pending += 1
				sent += 1
			if cancellable.is_cancelled() and not pending:
				break
			if not cancellable.is_cancelled() and time.monotonic() > deadline:
				# Cancelled calls are answered at once, so the loop ends with every callback run.
				cancellable.cancel()
				continue
			context.iteration(True)
	finally:
		context.pop_thread_default()
	return results


def names(targets: Sequence[tuple[str, str]], timeout: float) -> list[str | None]:
	"""The name of each accessible, by its bus name and path."""
	replies = run(
		[
			(busName, path, PROPERTIES, "Get", GLib.Variant("(ss)", (ACCESSIBLE, "Name")), "(v)")
			for busName, path in targets
		],
		timeout,
	)
	return [reply[0] if reply is not None else None for reply in replies]


def roles(targets: Sequence[tuple[str, str]], timeout: float) -> list[int | None]:
	"""The role of each accessible, as AT-SPI numbers roles."""
	replies = run([(busName, path, ACCESSIBLE, "GetRole", None, "(u)") for busName, path in targets], timeout)
	return [reply[0] if reply is not None else None for reply in replies]


def texts(targets: Sequence[tuple[str, str]], timeout: float) -> list[str | None]:
	"""The whole text of each accessible that has the Text interface; None for one that has not."""
	replies = run(
		[(busName, path, TEXT, "GetText", GLib.Variant("(ii)", (0, -1)), "(s)") for busName, path in targets],
		timeout,
	)
	return [reply[0] if reply is not None else None for reply in replies]


def children(targets: Sequence[tuple[str, str]], timeout: float) -> list[list[tuple[str, str]] | None]:
	"""The children of each accessible, by bus name and path."""
	replies = run(
		[(busName, path, ACCESSIBLE, "GetChildren", None, "(a(so))") for busName, path in targets],
		timeout,
	)
	return [list(reply[0]) if reply is not None else None for reply in replies]


def cells(
	table: tuple[str, str], positions: Sequence[tuple[int, int]], timeout: float
) -> list[tuple[str, str] | None]:
	"""The cell at each (row, column) of a table, by bus name and path."""
	busName, path = table
	replies = run(
		[
			(busName, path, TABLE, "GetAccessibleAt", GLib.Variant("(ii)", position), "((so))")
			for position in positions
		],
		timeout,
	)
	return [tuple(reply[0]) if reply is not None else None for reply in replies]
