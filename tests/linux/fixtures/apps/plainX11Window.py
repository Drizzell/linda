"""A bare X11 window that registers nothing on the accessibility bus, as mpv's, a game's or an SDL
program's: python-xlib alone, no toolkit.

Usage: plainX11Window.py TITLE. Prints "ready" once the window is mapped. Commands on standard input,
one a line: "title NEW TITLE" retitles the window, "quit" closes it; it also closes as its input does.
"""

import os
import select
import sys

from Xlib import X, Xatom, display


def setTitle(connection, window, title: str) -> None:
	window.change_property(
		connection.intern_atom("_NET_WM_NAME"), connection.intern_atom("UTF8_STRING"), 8, title.encode()
	)
	window.set_wm_name(title)
	connection.flush()


def main() -> None:
	connection = display.Display()
	screen = connection.screen()
	window = screen.root.create_window(
		0,
		0,
		400,
		300,
		0,
		screen.root_depth,
		X.InputOutput,
		X.CopyFromParent,
		background_pixel=screen.black_pixel,
		event_mask=X.StructureNotifyMask | X.KeyPressMask,
	)
	window.set_wm_class("plainwindow", "PlainWindow")
	window.change_property(connection.intern_atom("_NET_WM_PID"), Xatom.CARDINAL, 32, [os.getpid()])
	window.set_wm_hints(flags=1, input=1)
	setTitle(connection, window, sys.argv[1])
	window.map()
	connection.flush()
	while True:
		event = connection.next_event()
		if event.type == X.MapNotify:
			break
	print("ready", flush=True)
	while True:
		while connection.pending_events():
			connection.next_event()
		readable, _, _ = select.select([connection.fileno(), sys.stdin], [], [])
		if sys.stdin in readable:
			line = sys.stdin.readline()
			if not line or line.strip() == "quit":
				break
			command, _, argument = line.rstrip("\n").partition(" ")
			if command == "title":
				setTitle(connection, window, argument)
				print(f"ok {line.strip()}", flush=True)
	window.destroy()
	connection.flush()
	connection.close()


if __name__ == "__main__":
	main()
