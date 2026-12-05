"""A GTK 3 window with the lists NVDA searches by first letter: a button that has the focus first, then
a tree view, an icon view and a list box, and a text field after them.

Run inside the rig only. It prints "ready" once shown, and answers each line on its standard input:
"state" with a JSON object of where each list's cursor and selection are, whether the tree view's own
search box is showing, and the text field's text; "quit" by quitting.
"""

import json
import sys

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

TREE_ITEMS = ("Apples", "Avocados", "Bananas", "Blueberries", "Cherries", "Pears", "Plums")
ICON_ITEMS = ("Ant", "Bee", "Bear", "Cat")
ROW_ITEMS = ("Alpha", "Gold", "Beta", "Gamma", "Delta")
#: A row the list box's filter hides, which a letter must not land on.
FILTERED = "Gold"


def build() -> tuple[Gtk.Window, dict]:
	win = Gtk.Window(title="First letter window")
	win.set_default_size(400, 600)
	win.connect("destroy", Gtk.main_quit)
	box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
	box.set_border_width(8)
	win.add(box)
	button = Gtk.Button(label="Start")
	box.pack_start(button, False, False, 0)

	store = Gtk.ListStore(str)
	for item in TREE_ITEMS:
		store.append([item])
	tree = Gtk.TreeView(model=store)
	tree.append_column(Gtk.TreeViewColumn("Fruit", Gtk.CellRendererText(), text=0))
	tree.set_headers_visible(False)
	tree.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)
	box.pack_start(tree, False, False, 0)

	icons = Gtk.ListStore(str)
	for item in ICON_ITEMS:
		icons.append([item])
	iconView = Gtk.IconView(model=icons)
	iconView.set_text_column(0)
	iconView.set_columns(len(ICON_ITEMS))
	box.pack_start(iconView, False, False, 0)

	listBox = Gtk.ListBox()
	for item in ROW_ITEMS:
		listBox.add(Gtk.Label(label=item))
	listBox.set_filter_func(lambda row: row.get_child().get_label() != FILTERED)
	box.pack_start(listBox, False, False, 0)

	entry = Gtk.Entry()
	box.pack_start(entry, False, False, 0)

	win.show_all()
	tree.set_cursor(Gtk.TreePath.new_first(), None, False)
	iconView.set_cursor(Gtk.TreePath.new_first(), None, False)
	iconView.select_path(Gtk.TreePath.new_first())
	listBox.select_row(listBox.get_row_at_index(0))
	button.grab_focus()
	return win, {"tree": tree, "icons": iconView, "rows": listBox, "entry": entry}


def state(widgets: dict) -> dict:
	tree, iconView, listBox = widgets["tree"], widgets["icons"], widgets["rows"]
	cursor, _column = tree.get_cursor()
	_model, selected = tree.get_selection().get_selected_rows()
	search = tree.get_search_entry()
	ok, iconCursor, _cell = iconView.get_cursor()
	focusedRow = next((row.get_index() for row in listBox.get_children() if row.has_focus()), None)
	return {
		"tree": cursor.get_indices()[0] if cursor else None,
		"treeSelected": [path.get_indices()[0] for path in selected],
		"searchShowing": bool(search is not None and search.get_mapped()),
		"icons": iconCursor.get_indices()[0] if ok and iconCursor else None,
		"iconsSelected": sorted(path.get_indices()[0] for path in iconView.get_selected_items()),
		"rows": focusedRow,
		"rowsSelected": [row.get_index() for row in listBox.get_selected_rows()],
		"entry": widgets["entry"].get_text(),
	}


def main() -> None:
	win, widgets = build()

	def onCommand(source, _condition) -> bool:
		line = source.readline()
		if not line or line.strip() == "quit":
			Gtk.main_quit()
			return False
		if line.strip() == "state":
			print(json.dumps(state(widgets)), flush=True)
		return True

	GLib.io_add_watch(sys.stdin, GLib.IO_IN | GLib.IO_HUP, onCommand)

	def announce() -> bool:
		win.present()
		print("ready", flush=True)
		return False

	GLib.timeout_add(200, announce)
	Gtk.main()


if __name__ == "__main__":
	main()
