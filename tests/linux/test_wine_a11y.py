"""End-to-end tests for Wine accessibility backend (F6-F11) inside tests/linux/rig.

Compiles 32-bit and 64-bit Windows test binaries (Win32 controls/menus/RichEdit and
custom UIA provider) into tmp_path and verifies live focus tracking, Win32 control
enrichment, menus, UIA properties/patterns/events, TextInfo navigation, ES_PASSWORD
masking, AppModule/arch identity, and Wine <-> native AT-SPI <-> ownGui switching
under both X11 (marco) and Wayland (sway).

	LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_wine_a11y.py
	LINDA_RIG_COMPOSITOR=sway nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_wine_a11y.py
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import desktopSession
import harness
import pytest
from desktopSession import DesktopSession

STARTUP_TIMEOUT = 60.0
WINE_ENV_DEFAULTS = {
	"WINEDLLOVERRIDES": "mscoree,mshtml=",
	"WINEDEBUG": "-all",
}

CONFIG = """\
schemaVersion = 25
[general]
	language = en
	playStartAndExitSounds = False
	showWelcomeDialogAtStartup = False
[speech]
	synth = transcript
[braille]
	display = noBraille
[featureFlag]
	playErrorSound = 2
[addonStore]
	automaticUpdates = disabled
	baseServerURL = http://127.0.0.1:1
"""

DRIVER_PLUGIN = '''\
"""Test globalPlugin for querying live focus/AppModule/TextInfo state via JSON."""

import gc
import json
import os
import threading

import api
import core
import globalCommands
import globalPluginHandler
import inputCore
import keyboardHandler
from linuxPlatform.wine import manager as wineManager
from linuxPlatform.wine import server as wineServer
import queueHandler
import scriptHandler
import textInfos


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	def __init__(self):
		super().__init__()
		self._cmdPath = os.environ.get("LINDA_WINE_TEST_CMD")
		self._replyPath = os.environ.get("LINDA_WINE_TEST_REPLY")
		self._wineEvents = []
		self._eventsLock = threading.Lock()
		wineServer.registerEventListener("a11y.event", self._onWineEvent)
		if self._cmdPath:
			threading.Thread(target=self._watch, name="wineA11yDriver", daemon=True).start()

	def terminate(self):
		wineServer.unregisterEventListener("a11y.event", self._onWineEvent)
		super().terminate()

	def _onWineEvent(self, session, method, params):
		snap = params.get("snapshot") or {}
		entry = {
			"kind": params.get("kind"),
			"id": params.get("id") or snap.get("id"),
			"api": snap.get("api"),
			"name": snap.get("name"),
			"value": snap.get("value"),
			"role": snap.get("role"),
			"states": snap.get("states"),
		}
		with self._eventsLock:
			self._wineEvents.append(entry)
			if len(self._wineEvents) > 256:
				del self._wineEvents[:64]

	def _watch(self):
		lastSeq = 0
		while True:
			try:
				with open(self._cmdPath, encoding="utf-8") as f:
					data = json.load(f)
			except Exception:
				data = None
			if isinstance(data, dict) and data.get("seq", 0) > lastSeq:
				lastSeq = data["seq"]
				queueHandler.queueFunction(queueHandler.eventQueue, self._handle, data)
			import time

			time.sleep(0.05)

	def _writeReply(self, payload):
		if not self._replyPath:
			return
		tmp = f"{self._replyPath}.tmp"
		with open(tmp, "w", encoding="utf-8") as f:
			json.dump(payload, f)
		os.replace(tmp, self._replyPath)

	@staticmethod
	def _snapObj(obj):
		if obj is None:
			return None
		loc = getattr(obj, "location", None)
		return {
			"id": getattr(obj, "objectId", None),
			"role": obj.role.name if getattr(obj, "role", None) else None,
			"states": sorted(s.name for s in getattr(obj, "states", set())),
			"name": obj.name,
			"value": obj.value,
			"description": getattr(obj, "description", None),
			"keyboardShortcut": getattr(obj, "keyboardShortcut", None),
			"location": [loc.left, loc.top, loc.width, loc.height] if loc else None,
		}

	def _handle(self, cmd):
		seq = cmd.get("seq")
		op = cmd.get("op")
		res = {"seq": seq, "ok": True}
		try:
			if op == "inspectFocus":
				from NVDAObjects.AtSpi import AtSpi
				from NVDAObjects.Wine import WineObject

				focus = api.getFocusObject()
				fg = api.getForegroundObject()
				app = getattr(focus, "appModule", None)
				res["focus"] = {
					"type": type(focus).__name__,
					"module": type(focus).__module__,
					"objectId": getattr(focus, "objectId", None),
					"sessionId": getattr(focus, "sessionId", None),
					"isWine": isinstance(focus, WineObject),
					"isAtSpi": isinstance(focus, AtSpi),
					"role": focus.role.name if getattr(focus, "role", None) else None,
					"states": sorted(s.name for s in getattr(focus, "states", set())),
					"name": focus.name,
					"value": focus.value,
					"description": getattr(focus, "description", None),
					"keyboardShortcut": getattr(focus, "keyboardShortcut", None),
					"isProtected": bool(getattr(focus, "isProtected", False)),
					"windowClassName": getattr(focus, "windowClassName", ""),
					"appName": getattr(app, "appName", None),
					"appArchitecture": getattr(app, "appArchitecture", None),
					"is64BitProcess": getattr(app, "is64BitProcess", None),
					"fgType": type(fg).__name__ if fg else None,
					"fgRole": fg.role.name if getattr(fg, "role", None) else None,
					"fgDescription": getattr(fg, "description", None),
					"fgHwnd": getattr(fg, "windowHandle", 0),
				}
			elif op == "getFocusedSnapshot":
				focus = api.getFocusObject()
				sid = getattr(focus, "sessionId", None)
				res["snapshot"] = wineManager.getFocusedSnapshot(sid)
			elif op == "getRootSnapshot":
				focus = api.getFocusObject()
				sid = getattr(focus, "sessionId", None)
				hwnd = cmd.get("hwnd")
				res["snapshot"] = wineManager.getRootSnapshot(sid, hwnd=hwnd)
				res["foregroundHwnd"] = wineManager.getForegroundHwnd(sid)
				res["fgObj"] = self._snapObj(api.getForegroundObject())
			elif op == "inspectChildren":
				focus = api.getFocusObject()
				children = []
				ch = getattr(focus, "firstChild", None)
				seen = 0
				while ch is not None and seen < 24:
					children.append(self._snapObj(ch))
					ch = getattr(ch, "next", None)
					seen += 1
				res["children"] = children
			elif op == "navChain":
				focus = api.getFocusObject()
				par = getattr(focus, "parent", None)
				ch = getattr(focus, "firstChild", None)
				nxt = getattr(focus, "next", None)
				prev = getattr(focus, "previous", None)
				res["nav"] = {
					"parent": self._snapObj(par),
					"firstChild": self._snapObj(ch),
					"next": self._snapObj(nxt),
					"previous": self._snapObj(prev),
				}
			elif op == "navigateChildWindowByName":
				fg = api.getForegroundObject()
				target = cmd.get("name")
				ch = getattr(fg, "firstChild", None)
				found = None
				seen = 0
				while ch is not None and seen < 32:
					if getattr(ch, "name", None) == target:
						found = ch
						break
					ch = getattr(ch, "next", None)
					seen += 1
				res["found"] = self._snapObj(found)
				res["next"] = self._snapObj(getattr(found, "next", None)) if found else None
				res["previous"] = (
					self._snapObj(getattr(found.next, "previous", None))
					if found and getattr(found, "next", None)
					else None
				)
			elif op == "readText":
				focus = api.getFocusObject()
				tiAll = focus.makeTextInfo(textInfos.POSITION_ALL)
				tiLine = focus.makeTextInfo(textInfos.POSITION_FIRST)
				tiLine.expand(textInfos.UNIT_LINE)
				tiPara = focus.makeTextInfo(textInfos.POSITION_FIRST)
				tiPara.expand(textInfos.UNIT_PARAGRAPH)
				tiWord = focus.makeTextInfo(textInfos.POSITION_FIRST)
				tiWord.expand(textInfos.UNIT_WORD)
				tiChar = focus.makeTextInfo(textInfos.POSITION_FIRST)
				tiChar.expand(textInfos.UNIT_CHARACTER)
				caretChar = ""
				caretOffset = None
				try:
					tiCaret = focus.makeTextInfo(textInfos.POSITION_CARET)
					caretOffset = getattr(tiCaret, "_startOffset", None)
					tiCaret.expand(textInfos.UNIT_CHARACTER)
					caretChar = tiCaret.text
				except Exception:
					pass
				res["text"] = {
					"all": tiAll.text,
					"line": tiLine.text,
					"paragraph": tiPara.text,
					"word": tiWord.text,
					"char": tiChar.text,
					"caretChar": caretChar,
					"caretOffset": caretOffset,
					"isProtected": bool(getattr(focus, "isProtected", False)),
				}
			elif op == "uiaTextNavAndBookmark":
				focus = api.getFocusObject()
				ti = focus.makeTextInfo(textInfos.POSITION_FIRST)
				ti.expand(textInfos.UNIT_WORD)
				word0 = ti.text
				moved = ti.move(textInfos.UNIT_WORD, 1)
				ti.expand(textInfos.UNIT_WORD)
				word1 = ti.text
				bm = ti.bookmark
				del ti
				gc.collect()
				ti2 = focus.makeTextInfo(bm)
				bmText = ti2.text
				del ti2
				del bm
				gc.collect()
				tiPara = focus.makeTextInfo(textInfos.POSITION_FIRST)
				tiPara.expand(textInfos.UNIT_PARAGRAPH)
				res["uiaText"] = {
					"word0": word0,
					"moved": moved,
					"word1": word1,
					"bmText": bmText,
					"para": tiPara.text,
				}
			elif op == "doAction":
				focus = api.getFocusObject()
				focus.doAction()
			elif op == "doActionByName":
				target = cmd.get("name")
				fg = api.getForegroundObject()
				ch = getattr(fg, "firstChild", None)
				seen = 0
				found = None
				while ch is not None and seen < 32:
					if getattr(ch, "name", None) == target:
						found = ch
						break
					ch = getattr(ch, "next", None)
					seen += 1
				assert found is not None, f"missing foreground child {target!r} under {fg!r}"
				found.doAction()
			elif op == "doActionOnChild":
				focus = api.getFocusObject()
				idx = int(cmd.get("index", 0))
				ch = getattr(focus, "firstChild", None)
				for _ in range(idx):
					if ch is None:
						break
					ch = getattr(ch, "next", None)
				assert ch is not None, f"missing child {idx}"
				ch.doAction()
			elif op == "setValue":
				focus = api.getFocusObject()
				res["setValueOk"] = wineManager.setValue(focus.sessionId, focus.objectId, cmd["value"])
			elif op == "getObjectProps":
				focus = api.getFocusObject()
				res["snapshot"] = wineManager.getObjectProps(focus.sessionId, cmd["id"])
			elif op == "getWineEvents":
				with self._eventsLock:
					res["events"] = list(self._wineEvents)
			elif op == "clearWineEvents":
				with self._eventsLock:
					self._wineEvents.clear()
			elif op == "script":
				gesture = keyboardHandler.KeyboardInputGesture.fromName("NVDA+tab")
				scriptHandler.executeScript(
					getattr(globalCommands.commands, f"script_{cmd['name']}"),
					gesture,
				)
			elif op == "gesture":
				gesture = keyboardHandler.KeyboardInputGesture.fromName(cmd["name"])
				inputCore.manager.executeGesture(gesture)
			elif op == "exit":
				core.triggerNVDAExit()
		except Exception as e:
			res["ok"] = False
			res["error"] = str(e)
		self._writeReply(res)
'''

WIN32_DEMO_C = r"""
#define WIN32_LEAN_AND_MEAN
#define UNICODE
#define _UNICODE
#include <windows.h>
#include <commctrl.h>
#include <richedit.h>

#define ID_BTN_APPLY 101
#define ID_CHK_FEAT 102
#define ID_RAD_A 103
#define ID_RAD_B 104
#define ID_EDIT_MULTI 105
#define ID_EDIT_PW 106
#define ID_RICH_MULTI 107
#define ID_RICH_PW 108
#define ID_COMBO 109
#define ID_LIST 110
#define ID_TAB 111
#define ID_TREE 112
#define ID_LISTVIEW 113
#define ID_TRACKBAR 114
#define ID_STATUS 115
#define ID_STATIC_INFO 116
#define ID_MULTILIST 117
#define ID_BTN_DLG 118
#define ID_BTN_RACE 302
#define ID_BTN_NESTED 303
#define ID_BTN_NESTED_RACE 304

#define IDM_OPEN 201
#define IDM_EXIT 202
#define IDM_CHECK 203

static HWND g_main = NULL;
static HWND g_static = NULL;

static INT_PTR CALLBACK nested_dlg_proc(HWND hdlg, UINT msg, WPARAM wp, LPARAM lp) {
	(void)lp;
	if (msg == WM_INITDIALOG) {
		return TRUE;
	}
	if (msg == WM_COMMAND) {
		WORD cid = LOWORD(wp);
		if (cid == ID_BTN_NESTED_RACE) {
			if (g_main) {
				SetForegroundWindow(g_main);
			}
			return TRUE;
		}
		if (cid == IDOK || cid == IDCANCEL) {
			EndDialog(hdlg, cid);
			return TRUE;
		}
	}
	return FALSE;
}

static void show_nested_dialog(HWND owner, HINSTANCE hInst) {
	BYTE buf[512];
	memset(buf, 0, sizeof(buf));
	BYTE *p = buf;
	DLGTEMPLATE *dt = (DLGTEMPLATE *)p;
	dt->style = WS_POPUP | WS_CAPTION | WS_SYSMENU | DS_MODALFRAME | WS_VISIBLE;
	dt->cdit = 2;
	dt->x = 30;
	dt->y = 30;
	dt->cx = 150;
	dt->cy = 65;
	p += sizeof(DLGTEMPLATE);
	*(WORD *)p = 0; p += sizeof(WORD);
	*(WORD *)p = 0; p += sizeof(WORD);
	const wchar_t *title = L"Nested Dialog";
	memcpy(p, title, (wcslen(title) + 1) * sizeof(wchar_t));
	p += (wcslen(title) + 1) * sizeof(wchar_t);

	p = (BYTE *)(((uintptr_t)p + 3) & ~(uintptr_t)3);
	DLGITEMTEMPLATE *it1 = (DLGITEMTEMPLATE *)p;
	it1->style = WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_DEFPUSHBUTTON;
	it1->x = 10; it1->y = 30; it1->cx = 55; it1->cy = 14;
	it1->id = IDOK;
	p += sizeof(DLGITEMTEMPLATE);
	*(WORD *)p = 0xFFFF; p += sizeof(WORD);
	*(WORD *)p = 0x0080; p += sizeof(WORD);
	const wchar_t *ok = L"Nested OK";
	memcpy(p, ok, (wcslen(ok) + 1) * sizeof(wchar_t));
	p += (wcslen(ok) + 1) * sizeof(wchar_t);
	*(WORD *)p = 0; p += sizeof(WORD);

	p = (BYTE *)(((uintptr_t)p + 3) & ~(uintptr_t)3);
	DLGITEMTEMPLATE *it2 = (DLGITEMTEMPLATE *)p;
	it2->style = WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON;
	it2->x = 75; it2->y = 30; it2->cx = 60; it2->cy = 14;
	it2->id = ID_BTN_NESTED_RACE;
	p += sizeof(DLGITEMTEMPLATE);
	*(WORD *)p = 0xFFFF; p += sizeof(WORD);
	*(WORD *)p = 0x0080; p += sizeof(WORD);
	const wchar_t *race = L"Nested Race";
	memcpy(p, race, (wcslen(race) + 1) * sizeof(wchar_t));
	p += (wcslen(race) + 1) * sizeof(wchar_t);
	*(WORD *)p = 0;

	DialogBoxIndirectParamW(hInst, dt, owner, nested_dlg_proc, 0);
}

static INT_PTR CALLBACK demo_dlg_proc(HWND hdlg, UINT msg, WPARAM wp, LPARAM lp) {
	(void)lp;
	if (msg == WM_INITDIALOG) {
		return TRUE;
	}
	if (msg == WM_COMMAND) {
		WORD cid = LOWORD(wp);
		if (cid == ID_BTN_RACE) {
			HWND owner = GetWindow(hdlg, GW_OWNER);
			if (owner) {
				SetForegroundWindow(owner);
			}
			return TRUE;
		}
		if (cid == ID_BTN_NESTED) {
			show_nested_dialog(hdlg, (HINSTANCE)(LONG_PTR)GetWindowLongPtrW(hdlg, GWLP_HINSTANCE));
			return TRUE;
		}
		if (cid == IDOK || cid == IDCANCEL) {
			EndDialog(hdlg, cid);
			return TRUE;
		}
	}
	return FALSE;
}

static void show_demo_dialog(HWND owner, HINSTANCE hInst) {
	BYTE buf[1024];
	memset(buf, 0, sizeof(buf));
	BYTE *p = buf;
	DLGTEMPLATE *dt = (DLGTEMPLATE *)p;
	dt->style = WS_POPUP | WS_CAPTION | WS_SYSMENU | DS_MODALFRAME | WS_VISIBLE;
	dt->cdit = 4;
	dt->x = 20;
	dt->y = 20;
	dt->cx = 200;
	dt->cy = 90;
	p += sizeof(DLGTEMPLATE);
	*(WORD *)p = 0; p += sizeof(WORD); /* menu */
	*(WORD *)p = 0; p += sizeof(WORD); /* class */
	const wchar_t *title = L"Demo Dialog";
	memcpy(p, title, (wcslen(title) + 1) * sizeof(wchar_t));
	p += (wcslen(title) + 1) * sizeof(wchar_t);

	/* Item 1: Static body text */
	p = (BYTE *)(((uintptr_t)p + 3) & ~(uintptr_t)3);
	DLGITEMTEMPLATE *it1 = (DLGITEMTEMPLATE *)p;
	it1->style = WS_CHILD | WS_VISIBLE;
	it1->x = 10; it1->y = 10; it1->cx = 180; it1->cy = 16;
	it1->id = 301;
	p += sizeof(DLGITEMTEMPLATE);
	*(WORD *)p = 0xFFFF; p += sizeof(WORD);
	*(WORD *)p = 0x0082; p += sizeof(WORD); /* Static */
	const wchar_t *body = L"Dialog body text";
	memcpy(p, body, (wcslen(body) + 1) * sizeof(wchar_t));
	p += (wcslen(body) + 1) * sizeof(wchar_t);
	*(WORD *)p = 0; p += sizeof(WORD);

	/* Item 2: OK button */
	p = (BYTE *)(((uintptr_t)p + 3) & ~(uintptr_t)3);
	DLGITEMTEMPLATE *it2 = (DLGITEMTEMPLATE *)p;
	it2->style = WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_DEFPUSHBUTTON;
	it2->x = 10; it2->y = 45; it2->cx = 40; it2->cy = 14;
	it2->id = IDOK;
	p += sizeof(DLGITEMTEMPLATE);
	*(WORD *)p = 0xFFFF; p += sizeof(WORD);
	*(WORD *)p = 0x0080; p += sizeof(WORD); /* Button */
	const wchar_t *ok = L"OK";
	memcpy(p, ok, (wcslen(ok) + 1) * sizeof(wchar_t));
	p += (wcslen(ok) + 1) * sizeof(wchar_t);
	*(WORD *)p = 0; p += sizeof(WORD);

	/* Item 3: Race Owner button */
	p = (BYTE *)(((uintptr_t)p + 3) & ~(uintptr_t)3);
	DLGITEMTEMPLATE *it3 = (DLGITEMTEMPLATE *)p;
	it3->style = WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON;
	it3->x = 58; it3->y = 45; it3->cx = 58; it3->cy = 14;
	it3->id = ID_BTN_RACE;
	p += sizeof(DLGITEMTEMPLATE);
	*(WORD *)p = 0xFFFF; p += sizeof(WORD);
	*(WORD *)p = 0x0080; p += sizeof(WORD); /* Button */
	const wchar_t *race = L"Race Owner";
	memcpy(p, race, (wcslen(race) + 1) * sizeof(wchar_t));
	p += (wcslen(race) + 1) * sizeof(wchar_t);
	*(WORD *)p = 0; p += sizeof(WORD);

	/* Item 4: Nested Dialog button */
	p = (BYTE *)(((uintptr_t)p + 3) & ~(uintptr_t)3);
	DLGITEMTEMPLATE *it4 = (DLGITEMTEMPLATE *)p;
	it4->style = WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON;
	it4->x = 122; it4->y = 45; it4->cx = 68; it4->cy = 14;
	it4->id = ID_BTN_NESTED;
	p += sizeof(DLGITEMTEMPLATE);
	*(WORD *)p = 0xFFFF; p += sizeof(WORD);
	*(WORD *)p = 0x0080; p += sizeof(WORD); /* Button */
	const wchar_t *nested = L"Nested Dialog";
	memcpy(p, nested, (wcslen(nested) + 1) * sizeof(wchar_t));
	p += (wcslen(nested) + 1) * sizeof(wchar_t);
	*(WORD *)p = 0;

	DialogBoxIndirectParamW(hInst, dt, owner, demo_dlg_proc, 0);
}

static LRESULT CALLBACK tab_skip_edit_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	WNDPROC orig = (WNDPROC)GetPropW(hwnd, L"LindaOrigProc");
	LRESULT r = orig ? CallWindowProcW(orig, hwnd, msg, wp, lp) : DefWindowProcW(hwnd, msg, wp, lp);
	if (msg == WM_GETDLGCODE) {
		r &= ~(LRESULT)(DLGC_WANTTAB | DLGC_WANTALLKEYS);
	}
	return r;
}

static void make_tab_skip(HWND hwnd) {
	WNDPROC orig = (WNDPROC)(LONG_PTR)SetWindowLongPtrW(hwnd, GWLP_WNDPROC, (LONG_PTR)tab_skip_edit_proc);
	if (orig) {
		SetPropW(hwnd, L"LindaOrigProc", (HANDLE)orig);
	}
}

static LRESULT CALLBACK wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_COMMAND) {
		WORD cid = LOWORD(wp);
		if (cid == ID_BTN_APPLY && g_static) {
			SetWindowTextW(g_static, L"Applied OK");
			return 0;
		}
		if (cid == ID_BTN_DLG) {
			show_demo_dialog(hwnd, (HINSTANCE)(LONG_PTR)GetWindowLongPtrW(hwnd, GWLP_HINSTANCE));
			return 0;
		}
		if (cid == IDM_OPEN && g_static) {
			SetWindowTextW(g_static, L"Menu Opened");
			return 0;
		}
		if (cid == IDM_EXIT) {
			DestroyWindow(hwnd);
			return 0;
		}
	}
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE hPrev, LPWSTR cmd, int show) {
	(void)hPrev;
	(void)cmd;
	(void)show;
	INITCOMMONCONTROLSEX icc = {sizeof(icc), ICC_WIN95_CLASSES | ICC_TAB_CLASSES | ICC_LISTVIEW_CLASSES | ICC_TREEVIEW_CLASSES | ICC_BAR_CLASSES};
	InitCommonControlsEx(&icc);
	LoadLibraryW(L"msftedit.dll");

	WNDCLASSW wc = {0};
	wc.lpfnWndProc = wnd_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"LindaWin32Demo";
	wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
	RegisterClassW(&wc);

	HMENU hbar = CreateMenu();
	HMENU hfile = CreatePopupMenu();
	AppendMenuW(hfile, MF_STRING, IDM_OPEN, L"&Open\tCtrl+O");
	AppendMenuW(hfile, MF_STRING | MF_CHECKED, IDM_CHECK, L"&CheckItem\tCtrl+K");
	AppendMenuW(hfile, MF_STRING, IDM_EXIT, L"E&xit");
	AppendMenuW(hbar, MF_POPUP, (UINT_PTR)hfile, L"&File");

	g_main = CreateWindowExW(
		0, L"LindaWin32Demo", L"Linda Wine Win32 Demo",
		WS_OVERLAPPEDWINDOW | WS_VISIBLE,
		40, 40, 640, 520, NULL, hbar, hInst, NULL
	);

	CreateWindowExW(0, L"Button", L"&Apply", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
		10, 10, 100, 26, g_main, (HMENU)ID_BTN_APPLY, hInst, NULL);
	CreateWindowExW(0, L"Button", L"Enable feature", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_AUTOCHECKBOX,
		120, 10, 140, 26, g_main, (HMENU)ID_CHK_FEAT, hInst, NULL);
	CreateWindowExW(0, L"Button", L"Option A", WS_CHILD | WS_VISIBLE | WS_TABSTOP | WS_GROUP | BS_AUTORADIOBUTTON,
		270, 10, 90, 26, g_main, (HMENU)ID_RAD_A, hInst, NULL);
	CreateWindowExW(0, L"Button", L"Option B", WS_CHILD | WS_VISIBLE | BS_AUTORADIOBUTTON,
		370, 10, 90, 26, g_main, (HMENU)ID_RAD_B, hInst, NULL);

	g_static = CreateWindowExW(0, L"Static", L"Ready", WS_CHILD | WS_VISIBLE,
		470, 14, 150, 22, g_main, (HMENU)ID_STATIC_INFO, hInst, NULL);

	HWND hEdit = CreateWindowExW(WS_EX_CLIENTEDGE, L"Edit", L"Alpha beta\r\nGamma delta",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_MULTILINE | ES_AUTOVSCROLL,
		10, 45, 290, 60, g_main, (HMENU)ID_EDIT_MULTI, hInst, NULL);
	make_tab_skip(hEdit);
	CreateWindowExW(WS_EX_CLIENTEDGE, L"Edit", L"",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_PASSWORD | ES_AUTOHSCROLL,
		310, 45, 290, 26, g_main, (HMENU)ID_EDIT_PW, hInst, NULL);

	HWND hRich = CreateWindowExW(WS_EX_CLIENTEDGE, L"RICHEDIT50W", L"Rich one\r\nRich two",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_MULTILINE,
		10, 115, 290, 60, g_main, (HMENU)ID_RICH_MULTI, hInst, NULL);
	make_tab_skip(hRich);
	HWND hRichPw = CreateWindowExW(WS_EX_CLIENTEDGE, L"RICHEDIT50W", L"",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_PASSWORD,
		310, 115, 290, 26, g_main, (HMENU)ID_RICH_PW, hInst, NULL);
	make_tab_skip(hRichPw);

	HWND hCombo = CreateWindowExW(0, L"ComboBox", L"",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP | CBS_DROPDOWNLIST,
		10, 185, 160, 120, g_main, (HMENU)ID_COMBO, hInst, NULL);
	SendMessageW(hCombo, CB_ADDSTRING, 0, (LPARAM)L"First");
	SendMessageW(hCombo, CB_ADDSTRING, 0, (LPARAM)L"Second");
	SendMessageW(hCombo, CB_SETCURSEL, 0, 0);

	HWND hList = CreateWindowExW(WS_EX_CLIENTEDGE, L"ListBox", L"",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP | LBS_NOTIFY | LBS_HASSTRINGS,
		180, 185, 160, 70, g_main, (HMENU)ID_LIST, hInst, NULL);
	SendMessageW(hList, LB_ADDSTRING, 0, (LPARAM)L"Apple");
	SendMessageW(hList, LB_ADDSTRING, 0, (LPARAM)L"Banana");
	SendMessageW(hList, LB_SETCURSEL, 0, 0);

	HWND hTab = CreateWindowExW(0, WC_TABCONTROLW, L"",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP,
		350, 185, 250, 60, g_main, (HMENU)ID_TAB, hInst, NULL);
	TCITEMW tci = {0};
	tci.mask = TCIF_TEXT;
	tci.pszText = (LPWSTR)L"Tab One";
	SendMessageW(hTab, TCM_INSERTITEMW, 0, (LPARAM)&tci);
	tci.pszText = (LPWSTR)L"Tab Two";
	SendMessageW(hTab, TCM_INSERTITEMW, 1, (LPARAM)&tci);

	HWND hTree = CreateWindowExW(WS_EX_CLIENTEDGE, WC_TREEVIEWW, L"",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP | TVS_HASBUTTONS | TVS_HASLINES | TVS_LINESATROOT,
		10, 265, 200, 110, g_main, (HMENU)ID_TREE, hInst, NULL);
	TVINSERTSTRUCTW tvis = {0};
	tvis.hParent = TVI_ROOT;
	tvis.hInsertAfter = TVI_LAST;
	tvis.item.mask = TVIF_TEXT;
	tvis.item.pszText = (LPWSTR)L"RootNode";
	HTREEITEM hRoot = (HTREEITEM)SendMessageW(hTree, TVM_INSERTITEMW, 0, (LPARAM)&tvis);
	tvis.hParent = hRoot;
	tvis.item.pszText = (LPWSTR)L"ChildNode";
	SendMessageW(hTree, TVM_INSERTITEMW, 0, (LPARAM)&tvis);
	SendMessageW(hTree, TVM_SELECTITEM, TVGN_CARET, (LPARAM)hRoot);

	HWND hLv = CreateWindowExW(WS_EX_CLIENTEDGE, WC_LISTVIEWW, L"",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP | LVS_REPORT,
		220, 265, 240, 110, g_main, (HMENU)ID_LISTVIEW, hInst, NULL);
	LVCOLUMNW lvc = {0};
	lvc.mask = LVCF_TEXT | LVCF_WIDTH;
	lvc.cx = 100;
	lvc.pszText = (LPWSTR)L"Name";
	SendMessageW(hLv, LVM_INSERTCOLUMNW, 0, (LPARAM)&lvc);
	lvc.pszText = (LPWSTR)L"Value";
	SendMessageW(hLv, LVM_INSERTCOLUMNW, 1, (LPARAM)&lvc);
	LVITEMW lvi = {0};
	lvi.mask = LVIF_TEXT;
	lvi.iItem = 0;
	lvi.pszText = (LPWSTR)L"RowZero";
	SendMessageW(hLv, LVM_INSERTITEMW, 0, (LPARAM)&lvi);

	HWND hTrack = CreateWindowExW(0, TRACKBAR_CLASSW, L"",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP,
		470, 265, 130, 35, g_main, (HMENU)ID_TRACKBAR, hInst, NULL);
	SendMessageW(hTrack, TBM_SETRANGE, TRUE, MAKELONG(0, 100));
	SendMessageW(hTrack, TBM_SETPOS, TRUE, 42);

	HWND hStatus = CreateWindowExW(0, STATUSCLASSNAMEW, L"",
		WS_CHILD | WS_VISIBLE,
		0, 0, 0, 0, g_main, (HMENU)ID_STATUS, hInst, NULL);
	SendMessageW(hStatus, SB_SETTEXTW, 0, (LPARAM)L"Status Ready");

	HWND hMulti = CreateWindowExW(WS_EX_CLIENTEDGE, L"ListBox", L"",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP | LBS_MULTIPLESEL | LBS_HASSTRINGS | LBS_NOTIFY,
		10, 385, 220, 60, g_main, (HMENU)ID_MULTILIST, hInst, NULL);
	wchar_t long_item[1201];
	for (int i = 0; i < 1200; ++i) long_item[i] = L'M';
	long_item[1200] = L'\0';
	SendMessageW(hMulti, LB_ADDSTRING, 0, (LPARAM)long_item);
	SendMessageW(hMulti, LB_ADDSTRING, 0, (LPARAM)L"SelectedTwo");
	SendMessageW(hMulti, LB_SETSEL, FALSE, 0);
	SendMessageW(hMulti, LB_SETSEL, TRUE, 1);
	SendMessageW(hMulti, LB_SETCARETINDEX, 0, FALSE);

	CreateWindowExW(0, L"Button", L"Open Dialog", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
		240, 385, 120, 26, g_main, (HMENU)ID_BTN_DLG, hInst, NULL);

	SetFocus(GetDlgItem(g_main, ID_BTN_APPLY));
	(void)hEdit;

	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		if (!IsDialogMessageW(g_main, &msg)) {
			TranslateMessage(&msg);
			DispatchMessageW(&msg);
		}
	}
	return 0;
}
"""

UIA_DEMO_CPP = r"""
#define WIN32_LEAN_AND_MEAN
#define UNICODE
#define _UNICODE
#include <windows.h>
#include <uiautomation.h>
#include <stdio.h>
#include <string.h>

class UiaTextRange;
class UiaRootProvider;
class UiaExpandNode;

class UiaChildProvider :
	public IRawElementProviderSimple,
	public IRawElementProviderFragment,
	public IInvokeProvider,
	public IToggleProvider,
	public IValueProvider,
	public ITextProvider
{
public:
	LONG ref_ = 1;
	HWND hwnd_;
	UiaRootProvider *parent_;
	bool toggled_ = false;
	bool focused_ = true;
	wchar_t name_[128] = L"Custom UIA Toggle";
	wchar_t value_[128] = L"InitialValue";

	UiaChildProvider(HWND hwnd, UiaRootProvider *parent) : hwnd_(hwnd), parent_(parent) {}

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		*ppv = nullptr;
		if (riid == IID_IUnknown || riid == IID_IRawElementProviderSimple) {
			*ppv = static_cast<IRawElementProviderSimple *>(this);
		} else if (riid == IID_IRawElementProviderFragment) {
			*ppv = static_cast<IRawElementProviderFragment *>(this);
		} else if (riid == IID_IInvokeProvider) {
			*ppv = static_cast<IInvokeProvider *>(this);
		} else if (riid == IID_IToggleProvider) {
			*ppv = static_cast<IToggleProvider *>(this);
		} else if (riid == IID_IValueProvider) {
			*ppv = static_cast<IValueProvider *>(this);
		} else if (riid == IID_ITextProvider) {
			*ppv = static_cast<ITextProvider *>(this);
		} else {
			return E_NOINTERFACE;
		}
		AddRef();
		return S_OK;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return (ULONG)InterlockedIncrement(&ref_); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG c = (ULONG)InterlockedDecrement(&ref_);
		if (c == 0) delete this;
		return c;
	}

	HRESULT STDMETHODCALLTYPE get_ProviderOptions(ProviderOptions *p) override {
		*p = (ProviderOptions)(ProviderOptions_ServerSideProvider | ProviderOptions_UseComThreading);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPatternProvider(PATTERNID pid, IUnknown **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		if (pid == UIA_InvokePatternId) *p = static_cast<IInvokeProvider *>(this);
		else if (pid == UIA_TogglePatternId) *p = static_cast<IToggleProvider *>(this);
		else if (pid == UIA_ValuePatternId) *p = static_cast<IValueProvider *>(this);
		else if (pid == UIA_TextPatternId) *p = static_cast<ITextProvider *>(this);
		if (*p) { (*p)->AddRef(); }
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPropertyValue(PROPERTYID pid, VARIANT *p) override {
		VariantInit(p);
		if (pid == UIA_NamePropertyId) {
			p->vt = VT_BSTR;
			p->bstrVal = SysAllocString(name_);
		} else if (pid == UIA_ControlTypePropertyId) {
			p->vt = VT_I4;
			p->lVal = UIA_CheckBoxControlTypeId;
		} else if (pid == UIA_FrameworkIdPropertyId) {
			p->vt = VT_BSTR;
			p->bstrVal = SysAllocString(L"LindaCustomUIA");
		} else if (pid == UIA_IsEnabledPropertyId || pid == UIA_IsKeyboardFocusablePropertyId) {
			p->vt = VT_BOOL;
			p->boolVal = VARIANT_TRUE;
		} else if (pid == UIA_HasKeyboardFocusPropertyId) {
			p->vt = VT_BOOL;
			p->boolVal = focused_ ? VARIANT_TRUE : VARIANT_FALSE;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(IRawElementProviderSimple **p) override {
		*p = nullptr;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE Navigate(NavigateDirection dir, IRawElementProviderFragment **p) override;
	HRESULT STDMETHODCALLTYPE GetRuntimeId(SAFEARRAY **p) override {
		*p = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_BoundingRectangle(UiaRect *p) override {
		RECT r = {0};
		GetWindowRect(hwnd_, &r);
		p->left = (double)r.left + 10;
		p->top = (double)r.top + 10;
		p->width = 200;
		p->height = 40;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetEmbeddedFragmentRoots(SAFEARRAY **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE SetFocus() override { ::SetFocus(hwnd_); return S_OK; }
	HRESULT STDMETHODCALLTYPE get_FragmentRoot(IRawElementProviderFragmentRoot **p) override;

	HRESULT STDMETHODCALLTYPE Invoke() override { return Toggle(); }
	HRESULT STDMETHODCALLTYPE Toggle() override {
		toggled_ = !toggled_;
		wcscpy(name_, toggled_ ? L"Custom UIA Toggled" : L"Custom UIA Toggle");
		VARIANT oldV, newV;
		VariantInit(&oldV);
		VariantInit(&newV);
		newV.vt = VT_BSTR;
		newV.bstrVal = SysAllocString(name_);
		UiaRaiseAutomationPropertyChangedEvent(static_cast<IRawElementProviderSimple *>(this), UIA_NamePropertyId, oldV, newV);
		VariantClear(&newV);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ToggleState(ToggleState *p) override {
		*p = toggled_ ? ToggleState_On : ToggleState_Off;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE SetValue(LPCWSTR val) override {
		wcsncpy(value_, val ? val : L"", 127);
		value_[127] = L'\0';
		VARIANT oldV, newV;
		VariantInit(&oldV);
		VariantInit(&newV);
		newV.vt = VT_BSTR;
		newV.bstrVal = SysAllocString(value_);
		UiaRaiseAutomationPropertyChangedEvent(
			static_cast<IRawElementProviderSimple *>(this), UIA_ValueValuePropertyId, oldV, newV
		);
		VariantClear(&newV);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_Value(BSTR *p) override { *p = SysAllocString(value_); return S_OK; }
	HRESULT STDMETHODCALLTYPE get_IsReadOnly(BOOL *p) override { *p = FALSE; return S_OK; }

	HRESULT STDMETHODCALLTYPE GetSelection(SAFEARRAY **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE GetVisibleRanges(SAFEARRAY **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE RangeFromChild(IRawElementProviderSimple *, ITextRangeProvider **p) override {
		*p = nullptr; return S_OK;
	}
	HRESULT STDMETHODCALLTYPE RangeFromPoint(UiaPoint, ITextRangeProvider **p) override;
	HRESULT STDMETHODCALLTYPE get_DocumentRange(ITextRangeProvider **p) override;
	HRESULT STDMETHODCALLTYPE get_SupportedTextSelection(SupportedTextSelection *p) override {
		*p = SupportedTextSelection_Single;
		return S_OK;
	}
};

class UiaTextRange : public ITextRangeProvider {
public:
	LONG ref_ = 1;
	int start_ = 0;
	int end_ = 16;
	const wchar_t *text_ = L"UIA Text Content";

	UiaTextRange(int s, int e) : start_(s), end_(e) {}
	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		if (riid == IID_IUnknown || riid == IID_ITextRangeProvider) {
			*ppv = static_cast<ITextRangeProvider *>(this);
			AddRef();
			return S_OK;
		}
		*ppv = nullptr;
		return E_NOINTERFACE;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return (ULONG)InterlockedIncrement(&ref_); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG c = (ULONG)InterlockedDecrement(&ref_);
		if (c == 0) delete this;
		return c;
	}
	HRESULT STDMETHODCALLTYPE Clone(ITextRangeProvider **p) override { *p = new UiaTextRange(start_, end_); return S_OK; }
	HRESULT STDMETHODCALLTYPE Compare(ITextRangeProvider *o, BOOL *p) override {
		UiaTextRange *orng = static_cast<UiaTextRange *>(o);
		*p = (orng && start_ == orng->start_ && end_ == orng->end_) ? TRUE : FALSE;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE CompareEndpoints(TextPatternRangeEndpoint e1, ITextRangeProvider *o, TextPatternRangeEndpoint e2, int *p) override {
		UiaTextRange *orng = static_cast<UiaTextRange *>(o);
		int v1 = (e1 == TextPatternRangeEndpoint_Start) ? start_ : end_;
		int v2 = orng ? ((e2 == TextPatternRangeEndpoint_Start) ? orng->start_ : orng->end_) : 0;
		*p = (v1 < v2) ? -1 : ((v1 > v2) ? 1 : 0);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE ExpandToEnclosingUnit(TextUnit unit) override {
		if (unit == TextUnit_Character) {
			if (start_ < 0) start_ = 0;
			if (start_ > 16) start_ = 16;
			end_ = (start_ < 16) ? (start_ + 1) : 16;
		} else if (unit == TextUnit_Word) {
			if (start_ < 4) { start_ = 0; end_ = 3; }
			else if (start_ < 9) { start_ = 4; end_ = 8; }
			else { start_ = 9; end_ = 16; }
		} else {
			start_ = 0;
			end_ = 16;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE FindAttribute(TEXTATTRIBUTEID, VARIANT, BOOL, ITextRangeProvider **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE FindText(BSTR, BOOL, BOOL, ITextRangeProvider **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE GetAttributeValue(TEXTATTRIBUTEID, VARIANT *p) override { VariantInit(p); return S_OK; }
	HRESULT STDMETHODCALLTYPE GetBoundingRectangles(SAFEARRAY **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE GetChildren(SAFEARRAY **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE GetEnclosingElement(IRawElementProviderSimple **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE GetText(int maxLen, BSTR *p) override {
		int len = end_ - start_;
		if (len < 0) len = 0;
		if (maxLen >= 0 && maxLen < len) len = maxLen;
		*p = SysAllocStringLen(text_ + start_, (UINT)len);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Move(TextUnit unit, int count, int *moved) override {
		if (unit == TextUnit_Word) {
			static const int starts[3] = {0, 4, 9};
			int cur = (start_ < 4) ? 0 : ((start_ < 9) ? 1 : 2);
			int nxt = cur + count;
			if (nxt < 0) nxt = 0;
			if (nxt > 2) nxt = 2;
			if (moved) *moved = nxt - cur;
			start_ = starts[nxt];
			end_ = start_;
			return S_OK;
		}
		int ns = start_ + count;
		if (ns < 0) ns = 0;
		if (ns > 16) ns = 16;
		if (moved) *moved = ns - start_;
		start_ = ns;
		end_ = ns;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE MoveEndpointByUnit(TextPatternRangeEndpoint ep, TextUnit, int count, int *moved) override {
		int &target = (ep == TextPatternRangeEndpoint_Start) ? start_ : end_;
		int nt = target + count;
		if (nt < 0) nt = 0;
		if (nt > 16) nt = 16;
		if (moved) *moved = nt - target;
		target = nt;
		if (start_ > end_) {
			if (ep == TextPatternRangeEndpoint_Start) end_ = start_;
			else start_ = end_;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE MoveEndpointByRange(TextPatternRangeEndpoint e1, ITextRangeProvider *o, TextPatternRangeEndpoint e2) override {
		UiaTextRange *orng = static_cast<UiaTextRange *>(o);
		int v = orng ? ((e2 == TextPatternRangeEndpoint_Start) ? orng->start_ : orng->end_) : 0;
		if (e1 == TextPatternRangeEndpoint_Start) start_ = v; else end_ = v;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Select() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE AddToSelection() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE RemoveFromSelection() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE ScrollIntoView(BOOL) override { return S_OK; }
};

class UiaExpandNode :
	public IRawElementProviderSimple,
	public IRawElementProviderFragment,
	public IExpandCollapseProvider
{
public:
	LONG ref_ = 1;
	HWND hwnd_;
	UiaRootProvider *parent_;
	UiaChildProvider *prev_;
	bool expanded_ = false;
	wchar_t name_[128] = L"ExpandNode";

	UiaExpandNode(HWND hwnd, UiaRootProvider *parent, UiaChildProvider *prev)
		: hwnd_(hwnd), parent_(parent), prev_(prev) {}

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		*ppv = nullptr;
		if (riid == IID_IUnknown || riid == IID_IRawElementProviderSimple) {
			*ppv = static_cast<IRawElementProviderSimple *>(this);
		} else if (riid == IID_IRawElementProviderFragment) {
			*ppv = static_cast<IRawElementProviderFragment *>(this);
		} else if (riid == IID_IExpandCollapseProvider) {
			*ppv = static_cast<IExpandCollapseProvider *>(this);
		} else {
			return E_NOINTERFACE;
		}
		AddRef();
		return S_OK;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return (ULONG)InterlockedIncrement(&ref_); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG c = (ULONG)InterlockedDecrement(&ref_);
		if (c == 0) delete this;
		return c;
	}
	HRESULT STDMETHODCALLTYPE get_ProviderOptions(ProviderOptions *p) override {
		*p = (ProviderOptions)(ProviderOptions_ServerSideProvider | ProviderOptions_UseComThreading);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPatternProvider(PATTERNID pid, IUnknown **p) override {
		if (!p) return E_POINTER;
		*p = nullptr;
		if (pid == UIA_ExpandCollapsePatternId) {
			*p = static_cast<IExpandCollapseProvider *>(this);
			(*p)->AddRef();
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPropertyValue(PROPERTYID pid, VARIANT *p) override {
		VariantInit(p);
		if (pid == UIA_NamePropertyId) {
			p->vt = VT_BSTR;
			p->bstrVal = SysAllocString(name_);
		} else if (pid == UIA_ControlTypePropertyId) {
			p->vt = VT_I4;
			p->lVal = UIA_ButtonControlTypeId;
		} else if (pid == UIA_IsEnabledPropertyId || pid == UIA_IsKeyboardFocusablePropertyId) {
			p->vt = VT_BOOL;
			p->boolVal = VARIANT_TRUE;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(IRawElementProviderSimple **p) override {
		*p = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Navigate(NavigateDirection dir, IRawElementProviderFragment **p) override;
	HRESULT STDMETHODCALLTYPE GetRuntimeId(SAFEARRAY **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_BoundingRectangle(UiaRect *p) override {
		RECT r = {0};
		GetWindowRect(hwnd_, &r);
		p->left = (double)r.left + 10;
		p->top = (double)r.top + 60;
		p->width = 200;
		p->height = 30;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetEmbeddedFragmentRoots(SAFEARRAY **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE SetFocus() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE get_FragmentRoot(IRawElementProviderFragmentRoot **p) override;
	HRESULT STDMETHODCALLTYPE Expand() override { expanded_ = true; return S_OK; }
	HRESULT STDMETHODCALLTYPE Collapse() override { expanded_ = false; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_ExpandCollapseState(ExpandCollapseState *p) override {
		*p = expanded_ ? ExpandCollapseState_Expanded : ExpandCollapseState_Collapsed;
		return S_OK;
	}
};

class UiaRootProvider :
	public IRawElementProviderSimple,
	public IRawElementProviderFragment,
	public IRawElementProviderFragmentRoot
{
public:
	LONG ref_ = 1;
	HWND hwnd_;
	UiaChildProvider *child_;
	UiaExpandNode *expand_;

	explicit UiaRootProvider(HWND hwnd) : hwnd_(hwnd) {
		child_ = new UiaChildProvider(hwnd, this);
		expand_ = new UiaExpandNode(hwnd, this, child_);
	}
	~UiaRootProvider() {
		if (expand_) expand_->Release();
		if (child_) child_->Release();
	}
	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		*ppv = nullptr;
		if (riid == IID_IUnknown || riid == IID_IRawElementProviderSimple) {
			*ppv = static_cast<IRawElementProviderSimple *>(this);
		} else if (riid == IID_IRawElementProviderFragment) {
			*ppv = static_cast<IRawElementProviderFragment *>(this);
		} else if (riid == IID_IRawElementProviderFragmentRoot) {
			*ppv = static_cast<IRawElementProviderFragmentRoot *>(this);
		} else {
			return E_NOINTERFACE;
		}
		AddRef();
		return S_OK;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return (ULONG)InterlockedIncrement(&ref_); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG c = (ULONG)InterlockedDecrement(&ref_);
		if (c == 0) delete this;
		return c;
	}
	HRESULT STDMETHODCALLTYPE get_ProviderOptions(ProviderOptions *p) override {
		*p = (ProviderOptions)(ProviderOptions_ServerSideProvider | ProviderOptions_UseComThreading);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPatternProvider(PATTERNID, IUnknown **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE GetPropertyValue(PROPERTYID pid, VARIANT *p) override {
		VariantInit(p);
		if (pid == UIA_NamePropertyId) {
			p->vt = VT_BSTR;
			p->bstrVal = SysAllocString(L"UIA Demo Root");
		} else if (pid == UIA_ControlTypePropertyId) {
			p->vt = VT_I4;
			p->lVal = UIA_WindowControlTypeId;
		} else if (pid == UIA_IsEnabledPropertyId || pid == UIA_IsKeyboardFocusablePropertyId) {
			p->vt = VT_BOOL;
			p->boolVal = VARIANT_TRUE;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(IRawElementProviderSimple **p) override {
		return UiaHostProviderFromHwnd(hwnd_, p);
	}
	HRESULT STDMETHODCALLTYPE Navigate(NavigateDirection dir, IRawElementProviderFragment **p) override {
		*p = nullptr;
		if (dir == NavigateDirection_FirstChild) {
			*p = static_cast<IRawElementProviderFragment *>(child_);
			(*p)->AddRef();
		} else if (dir == NavigateDirection_LastChild) {
			*p = static_cast<IRawElementProviderFragment *>(expand_);
			(*p)->AddRef();
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetRuntimeId(SAFEARRAY **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_BoundingRectangle(UiaRect *p) override {
		RECT r = {0};
		GetWindowRect(hwnd_, &r);
		p->left = (double)r.left;
		p->top = (double)r.top;
		p->width = (double)(r.right - r.left);
		p->height = (double)(r.bottom - r.top);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetEmbeddedFragmentRoots(SAFEARRAY **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE SetFocus() override { ::SetFocus(hwnd_); return S_OK; }
	HRESULT STDMETHODCALLTYPE get_FragmentRoot(IRawElementProviderFragmentRoot **p) override {
		*p = static_cast<IRawElementProviderFragmentRoot *>(this);
		(*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE ElementProviderFromPoint(double, double, IRawElementProviderFragment **p) override {
		*p = static_cast<IRawElementProviderFragment *>(child_);
		(*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetFocus(IRawElementProviderFragment **p) override {
		*p = static_cast<IRawElementProviderFragment *>(child_);
		(*p)->AddRef();
		return S_OK;
	}
};

HRESULT STDMETHODCALLTYPE UiaChildProvider::Navigate(NavigateDirection dir, IRawElementProviderFragment **p) {
	*p = nullptr;
	if (dir == NavigateDirection_Parent && parent_) {
		*p = static_cast<IRawElementProviderFragment *>(parent_);
		(*p)->AddRef();
	} else if (dir == NavigateDirection_NextSibling && parent_ && parent_->expand_) {
		*p = static_cast<IRawElementProviderFragment *>(parent_->expand_);
		(*p)->AddRef();
	}
	return S_OK;
}
HRESULT STDMETHODCALLTYPE UiaExpandNode::Navigate(NavigateDirection dir, IRawElementProviderFragment **p) {
	*p = nullptr;
	if (dir == NavigateDirection_Parent && parent_) {
		*p = static_cast<IRawElementProviderFragment *>(parent_);
		(*p)->AddRef();
	} else if (dir == NavigateDirection_PreviousSibling && prev_) {
		*p = static_cast<IRawElementProviderFragment *>(prev_);
		(*p)->AddRef();
	}
	return S_OK;
}
HRESULT STDMETHODCALLTYPE UiaExpandNode::get_FragmentRoot(IRawElementProviderFragmentRoot **p) {
	*p = static_cast<IRawElementProviderFragmentRoot *>(parent_);
	if (*p) (*p)->AddRef();
	return S_OK;
}
HRESULT STDMETHODCALLTYPE UiaChildProvider::get_FragmentRoot(IRawElementProviderFragmentRoot **p) {
	*p = static_cast<IRawElementProviderFragmentRoot *>(parent_);
	if (*p) (*p)->AddRef();
	return S_OK;
}
HRESULT STDMETHODCALLTYPE UiaChildProvider::RangeFromPoint(UiaPoint, ITextRangeProvider **p) {
	*p = new UiaTextRange(0, 16);
	return S_OK;
}
HRESULT STDMETHODCALLTYPE UiaChildProvider::get_DocumentRange(ITextRangeProvider **p) {
	*p = new UiaTextRange(0, 16);
	return S_OK;
}

static UiaRootProvider *g_root = nullptr;

static LRESULT CALLBACK uia_wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_GETOBJECT && (LONG)lp == UiaRootObjectId) {
		if (!g_root) g_root = new UiaRootProvider(hwnd);
		return UiaReturnRawElementProvider(hwnd, wp, lp, static_cast<IRawElementProviderSimple *>(g_root));
	}
	if (msg == WM_KEYDOWN && (wp == VK_SPACE || wp == VK_RETURN)) {
		if (g_root && g_root->child_) g_root->child_->Toggle();
		return 0;
	}
	if (msg == WM_KEYDOWN && wp == VK_F2) {
		if (g_root && g_root->expand_) {
			wcscpy(g_root->expand_->name_, L"ExpandNodeRenamed");
			VARIANT oldV, newV;
			VariantInit(&oldV);
			VariantInit(&newV);
			newV.vt = VT_BSTR;
			newV.bstrVal = SysAllocString(L"ExpandNodeRenamed");
			UiaRaiseAutomationPropertyChangedEvent(
				static_cast<IRawElementProviderSimple *>(g_root->expand_), UIA_NamePropertyId, oldV, newV
			);
			VariantClear(&newV);
			UiaRaiseStructureChangedEvent(
				static_cast<IRawElementProviderSimple *>(g_root), StructureChangeType_ChildAdded, nullptr, 0
			);
		}
		return 0;
	}
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE, LPWSTR, int) {
	CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
	WNDCLASSW wc = {0};
	wc.lpfnWndProc = uia_wnd_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"LindaUiaDemo";
	wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
	RegisterClassW(&wc);
	HWND hwnd = CreateWindowExW(
		0, L"LindaUiaDemo", L"Linda Wine UIA Demo",
		WS_OVERLAPPEDWINDOW | WS_VISIBLE,
		80, 80, 400, 300, nullptr, nullptr, hInst, nullptr
	);
	g_root = new UiaRootProvider(hwnd);
	SetFocus(hwnd);
	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	if (g_root) {
		g_root->Release();
		g_root = nullptr;
	}
	CoUninitialize();
	return 0;
}
"""


LATE_UIA_DEMO_CPP = r"""
#define WIN32_LEAN_AND_MEAN
#define UNICODE
#define _UNICODE
#include <windows.h>
#include <uiautomation.h>
#include <string.h>

typedef LRESULT(WINAPI *pfn_UiaReturnRawElementProvider)(
	HWND, WPARAM, LPARAM, IRawElementProviderSimple *
);
typedef HRESULT(WINAPI *pfn_UiaRaiseAutomationPropertyChangedEvent)(
	IRawElementProviderSimple *, PROPERTYID, VARIANT, VARIANT
);
typedef HRESULT(WINAPI *pfn_UiaHostProviderFromHwnd)(HWND, IRawElementProviderSimple **);

static pfn_UiaReturnRawElementProvider g_pUiaReturn = nullptr;
static pfn_UiaRaiseAutomationPropertyChangedEvent g_pUiaPropChanged = nullptr;
static pfn_UiaHostProviderFromHwnd g_pUiaHost = nullptr;

class LateChildProvider :
	public IRawElementProviderSimple,
	public IRawElementProviderFragment
{
public:
	LONG ref_ = 1;
	HWND hwnd_;
	wchar_t name_[128] = L"Late UIA Init";

	explicit LateChildProvider(HWND hwnd) : hwnd_(hwnd) {}

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		*ppv = nullptr;
		if (riid == IID_IUnknown || riid == IID_IRawElementProviderSimple) {
			*ppv = static_cast<IRawElementProviderSimple *>(this);
		} else if (riid == IID_IRawElementProviderFragment) {
			*ppv = static_cast<IRawElementProviderFragment *>(this);
		} else {
			return E_NOINTERFACE;
		}
		AddRef();
		return S_OK;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return (ULONG)InterlockedIncrement(&ref_); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG c = (ULONG)InterlockedDecrement(&ref_);
		if (c == 0) delete this;
		return c;
	}
	HRESULT STDMETHODCALLTYPE get_ProviderOptions(ProviderOptions *p) override {
		*p = (ProviderOptions)(ProviderOptions_ServerSideProvider | ProviderOptions_UseComThreading);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPatternProvider(PATTERNID, IUnknown **p) override {
		*p = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPropertyValue(PROPERTYID pid, VARIANT *p) override {
		VariantInit(p);
		if (pid == UIA_NamePropertyId) {
			p->vt = VT_BSTR;
			p->bstrVal = SysAllocString(name_);
		} else if (pid == UIA_ControlTypePropertyId) {
			p->vt = VT_I4;
			p->lVal = UIA_ButtonControlTypeId;
		} else if (pid == UIA_IsEnabledPropertyId || pid == UIA_IsKeyboardFocusablePropertyId ||
			pid == UIA_HasKeyboardFocusPropertyId) {
			p->vt = VT_BOOL;
			p->boolVal = VARIANT_TRUE;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(IRawElementProviderSimple **p) override {
		if (g_pUiaHost) {
			return g_pUiaHost(hwnd_, p);
		}
		*p = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Navigate(NavigateDirection, IRawElementProviderFragment **p) override {
		*p = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetRuntimeId(SAFEARRAY **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_BoundingRectangle(UiaRect *p) override {
		RECT r = {0};
		GetWindowRect(hwnd_, &r);
		p->left = (double)r.left;
		p->top = (double)r.top;
		p->width = (double)(r.right - r.left);
		p->height = (double)(r.bottom - r.top);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetEmbeddedFragmentRoots(SAFEARRAY **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE SetFocus() override { ::SetFocus(hwnd_); return S_OK; }
	HRESULT STDMETHODCALLTYPE get_FragmentRoot(IRawElementProviderFragmentRoot **p) override {
		*p = nullptr;
		return S_OK;
	}
};

static LateChildProvider *g_late_prov = nullptr;
static HWND g_child_uia = NULL;
static bool g_uia_loaded = false;
static HMODULE g_plugin_dll = NULL;
typedef HWND (*pfn_CreatePluginUiaWindow)(HWND parent);
typedef void (*pfn_DestroyPluginUiaWindow)(void);
typedef void (*pfn_FocusAndFirePluginEvents)(void);
static pfn_DestroyPluginUiaWindow g_pDestroyPlugin = nullptr;

#define WM_LINDA_DESTROY_PLUGIN (WM_APP + 1)

static void load_uia_late() {
	if (g_uia_loaded) return;
	HMODULE hm = LoadLibraryW(L"uiautomationcore.dll");
	if (hm) {
		g_pUiaReturn = (pfn_UiaReturnRawElementProvider)(void *)GetProcAddress(hm, "UiaReturnRawElementProvider");
		g_pUiaPropChanged = (pfn_UiaRaiseAutomationPropertyChangedEvent)(void *)GetProcAddress(
			hm, "UiaRaiseAutomationPropertyChangedEvent"
		);
		g_pUiaHost = (pfn_UiaHostProviderFromHwnd)(void *)GetProcAddress(hm, "UiaHostProviderFromHwnd");
		g_uia_loaded = true;
	}
}

static void load_late_plugin(HWND main_hwnd, bool focus_on_create) {
	if (g_plugin_dll) return;
#ifdef _WIN64
	const wchar_t *dll_name = L"late_plugin64.dll";
#else
	const wchar_t *dll_name = L"late_plugin32.dll";
#endif
	g_plugin_dll = LoadLibraryW(dll_name);
	if (g_plugin_dll) {
		pfn_CreatePluginUiaWindow create_fn = (pfn_CreatePluginUiaWindow)(void *)GetProcAddress(
			g_plugin_dll, "CreatePluginUiaWindow"
		);
		g_pDestroyPlugin = (pfn_DestroyPluginUiaWindow)(void *)GetProcAddress(
			g_plugin_dll, "DestroyPluginUiaWindow"
		);
		if (create_fn) {
			HWND plugin_child = create_fn(main_hwnd);
			if (plugin_child && focus_on_create) {
				SetFocus(plugin_child);
			}
		}
	}
}

static void load_and_fire_back_to_back(HWND main_hwnd) {
	load_late_plugin(main_hwnd, false);
	if (g_plugin_dll) {
		pfn_FocusAndFirePluginEvents fire_fn = (pfn_FocusAndFirePluginEvents)(void *)GetProcAddress(
			g_plugin_dll, "FocusAndFirePluginEvents"
		);
		if (fire_fn) {
			fire_fn();
		}
	}
}

static LRESULT CALLBACK late_child_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_GETOBJECT && (LONG)lp == UiaRootObjectId && g_pUiaReturn) {
		if (!g_late_prov) g_late_prov = new LateChildProvider(hwnd);
		return g_pUiaReturn(hwnd, wp, lp, static_cast<IRawElementProviderSimple *>(g_late_prov));
	}
	if (msg == WM_KEYDOWN && wp == VK_F4) {
		load_late_plugin(GetParent(hwnd), true);
		return 0;
	}
	if (msg == WM_KEYDOWN && wp == VK_F6) {
		load_and_fire_back_to_back(GetParent(hwnd));
		return 0;
	}
	if (msg == WM_KEYDOWN && wp == VK_SPACE) {
		if (g_late_prov && g_pUiaPropChanged) {
			wcscpy(g_late_prov->name_, L"Late UIA Clicked");
			VARIANT ov, nv;
			VariantInit(&ov);
			VariantInit(&nv);
			nv.vt = VT_BSTR;
			nv.bstrVal = SysAllocString(L"Late UIA Clicked");
			g_pUiaPropChanged(static_cast<IRawElementProviderSimple *>(g_late_prov), UIA_NamePropertyId, ov, nv);
			VariantClear(&nv);
		}
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

static LRESULT CALLBACK late_btn_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	WNDPROC orig = (WNDPROC)GetPropW(hwnd, L"LindaOrig");
	if (msg == WM_KEYDOWN && wp == VK_F3) {
		load_uia_late();
		if (g_late_prov) {
			wcscpy(g_late_prov->name_, L"Late UIA Ready");
		}
		if (g_child_uia) {
			SetFocus(g_child_uia);
		}
		return 0;
	}
	if (msg == WM_KEYDOWN && wp == VK_F4) {
		load_late_plugin(GetParent(hwnd), true);
		return 0;
	}
	return orig ? CallWindowProcW(orig, hwnd, msg, wp, lp) : DefWindowProcW(hwnd, msg, wp, lp);
}

static LRESULT CALLBACK late_main_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_LINDA_DESTROY_PLUGIN) {
		if (g_late_prov) {
			wcscpy(g_late_prov->name_, L"Late UIA Ready");
		}
		if (g_child_uia) {
			SetFocus(g_child_uia);
		}
		if (g_pDestroyPlugin) {
			g_pDestroyPlugin();
			g_pDestroyPlugin = nullptr;
		}
		if (g_plugin_dll) {
			FreeLibrary(g_plugin_dll);
			g_plugin_dll = nullptr;
		}
		return 0;
	}
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE, LPWSTR, int) {
	CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
	WNDCLASSW wc = {0};
	wc.lpfnWndProc = late_main_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"LindaLateMain";
	wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
	RegisterClassW(&wc);

	WNDCLASSW cwc = {0};
	cwc.lpfnWndProc = late_child_proc;
	cwc.hInstance = hInst;
	cwc.lpszClassName = L"LindaLateChild";
	cwc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
	RegisterClassW(&cwc);

	HWND main_hwnd = CreateWindowExW(
		0, L"LindaLateMain", L"Linda Late UIA Demo",
		WS_OVERLAPPEDWINDOW | WS_VISIBLE,
		90, 90, 420, 240, nullptr, nullptr, hInst, nullptr
	);
	HWND btn = CreateWindowExW(
		0, L"Button", L"Trigger Late UIA",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
		10, 10, 140, 26, main_hwnd, (HMENU)100, hInst, nullptr
	);
	WNDPROC orig = (WNDPROC)(LONG_PTR)SetWindowLongPtrW(btn, GWLP_WNDPROC, (LONG_PTR)late_btn_proc);
	if (orig) SetPropW(btn, L"LindaOrig", (HANDLE)orig);

	HWND child_uia = CreateWindowExW(
		0, L"LindaLateChild", L"",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP,
		10, 45, 180, 40, main_hwnd, (HMENU)101, hInst, nullptr
	);
	g_child_uia = child_uia;
	CreateWindowExW(
		0, L"Static", L"AfterUiaSibling",
		WS_CHILD | WS_VISIBLE,
		10, 95, 180, 24, main_hwnd, (HMENU)102, hInst, nullptr
	);
	g_late_prov = new LateChildProvider(child_uia);
	SetFocus(btn);

	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	if (g_late_prov) {
		g_late_prov->Release();
		g_late_prov = nullptr;
	}
	CoUninitialize();
	return 0;
}
"""

LATE_PLUGIN_DLL_CPP = r"""
#define WIN32_LEAN_AND_MEAN
#define UNICODE
#define _UNICODE
#include <windows.h>
#include <uiautomation.h>
#include <string.h>

typedef HRESULT(WINAPI *pfn_UiaRaiseAutomationPropertyChangedEvent)(
	IRawElementProviderSimple *, PROPERTYID, VARIANT, VARIANT
);

class PluginChildProvider : public IRawElementProviderSimple {
public:
	LONG ref_ = 1;
	HWND hwnd_;
	wchar_t name_[128] = L"Late Plugin Ready";

	explicit PluginChildProvider(HWND hwnd) : hwnd_(hwnd) {}

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		if (riid == IID_IUnknown || riid == IID_IRawElementProviderSimple) {
			*ppv = static_cast<IRawElementProviderSimple *>(this);
			AddRef();
			return S_OK;
		}
		*ppv = nullptr;
		return E_NOINTERFACE;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return (ULONG)InterlockedIncrement(&ref_); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG c = (ULONG)InterlockedDecrement(&ref_);
		if (c == 0) delete this;
		return c;
	}
	HRESULT STDMETHODCALLTYPE get_ProviderOptions(ProviderOptions *p) override {
		*p = (ProviderOptions)(ProviderOptions_ServerSideProvider | ProviderOptions_UseComThreading);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPatternProvider(PATTERNID, IUnknown **p) override {
		*p = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPropertyValue(PROPERTYID pid, VARIANT *p) override {
		VariantInit(p);
		if (pid == UIA_NamePropertyId) {
			p->vt = VT_BSTR;
			p->bstrVal = SysAllocString(name_);
		} else if (pid == UIA_ControlTypePropertyId) {
			p->vt = VT_I4;
			p->lVal = UIA_ButtonControlTypeId;
		} else if (pid == UIA_IsEnabledPropertyId || pid == UIA_IsKeyboardFocusablePropertyId ||
			pid == UIA_HasKeyboardFocusPropertyId) {
			p->vt = VT_BOOL;
			p->boolVal = VARIANT_TRUE;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(IRawElementProviderSimple **p) override {
		*p = nullptr;
		return S_OK;
	}
};

static HINSTANCE g_dll_inst = nullptr;
static HWND g_plugin_hwnd = nullptr;
static PluginChildProvider *g_plugin_prov = nullptr;

#define WM_LINDA_DESTROY_PLUGIN (WM_APP + 1)

static LRESULT CALLBACK plugin_child_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_GETOBJECT && (LONG)lp == UiaRootObjectId) {
		if (!g_plugin_prov) g_plugin_prov = new PluginChildProvider(hwnd);
		return UiaReturnRawElementProvider(hwnd, wp, lp, static_cast<IRawElementProviderSimple *>(g_plugin_prov));
	}
	if (msg == WM_KEYDOWN && wp == VK_SPACE) {
		if (g_plugin_prov) {
			wcscpy(g_plugin_prov->name_, L"Late Plugin Clicked");
			HMODULE uia = GetModuleHandleW(L"uiautomationcore.dll");
			if (uia) {
				pfn_UiaRaiseAutomationPropertyChangedEvent fn =
					(pfn_UiaRaiseAutomationPropertyChangedEvent)(void *)GetProcAddress(
						uia, "UiaRaiseAutomationPropertyChangedEvent"
					);
				if (fn) {
					VARIANT ov, nv;
					VariantInit(&ov);
					VariantInit(&nv);
					nv.vt = VT_BSTR;
					nv.bstrVal = SysAllocString(L"Late Plugin Clicked");
					fn(static_cast<IRawElementProviderSimple *>(g_plugin_prov), UIA_NamePropertyId, ov, nv);
					VariantClear(&nv);
				}
			}
		}
		return 0;
	}
	if (msg == WM_KEYDOWN && wp == VK_F5) {
		HWND parent = GetParent(hwnd);
		if (parent) {
			PostMessageW(parent, WM_LINDA_DESTROY_PLUGIN, 0, 0);
		}
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

extern "C" __declspec(dllexport) HWND CreatePluginUiaWindow(HWND parent) {
	if (g_plugin_hwnd && IsWindow(g_plugin_hwnd)) {
		return g_plugin_hwnd;
	}
	WNDCLASSW wc = {0};
	wc.lpfnWndProc = plugin_child_proc;
	wc.hInstance = g_dll_inst;
	wc.lpszClassName = L"LindaLatePluginChild";
	wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
	RegisterClassW(&wc);
	g_plugin_hwnd = CreateWindowExW(
		0, L"LindaLatePluginChild", L"",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP,
		200, 45, 180, 40, parent, (HMENU)103, g_dll_inst, nullptr
	);
	if (g_plugin_hwnd) {
		g_plugin_prov = new PluginChildProvider(g_plugin_hwnd);
	}
	return g_plugin_hwnd;
}

extern "C" __declspec(dllexport) void FocusAndFirePluginEvents(void) {
	if (!g_plugin_hwnd || !IsWindow(g_plugin_hwnd) || !g_plugin_prov) {
		return;
	}
	SetFocus(g_plugin_hwnd);
	wcscpy(g_plugin_prov->name_, L"Late Plugin BackToBack");
	VARIANT ov, nv;
	VariantInit(&ov);
	VariantInit(&nv);
	nv.vt = VT_BSTR;
	nv.bstrVal = SysAllocString(L"Late Plugin BackToBack");
	UiaRaiseAutomationPropertyChangedEvent(
		static_cast<IRawElementProviderSimple *>(g_plugin_prov), UIA_NamePropertyId, ov, nv
	);
	VariantClear(&nv);
	UiaRaiseStructureChangedEvent(
		static_cast<IRawElementProviderSimple *>(g_plugin_prov),
		StructureChangeType_ChildAdded,
		nullptr,
		0
	);
}

extern "C" __declspec(dllexport) void DestroyPluginUiaWindow(void) {
	if (g_plugin_prov) {
		CoDisconnectObject(static_cast<IRawElementProviderSimple *>(g_plugin_prov), 0);
	}
	if (g_plugin_hwnd && IsWindow(g_plugin_hwnd)) {
		DestroyWindow(g_plugin_hwnd);
	}
	g_plugin_hwnd = nullptr;
	if (g_plugin_prov) {
		g_plugin_prov->Release();
		g_plugin_prov = nullptr;
	}
	UnregisterClassW(L"LindaLatePluginChild", g_dll_inst);
}

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID) {
	if (reason == DLL_PROCESS_ATTACH) {
		g_dll_inst = hinst;
	}
	return TRUE;
}
"""

MSAA_IA2_FALLBACK_DEMO_C = r"""
#define WIN32_LEAN_AND_MEAN
#define UNICODE
#define _UNICODE
#include <windows.h>
#include <oleacc.h>
#include <ole2.h>
#include <stddef.h>

typedef struct {
	const IAccessibleVtbl *acc_vtbl;
	const IServiceProviderVtbl *sp_vtbl;
	LONG ref;
	HWND hwnd;
} Ia2FailAcc;

static Ia2FailAcc *from_sp(IServiceProvider *sp) {
	return (Ia2FailAcc *)((char *)sp - offsetof(Ia2FailAcc, sp_vtbl));
}

static HRESULT STDMETHODCALLTYPE acc_qi(IAccessible *This, REFIID riid, void **ppv) {
	Ia2FailAcc *obj = (Ia2FailAcc *)This;
	if (!ppv) return E_POINTER;
	*ppv = NULL;
	if (IsEqualIID(riid, &IID_IUnknown) || IsEqualIID(riid, &IID_IDispatch) ||
		IsEqualIID(riid, &IID_IAccessible)) {
		*ppv = This;
		obj->acc_vtbl->AddRef(This);
		return S_OK;
	}
	if (IsEqualIID(riid, &IID_IServiceProvider)) {
		*ppv = &obj->sp_vtbl;
		obj->acc_vtbl->AddRef(This);
		return S_OK;
	}
	return E_NOINTERFACE;
}
static ULONG STDMETHODCALLTYPE acc_addref(IAccessible *This) {
	Ia2FailAcc *obj = (Ia2FailAcc *)This;
	return (ULONG)InterlockedIncrement(&obj->ref);
}
static ULONG STDMETHODCALLTYPE acc_release(IAccessible *This) {
	Ia2FailAcc *obj = (Ia2FailAcc *)This;
	return (ULONG)InterlockedDecrement(&obj->ref);
}
static HRESULT STDMETHODCALLTYPE acc_get_tic(IAccessible *This, UINT *pctinfo) {
	(void)This; if (pctinfo) *pctinfo = 0; return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_get_ti(IAccessible *This, UINT itinfo, LCID lcid, ITypeInfo **pptinfo) {
	(void)This; (void)itinfo; (void)lcid; if (pptinfo) *pptinfo = NULL; return E_NOTIMPL;
}
static HRESULT STDMETHODCALLTYPE acc_get_ids(
	IAccessible *This, REFIID riid, LPOLESTR *rgszNames, UINT cNames, LCID lcid, DISPID *rgDispId
) {
	(void)This; (void)riid; (void)rgszNames; (void)cNames; (void)lcid; (void)rgDispId;
	return DISP_E_UNKNOWNNAME;
}
static HRESULT STDMETHODCALLTYPE acc_invoke(
	IAccessible *This, DISPID dispIdMember, REFIID riid, LCID lcid, WORD wFlags,
	DISPPARAMS *pDispParams, VARIANT *pVarResult, EXCEPINFO *pExcepInfo, UINT *puArgErr
) {
	(void)This; (void)dispIdMember; (void)riid; (void)lcid; (void)wFlags;
	(void)pDispParams; (void)pVarResult; (void)pExcepInfo; (void)puArgErr;
	return DISP_E_MEMBERNOTFOUND;
}
static HRESULT STDMETHODCALLTYPE acc_get_parent(IAccessible *This, IDispatch **ppdispParent) {
	(void)This; if (ppdispParent) *ppdispParent = NULL; return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_get_child_count(IAccessible *This, long *pcountChildren) {
	(void)This; if (pcountChildren) *pcountChildren = 0; return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_get_child(IAccessible *This, VARIANT varChild, IDispatch **ppdispChild) {
	(void)This; (void)varChild; if (ppdispChild) *ppdispChild = NULL; return E_INVALIDARG;
}
static HRESULT STDMETHODCALLTYPE acc_get_name(IAccessible *This, VARIANT varChild, BSTR *pszName) {
	(void)This;
	if (!pszName) return E_POINTER;
	*pszName = NULL;
	if (varChild.vt == VT_I4 && varChild.lVal == CHILDID_SELF) {
		*pszName = SysAllocString(L"MSAA_QueryServiceFail");
		return S_OK;
	}
	return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_get_value(IAccessible *This, VARIANT varChild, BSTR *pszValue) {
	(void)This; (void)varChild; if (pszValue) *pszValue = NULL; return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_get_desc(IAccessible *This, VARIANT varChild, BSTR *pszDescription) {
	(void)This; (void)varChild; if (pszDescription) *pszDescription = NULL; return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_get_role(IAccessible *This, VARIANT varChild, VARIANT *pvarRole) {
	(void)This;
	if (!pvarRole) return E_POINTER;
	VariantInit(pvarRole);
	if (varChild.vt == VT_I4 && varChild.lVal == CHILDID_SELF) {
		pvarRole->vt = VT_I4;
		pvarRole->lVal = ROLE_SYSTEM_PUSHBUTTON;
		return S_OK;
	}
	return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_get_state(IAccessible *This, VARIANT varChild, VARIANT *pvarState) {
	(void)This;
	if (!pvarState) return E_POINTER;
	VariantInit(pvarState);
	if (varChild.vt == VT_I4 && varChild.lVal == CHILDID_SELF) {
		pvarState->vt = VT_I4;
		pvarState->lVal = STATE_SYSTEM_FOCUSABLE | STATE_SYSTEM_FOCUSED;
		return S_OK;
	}
	return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_get_help(IAccessible *This, VARIANT varChild, BSTR *pszHelp) {
	(void)This; (void)varChild; if (pszHelp) *pszHelp = NULL; return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_get_help_topic(
	IAccessible *This, BSTR *pszHelpFile, VARIANT varChild, long *pidTopic
) {
	(void)This; (void)varChild;
	if (pszHelpFile) *pszHelpFile = NULL;
	if (pidTopic) *pidTopic = 0;
	return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_get_kbd(IAccessible *This, VARIANT varChild, BSTR *pszKeyboardShortcut) {
	(void)This; (void)varChild; if (pszKeyboardShortcut) *pszKeyboardShortcut = NULL; return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_get_focus(IAccessible *This, VARIANT *pvarChild) {
	(void)This;
	if (!pvarChild) return E_POINTER;
	VariantInit(pvarChild);
	pvarChild->vt = VT_I4;
	pvarChild->lVal = CHILDID_SELF;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_get_sel(IAccessible *This, VARIANT *pvarChildren) {
	(void)This; if (pvarChildren) VariantInit(pvarChildren); return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_get_def_action(IAccessible *This, VARIANT varChild, BSTR *pszDefaultAction) {
	(void)This;
	if (!pszDefaultAction) return E_POINTER;
	*pszDefaultAction = NULL;
	if (varChild.vt == VT_I4 && varChild.lVal == CHILDID_SELF) {
		*pszDefaultAction = SysAllocString(L"Press");
		return S_OK;
	}
	return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_select(IAccessible *This, long flagsSelect, VARIANT varChild) {
	(void)This; (void)flagsSelect; (void)varChild; return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_location(
	IAccessible *This, long *pxLeft, long *pyTop, long *pcxWidth, long *pcyHeight, VARIANT varChild
) {
	Ia2FailAcc *obj = (Ia2FailAcc *)This;
	(void)varChild;
	RECT r = {0};
	GetWindowRect(obj->hwnd, &r);
	if (pxLeft) *pxLeft = r.left;
	if (pyTop) *pyTop = r.top;
	if (pcxWidth) *pcxWidth = r.right - r.left;
	if (pcyHeight) *pcyHeight = r.bottom - r.top;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_navigate(
	IAccessible *This, long navDir, VARIANT varStart, VARIANT *pvarEndUpAt
) {
	(void)This; (void)navDir; (void)varStart;
	if (pvarEndUpAt) VariantInit(pvarEndUpAt);
	return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_hit_test(IAccessible *This, long xLeft, long yTop, VARIANT *pvarChild) {
	(void)This; (void)xLeft; (void)yTop;
	if (!pvarChild) return E_POINTER;
	VariantInit(pvarChild);
	pvarChild->vt = VT_I4;
	pvarChild->lVal = CHILDID_SELF;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_do_def_action(IAccessible *This, VARIANT varChild) {
	(void)This; (void)varChild; return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_put_name(IAccessible *This, VARIANT varChild, BSTR szName) {
	(void)This; (void)varChild; (void)szName; return E_NOTIMPL;
}
static HRESULT STDMETHODCALLTYPE acc_put_value(IAccessible *This, VARIANT varChild, BSTR szValue) {
	(void)This; (void)varChild; (void)szValue; return E_NOTIMPL;
}

static HRESULT STDMETHODCALLTYPE sp_qi(IServiceProvider *This, REFIID riid, void **ppv) {
	Ia2FailAcc *obj = from_sp(This);
	return acc_qi((IAccessible *)obj, riid, ppv);
}
static ULONG STDMETHODCALLTYPE sp_addref(IServiceProvider *This) {
	return acc_addref((IAccessible *)from_sp(This));
}
static ULONG STDMETHODCALLTYPE sp_release(IServiceProvider *This) {
	return acc_release((IAccessible *)from_sp(This));
}
static HRESULT STDMETHODCALLTYPE sp_query_service(
	IServiceProvider *This, REFGUID guidService, REFIID riid, void **ppvObject
) {
	(void)This; (void)guidService; (void)riid;
	if (ppvObject) *ppvObject = NULL;
	return E_FAIL;
}

static const IAccessibleVtbl g_acc_vtbl = {
	acc_qi, acc_addref, acc_release,
	acc_get_tic, acc_get_ti, acc_get_ids, acc_invoke,
	acc_get_parent, acc_get_child_count, acc_get_child,
	acc_get_name, acc_get_value, acc_get_desc, acc_get_role, acc_get_state,
	acc_get_help, acc_get_help_topic, acc_get_kbd, acc_get_focus, acc_get_sel,
	acc_get_def_action, acc_select, acc_location, acc_navigate, acc_hit_test,
	acc_do_def_action, acc_put_name, acc_put_value
};
static const IServiceProviderVtbl g_sp_vtbl = {
	sp_qi, sp_addref, sp_release, sp_query_service
};
static Ia2FailAcc g_acc = {&g_acc_vtbl, &g_sp_vtbl, 1, NULL};

static LRESULT CALLBACK ia2_fail_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_GETOBJECT && (LONG)lp == OBJID_CLIENT) {
		g_acc.hwnd = hwnd;
		return LresultFromObject(&IID_IAccessible, wp, (LPUNKNOWN)&g_acc);
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

static LRESULT CALLBACK msaa_main_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE hPrev, LPWSTR cmd, int show) {
	(void)hPrev; (void)cmd; (void)show;
	CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);
	WNDCLASSW wc = {0};
	wc.lpfnWndProc = msaa_main_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"LindaMsaaMain";
	wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
	RegisterClassW(&wc);

	WNDCLASSW cwc = {0};
	cwc.lpfnWndProc = ia2_fail_proc;
	cwc.hInstance = hInst;
	cwc.lpszClassName = L"LindaIa2FailCtrl";
	cwc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
	RegisterClassW(&cwc);

	HWND main_hwnd = CreateWindowExW(
		0, L"LindaMsaaMain", L"Linda MSAA Fallback Demo",
		WS_OVERLAPPEDWINDOW | WS_VISIBLE,
		100, 100, 400, 220, NULL, NULL, hInst, NULL
	);
	HWND child = CreateWindowExW(
		0, L"LindaIa2FailCtrl", L"",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP,
		20, 20, 220, 40, main_hwnd, (HMENU)101, hInst, NULL
	);
	g_acc.hwnd = child;
	SetFocus(child);

	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	CoUninitialize();
	return 0;
}
"""


def _compileFixture(
	src: str,
	outExe: Path,
	arch: str,
	cpp: bool = False,
	linkUia: bool = True,
	shared: bool = False,
) -> Path:
	compiler = (
		("x86_64-w64-mingw32-g++" if cpp else "x86_64-w64-mingw32-gcc")
		if arch == "x64"
		else ("i686-w64-mingw32-g++" if cpp else "i686-w64-mingw32-gcc")
	)
	mcfgEnv = "LINDA_MINGW64_MCFGTHREAD_LIB" if arch == "x64" else "LINDA_MINGW32_MCFGTHREAD_LIB"
	mcfgDir = os.environ.get(mcfgEnv, "")
	srcPath = outExe.with_suffix(".cpp" if cpp else ".c")
	srcPath.write_text(src, encoding="utf-8")
	cmd = [
		compiler,
		"-O2",
		"-shared" if shared else "-municode",
		"-static",
		"-static-libgcc",
	]
	if cpp:
		cmd.append("-static-libstdc++")
	if mcfgDir:
		cmd.extend(["-L", mcfgDir])
	cmd.extend(
		[
			str(srcPath),
			"-o",
			str(outExe),
			"-luser32",
			"-lgdi32",
			"-lcomctl32",
			"-lole32",
			"-loleaut32",
			"-loleacc",
			"-luuid",
		]
	)
	if cpp and linkUia:
		cmd.append("-luiautomationcore")
	res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
	assert res.returncode == 0, f"compile failed ({outExe}):\n{res.stdout}\n{res.stderr}"
	return outExe


@pytest.fixture(scope="module")
def wineBridgeBuild(tmp_path_factory: pytest.TempPathFactory) -> Path:
	for tool in ("make", "wine", "x86_64-w64-mingw32-gcc", "i686-w64-mingw32-gcc"):
		assert shutil.which(tool), f"{tool} must be on PATH inside rig"
	buildDir = tmp_path_factory.mktemp("wine-bridge-build")
	res = subprocess.run(
		[
			"make",
			f"-j{os.cpu_count() or 4}",
			"-C",
			str(harness.ROOT / "wine" / "bridge"),
			f"BUILD_DIR={buildDir}",
			"all",
		],
		capture_output=True,
		text=True,
		timeout=180,
		check=False,
	)
	assert res.returncode == 0, f"wine/bridge build failed:\n{res.stdout}\n{res.stderr}"
	return buildDir


@pytest.fixture(scope="module")
def wineTestBinaries(tmp_path_factory: pytest.TempPathFactory) -> dict[tuple[str, str], Path]:
	outDir = tmp_path_factory.mktemp("wine-a11y-fixtures")
	bins: dict[tuple[str, str], Path] = {}
	for arch in ("x64", "x86"):
		suffix = "64" if arch == "x64" else "32"
		bins[("win32", arch)] = _compileFixture(
			WIN32_DEMO_C,
			outDir / f"win32_demo{suffix}.exe",
			arch,
			cpp=False,
		)
		bins[("uia", arch)] = _compileFixture(
			UIA_DEMO_CPP,
			outDir / f"uia_demo{suffix}.exe",
			arch,
			cpp=True,
		)
		bins[("late_plugin", arch)] = _compileFixture(
			LATE_PLUGIN_DLL_CPP,
			outDir / f"late_plugin{suffix}.dll",
			arch,
			cpp=True,
			linkUia=True,
			shared=True,
		)
		bins[("late_uia", arch)] = _compileFixture(
			LATE_UIA_DEMO_CPP,
			outDir / f"late_uia_demo{suffix}.exe",
			arch,
			cpp=True,
			linkUia=False,
		)
		bins[("msaa_fallback", arch)] = _compileFixture(
			MSAA_IA2_FALLBACK_DEMO_C,
			outDir / f"msaa_fallback{suffix}.exe",
			arch,
			cpp=False,
		)
	return bins


@pytest.fixture(scope="module")
def winePrefix(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
	prefix = tmp_path_factory.mktemp("wineprefix-a11y")
	env = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefix)}
	boot = subprocess.run(
		["wineboot", "--init"],
		env=env,
		capture_output=True,
		text=True,
		timeout=90,
		check=False,
	)
	assert boot.returncode == 0, f"wineboot failed:\n{boot.stdout}\n{boot.stderr}"
	try:
		yield prefix
	finally:
		subprocess.run(["wineserver", "-k"], env=env, capture_output=True, timeout=15, check=False)


class _WineTestHarness:
	def __init__(self, desktop: DesktopSession, directory: Path, prefix: Path, bridgeBuildDir: Path) -> None:
		self.desktop = desktop
		self.directory = directory
		self.prefix = prefix
		self.bridgeBuildDir = bridgeBuildDir
		self.infoFile = directory / "wine-bridge.json"
		self.cmdFile = directory / "driver-cmd.json"
		self.replyFile = directory / "driver-reply.json"
		self._seq = 0
		self._wineProcs: list[subprocess.Popen[str]] = []

		hooks = directory / "hooks"
		(hooks / "globalPlugins").mkdir(parents=True)
		(hooks / "synthDrivers").symlink_to(harness.HERE / "synthDrivers")
		(hooks / "globalPlugins" / "wineA11yDriver.py").write_text(DRIVER_PLUGIN, encoding="utf-8")
		cfg = directory / "nvda.ini"
		cfg.write_text(CONFIG, encoding="utf-8")

		self.launch = desktop.startNVDA(
			cfg,
			env={
				"LINDA_TEST_HOOKS_DIR": str(hooks),
				"LINDA_WINE_BRIDGE_INFO": str(self.infoFile),
				"LINDA_WINE_TEST_CMD": str(self.cmdFile),
				"LINDA_WINE_TEST_REPLY": str(self.replyFile),
			},
		)
		deadline = time.monotonic() + STARTUP_TIMEOUT
		while not self.infoFile.is_file():
			assert time.monotonic() < deadline, "Linda did not write wine-bridge.json"
			time.sleep(0.05)

	def spawnWine(self, exe: Path) -> subprocess.Popen[str]:
		env = {
			**os.environ,
			**WINE_ENV_DEFAULTS,
			"WINEPREFIX": str(self.prefix),
			"LINDA_WINE_BRIDGE_INFO": str(self.infoFile),
		}
		proc = subprocess.Popen(
			["wine", str(exe)],
			env=env,
			stdout=subprocess.PIPE,
			stderr=subprocess.PIPE,
			text=True,
		)
		self._wineProcs.append(proc)
		return proc

	def startBridge(self) -> subprocess.Popen[str]:
		bridgeExe = self.bridgeBuildDir / "bin" / "linda_wine_bridge64.exe"
		return self.spawnWine(bridgeExe)

	def query(self, op: str, **kwargs: Any) -> dict[str, Any]:
		self._seq += 1
		seq = self._seq
		payload = {"seq": seq, "op": op, **kwargs}
		tmp = self.cmdFile.with_suffix(".tmp")
		tmp.write_text(json.dumps(payload), encoding="utf-8")
		os.replace(tmp, self.cmdFile)
		deadline = time.monotonic() + 10.0
		while time.monotonic() < deadline:
			if self.replyFile.is_file():
				try:
					reply = json.loads(self.replyFile.read_text(encoding="utf-8"))
					if reply.get("seq") == seq:
						assert reply.get("ok"), f"driver op {op} failed: {reply}"
						return reply
				except json.JSONDecodeError:
					pass
			time.sleep(0.05)
		raise AssertionError(f"driver op {op} timed out")

	def waitUntilFocus(self, predicate, timeout: float = 15.0) -> dict[str, Any]:
		deadline = time.monotonic() + timeout
		last = None
		while time.monotonic() < deadline:
			last = self.query("inspectFocus").get("focus")
			if last and predicate(last):
				return last
			time.sleep(0.15)
		raise AssertionError(f"focus did not satisfy predicate within {timeout}s; last={last!r}")

	def close(self) -> None:
		for p in reversed(self._wineProcs):
			if p.poll() is None:
				p.terminate()
				try:
					p.wait(3)
				except subprocess.TimeoutExpired:
					p.kill()
					p.wait()

	def finishClean(self) -> None:
		self.close()
		self.desktop.close()
		self.launch.assertClean()


@pytest.fixture
def wineRig(
	tmp_path: Path,
	winePrefix: Path,
	wineBridgeBuild: Path,
) -> Iterator[_WineTestHarness]:
	with DesktopSession(tmp_path / "desktop") as session:
		h = _WineTestHarness(session, tmp_path / "run", winePrefix, wineBridgeBuild)
		try:
			yield h
		finally:
			h.close()


def _activateWindow(title: str) -> None:
	if desktopSession.compositor() == "sway":
		desktopSession._swayFocus(title)
	else:
		subprocess.run(["wmctrl", "-F", "-a", title], check=False, capture_output=True)


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_win32ControlsMenusTextPasswordAndAppModule(
	wineRig: _WineTestHarness,
	wineTestBinaries: dict[tuple[str, str], Path],
	arch: str,
) -> None:
	expectedApp = "win32_demo64" if arch == "x64" else "win32_demo32"
	expectedArch = "AMD64" if arch == "x64" else "x86"

	wineRig.spawnWine(wineTestBinaries[("win32", arch)])
	wineRig.startBridge()

	focus = wineRig.waitUntilFocus(
		lambda f: f.get("isWine") and f.get("role") == "BUTTON",
	)
	assert focus["appName"] == expectedApp
	assert focus["appArchitecture"] == expectedArch
	assert focus["is64BitProcess"] is (arch == "x64")

	# Static sibling inspection + doAction on Apply button updates Static name
	fgChild = wineRig.query("navigateChildWindowByName", name="Ready")
	assert fgChild["found"] is not None
	assert fgChild["found"]["role"] == "STATICTEXT"
	wineRig.query("doAction")
	deadline = time.monotonic() + 5.0
	while time.monotonic() < deadline:
		updated = wineRig.query("navigateChildWindowByName", name="Applied OK")["found"]
		if updated is not None:
			break
		time.sleep(0.1)
	else:
		raise AssertionError("doAction on Apply button did not update Static label")

	# CheckBox toggle (Tab -> CheckBox, Space -> checked)
	mark = wineRig.desktop.mark()
	wineRig.desktop.press("Tab")
	chkFocus = wineRig.waitUntilFocus(lambda f: f.get("role") == "CHECKBOX")
	assert "CHECKABLE" in chkFocus["states"]
	wineRig.desktop.press("space")
	wineRig.desktop.expect("checked", since=mark, timeout=5.0)

	# RadioButton
	wineRig.desktop.press("Tab")
	radFocus = wineRig.waitUntilFocus(lambda f: f.get("role") == "RADIOBUTTON")
	assert radFocus["name"] == "Option A"

	# Multi-line Edit + TextInfo char/word/line/paragraph + live typing + caretMove
	wineRig.desktop.press("Tab")
	editFocus = wineRig.waitUntilFocus(
		lambda f: f.get("role") == "EDITABLETEXT" and f.get("windowClassName") == "Edit"
	)
	assert "MULTILINE" in editFocus["states"]
	txt = wineRig.query("readText")["text"]
	assert txt["char"] == "A"
	assert "Alpha" in txt["word"]
	assert "Alpha beta" in txt["line"]
	assert "Alpha beta" in txt["paragraph"]
	assert "Gamma delta" in txt["all"]

	wineRig.desktop.typeText("Z")
	deadline = time.monotonic() + 5.0
	while time.monotonic() < deadline:
		editAfter = wineRig.query("readText")["text"]
		if "Z" in editAfter["all"] and editAfter.get("caretOffset") == 1:
			break
		time.sleep(0.1)
	else:
		raise AssertionError(f"Edit live typing did not advance caret: text={editAfter!r}")
	wineRig.desktop.press("Left")
	deadline = time.monotonic() + 5.0
	while time.monotonic() < deadline:
		editMoved = wineRig.query("readText")["text"]
		if editMoved.get("caretOffset") == 0 and editMoved.get("caretChar") == "Z":
			break
		time.sleep(0.1)
	else:
		raise AssertionError(f"Edit Left arrow caret navigation failed: text={editMoved!r}")

	# Password Edit security: ES_PASSWORD must set PROTECTED & never leak typed secret
	secret = "Wx9Qp3Zm7Rt2"
	wineRig.desktop.press("Tab")
	pwFocus = wineRig.waitUntilFocus(lambda f: f.get("isProtected") is True)
	assert "PROTECTED" in pwFocus["states"]
	wineRig.desktop.typeText(secret)
	pwRead = wineRig.query("readText")["text"]
	assert secret not in pwRead["all"]

	# RichEdit50W multi-line + char/paragraph/live edit/caretMove + RichEdit ES_PASSWORD
	wineRig.desktop.press("Tab")
	richFocus = wineRig.waitUntilFocus(
		lambda f: (f.get("windowClassName") or "").lower() == "richedit50w",
	)
	assert "MULTILINE" in richFocus["states"]
	richTxt = wineRig.query("readText")["text"]
	assert richTxt["char"] == "R"
	assert "Rich one" in richTxt["line"]
	assert "Rich one" in richTxt["paragraph"]
	wineRig.desktop.typeText("X")
	deadline = time.monotonic() + 5.0
	while time.monotonic() < deadline:
		richAfter = wineRig.query("readText")["text"]
		if "X" in richAfter["all"] and (richAfter.get("caretOffset") or 0) >= 1:
			break
		time.sleep(0.1)
	else:
		raise AssertionError(f"RichEdit live typing did not advance caret: text={richAfter!r}")
	prevOff = richAfter["caretOffset"]
	wineRig.desktop.press("Left")
	deadline = time.monotonic() + 5.0
	while time.monotonic() < deadline:
		richMoved = wineRig.query("readText")["text"]
		if richMoved.get("caretOffset") == prevOff - 1:
			break
		time.sleep(0.1)
	else:
		raise AssertionError(f"RichEdit Left arrow caret navigation failed: text={richMoved!r}")

	wineRig.desktop.press("Tab")
	richPw = wineRig.waitUntilFocus(
		lambda f: (f.get("windowClassName") or "").lower() == "richedit50w" and f.get("isProtected") is True,
	)
	assert "PROTECTED" in richPw["states"]
	wineRig.desktop.typeText(secret)
	richPwRead = wineRig.query("readText")["text"]
	assert secret not in richPwRead["all"]

	# ComboBox, ListBox, TabControl, TreeView, ListView, Trackbar
	wineRig.desktop.press("Tab")
	comboFocus = wineRig.waitUntilFocus(lambda f: f.get("role") == "COMBOBOX")
	assert comboFocus["value"] == "First"

	wineRig.desktop.press("Tab")
	listFocus = wineRig.waitUntilFocus(lambda f: f.get("role") in ("LIST", "LISTITEM"))
	assert listFocus["role"] in ("LIST", "LISTITEM")
	if listFocus["role"] == "LISTITEM":
		assert listFocus["name"] == "Apple"
		listNav = wineRig.query("navChain")["nav"]
		assert listNav["next"] and listNav["next"]["name"] == "Banana"
	else:
		ch = wineRig.query("inspectChildren")["children"]
		assert [c["name"] for c in ch[:2]] == ["Apple", "Banana"]

	wineRig.desktop.press("Tab")
	tabFocus = wineRig.waitUntilFocus(lambda f: f.get("role") in ("TAB", "TABCONTROL"))
	assert tabFocus["role"] in ("TAB", "TABCONTROL")
	if tabFocus["role"] == "TAB":
		assert tabFocus["name"] == "Tab One"
		assert "SELECTED" in tabFocus["states"]
		tabNav = wineRig.query("navChain")["nav"]
		assert tabNav["next"] and tabNav["next"]["name"] == "Tab Two"
	else:
		ch = wineRig.query("inspectChildren")["children"]
		assert [c["name"] for c in ch[:2]] == ["Tab One", "Tab Two"]

	wineRig.desktop.press("Tab")
	treeFocus = wineRig.waitUntilFocus(lambda f: f.get("role") in ("TREEVIEW", "TREEVIEWITEM"))
	assert treeFocus["role"] in ("TREEVIEW", "TREEVIEWITEM")
	if treeFocus["role"] == "TREEVIEWITEM":
		assert treeFocus["name"] == "RootNode"
		assert "COLLAPSED" in treeFocus["states"]
		wineRig.query("doAction")
		deadline = time.monotonic() + 5.0
		while time.monotonic() < deadline:
			treeChild = wineRig.query("navChain")["nav"]["firstChild"]
			if treeChild and treeChild.get("name") == "ChildNode":
				break
			time.sleep(0.1)
		else:
			raise AssertionError("TreeView doAction expand did not expose ChildNode")

	wineRig.desktop.press("Tab")
	lvFocus = wineRig.waitUntilFocus(lambda f: f.get("role") in ("TABLE", "LIST", "TABLEROW", "LISTITEM"))
	assert lvFocus["role"] in ("TABLE", "LIST", "TABLEROW", "LISTITEM")
	if lvFocus["role"] in ("TABLEROW", "LISTITEM"):
		assert "RowZero" in (lvFocus.get("name") or "")
	else:
		ch = wineRig.query("inspectChildren")["children"]
		assert ch and "RowZero" in (ch[0].get("name") or "")

	wineRig.desktop.press("Tab")
	sliderFocus = wineRig.waitUntilFocus(lambda f: f.get("role") == "SLIDER")
	assert "42" in (sliderFocus.get("value") or "")

	# Multi-select ListBox: unselected caret item must NOT have SELECTED; >=1024-char item truncated
	wineRig.desktop.press("Tab")
	multiFocus = wineRig.waitUntilFocus(
		lambda f: f.get("role") in ("LIST", "LISTITEM") and (f.get("name") or "").startswith("MMMM"),
	)
	assert "FOCUSED" in multiFocus["states"]
	assert "SELECTED" not in multiFocus["states"]
	assert len(multiFocus["name"]) == 1023
	multiNext = wineRig.query("navChain")["nav"]["next"]
	assert multiNext is not None
	assert multiNext["name"] == "SelectedTwo"
	assert "SELECTED" in multiNext["states"]

	# Status bar reporting
	mark = wineRig.desktop.mark()
	wineRig.query("script", name="reportStatusLine")
	wineRig.desktop.expect("Status Ready", since=mark, timeout=5.0)

	# Native Win32 menu bar + CHECKMENUITEM + a11y.getObjectProps consistency
	mark = wineRig.desktop.mark()
	wineRig.desktop.press("F10", "Down")
	wineRig.desktop.expect("Open…", since=mark, timeout=5.0)
	wineRig.desktop.press("Down")
	chkMenuFocus = wineRig.waitUntilFocus(lambda f: f.get("role") == "CHECKMENUITEM")
	assert chkMenuFocus["name"] == "CheckItem"
	assert "CHECKED" in chkMenuFocus["states"]
	assert "CHECKABLE" in chkMenuFocus["states"]
	assert chkMenuFocus["keyboardShortcut"] == "Ctrl+K"
	menuProps = wineRig.query("getObjectProps", id=chkMenuFocus["objectId"])["snapshot"]
	assert menuProps is not None
	assert menuProps["role"] == "CHECKMENUITEM"
	assert menuProps["name"] == "CheckItem"
	assert "CHECKED" in menuProps["states"]
	assert menuProps["keyboardShortcut"] == "Ctrl+K"
	wineRig.desktop.press("Escape", "Escape")

	# #32770 Dialog + Dialog.getDialogText + nested modal + SetForegroundWindow(owner) race + windowDestroy
	wineRig.desktop.press("Tab")
	dlgBtn = wineRig.waitUntilFocus(
		lambda f: f.get("role") == "BUTTON" and f.get("name") == "Open Dialog",
	)
	assert dlgBtn["name"] == "Open Dialog"
	ownerHwnd = dlgBtn["fgHwnd"]
	assert ownerHwnd
	wineRig.query("clearWineEvents")
	wineRig.desktop.press("space")
	okBtn = wineRig.waitUntilFocus(
		lambda f: f.get("role") == "BUTTON" and f.get("name") == "OK" and f.get("fgRole") == "DIALOG",
	)
	assert okBtn["fgRole"] == "DIALOG"
	assert "Dialog body text" in (okBtn.get("fgDescription") or "")

	# Nested modal #32770 dialog + SetForegroundWindow(main) while both owner and parent dialog are disabled
	wineRig.desktop.press("Tab", "Tab")
	wineRig.waitUntilFocus(lambda f: f.get("role") == "BUTTON" and f.get("name") == "Nested Dialog")
	wineRig.desktop.press("space")
	wineRig.waitUntilFocus(
		lambda f: f.get("role") == "BUTTON" and f.get("name") == "Nested OK" and f.get("fgRole") == "DIALOG",
	)
	wineRig.desktop.press("Tab")
	wineRig.waitUntilFocus(lambda f: f.get("role") == "BUTTON" and f.get("name") == "Nested Race")
	wineRig.desktop.press("space")
	deadline = time.monotonic() + 5.0
	while time.monotonic() < deadline:
		rootNested = wineRig.query("getRootSnapshot", hwnd=ownerHwnd)["snapshot"]
		focusedNested = wineRig.query("getFocusedSnapshot")["snapshot"]
		if (
			rootNested
			and rootNested.get("windowClassName") == "#32770"
			and rootNested.get("name") == "Nested Dialog"
			and "UNAVAILABLE" not in rootNested.get("states", [])
			and focusedNested
			and "UNAVAILABLE" not in focusedNested.get("states", [])
			and focusedNested.get("windowClassName") != "LindaWin32Demo"
		):
			break
		time.sleep(0.1)
	else:
		raise AssertionError(
			f"Nested modal failed owner redirect: rootNested={rootNested!r} focusedNested={focusedNested!r}"
		)
	wineRig.query("doActionByName", name="Nested OK")
	wineRig.waitUntilFocus(
		lambda f: (
			f.get("role") == "BUTTON"
			and f.get("fgRole") == "DIALOG"
			and f.get("name") in ("OK", "Race Owner", "Nested Dialog")
		),
	)

	# Trigger SetForegroundWindow(owner) while #32770 modal dialog is active -> must keep #32770 active
	wineRig.query("doActionByName", name="Race Owner")
	deadline = time.monotonic() + 5.0
	while time.monotonic() < deadline:
		rootFg = wineRig.query("getRootSnapshot")["snapshot"]
		rootOwner = wineRig.query("getRootSnapshot", hwnd=ownerHwnd)["snapshot"]
		focusedRpc = wineRig.query("getFocusedSnapshot")["snapshot"]
		if (
			rootFg
			and rootFg.get("windowClassName") == "#32770"
			and rootFg.get("name") == "Demo Dialog"
			and "UNAVAILABLE" not in rootFg.get("states", [])
			and rootOwner
			and rootOwner.get("windowClassName") == "#32770"
			and rootOwner.get("name") == "Demo Dialog"
			and focusedRpc
			and "UNAVAILABLE" not in focusedRpc.get("states", [])
			and focusedRpc.get("windowClassName") != "LindaWin32Demo"
		):
			break
		time.sleep(0.1)
	else:
		raise AssertionError(
			f"SetForegroundWindow(owner) leaked disabled owner: rootFg={rootFg!r} "
			f"rootOwner={rootOwner!r} focused={focusedRpc!r}"
		)

	wineRig.query("doActionByName", name="OK")
	wineRig.waitUntilFocus(
		lambda f: f.get("isWine") and f.get("windowClassName") != "#32770" and f.get("name") != "OK",
	)
	evs = wineRig.query("getWineEvents")["events"]
	assert any(e.get("kind") == "windowDestroy" for e in evs)

	wineRig.finishClean()
	# Verify zero password leakage across logs and transcript
	nvdaLog = (wineRig.launch.directory / "nvda.log").read_text(encoding="utf-8", errors="replace")
	transcriptText = "\n".join(wineRig.launch.spokenTexts())
	harness.assertMarkerAbsent(secret, {"nvda.log": nvdaLog, "transcript": transcriptText})


def test_typedCharacterEchoedOnceAndCaretSpeech(wineRig: _WineTestHarness) -> None:
	"""Typing into a Wine edit speaks the character once, and an arrow speaks the one it reaches."""
	wineRig.spawnWine(Path("notepad"))
	wineRig.startBridge()
	wineRig.waitUntilFocus(lambda f: f.get("role") == "EDITABLETEXT")

	mark = wineRig.desktop.mark()
	wineRig.desktop.typeText("Z")
	wineRig.desktop.expect("Z", since=mark, timeout=5.0)
	# The typed-character fallback waits 80 ms for an AT-SPI insert no Wine object sends; give it its
	# window to echo a second time before counting what was spoken.
	time.sleep(0.5)
	spoken = wineRig.desktop.spokenSince(mark)
	assert spoken.count("Z") == 1, f"typed character was spoken {spoken.count('Z')} times: {spoken!r}"

	mark = wineRig.desktop.mark()
	wineRig.desktop.press("Left")
	wineRig.desktop.expect("Z", since=mark, timeout=5.0)

	wineRig.finishClean()


def _stripOriginalFirstThunk(pePath: Path) -> int:
	"""Zero out OriginalFirstThunk on every import descriptor of a PE image (like bass.dll, issue #112)."""
	data = bytearray(pePath.read_bytes())
	lfanew = struct.unpack_from("<I", data, 0x3C)[0]
	assert data[lfanew : lfanew + 4] == b"PE\x00\x00"
	numSections = struct.unpack_from("<H", data, lfanew + 6)[0]
	optSize = struct.unpack_from("<H", data, lfanew + 20)[0]
	optOff = lfanew + 24
	magic = struct.unpack_from("<H", data, optOff)[0]
	assert magic in (0x10B, 0x20B)
	thunkSize = 4 if magic == 0x10B else 8
	ddOff = optOff + (96 if magic == 0x10B else 112)
	impRva, _impSize = struct.unpack_from("<II", data, ddOff + 8)
	assert impRva != 0

	sections: list[tuple[int, int, int]] = []
	secOff = optOff + optSize
	for i in range(numSections):
		vsize, vaddr, rsize, rptr = struct.unpack_from("<IIII", data, secOff + i * 40 + 8)
		sections.append((vaddr, max(vsize, rsize), rptr))

	def rvaToOff(rva: int) -> int:
		for vaddr, span, rptr in sections:
			if vaddr <= rva < vaddr + span:
				return rptr + (rva - vaddr)
		raise AssertionError(f"RVA {rva:#x} outside sections")

	stripped = 0
	off = rvaToOff(impRva)
	while True:
		oft, ts, fwd, nameRva, ft = struct.unpack_from("<IIIII", data, off)
		if not (oft or ts or fwd or nameRva or ft):
			break
		if oft and ft:
			src = rvaToOff(oft)
			dst = rvaToOff(ft)
			if src != dst:
				pos = 0
				while True:
					entry = data[src + pos : src + pos + thunkSize]
					data[dst + pos : dst + pos + thunkSize] = entry
					if not any(entry):
						break
					pos += thunkSize
			struct.pack_into("<I", data, off, 0)
			stripped += 1
		off += 20
	assert stripped >= 1
	pePath.write_bytes(data)
	return stripped


_ZERO_OFT_DLL_SRC = r"""
#define WIN32_LEAN_AND_MEAN
#include <windows.h>

__declspec(dllexport) int WINAPI zero_oft_ping(void) {
	HMODULE k32 = LoadLibraryA("kernel32.dll");
	if (!k32) {
		return 0;
	}
	FARPROC p = GetProcAddress(k32, "GetTickCount");
	FreeLibrary(k32);
	return p != NULL ? 1 : 0;
}

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID reserved) {
	(void)hinst;
	(void)reason;
	(void)reserved;
	return TRUE;
}
"""

_ZERO_OFT_HOST_SRC = r"""
#define WIN32_LEAN_AND_MEAN
#include <windows.h>

typedef int (WINAPI *pfn_ping)(void);

static HWND g_btn = NULL;
static HMODULE g_early = NULL;
static wchar_t g_late_path[MAX_PATH] = L"";

static LRESULT CALLBACK WndProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_CREATE) {
		g_btn = CreateWindowW(
			L"BUTTON", L"Zero OFT Alive",
			WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
			20, 20, 220, 36, hwnd, (HMENU)101, NULL, NULL
		);
		SetFocus(g_btn);
		return 0;
	}
	if (msg == WM_COMMAND && LOWORD(wp) == 101) {
		HMODULE late = LoadLibraryW(g_late_path);
		int ok1 = 0, ok2 = 0;
		if (g_early) {
			pfn_ping p1 = (pfn_ping)(void *)GetProcAddress(g_early, "zero_oft_ping");
			if (!p1) p1 = (pfn_ping)(void *)GetProcAddress(g_early, "zero_oft_ping@0");
			if (p1) ok1 = p1();
		}
		if (late) {
			pfn_ping p2 = (pfn_ping)(void *)GetProcAddress(late, "zero_oft_ping");
			if (!p2) p2 = (pfn_ping)(void *)GetProcAddress(late, "zero_oft_ping@0");
			if (p2) ok2 = p2();
		}
		SetWindowTextW(g_btn, (ok1 && ok2) ? L"Zero OFT Passed" : L"Zero OFT Failed");
		return 0;
	}
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

int WINAPI wWinMain(HINSTANCE hinst, HINSTANCE prev, LPWSTR cmd, int show) {
	(void)prev;
	(void)cmd;
	wchar_t dir[MAX_PATH];
	GetModuleFileNameW(NULL, dir, MAX_PATH);
	wchar_t *slash = wcsrchr(dir, L'\\');
	if (slash) *(slash + 1) = L'\0';
	wchar_t early_path[MAX_PATH];
	lstrcpyW(early_path, dir);
	lstrcatW(early_path, L"zero_oft32_early.dll");
	lstrcpyW(g_late_path, dir);
	lstrcatW(g_late_path, L"zero_oft32_late.dll");
	g_early = LoadLibraryW(early_path);

	WNDCLASSW wc;
	ZeroMemory(&wc, sizeof(wc));
	wc.lpfnWndProc = WndProc;
	wc.hInstance = hinst;
	wc.lpszClassName = L"LindaZeroOftHost";
	RegisterClassW(&wc);

	HWND hwnd = CreateWindowW(
		L"LindaZeroOftHost", L"Zero OFT Host",
		WS_OVERLAPPEDWINDOW | WS_VISIBLE,
		100, 100, 320, 140, NULL, NULL, hinst, NULL
	);
	ShowWindow(hwnd, show ? show : SW_SHOW);
	UpdateWindow(hwnd);
	MSG m;
	while (GetMessageW(&m, NULL, 0, 0) > 0) {
		TranslateMessage(&m);
		DispatchMessageW(&m);
	}
	return 0;
}
"""


def test_hookSurvivesDllWithoutOriginalFirstThunk(
	wineRig: _WineTestHarness,
	tmp_path: Path,
) -> None:
	"""Hook IAT patching must not fault on DLLs whose OriginalFirstThunk is 0 (issue #112)."""
	earlyDll = _compileFixture(_ZERO_OFT_DLL_SRC, tmp_path / "zero_oft32_early.dll", "x86", shared=True)
	_stripOriginalFirstThunk(earlyDll)
	lateDll = tmp_path / "zero_oft32_late.dll"
	shutil.copy2(earlyDll, lateDll)
	hostExe = _compileFixture(_ZERO_OFT_HOST_SRC, tmp_path / "zero_oft_host32.exe", "x86")

	wineRig.spawnWine(hostExe)
	wineRig.startBridge()
	focus = wineRig.waitUntilFocus(
		lambda f: f.get("isWine") and f.get("name") == "Zero OFT Alive",
		timeout=20.0,
	)
	assert focus["role"] == "BUTTON"

	# Pressing Space triggers LoadLibraryW on zero_oft32_late.dll (patched via My_LoadLibraryW)
	# and verifies both zero-OFT DLLs run GetProcAddress/LoadLibraryA cleanly without crashing.
	wineRig.desktop.press("space")
	wineRig.waitUntilFocus(
		lambda f: f.get("isWine") and f.get("name") == "Zero OFT Passed",
		timeout=10.0,
	)
	wineRig.finishClean()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_customUiaProviderAndEvents(
	wineRig: _WineTestHarness,
	wineTestBinaries: dict[tuple[str, str], Path],
	arch: str,
) -> None:
	wineRig.spawnWine(wineTestBinaries[("uia", arch)])
	wineRig.startBridge()

	focus = wineRig.waitUntilFocus(
		lambda f: f.get("isWine") and "Custom UIA" in (f.get("name") or ""),
	)
	assert focus["role"] == "CHECKBOX"
	assert "CHECKABLE" in focus["states"]
	assert focus["value"] == "InitialValue"

	# IValueProvider SetValue + get_Value round-trip (via in-process hook bridge)
	setRes = wineRig.query("setValue", value="UpdatedUIA")
	assert setRes["setValueOk"] is True
	updatedFocus = wineRig.waitUntilFocus(lambda f: f.get("value") == "UpdatedUIA")
	assert updatedFocus["value"] == "UpdatedUIA"

	# Fragment tree navigation (parent, next sibling ExpandNode, previous back)
	nav = wineRig.query("navChain")["nav"]
	assert nav["parent"] and nav["parent"]["name"] == "UIA Demo Root"
	assert nav["next"] and nav["next"]["name"] == "ExpandNode"

	# TextPattern readText, Move, and WineUIATextInfo bookmark -> GC -> makeTextInfo round-trip
	txt = wineRig.query("readText")["text"]
	assert txt["all"] == "UIA Text Content"
	uiaTxt = wineRig.query("uiaTextNavAndBookmark")["uiaText"]
	assert uiaTxt["word0"] == "UIA"
	assert uiaTxt["moved"] == 1
	assert uiaTxt["word1"] == "Text"
	assert uiaTxt["bmText"] == "Text"
	assert uiaTxt["para"] == "UIA Text Content"

	# doAction on UIA provider toggles Custom UIA Toggled
	mark = wineRig.desktop.mark()
	wineRig.query("doAction")
	wineRig.desktop.expect("Custom UIA Toggled", since=mark, timeout=5.0)

	# Non-focused PropertyChanged (ExpandNode -> ExpandNodeRenamed) + StructureChanged event
	wineRig.query("clearWineEvents")
	wineRig.desktop.press("F2")
	deadline = time.monotonic() + 5.0
	while time.monotonic() < deadline:
		evs = wineRig.query("getWineEvents")["events"]
		hasStruct = any(e.get("kind") == "structureChange" for e in evs)
		hasRenamed = any(e.get("kind") == "nameChange" and e.get("name") == "ExpandNodeRenamed" for e in evs)
		if hasStruct and hasRenamed:
			break
		time.sleep(0.1)
	else:
		raise AssertionError(f"Expected structureChange and ExpandNodeRenamed nameChange, got {evs!r}")

	wineRig.finishClean()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_msaaIa2FallbackFocus(
	wineRig: _WineTestHarness,
	wineTestBinaries: dict[tuple[str, str], Path],
	arch: str,
) -> None:
	wineRig.spawnWine(wineTestBinaries[("msaa_fallback", arch)])
	wineRig.startBridge()

	focus = wineRig.waitUntilFocus(
		lambda f: f.get("isWine") and f.get("windowClassName") == "LindaIa2FailCtrl",
	)
	assert focus["role"] == "BUTTON"
	assert focus["name"] == "MSAA_QueryServiceFail"

	focusedRpc = wineRig.query("getFocusedSnapshot")["snapshot"]
	assert focusedRpc is not None
	assert focusedRpc["api"] == "msaa"
	assert focusedRpc["role"] == "BUTTON"
	assert focusedRpc["name"] == "MSAA_QueryServiceFail"
	wineRig.finishClean()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_lateLoadedUiaAndChildSibling(
	wineRig: _WineTestHarness,
	wineTestBinaries: dict[tuple[str, str], Path],
	arch: str,
) -> None:
	wineRig.spawnWine(wineTestBinaries[("late_uia", arch)])
	wineRig.startBridge()

	# Wait for child HWND to become focus first (before LoadLibraryW("uiautomationcore.dll"))
	wineRig.waitUntilFocus(lambda f: f.get("isWine") and f.get("appName", "").startswith("late_uia_demo"))

	# Trigger LoadLibraryW("uiautomationcore.dll") + GetProcAddress(...) after hook attached
	wineRig.desktop.press("F3")
	lateFocus = wineRig.waitUntilFocus(
		lambda f: f.get("isWine") and f.get("name") == "Late UIA Ready",
	)
	assert lateFocus["role"] == "BUTTON"

	# Defect #1 regression: a11y.getFocused must resolve child UIA HWND (target), not parent frame
	focusedRpc = wineRig.query("getFocusedSnapshot")["snapshot"]
	assert focusedRpc is not None
	assert focusedRpc["api"] == "uia"
	assert focusedRpc["role"] == "BUTTON"
	assert focusedRpc["name"] == "Late UIA Ready"
	assert focusedRpc["isTopLevel"] is False

	# Child-HWND UIA provider sibling navigation falls back to Win32 Static sibling
	nav = wineRig.query("navChain")["nav"]
	assert nav["next"] is not None, "child-HWND UIA provider next sibling returned None"
	assert nav["next"]["name"] == "AfterUiaSibling"
	assert nav["next"]["role"] == "STATICTEXT"

	# PropertyChanged event from late-loaded GetProcAddress hook
	mark = wineRig.desktop.mark()
	wineRig.desktop.press("space")
	wineRig.desktop.expect("Late UIA Clicked", since=mark, timeout=5.0)

	# Defect #4 regression: late-loaded plugin DLL loaded AFTER g_uia_patched == 1 + FreeLibrary
	wineRig.desktop.press("F4")
	pluginFocus = wineRig.waitUntilFocus(
		lambda f: f.get("isWine") and f.get("name") == "Late Plugin Ready",
	)
	assert pluginFocus["role"] == "BUTTON"
	mark = wineRig.desktop.mark()
	wineRig.desktop.press("space")
	wineRig.desktop.expect("Late Plugin Clicked", since=mark, timeout=5.0)
	wineRig.desktop.press("F5")
	restoredFocus = wineRig.waitUntilFocus(
		lambda f: f.get("isWine") and f.get("name") == "Late UIA Ready",
	)
	assert restoredFocus["role"] == "BUTTON"

	# Unload + Reload (StaticPluginUnloadReload): reload plugin a second time after FreeLibrary
	wineRig.desktop.press("F4")
	reloadedFocus = wineRig.waitUntilFocus(
		lambda f: f.get("isWine") and f.get("name") == "Late Plugin Ready",
	)
	assert reloadedFocus["role"] == "BUTTON"
	reloadedSnap = wineRig.query("getFocusedSnapshot")["snapshot"]
	assert reloadedSnap is not None
	assert reloadedSnap["api"] == "uia"
	assert reloadedSnap["role"] == "BUTTON"
	assert reloadedSnap["name"] == "Late Plugin Ready"
	mark = wineRig.desktop.mark()
	wineRig.desktop.press("space")
	wineRig.desktop.expect("Late Plugin Clicked", since=mark, timeout=5.0)
	wineRig.desktop.press("F5")
	restored2 = wineRig.waitUntilFocus(
		lambda f: f.get("isWine") and f.get("name") == "Late UIA Ready",
	)
	assert restored2["role"] == "BUTTON"

	# Back-to-back SetFocus + UiaRaiseAutomationPropertyChangedEvent + UiaRaiseStructureChangedEvent
	# inside a single message handler (must not deadlock/drop via mutual SMTO_BLOCK)
	wineRig.query("clearWineEvents")
	wineRig.desktop.press("F6")
	b2bFocus = wineRig.waitUntilFocus(
		lambda f: f.get("isWine") and f.get("name") == "Late Plugin BackToBack",
	)
	assert b2bFocus["role"] == "BUTTON"
	b2bSnap = wineRig.query("getFocusedSnapshot")["snapshot"]
	assert b2bSnap is not None
	assert b2bSnap["api"] == "uia"
	assert b2bSnap["role"] == "BUTTON"
	assert b2bSnap["name"] == "Late Plugin BackToBack"
	deadline = time.monotonic() + 5.0
	evs: list[dict[str, Any]] = []
	while time.monotonic() < deadline:
		evs = wineRig.query("getWineEvents")["events"]
		hasName = any(
			e.get("kind") == "nameChange"
			and e.get("name") == "Late Plugin BackToBack"
			and e.get("api") == "uia"
			for e in evs
		)
		hasStruct = any(e.get("kind") == "structureChange" for e in evs)
		if hasName and hasStruct:
			break
		time.sleep(0.1)
	else:
		raise AssertionError(f"Expected back-to-back nameChange and structureChange, got {evs!r}")

	wineRig.desktop.press("F5")
	restored3 = wineRig.waitUntilFocus(
		lambda f: f.get("isWine") and f.get("name") == "Late UIA Ready",
	)
	assert restored3["role"] == "BUTTON"
	wineRig.finishClean()


def test_wineUnitAndArbitratorEdgeCases(tmp_path: Path) -> None:
	code = """\
import gc
import json
import os
import socket
import struct
import time
import types
import weakref

import NVDAHelper  # noqa: F401
import api
import braille
import speech
import vision
import controlTypes
import eventHandler
import textInfos
from NVDAObjects.AtSpi import AtSpi
from NVDAObjects.Wine import WineObject
from NVDAObjects.Wine.controls import WineDialog
from NVDAObjects.Wine.textInfo import WineUIATextInfo
from linuxPlatform import displayServer, processes
from linuxPlatform.atspi import handler as atspiHandler
from linuxPlatform.wine import arbitrator, manager, protocol, server as wineServer
import appModuleHandler
import queueHandler

braille.handler = types.SimpleNamespace(shouldAutoTether=False, handleReviewMove=lambda **kw: None)
vision.handler = types.SimpleNamespace(handleReviewMove=lambda **kw: None, handleForeground=lambda obj: None)
cancel_calls = {"n": 0}
speech.cancelSpeech = lambda: cancel_calls.__setitem__("n", cancel_calls["n"] + 1)

# 1. WineUIATextInfo._get_bookmark() retains range across del ti + gc.collect()
released = []
ops = []
orig_textInfoOp = manager.textInfoOp
clone_counter = {"n": 200}

def fake_textInfoOp(sessionId, objectId, op, **kwargs):
	ops.append((op, kwargs))
	if op == "createRange":
		return {"rangeId": 100}
	if op == "cloneRange":
		rid = kwargs.get("rangeId")
		if rid in released or not rid:
			return None
		clone_counter["n"] += 1
		return {"rangeId": clone_counter["n"]}
	if op == "releaseRange":
		released.append(kwargs.get("rangeId"))
		return {"ok": True}
	if op == "getRangeText":
		return {"text": "BookmarkText"}
	return {"ok": True}

manager.textInfoOp = fake_textInfoOp
try:
	uia_obj = WineObject(sessionId=1, objectId="u:1:1", snapshot={"id": "u:1:1", "winPid": 111, "api": "uia", "hasText": True})
	ti = WineUIATextInfo(uia_obj, textInfos.POSITION_FIRST)
	bm = ti.bookmark
	assert bm.data == 201
	assert 201 not in released
	del ti
	gc.collect()
	assert 100 in released
	assert 201 not in released
	ti2 = uia_obj.makeTextInfo(bm)
	assert ti2.text == "BookmarkText"
	del ti2
	del bm
	gc.collect()
	assert 201 in released
finally:
	manager.textInfoOp = orig_textInfoOp

# 2. manager._findLiveObject() prioritizes api.getFocusObject() over transient WineObject
focus_obj = WineObject(sessionId=1, objectId="w:abc:-4:0", snapshot={"id": "w:abc:-4:0", "winPid": 111, "name": "Orig"})
api.setFocusObject(focus_obj)
transient = WineObject(sessionId=1, objectId="w:abc:-4:0", snapshot={"id": "w:abc:-4:0", "winPid": 111, "name": "Trans"})
assert manager._findLiveObject(1, "w:abc:-4:0") is focus_obj
del transient

# 2b. Non-focused live WineObject stays registered across transient WineObject GC
sib_obj = WineObject(
	sessionId=1,
	objectId="w:sib:2",
	snapshot={"id": "w:sib:2", "winPid": 111, "name": "Sib"},
)
transient_sib = WineObject(
	sessionId=1,
	objectId="w:sib:2",
	snapshot={"id": "w:sib:2", "winPid": 111, "name": "TransSib"},
)
del transient_sib
gc.collect()
assert manager._findLiveObject(1, "w:sib:2") is sib_obj
del sib_obj
gc.collect()
assert manager._findLiveObject(1, "w:sib:2") is None

# 3. Malformed/cyclic snapshots hardening
snap_nopid = manager._registerSnapshot(1, {"id": "no_pid", "name": "NoPid"})
assert snap_nopid["sessionId"] == 1
bad_obj = WineObject(sessionId=1, objectId="bad_1", snapshot={"id": "bad_1", "winPid": 111, "states": 12345, "location": [1, "bad", 3, 4]})
assert bad_obj.states == set()
assert bad_obj.location is None

orig_nav = manager.navigate
nav_calls = {"n": 0}
def cyclic_nav(sid, oid, direction):
	nav_calls["n"] += 1
	nxt = "cyc2" if oid == "cyc1" else "cyc1"
	return {"id": nxt, "winPid": 111, "isTopLevel": False}
manager.navigate = cyclic_nav
try:
	cyc = WineObject(sessionId=1, objectId="cyc1", snapshot={"id": "cyc1", "winPid": 111, "isTopLevel": False})
	assert cyc.findStatusBar() is None
	assert nav_calls["n"] <= 65
finally:
	manager.navigate = orig_nav

# 4. WineDialog._get_description preserves super().description
dlg = WineDialog.__new__(WineDialog)
dlg._snapshot = {"id": "dlg1", "winPid": 111, "description": "Explicit help"}
dlg.description = "Explicit help"
assert dlg.description == "Explicit help"

# 5. Live server: _pruneClosedSessions, flood coalescing, notepad.exe guard, arbitrator Mutter & X11 popup
manager.initialize()
wineServer.start()
try:
	info = json.loads(open(os.environ["LINDA_WINE_BRIDGE_INFO"]).read()) if os.environ.get("LINDA_WINE_BRIDGE_INFO") else None
	if info is None:
		path, _ = wineServer.resolveInfoPath()
		info = json.loads(open(path).read())

	def send_frame(sock, payload):
		data = json.dumps(payload).encode("utf-8")
		sock.sendall(struct.pack("<I", len(data)) + data)

	s = socket.create_connection(("127.0.0.1", info["port"]), timeout=3.0)
	send_frame(s, {
		"type": "hello",
		"id": 1,
		"protocolVersion": 1,
		"token": info["token"],
		"prefixId": "p1",
		"arch": "x86",
		"winePid": 2222,
		"exeName": "notepad.exe",
		"desktopNamespace": "Default",
	})
	# Read helloAck
	hdr = s.recv(4)
	ln = struct.unpack("<I", hdr)[0]
	s.recv(ln)
	send_frame(s, {"type": "event", "method": "a11y.event", "params": {"kind": "bridgeReady", "bridgeWinPid": 2222, "linuxPid": 998877}})
	send_frame(s, {"type": "event", "method": "a11y.foregroundWindow", "params": {
		"hwnd": 777, "active": True, "winPid": 2222, "linuxPid": 998877, "exeName": "notepad.exe", "arch": "x86",
		"snapshot": {"id": "np_root", "winPid": 2222, "linuxPid": 998877, "exeName": "notepad.exe", "arch": "x86", "isTopLevel": True},
	}})
	time.sleep(0.05)
	wineServer.pumpAll()
	manager.pumpAll()
	assert manager.isKnownWineLinuxPid(998877) is True

	# Notepad.exe AppModule guard
	sid = manager._selectSessionId()
	np_obj = WineObject(sessionId=sid, objectId="np_root")
	assert np_obj.appModule.appName == "notepad"
	import sys
	assert "appModules.notepad" not in sys.modules

	# Missing winPid in getRelationKwargs
	send_frame(s, {"type": "event", "method": "a11y.focus", "params": {"snapshot": {"id": "no_winpid", "name": "NoPid"}}})
	time.sleep(0.05)
	wineServer.pumpAll()
	kw = manager.getRelationKwargs("focus")
	# Even if getFocused returns fallback/live, registered snapshot has sessionId
	assert manager.getCachedSnapshot(manager._selectSessionId(), "no_winpid")["sessionId"] == manager._selectSessionId()

	# Flood coalescing: 500 nameChange events across 10 objects -> <= 10 queued events
	queued_before = len(queueHandler.eventQueue.queue) if hasattr(queueHandler.eventQueue, "queue") else 0
	for r in range(50):
		for k in range(10):
			oid = f"flood_{k}"
			send_frame(s, {"type": "event", "method": "a11y.event", "params": {
				"kind": "nameChange", "id": oid,
				"snapshot": {"id": oid, "winPid": 2222, "name": f"N_{r}_{k}"},
			}})
	time.sleep(0.1)
	t0 = time.monotonic()
	wineServer.pumpAll()
	dt = time.monotonic() - t0
	assert dt < 0.3, f"pumpAll too slow: {dt}s"
	# Verify latest snapshot preserved
	assert manager.getCachedSnapshot(manager._selectSessionId(), "flood_0")["name"] == "N_49_0"
	manager.pumpAll()

	# Arbitrator generic Wayland (mutter) deactivated native window vs active Wine
	orig_kind = displayServer.kind
	orig_comp = displayServer.compositor
	orig_x11 = arbitrator._x11ActiveWindowInfo
	try:
		# Arbitrator generic Wayland (mutter) deactivated native window vs active Wine
		displayServer.kind = lambda: "wayland"
		displayServer.compositor = lambda: "gnome"
		native_win = types.SimpleNamespace(busName=":1.99", path="/org/a11y/atspi/accessible/1")
		atspiHandler._processIDs[native_win.busName] = 55555
		atspiHandler._setForeground(native_win, active=True)
		assert arbitrator.isWineForeground() is False
		atspiHandler._setForeground(native_win, active=False)
		assert arbitrator.isWineForeground() is True

		# GNOME Wayland (XWayland): mutter-x11-frames titlebar frame must NOT block Wine foreground (issue #108)
		mutter_frame = types.SimpleNamespace(
			busName=":1.88",
			path="/org/gtk/application/mutter_x11_frames/a11y/deadbeef",
		)
		atspiHandler._processIDs[mutter_frame.busName] = 44444
		atspiHandler._applicationNames[mutter_frame.busName] = "mutter-x11-frames"
		assert arbitrator.shouldSuppressAtspiNode(mutter_frame) is True
		atspiHandler._setForeground(mutter_frame, active=True)
		assert arbitrator.isWineForeground() is True
		atspiHandler._setForeground(mutter_frame, active=False)

		# Also match wrapped/renamed mutter-x11-frames binary via exe name even with generic AT-SPI path
		orig_exe = arbitrator._procExeBasename
		try:
			arbitrator._procExeBasename = lambda p: ".mutter-x11-frames-wrapped" if p == 44445 else orig_exe(p)
			wrapped_frame = types.SimpleNamespace(busName=":1.89", path="/org/a11y/atspi/accessible/2")
			atspiHandler._processIDs[wrapped_frame.busName] = 44445
			assert arbitrator.isXWaylandFrameHelperPid(44445) is True
			assert arbitrator.shouldSuppressAtspiNode(wrapped_frame) is True
			atspiHandler._setForeground(wrapped_frame, active=True)
			assert arbitrator.isWineForeground() is True
			arbitrator.onAtspiNativeWindowActivated(44445)
			assert arbitrator.isWineForeground() is True
			atspiHandler._setForeground(None)
		finally:
			arbitrator._procExeBasename = orig_exe

		# Native window settling race on Wayland: Wine focus rejected while native window is still
		# settling deactivation must trigger refocus once native deactivation completes (issue #108).
		refocus_calls = {"n": 0}
		orig_refocus = arbitrator.refocusWineIfActive
		orig_sched = arbitrator._scheduleRefocusWine
		try:
			arbitrator.refocusWineIfActive = lambda: refocus_calls.__setitem__("n", refocus_calls["n"] + 1)
			arbitrator._scheduleRefocusWine = lambda: None
			atspiHandler._setForeground(native_win, active=True)
			arbitrator.onAtspiNativeWindowActivated(55555)
			assert arbitrator.isWineForeground() is False
			arbitrator.onWineFocus(sid, {"id": "w:888:-4:0", "hwnd": 888, "linuxPid": 998877})
			assert arbitrator.shouldAcceptWineFocus(sid, {}) is False
			atspiHandler._setForeground(native_win, active=False)
			arbitrator.onAtspiNativeWindowDeactivated(55555)
			assert arbitrator.isWineForeground() is True
			assert refocus_calls["n"] == 1
		finally:
			arbitrator.refocusWineIfActive = orig_refocus
			arbitrator._scheduleRefocusWine = orig_sched
			atspiHandler._setForeground(None)

		# Arbitrator X11 ownGui override-redirect popup while _NET_ACTIVE_WINDOW on Wine
		displayServer.kind = lambda: "x11"
		displayServer.compositor = lambda: None
		arbitrator._x11ActiveWindowInfo = lambda: (998877, ("notepad.exe", "Wine"))
		assert arbitrator.isWineForeground() is True

		# WineObject.event_foreground() syncs api.getForegroundObject() for current hwnd and ignores stale hwnd
		dlg_snap = {"id": "w:888:-4:0", "hwnd": 888, "winPid": 2222, "role": "DIALOG", "windowClassName": "#32770", "isTopLevel": True}
		old_snap = {"id": "w:777:-4:0", "hwnd": 777, "winPid": 2222, "role": "PANE", "windowClassName": "Demo", "isTopLevel": True}
		old_fg_obj = WineObject(sessionId=sid, objectId="w:777:-4:0", snapshot=old_snap)
		dlg_fg_obj = WineObject(sessionId=sid, objectId="w:888:-4:0", snapshot=dlg_snap)
		api.setForegroundObject(old_fg_obj)
		send_frame(s, {"type": "event", "method": "a11y.foregroundWindow", "params": {
			"hwnd": 888, "active": True, "winPid": 2222, "linuxPid": 998877, "exeName": "notepad.exe", "arch": "x86",
			"snapshot": dlg_snap,
		}})
		time.sleep(0.05)
		wineServer.pumpAll()
		assert manager.getForegroundHwnd(sid) == 888
		cancel_calls["n"] = 0
		dlg_fg_obj.event_foreground()
		assert api.getForegroundObject() == dlg_fg_obj
		assert cancel_calls["n"] == 1
		old_fg_obj.event_foreground()
		assert api.getForegroundObject() == dlg_fg_obj
		assert cancel_calls["n"] == 1

		# Stale event_foreground() must NOT cancelSpeech() when api.getForegroundObject() == self
		api.setForegroundObject(old_fg_obj)
		cancel_calls["n"] = 0
		old_fg_obj.event_foreground()
		assert cancel_calls["n"] == 0
		assert api.getForegroundObject() == old_fg_obj
		api.setForegroundObject(dlg_fg_obj)

		# getRootSnapshot() passes foreground=True and updates foregroundHwnd from resolved snapshot
		orig_call = manager._callSession
		root_calls = []
		def fake_get_root_call(sessionId, method, params=None, timeout=manager.DEFAULT_RPC_TIMEOUT):
			if method == "a11y.getRoot":
				root_calls.append(dict(params or {}))
				return {"snapshot": {"id": "w:999:-4:0", "hwnd": 999, "winPid": 2222, "role": "DIALOG", "isTopLevel": True}}
			return orig_call(sessionId, method, params=params, timeout=timeout)
		manager._callSession = fake_get_root_call
		try:
			rsnap = manager.getRootSnapshot(sid)
			assert rsnap is not None and rsnap["hwnd"] == 999
			assert root_calls == [{"hwnd": 888, "foreground": True}]
			assert manager.getForegroundHwnd(sid) == 999
		finally:
			manager._callSession = orig_call

		# Mutter Wayland: deactivate native -> onWineFocus still recovers Wine foreground
		displayServer.kind = lambda: "wayland"
		displayServer.compositor = lambda: "mutter"
		arbitrator.onAtspiNativeWindowActivated(55555)
		assert arbitrator.isWineForeground() is False
		arbitrator.onAtspiNativeWindowDeactivated(55555)
		arbitrator.onWineFocus(sid, {"id": "w:888:-4:0", "hwnd": 888, "linuxPid": 998877})
		assert arbitrator.isWineForeground() is True

		# X11 ownGui override race: onWineFocus must NOT flip foreground while ownGui is active
		displayServer.kind = lambda: "x11"
		displayServer.compositor = lambda: None
		orig_last_queued = eventHandler.lastQueuedFocusObject
		orig_atspi_client = atspiHandler.client
		try:
			api.setFocusObject(old_fg_obj)
			eventHandler.lastQueuedFocusObject = None
			arbitrator.onAtspiNativeFocus(os.getpid())
			assert arbitrator.isWineForeground() is False
			arbitrator.onWineFocus(sid, {"id": "w:888:-4:0", "hwnd": 888, "linuxPid": 998877})
			assert arbitrator.isWineForeground() is False
			assert arbitrator.shouldAcceptWineFocus(sid, {}) is False

			# Popped-down ownGui AtSpi in lastQueuedFocusObject recovers cleanly
			popped_menu = AtSpi.__new__(AtSpi)
			popped_menu.node = types.SimpleNamespace(
				busName=":1.77",
				path="/org/a11y/atspi/accessible/99",
				key=(":1.77", "/org/a11y/atspi/accessible/99"),
			)
			popped_menu.processID = os.getpid()
			atspiHandler.client = lambda: types.SimpleNamespace(
				states=lambda _node: frozenset({"visible"}),
			)
			eventHandler.lastQueuedFocusObject = popped_menu
			assert arbitrator.isWineForeground() is True
		finally:
			eventHandler.lastQueuedFocusObject = orig_last_queued
			atspiHandler.client = orig_atspi_client

		# Child control focus must not clobber top-level foreground HWND, so closing/deactivating the
		# top-level Wine window clears Wine foreground cleanly (issue #112).
		displayServer.kind = lambda: "x11"
		displayServer.compositor = lambda: None
		arbitrator._x11ActiveWindowInfo = lambda: None
		arbitrator.onWineForegroundWindow(sid, {"active": True, "hwnd": 888, "linuxPid": 998877})
		arbitrator.onWineFocus(sid, {"id": "w:889:-4:0", "hwnd": 889, "isTopLevel": False, "linuxPid": 998877})
		assert arbitrator.isWineForeground() is True
		arbitrator.onWineWindowDestroyed(sid, 888)
		assert arbitrator.isWineForeground() is False

		arbitrator.onWineForegroundWindow(sid, {"active": True, "hwnd": 888, "linuxPid": 998877})
		arbitrator.onWineFocus(sid, {"id": "w:889:-4:0", "hwnd": 889, "isTopLevel": False, "linuxPid": 998877})
		arbitrator.onWineForegroundWindow(sid, {"active": False, "hwnd": 888})
		assert arbitrator.isWineForeground() is False

		# EWMH _NET_ACTIVE_WINDOW == 0 reports no active window -> Wine is not foreground.
		arbitrator.onWineForegroundWindow(sid, {"active": True, "hwnd": 888, "linuxPid": 998877})
		arbitrator._x11ActiveWindowInfo = lambda: (0, ())
		assert arbitrator.isWineForeground() is False
	finally:
		displayServer.kind = orig_kind
		displayServer.compositor = orig_comp
		arbitrator._x11ActiveWindowInfo = orig_x11
		atspiHandler._setForeground(None)

	# Open second session s2, close s1 -> verify Bug 3 & Bug 4 isolation while s2 stays active
	s2 = socket.create_connection(("127.0.0.1", info["port"]), timeout=3.0)
	try:
		send_frame(s2, {
			"type": "hello",
			"id": 1,
			"protocolVersion": 1,
			"token": info["token"],
			"prefixId": "p2",
			"arch": "x64",
			"winePid": 3333,
			"exeName": "calc.exe",
			"desktopNamespace": "Default",
		})
		hdr2 = s2.recv(4)
		s2.recv(struct.unpack("<I", hdr2)[0])
		send_frame(s2, {
			"type": "event",
			"method": "a11y.event",
			"params": {"kind": "bridgeReady", "bridgeWinPid": 3333, "linuxPid": 88002},
		})
		send_frame(s2, {
			"type": "event",
			"method": "a11y.foregroundWindow",
			"params": {
				"hwnd": 4004,
				"active": True,
				"winPid": 3333,
				"linuxPid": 88002,
				"exeName": "calc.exe",
				"arch": "x64",
				"snapshot": {
					"id": "calc_root",
					"winPid": 3333,
					"linuxPid": 88002,
					"exeName": "calc.exe",
					"arch": "x64",
					"isTopLevel": True,
				},
			},
		})
		time.sleep(0.05)
		wineServer.pumpAll()
		manager.pumpAll()
		sid2 = manager._selectSessionId()
		assert sid2 != sid
		assert manager.getForegroundHwnd(sid2) == 4004

		# Close s1 while s2 remains active
		s.close()
		time.sleep(0.05)
		manager.pumpAll()
		assert manager.isKnownWineLinuxPid(998877) is False
		assert manager.getWineProcessInfo(998877) is None
		assert processes.getAppName(998877) == ""
		assert manager.getForegroundHwnd(sid) == 0
		assert manager.isKnownWineLinuxPid(88002) is True
		assert manager.getWineProcessInfo(88002) is not None
		assert processes.getAppName(88002) == "calc"
		assert manager.getForegroundHwnd(sid2) == 4004
	finally:
		s2.close()
	time.sleep(0.05)
	manager.pumpAll()
	assert manager.isKnownWineLinuxPid(88002) is False
	assert manager.getWineProcessInfo(88002) is None
	assert processes.getAppName(88002) == ""
	assert manager.getForegroundHwnd(sid2) == 0
finally:
	manager.terminate()
	wineServer.stop()
"""
	res = harness.runChild(tmp_path, code, prepare="config")
	res.assertClean()


def test_wineNativeAtspiAndOwnGuiSwitching(
	wineRig: _WineTestHarness,
	wineTestBinaries: dict[tuple[str, str], Path],
) -> None:
	# Start native GTK3 fixture alongside Wine x64 demo
	wineRig.desktop.startApp(wineRig.desktop.fixture("gtkFixture"), title="Fixture window")
	wineRig.spawnWine(wineTestBinaries[("win32", "x64")])
	wineRig.startBridge()

	wineFocus = wineRig.waitUntilFocus(lambda f: f.get("isWine"))
	assert wineFocus["appName"] == "win32_demo64"

	# Switch to native GTK3 window -> AtSpi takes focus cleanly
	mark = wineRig.desktop.mark()
	_activateWindow("Fixture window")
	gtkFocus = wineRig.waitUntilFocus(lambda f: f.get("isAtSpi"))
	assert gtkFocus["appName"] != "win32_demo64"
	wineRig.desktop.expect("Press me…", since=mark, timeout=5.0)

	# Switch back to Wine window -> WineObject regains focus without Desktop focus theft
	_activateWindow("Linda Wine Win32 Demo")
	wineBack = wineRig.waitUntilFocus(lambda f: f.get("isWine"))
	assert wineBack["appName"] == "win32_demo64"

	# Open NVDA menu / control panel (ownGui) while Wine is foreground -> native a11y reads it cleanly
	mark = wineRig.desktop.mark()
	wineRig.query("script", name="showGui")
	nvdaFocus = wineRig.waitUntilFocus(lambda f: not f.get("isWine") and f.get("appName") == "nvda")
	assert nvdaFocus["appName"] == "nvda"
	assert nvdaFocus["isWine"] is False
	if desktopSession.compositor() is not None:
		wineRig.desktop.expect("Linda dialog", "level 1 Preferences…", since=mark, timeout=5.0)
	else:
		wineRig.desktop.expect("Preferences…", since=mark, timeout=5.0)
	wineRig.desktop.press("Escape")

	# Back on Wine after dismissing NVDA menu
	wineRig.waitUntilFocus(lambda f: f.get("isWine"))
	wineRig.finishClean()
