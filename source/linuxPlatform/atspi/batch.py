"""Many calls to the accessibles of an application at once, each sent without waiting for the one before.

Through libatspi every call waits for its answer before the next is sent, so reading the names of
three thousand files in Caja's view took three seconds of round trips while the application itself
answered in a fraction of that. Here the calls go out together on a connection to the accessibility bus
of this module's own, IN_FLIGHT at a time, and their replies are read as they come, on a main context
of the batch's own, so that nothing else NVDA's main thread would run is run meanwhile.

The accessibility bus's daemon refuses a connection more replies pending than its limit, 128 by the
daemon's own default, which the accessibility bus's configuration keeps; IN_FLIGHT stays below it.

Each function below gives, for each call, what it asks for, None where the call failed, and UNANSWERED
where it got no answer in time.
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


class _Unanswered:
	"""What a call that got no answer in time gives: one cancelled at the deadline, past its own timeout,
	or never sent. Not the same as a call that failed, which gives None: an item whose text was not
	answered is not known to have none."""

	def __bool__(self) -> bool:
		return False

	def __repr__(self) -> str:
		return "UNANSWERED"


UNANSWERED = _Unanswered()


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


def run(calls: Sequence[Call], timeout: float) -> list:
	"""Make every call, and return each one's reply, unpacked, in the calls' order: None for a call that
	failed, and UNANSWERED for one that was not answered within timeout seconds of the start, when those
	still unanswered are cancelled and none is sent any more."""
	connection = _bus()
	if connection is None or not calls:
		return [None] * len(calls)
	results: list = [UNANSWERED] * len(calls)
	context = GLib.MainContext.new()
	cancellable = Gio.Cancellable()
	pending = 0
	sent = 0

	def finished(source, result, index) -> None:
		nonlocal pending
		pending -= 1
		try:
			results[index] = source.call_finish(result).unpack()
		except GLib.Error as e:
			unanswered = e.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED) or e.matches(
				Gio.io_error_quark(), Gio.IOErrorEnum.TIMED_OUT
			)
			results[index] = UNANSWERED if unanswered else None

	deadline = time.monotonic() + timeout
	# Wakes the loop at the deadline, which otherwise waits for a reply or a call's own timeout.
	waker = GLib.timeout_source_new(max(int(timeout * 1000), 0) + 1)
	waker.set_callback(lambda *_args: GLib.SOURCE_REMOVE)
	waker.attach(context)
	context.push_thread_default()
	try:
		while sent < len(calls) or pending:
			if not cancellable.is_cancelled() and time.monotonic() >= deadline:
				# Cancelled calls are answered at once, so the loop ends with every callback run.
				cancellable.cancel()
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
			context.iteration(True)
	finally:
		waker.destroy()
		context.pop_thread_default()
	return results


def _first(reply):
	"""A reply's only value; None and UNANSWERED as they are."""
	return reply[0] if isinstance(reply, tuple) else reply


def names(targets: Sequence[tuple[str, str]], timeout: float) -> list:
	"""The name of each accessible, by its bus name and path."""
	replies = run(
		[
			(busName, path, PROPERTIES, "Get", GLib.Variant("(ss)", (ACCESSIBLE, "Name")), "(v)")
			for busName, path in targets
		],
		timeout,
	)
	return [_first(reply) for reply in replies]


def roles(targets: Sequence[tuple[str, str]], timeout: float) -> list:
	"""The role of each accessible, as AT-SPI numbers roles."""
	replies = run([(busName, path, ACCESSIBLE, "GetRole", None, "(u)") for busName, path in targets], timeout)
	return [_first(reply) for reply in replies]


def states(targets: Sequence[tuple[str, str]], timeout: float) -> list:
	"""The states of each accessible, as one number of AT-SPI's state bits, StateType n being bit n."""
	replies = run(
		[(busName, path, ACCESSIBLE, "GetState", None, "(au)") for busName, path in targets], timeout
	)
	return [
		sum(int(word) << (32 * index) for index, word in enumerate(reply[0]))
		if isinstance(reply, tuple)
		else reply
		for reply in replies
	]


def texts(targets: Sequence[tuple[str, str]], timeout: float) -> list:
	"""The whole text of each accessible that has the Text interface; None for one that has not."""
	replies = run(
		[(busName, path, TEXT, "GetText", GLib.Variant("(ii)", (0, -1)), "(s)") for busName, path in targets],
		timeout,
	)
	return [_first(reply) for reply in replies]


def children(targets: Sequence[tuple[str, str]], timeout: float) -> list:
	"""The children of each accessible, by bus name and path."""
	replies = run(
		[(busName, path, ACCESSIBLE, "GetChildren", None, "(a(so))") for busName, path in targets],
		timeout,
	)
	return [list(reply[0]) if isinstance(reply, tuple) else reply for reply in replies]


def cells(table: tuple[str, str], positions: Sequence[tuple[int, int]], timeout: float) -> list:
	"""The cell at each (row, column) of a table, by bus name and path."""
	busName, path = table
	replies = run(
		[
			(busName, path, TABLE, "GetAccessibleAt", GLib.Variant("(ii)", position), "((so))")
			for position in positions
		],
		timeout,
	)
	return [tuple(reply[0]) if isinstance(reply, tuple) else reply for reply in replies]
