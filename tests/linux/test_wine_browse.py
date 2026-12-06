"""End-to-end and unit verification for Wine Browse Mode (Milestone M4: F12 & F13).

Tests BOTH x64 and x86 targets using genuine in-proc UIA and MSAA/IA2 documents
under both X11 (marco) and Wayland (sway), plus unit tests for libnvdaVbuf.so
stream roundtrips, SHM decoding/unlinking, WineBufferTextInfo normalization,
and WineObject.scrollIntoView / liveRegionChange.

Run examples:
	LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_wine_browse.py
	LINDA_RIG_COMPOSITOR=sway nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_wine_browse.py
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import desktopSession
import harness
import pytest
import webSession
from desktopSession import DesktopSession

STARTUP_TIMEOUT = 60.0
WINE_ENV_DEFAULTS = {
	"WINEDLLOVERRIDES": "mscoree,mshtml=",
	"WINEDEBUG": "-all",
}
TIMED_SPEECH = {"LINDA_TRANSCRIPT_MODE": "timed", "LINDA_TRANSCRIPT_MS_PER_CHAR": "8"}

WORKSPACE_KEYS_OFF = "[org/mate/marco/global-keybindings]\n" + "".join(
	f"switch-to-workspace-{direction}='disabled'\n" for direction in ("left", "right", "up", "down")
)


def _step(desktop: DesktopSession, key: str, *expected: str, timeout: float = 8.0) -> int:
	mark = desktop.mark()
	desktop.press(key)
	if not expected:
		return mark
	deadline = time.monotonic() + timeout
	while True:
		spoken = desktop.spokenSince(mark)
		joined = "\n".join(spoken)
		pos = 0
		matched = True
		for exp in expected:
			idx = joined.find(exp, pos)
			if idx < 0:
				matched = False
				break
			pos = idx + len(exp)
		if matched:
			return mark
		if time.monotonic() >= deadline:
			raise AssertionError(
				f"NVDA did not speak {list(expected)} in order within {timeout} s; it spoke {spoken}\n"
				f"{desktop.nvda.describe() if desktop.nvda else ''}"
			)
		time.sleep(0.05)


# ---------------------------------------------------------------------------
# C++ UIA Document Fixture (x64 & x86)
# ---------------------------------------------------------------------------
BROWSE_UIA_DEMO_CPP = r"""
#define UNICODE
#define _UNICODE
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <uiautomation.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>

#ifndef UIA_LandmarkTypePropertyId
#define UIA_LandmarkTypePropertyId 30157
#endif
#ifndef UIA_LocalizedLandmarkTypePropertyId
#define UIA_LocalizedLandmarkTypePropertyId 30158
#endif
#ifndef UIA_HeadingLevelPropertyId
#define UIA_HeadingLevelPropertyId 30173
#endif
#ifndef UIA_LiveSettingPropertyId
#define UIA_LiveSettingPropertyId 30135
#endif
#ifndef UIA_AriaRolePropertyId
#define UIA_AriaRolePropertyId 30101
#endif
#ifndef UIA_AriaPropertiesPropertyId
#define UIA_AriaPropertiesPropertyId 30102
#endif
#ifndef UIA_CustomLandmarkTypeId
#define UIA_CustomLandmarkTypeId 80000
#endif
#ifndef UIA_MainLandmarkTypeId
#define UIA_MainLandmarkTypeId 80002
#endif
#ifndef UIA_NavigationLandmarkTypeId
#define UIA_NavigationLandmarkTypeId 80003
#endif

static HWND g_hwnd = NULL;
static bool g_large_mode = false;
static bool g_mutated = false;

enum class NodeKind {
	Document,
	Heading,
	Landmark,
	Link,
	Group,
	Text,
	Graphic,
	List,
	ListItem,
	Edit,
	CheckBox,
	RadioButton,
	ComboBox,
	Button,
	Application,
	Table,
	Row,
	HeaderCell,
	DataCell,
};

struct DemoNode;
static DemoNode *g_root = nullptr;
static DemoNode *g_live_node = nullptr;
static DemoNode *g_dynamic_parent = nullptr;
static DemoNode *g_focused_node = nullptr;
static DemoNode *g_status_node = nullptr;

class DemoNode final
	: public IRawElementProviderSimple,
	  public IRawElementProviderFragment,
	  public IRawElementProviderFragmentRoot,
	  public IInvokeProvider,
	  public IToggleProvider,
	  public IValueProvider,
	  public IGridProvider,
	  public ITableProvider,
	  public IGridItemProvider,
	  public ITableItemProvider {
public:
	LONG ref_count = 1;
	int id = 0;
	NodeKind kind = NodeKind::Text;
	CONTROLTYPEID control_type = UIA_TextControlTypeId;
	wchar_t name[256] = {};
	wchar_t value[256] = {};
	wchar_t aria_role[64] = {};
	wchar_t aria_props[128] = {};
	int heading_level = 0;
	long landmark_type = 0;
	long live_setting = 0;
	bool focusable = false;
	bool invokable = false;
	bool toggleable = false;
	bool toggled = false;
	bool has_value = false;
	bool is_table = false;
	bool is_cell = false;
	int row_count = 0;
	int col_count = 0;
	int row_idx = 0;
	int col_idx = 0;
	int row_span = 1;
	int col_span = 1;
	int action_tag = 0;
	DemoNode *table_owner = nullptr;
	DemoNode *parent = nullptr;
	size_t sibling_index = 0;
	DemoNode **children = nullptr;
	size_t child_count = 0;
	size_t child_cap = 0;
	DemoNode *col_headers[4] = {};
	size_t col_header_count = 0;
	RECT rect = {20, 20, 400, 60};

	DemoNode(int nid, NodeKind k, CONTROLTYPEID ct, const wchar_t *nm)
		: id(nid), kind(k), control_type(ct) {
		set_name(nm);
	}

	~DemoNode() {
		std::free(children);
	}

	void set_name(const wchar_t *s) {
		if (s) {
			wcsncpy(name, s, 255);
			name[255] = L'\0';
		} else {
			name[0] = L'\0';
		}
	}
	void set_value_str(const wchar_t *s) {
		if (s) {
			wcsncpy(value, s, 255);
			value[255] = L'\0';
		} else {
			value[0] = L'\0';
		}
	}
	void set_aria_role(const wchar_t *s) {
		if (s) {
			wcsncpy(aria_role, s, 63);
			aria_role[63] = L'\0';
		} else {
			aria_role[0] = L'\0';
		}
	}
	void set_aria_props(const wchar_t *s) {
		if (s) {
			wcsncpy(aria_props, s, 127);
			aria_props[127] = L'\0';
		} else {
			aria_props[0] = L'\0';
		}
	}

	void add(DemoNode *child) {
		if (child_count == child_cap) {
			size_t ncap = child_cap ? child_cap * 2 : 16;
			DemoNode **nb = static_cast<DemoNode **>(std::realloc(children, ncap * sizeof(DemoNode *)));
			if (!nb) return;
			children = nb;
			child_cap = ncap;
		}
		child->parent = this;
		child->sibling_index = child_count;
		children[child_count++] = child;
	}

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		*ppv = nullptr;
		if (riid == IID_IUnknown || riid == IID_IRawElementProviderSimple) {
			*ppv = static_cast<IRawElementProviderSimple *>(this);
		} else if (riid == IID_IRawElementProviderFragment) {
			*ppv = static_cast<IRawElementProviderFragment *>(this);
		} else if (riid == IID_IRawElementProviderFragmentRoot && kind == NodeKind::Document) {
			*ppv = static_cast<IRawElementProviderFragmentRoot *>(this);
		} else if (riid == IID_IInvokeProvider && invokable) {
			*ppv = static_cast<IInvokeProvider *>(this);
		} else if (riid == IID_IToggleProvider && toggleable) {
			*ppv = static_cast<IToggleProvider *>(this);
		} else if (riid == IID_IValueProvider && has_value) {
			*ppv = static_cast<IValueProvider *>(this);
		} else if (riid == IID_IGridProvider && is_table) {
			*ppv = static_cast<IGridProvider *>(this);
		} else if (riid == IID_ITableProvider && is_table) {
			*ppv = static_cast<ITableProvider *>(this);
		} else if (riid == IID_IGridItemProvider && is_cell) {
			*ppv = static_cast<IGridItemProvider *>(this);
		} else if (riid == IID_ITableItemProvider && is_cell) {
			*ppv = static_cast<ITableItemProvider *>(this);
		} else {
			return E_NOINTERFACE;
		}
		AddRef();
		return S_OK;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return static_cast<ULONG>(InterlockedIncrement(&ref_count)); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG c = static_cast<ULONG>(InterlockedDecrement(&ref_count));
		if (c == 0) delete this;
		return c;
	}

	HRESULT STDMETHODCALLTYPE get_ProviderOptions(ProviderOptions *pRet) override {
		if (!pRet) return E_POINTER;
		*pRet = ProviderOptions_ServerSideProvider;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPatternProvider(PATTERNID pid, IUnknown **ppRet) override {
		if (!ppRet) return E_POINTER;
		*ppRet = nullptr;
		if (pid == UIA_InvokePatternId && invokable) {
			*ppRet = static_cast<IInvokeProvider *>(this);
			AddRef();
			return S_OK;
		}
		if (pid == UIA_TogglePatternId && toggleable) {
			*ppRet = static_cast<IToggleProvider *>(this);
			AddRef();
			return S_OK;
		}
		if (pid == UIA_ValuePatternId && has_value) {
			*ppRet = static_cast<IValueProvider *>(this);
			AddRef();
			return S_OK;
		}
		if (pid == UIA_GridPatternId && is_table) {
			*ppRet = static_cast<IGridProvider *>(this);
			AddRef();
			return S_OK;
		}
		if (pid == UIA_TablePatternId && is_table) {
			*ppRet = static_cast<ITableProvider *>(this);
			AddRef();
			return S_OK;
		}
		if (pid == UIA_GridItemPatternId && is_cell) {
			*ppRet = static_cast<IGridItemProvider *>(this);
			AddRef();
			return S_OK;
		}
		if (pid == UIA_TableItemPatternId && is_cell) {
			*ppRet = static_cast<ITableItemProvider *>(this);
			AddRef();
			return S_OK;
		}
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE GetPropertyValue(PROPERTYID pid, VARIANT *pRet) override {
		if (!pRet) return E_POINTER;
		VariantInit(pRet);
		if (pid == UIA_ControlTypePropertyId) {
			pRet->vt = VT_I4;
			pRet->lVal = control_type;
		} else if (pid == UIA_NamePropertyId && name[0]) {
			pRet->vt = VT_BSTR;
			pRet->bstrVal = SysAllocString(name);
		} else if (pid == UIA_AriaRolePropertyId && aria_role[0]) {
			pRet->vt = VT_BSTR;
			pRet->bstrVal = SysAllocString(aria_role);
		} else if (pid == UIA_AriaPropertiesPropertyId && aria_props[0]) {
			pRet->vt = VT_BSTR;
			pRet->bstrVal = SysAllocString(aria_props);
		} else if (pid == UIA_HeadingLevelPropertyId && heading_level > 0) {
			pRet->vt = VT_I4;
			pRet->lVal = 80050 + heading_level;
		} else if (pid == UIA_LandmarkTypePropertyId && landmark_type != 0) {
			pRet->vt = VT_I4;
			pRet->lVal = landmark_type;
		} else if (pid == UIA_LiveSettingPropertyId && live_setting != 0) {
			pRet->vt = VT_I4;
			pRet->lVal = live_setting;
		} else if (pid == UIA_IsKeyboardFocusablePropertyId) {
			pRet->vt = VT_BOOL;
			pRet->boolVal = focusable ? VARIANT_TRUE : VARIANT_FALSE;
		} else if (pid == UIA_HasKeyboardFocusPropertyId) {
			pRet->vt = VT_BOOL;
			pRet->boolVal = (g_focused_node == this) ? VARIANT_TRUE : VARIANT_FALSE;
		} else if (pid == UIA_IsContentElementPropertyId || pid == UIA_IsControlElementPropertyId) {
			pRet->vt = VT_BOOL;
			pRet->boolVal = VARIANT_TRUE;
		} else if (pid == UIA_AutomationIdPropertyId) {
			wchar_t buf[32];
			_snwprintf(buf, 32, L"node_%d", id);
			pRet->vt = VT_BSTR;
			pRet->bstrVal = SysAllocString(buf);
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(IRawElementProviderSimple **ppRet) override {
		if (!ppRet) return E_POINTER;
		*ppRet = nullptr;
		if (kind == NodeKind::Document && g_hwnd) {
			return UiaHostProviderFromHwnd(g_hwnd, ppRet);
		}
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE Navigate(NavigateDirection dir, IRawElementProviderFragment **ppRet) override {
		if (!ppRet) return E_POINTER;
		*ppRet = nullptr;
		DemoNode *res = nullptr;
		if (dir == NavigateDirection_Parent) {
			res = parent;
		} else if (dir == NavigateDirection_FirstChild && child_count > 0) {
			res = children[0];
		} else if (dir == NavigateDirection_LastChild && child_count > 0) {
			res = children[child_count - 1];
		} else if (parent && dir == NavigateDirection_NextSibling) {
			if (sibling_index + 1 < parent->child_count) {
				res = parent->children[sibling_index + 1];
			}
		} else if (parent && dir == NavigateDirection_PreviousSibling) {
			if (sibling_index > 0 && sibling_index - 1 < parent->child_count) {
				res = parent->children[sibling_index - 1];
			}
		}
		if (res) {
			*ppRet = static_cast<IRawElementProviderFragment *>(res);
			res->AddRef();
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetRuntimeId(SAFEARRAY **ppRet) override {
		if (!ppRet) return E_POINTER;
		*ppRet = nullptr;
		if (kind == NodeKind::Document) return S_OK;
		SAFEARRAY *sa = SafeArrayCreateVector(VT_I4, 0, 2);
		if (!sa) return E_OUTOFMEMORY;
		LONG idx = 0;
		int v0 = UiaAppendRuntimeId;
		SafeArrayPutElement(sa, &idx, &v0);
		idx = 1;
		SafeArrayPutElement(sa, &idx, &id);
		*ppRet = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_BoundingRectangle(UiaRect *pRet) override {
		if (!pRet) return E_POINTER;
		RECT r = rect;
		if (g_hwnd) MapWindowPoints(g_hwnd, nullptr, reinterpret_cast<POINT *>(&r), 2);
		pRet->left = r.left;
		pRet->top = r.top;
		pRet->width = r.right - r.left;
		pRet->height = r.bottom - r.top;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetEmbeddedFragmentRoots(SAFEARRAY **ppRet) override {
		if (ppRet) *ppRet = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE SetFocus() override {
		g_focused_node = this;
		if (g_hwnd) ::SetFocus(g_hwnd);
		UiaRaiseAutomationEvent(static_cast<IRawElementProviderSimple *>(this), UIA_AutomationFocusChangedEventId);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_FragmentRoot(IRawElementProviderFragmentRoot **ppRet) override {
		if (!ppRet) return E_POINTER;
		*ppRet = static_cast<IRawElementProviderFragmentRoot *>(g_root);
		if (g_root) g_root->AddRef();
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE ElementProviderFromPoint(double, double, IRawElementProviderFragment **ppRet) override {
		if (!ppRet) return E_POINTER;
		*ppRet = static_cast<IRawElementProviderFragment *>(this);
		AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetFocus(IRawElementProviderFragment **ppRet) override {
		if (!ppRet) return E_POINTER;
		DemoNode *f = g_focused_node ? g_focused_node : g_root;
		*ppRet = static_cast<IRawElementProviderFragment *>(f);
		if (f) f->AddRef();
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE Invoke() override {
		if (action_tag == 1 && g_status_node) {
			g_status_node->set_name(L"Link activated");
			UiaRaiseAutomationEvent(
				static_cast<IRawElementProviderSimple *>(g_status_node), UIA_LiveRegionChangedEventId
			);
		} else if (action_tag == 2 && !g_mutated && g_dynamic_parent) {
			g_mutated = true;
			if (g_status_node) {
				g_status_node->set_name(L"Form submitted");
			}
			DemoNode *dh = new DemoNode(900, NodeKind::Heading, UIA_TextControlTypeId, L"Dynamic Heading");
			dh->heading_level = 2;
			g_dynamic_parent->add(dh);
			UiaRaiseStructureChangedEvent(
				static_cast<IRawElementProviderSimple *>(g_dynamic_parent),
				StructureChangeType_ChildrenInvalidated,
				nullptr,
				0
			);
		}
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE Toggle() override {
		toggled = !toggled;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ToggleState(ToggleState *pRet) override {
		if (!pRet) return E_POINTER;
		*pRet = toggled ? ToggleState_On : ToggleState_Off;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE SetValue(LPCWSTR val) override {
		set_value_str(val ? val : L"");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_Value(BSTR *pRet) override {
		if (!pRet) return E_POINTER;
		*pRet = SysAllocString(value);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_IsReadOnly(BOOL *pRet) override {
		if (!pRet) return E_POINTER;
		*pRet = FALSE;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE GetItem(int row, int col, IRawElementProviderSimple **ppRet) override {
		if (!ppRet) return E_POINTER;
		*ppRet = nullptr;
		if (row >= 0 && static_cast<size_t>(row) < child_count) {
			DemoNode *rnode = children[static_cast<size_t>(row)];
			if (col >= 0 && static_cast<size_t>(col) < rnode->child_count) {
				DemoNode *cnode = rnode->children[static_cast<size_t>(col)];
				*ppRet = static_cast<IRawElementProviderSimple *>(cnode);
				cnode->AddRef();
			}
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_RowCount(int *pRet) override {
		if (pRet) *pRet = row_count;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ColumnCount(int *pRet) override {
		if (pRet) *pRet = col_count;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetRowHeaders(SAFEARRAY **ppRet) override {
		if (ppRet) *ppRet = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetColumnHeaders(SAFEARRAY **ppRet) override {
		if (!ppRet) return E_POINTER;
		*ppRet = nullptr;
		if (child_count == 0) return S_OK;
		DemoNode *hdr = children[0];
		SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, static_cast<ULONG>(hdr->child_count));
		for (LONG i = 0; i < static_cast<LONG>(hdr->child_count); ++i) {
			IUnknown *unk = static_cast<IRawElementProviderSimple *>(hdr->children[static_cast<size_t>(i)]);
			SafeArrayPutElement(sa, &i, unk);
		}
		*ppRet = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_RowOrColumnMajor(RowOrColumnMajor *pRet) override {
		if (pRet) *pRet = RowOrColumnMajor_RowMajor;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE get_Row(int *pRet) override {
		if (pRet) *pRet = row_idx;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_Column(int *pRet) override {
		if (pRet) *pRet = col_idx;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_RowSpan(int *pRet) override {
		if (pRet) *pRet = row_span;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ColumnSpan(int *pRet) override {
		if (pRet) *pRet = col_span;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ContainingGrid(IRawElementProviderSimple **ppRet) override {
		if (!ppRet) return E_POINTER;
		*ppRet = static_cast<IRawElementProviderSimple *>(table_owner);
		if (table_owner) table_owner->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetRowHeaderItems(SAFEARRAY **ppRet) override {
		if (ppRet) *ppRet = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetColumnHeaderItems(SAFEARRAY **ppRet) override {
		if (!ppRet) return E_POINTER;
		*ppRet = nullptr;
		if (col_header_count == 0) return S_OK;
		SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, static_cast<ULONG>(col_header_count));
		for (LONG i = 0; i < static_cast<LONG>(col_header_count); ++i) {
			IUnknown *unk = static_cast<IRawElementProviderSimple *>(col_headers[static_cast<size_t>(i)]);
			SafeArrayPutElement(sa, &i, unk);
		}
		*ppRet = sa;
		return S_OK;
	}
};

static void build_tree() {
	int nid = 1;
	g_root = new DemoNode(nid++, NodeKind::Document, UIA_DocumentControlTypeId, L"Wine Browse UIA Demo");
	g_root->focusable = true;
	g_focused_node = g_root;

	DemoNode *h1 = new DemoNode(nid++, NodeKind::Heading, UIA_TextControlTypeId, L"Main Heading");
	h1->heading_level = 1;
	g_root->add(h1);

	DemoNode *h2 = new DemoNode(nid++, NodeKind::Heading, UIA_TextControlTypeId, L"Sub Heading");
	h2->heading_level = 2;
	g_root->add(h2);

	for (int lvl = 3; lvl <= 6; ++lvl) {
		wchar_t hbuf[32];
		_snwprintf(hbuf, 32, L"Level %d Heading", lvl);
		DemoNode *hl = new DemoNode(nid++, NodeKind::Heading, UIA_TextControlTypeId, hbuf);
		hl->heading_level = lvl;
		g_root->add(hl);
	}

	DemoNode *nav = new DemoNode(nid++, NodeKind::Landmark, UIA_GroupControlTypeId, L"Main Nav");
	nav->landmark_type = UIA_NavigationLandmarkTypeId;
	nav->set_aria_role(L"navigation");
	DemoNode *lnk1 = new DemoNode(nid++, NodeKind::Link, UIA_HyperlinkControlTypeId, L"Example Link");
	lnk1->focusable = true;
	lnk1->invokable = true;
	lnk1->action_tag = 1;
	nav->add(lnk1);
	DemoNode *lnk2 = new DemoNode(nid++, NodeKind::Link, UIA_HyperlinkControlTypeId, L"Visited Link");
	lnk2->focusable = true;
	lnk2->set_aria_props(L"visited=true");
	nav->add(lnk2);
	g_root->add(nav);

	DemoNode *main_lm = new DemoNode(nid++, NodeKind::Landmark, UIA_GroupControlTypeId, L"Article Main");
	main_lm->landmark_type = UIA_MainLandmarkTypeId;
	main_lm->set_aria_role(L"main");
	g_dynamic_parent = main_lm;

	DemoNode *box = new DemoNode(nid++, NodeKind::Group, UIA_GroupControlTypeId, L"Content Box");
	box->set_aria_role(L"group");
	DemoNode *bq = new DemoNode(nid++, NodeKind::Group, UIA_GroupControlTypeId, L"");
	bq->set_aria_role(L"blockquote");
	bq->add(new DemoNode(nid++, NodeKind::Text, UIA_TextControlTypeId, L"Quoted wisdom from the document."));
	box->add(bq);
	box->add(new DemoNode(
		nid++,
		NodeKind::Text,
		UIA_TextControlTypeId,
		L"This paragraph has more than thirty characters of plain text without any links inside it."
	));
	main_lm->add(box);

	main_lm->add(new DemoNode(nid++, NodeKind::Graphic, UIA_ImageControlTypeId, L"Demo Logo"));

	DemoNode *lst = new DemoNode(nid++, NodeKind::List, UIA_ListControlTypeId, L"Demo List");
	lst->add(new DemoNode(nid++, NodeKind::ListItem, UIA_ListItemControlTypeId, L"First item"));
	lst->add(new DemoNode(nid++, NodeKind::ListItem, UIA_ListItemControlTypeId, L"Second item"));
	main_lm->add(lst);
	DemoNode *lnk3 = new DemoNode(nid++, NodeKind::Link, UIA_HyperlinkControlTypeId, L"Footer Link");
	lnk3->focusable = true;
	main_lm->add(lnk3);
	g_root->add(main_lm);

	DemoNode *form = new DemoNode(nid++, NodeKind::Group, UIA_GroupControlTypeId, L"Demo Form");
	form->set_aria_role(L"form");
	DemoNode *edt = new DemoNode(nid++, NodeKind::Edit, UIA_EditControlTypeId, L"Username");
	edt->focusable = true;
	edt->has_value = true;
	form->add(edt);

	DemoNode *chk = new DemoNode(nid++, NodeKind::CheckBox, UIA_CheckBoxControlTypeId, L"Subscribe");
	chk->focusable = true;
	chk->toggleable = true;
	form->add(chk);

	DemoNode *rad = new DemoNode(nid++, NodeKind::RadioButton, UIA_RadioButtonControlTypeId, L"Option A");
	rad->focusable = true;
	rad->set_aria_role(L"radio");
	form->add(rad);

	DemoNode *cmb = new DemoNode(nid++, NodeKind::ComboBox, UIA_ComboBoxControlTypeId, L"Color");
	cmb->focusable = true;
	cmb->has_value = true;
	cmb->set_value_str(L"Blue");
	form->add(cmb);

	DemoNode *btn = new DemoNode(nid++, NodeKind::Button, UIA_ButtonControlTypeId, L"Submit Form");
	btn->focusable = true;
	btn->invokable = true;
	btn->action_tag = 2;
	form->add(btn);

	DemoNode *app = new DemoNode(nid++, NodeKind::Application, UIA_CustomControlTypeId, L"Embedded Widget");
	app->set_aria_role(L"application");
	app->focusable = true;
	form->add(app);
	g_root->add(form);

	/* 3x3 Data Table */
	DemoNode *tbl = new DemoNode(nid++, NodeKind::Table, UIA_TableControlTypeId, L"Rooms");
	tbl->is_table = true;
	tbl->row_count = 3;
	tbl->col_count = 3;
	const wchar_t *headers[3] = {L"Room", L"Monday", L"Tuesday"};
	DemoNode *r0 = new DemoNode(nid++, NodeKind::Row, UIA_CustomControlTypeId, L"");
	for (int c = 0; c < 3; ++c) {
		DemoNode *hc = new DemoNode(nid++, NodeKind::HeaderCell, UIA_HeaderItemControlTypeId, headers[c]);
		hc->is_cell = true;
		hc->table_owner = tbl;
		hc->row_idx = 0;
		hc->col_idx = c;
		r0->add(hc);
	}
	tbl->add(r0);

	const wchar_t *row1[3] = {L"Kitchen", L"Clean", L"Cook"};
	DemoNode *r1 = new DemoNode(nid++, NodeKind::Row, UIA_CustomControlTypeId, L"");
	for (int c = 0; c < 3; ++c) {
		DemoNode *dc = new DemoNode(nid++, NodeKind::DataCell, UIA_DataItemControlTypeId, row1[c]);
		dc->is_cell = true;
		dc->table_owner = tbl;
		dc->row_idx = 1;
		dc->col_idx = c;
		dc->col_headers[0] = r0->children[static_cast<size_t>(c)];
		dc->col_header_count = 1;
		r1->add(dc);
	}
	tbl->add(r1);

	DemoNode *r2 = new DemoNode(nid++, NodeKind::Row, UIA_CustomControlTypeId, L"");
	DemoNode *r2c0 = new DemoNode(nid++, NodeKind::DataCell, UIA_DataItemControlTypeId, L"Hall");
	r2c0->is_cell = true;
	r2c0->table_owner = tbl;
	r2c0->row_idx = 2;
	r2c0->col_idx = 0;
	r2c0->col_headers[0] = r0->children[0];
	r2c0->col_header_count = 1;
	r2->add(r2c0);

	DemoNode *r2c1 = new DemoNode(nid++, NodeKind::DataCell, UIA_DataItemControlTypeId, L"Paint all week");
	r2c1->is_cell = true;
	r2c1->table_owner = tbl;
	r2c1->row_idx = 2;
	r2c1->col_idx = 1;
	r2c1->col_span = 2;
	r2c1->col_headers[0] = r0->children[1];
	r2c1->col_headers[1] = r0->children[2];
	r2c1->col_header_count = 2;
	r2->add(r2c1);
	tbl->add(r2);
	g_root->add(tbl);

	/* 1x2 Layout Table (skipped by t) */
	DemoNode *ltbl = new DemoNode(nid++, NodeKind::Table, UIA_TableControlTypeId, L"Layout");
	ltbl->is_table = true;
	ltbl->set_aria_role(L"presentation");
	ltbl->row_count = 1;
	ltbl->col_count = 2;
	DemoNode *lr0 = new DemoNode(nid++, NodeKind::Row, UIA_CustomControlTypeId, L"");
	DemoNode *lc0 = new DemoNode(nid++, NodeKind::DataCell, UIA_DataItemControlTypeId, L"Layout Left");
	lc0->is_cell = true;
	lc0->table_owner = ltbl;
	lc0->row_idx = 0;
	lc0->col_idx = 0;
	DemoNode *lc1 = new DemoNode(nid++, NodeKind::DataCell, UIA_DataItemControlTypeId, L"Layout Right");
	lc1->is_cell = true;
	lc1->table_owner = ltbl;
	lc1->row_idx = 0;
	lc1->col_idx = 1;
	lr0->add(lc0);
	lr0->add(lc1);
	ltbl->add(lr0);
	g_root->add(ltbl);

	g_status_node = new DemoNode(nid++, NodeKind::Text, UIA_TextControlTypeId, L"Ready");
	g_status_node->live_setting = 1;
	g_root->add(g_status_node);

	g_live_node = new DemoNode(nid++, NodeKind::Text, UIA_TextControlTypeId, L"");
	g_live_node->live_setting = 1;
	g_root->add(g_live_node);

	if (g_large_mode) {
		for (int i = 0; i < 1800; ++i) {
			wchar_t lbuf[160];
			_snwprintf(
				lbuf,
				160,
				L"Large item #%d padding text for Wine browse mode SHM transfer verification over 256 KiB.",
				i + 1
			);
			g_root->add(new DemoNode(nid++, NodeKind::Text, UIA_TextControlTypeId, lbuf));
		}
	}
}

static LRESULT CALLBACK wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
	if (msg == WM_GETOBJECT && static_cast<LONG>(lParam) == UiaRootObjectId && g_root) {
		return UiaReturnRawElementProvider(hwnd, wParam, lParam, static_cast<IRawElementProviderSimple *>(g_root));
	}
	if (msg == WM_SETFOCUS) {
		if (g_root) {
			UiaRaiseAutomationEvent(
				static_cast<IRawElementProviderSimple *>(g_focused_node ? g_focused_node : g_root),
				UIA_AutomationFocusChangedEventId
			);
		}
		return 0;
	}
	if (msg == WM_KEYDOWN || msg == WM_SYSKEYDOWN) {
		if (wParam == VK_F9 && g_live_node) {
			g_live_node->set_name(L"Live update ready");
			UiaRaiseAutomationEvent(
				static_cast<IRawElementProviderSimple *>(g_live_node), UIA_LiveRegionChangedEventId
			);
			return 0;
		}
		if (wParam == VK_F10 && !g_mutated && g_dynamic_parent) {
			g_mutated = true;
			DemoNode *dh = new DemoNode(901, NodeKind::Heading, UIA_TextControlTypeId, L"Dynamic Heading");
			dh->heading_level = 2;
			g_dynamic_parent->add(dh);
			UiaRaiseStructureChangedEvent(
				static_cast<IRawElementProviderSimple *>(g_dynamic_parent),
				StructureChangeType_ChildrenInvalidated,
				nullptr,
				0
			);
			return 0;
		}
	}
	if (msg == WM_CHAR && g_focused_node && g_focused_node->has_value) {
		wchar_t ch = static_cast<wchar_t>(wParam);
		if (ch >= 32) {
			size_t len = wcslen(g_focused_node->value);
			if (len + 1 < 255) {
				g_focused_node->value[len] = ch;
				g_focused_node->value[len + 1] = L'\0';
			}
		}
		return 0;
	}
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wParam, lParam);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE, LPWSTR lpCmdLine, int nCmdShow) {
	if (lpCmdLine && wcsstr(lpCmdLine, L"--large") != nullptr) {
		g_large_mode = true;
	}
	CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
	build_tree();

	WNDCLASSEXW wc = {};
	wc.cbSize = sizeof(wc);
	wc.lpfnWndProc = wnd_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"LindaBrowseUiaDemo";
	RegisterClassExW(&wc);

	g_hwnd = CreateWindowExW(
		0,
		L"LindaBrowseUiaDemo",
		L"Wine Browse UIA Demo Window",
		WS_OVERLAPPEDWINDOW,
		40,
		40,
		720,
		520,
		nullptr,
		nullptr,
		hInst,
		nullptr
	);
	ShowWindow(g_hwnd, nCmdShow);
	UpdateWindow(g_hwnd);

	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	CoUninitialize();
	return 0;
}
"""


# ---------------------------------------------------------------------------
# C MSAA/IA2 Document Fixture (x64 & x86)
# ---------------------------------------------------------------------------
BROWSE_IA2_DEMO_C = r"""
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <oleacc.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static const GUID MY_IID_IAccessible2 =
	{0xE89F726E, 0xC4F4, 0x4c19, {0xBB, 0x19, 0xB6, 0x47, 0xD7, 0xFA, 0x84, 0x78}};

#ifndef IA2_ROLE_HEADING
#define IA2_ROLE_HEADING 0x413
#endif
#ifndef IA2_ROLE_SECTION
#define IA2_ROLE_SECTION 0x421
#endif
#ifndef IA2_ROLE_BLOCK_QUOTE
#define IA2_ROLE_BLOCK_QUOTE 0x42E
#endif
#ifndef IA2_ROLE_LANDMARK
#define IA2_ROLE_LANDMARK 0x429
#endif

static HWND g_hwnd = NULL;
static BOOL g_checked = FALSE;
static wchar_t g_status[128] = L"IA2 Ready";

typedef struct DemoAcc DemoAcc;

typedef struct {
	HRESULT (STDMETHODCALLTYPE *QueryInterface)(void *This, REFIID riid, void **ppv);
	ULONG (STDMETHODCALLTYPE *AddRef)(void *This);
	ULONG (STDMETHODCALLTYPE *Release)(void *This);
	HRESULT (STDMETHODCALLTYPE *QueryService)(void *This, REFGUID guidService, REFIID riid, void **ppv);
} MyServiceProviderVtbl;

typedef struct {
	HRESULT (STDMETHODCALLTYPE *QueryInterface)(void *This, REFIID riid, void **ppv);
	ULONG (STDMETHODCALLTYPE *AddRef)(void *This);
	ULONG (STDMETHODCALLTYPE *Release)(void *This);
	HRESULT (STDMETHODCALLTYPE *GetTypeInfoCount)(void *This, UINT *pctinfo);
	HRESULT (STDMETHODCALLTYPE *GetTypeInfo)(void *This, UINT i, LCID lcid, ITypeInfo **ppTInfo);
	HRESULT (STDMETHODCALLTYPE *GetIDsOfNames)(void *This, REFIID, LPOLESTR *, UINT, LCID, DISPID *);
	HRESULT (STDMETHODCALLTYPE *Invoke)(
		void *This, DISPID, REFIID, LCID, WORD, DISPPARAMS *, VARIANT *, EXCEPINFO *, UINT *
	);
	HRESULT (STDMETHODCALLTYPE *get_accParent)(void *This, IDispatch **ppdispParent);
	HRESULT (STDMETHODCALLTYPE *get_accChildCount)(void *This, long *pcountChildren);
	HRESULT (STDMETHODCALLTYPE *get_accChild)(void *This, VARIANT varChild, IDispatch **ppdispChild);
	HRESULT (STDMETHODCALLTYPE *get_accName)(void *This, VARIANT varChild, BSTR *pszName);
	HRESULT (STDMETHODCALLTYPE *get_accValue)(void *This, VARIANT varChild, BSTR *pszValue);
	HRESULT (STDMETHODCALLTYPE *get_accDescription)(void *This, VARIANT varChild, BSTR *pszDesc);
	HRESULT (STDMETHODCALLTYPE *get_accRole)(void *This, VARIANT varChild, VARIANT *pvarRole);
	HRESULT (STDMETHODCALLTYPE *get_accState)(void *This, VARIANT varChild, VARIANT *pvarState);
	HRESULT (STDMETHODCALLTYPE *get_accHelp)(void *This, VARIANT varChild, BSTR *pszHelp);
	HRESULT (STDMETHODCALLTYPE *get_accHelpTopic)(void *This, BSTR *, VARIANT, long *);
	HRESULT (STDMETHODCALLTYPE *get_accKeyboardShortcut)(void *This, VARIANT, BSTR *);
	HRESULT (STDMETHODCALLTYPE *get_accFocus)(void *This, VARIANT *pvarChild);
	HRESULT (STDMETHODCALLTYPE *get_accSelection)(void *This, VARIANT *pvarChildren);
	HRESULT (STDMETHODCALLTYPE *get_accDefaultAction)(void *This, VARIANT varChild, BSTR *pszDefaultAction);
	HRESULT (STDMETHODCALLTYPE *accSelect)(void *This, long flagsSelect, VARIANT varChild);
	HRESULT (STDMETHODCALLTYPE *accLocation)(
		void *This, long *pxLeft, long *pyTop, long *pcxWidth, long *pcyHeight, VARIANT varChild
	);
	HRESULT (STDMETHODCALLTYPE *accNavigate)(void *This, long navDir, VARIANT varStart, VARIANT *pvarEnd);
	HRESULT (STDMETHODCALLTYPE *accHitTest)(void *This, long xLeft, long yTop, VARIANT *pvarChild);
	HRESULT (STDMETHODCALLTYPE *accDoDefaultAction)(void *This, VARIANT varChild);
	HRESULT (STDMETHODCALLTYPE *put_accName)(void *This, VARIANT varChild, BSTR szName);
	HRESULT (STDMETHODCALLTYPE *put_accValue)(void *This, VARIANT varChild, BSTR szValue);
	HRESULT (STDMETHODCALLTYPE *get_nRelations)(void *This, long *nRelations);
	HRESULT (STDMETHODCALLTYPE *get_relation)(void *This, long, IUnknown **);
	HRESULT (STDMETHODCALLTYPE *get_relations)(void *This, long, IUnknown **, long *);
	HRESULT (STDMETHODCALLTYPE *role)(void *This, long *role);
	HRESULT (STDMETHODCALLTYPE *scrollTo)(void *This, long scrollType);
	HRESULT (STDMETHODCALLTYPE *scrollToPoint)(void *This, long coordinateType, long x, long y);
	HRESULT (STDMETHODCALLTYPE *get_groupPosition)(void *This, long *, long *, long *);
	HRESULT (STDMETHODCALLTYPE *get_states)(void *This, long *states);
	HRESULT (STDMETHODCALLTYPE *get_extendedRole)(void *This, BSTR *);
	HRESULT (STDMETHODCALLTYPE *get_localizedExtendedRole)(void *This, BSTR *);
	HRESULT (STDMETHODCALLTYPE *get_nExtendedStates)(void *This, long *);
	HRESULT (STDMETHODCALLTYPE *get_extendedStates)(void *This, long, BSTR **, long *);
	HRESULT (STDMETHODCALLTYPE *get_localizedExtendedStates)(void *This, long, BSTR **, long *);
	HRESULT (STDMETHODCALLTYPE *get_uniqueID)(void *This, long *uniqueID);
	HRESULT (STDMETHODCALLTYPE *get_windowHandle)(void *This, HWND *windowHandle);
	HRESULT (STDMETHODCALLTYPE *get_indexInParent)(void *This, long *indexInParent);
	HRESULT (STDMETHODCALLTYPE *get_locale)(void *This, void *locale);
	HRESULT (STDMETHODCALLTYPE *get_attributes)(void *This, BSTR *attributes);
} MyIA2Vtbl;

struct DemoAcc {
	const MyIA2Vtbl *lpVtbl;
	const MyServiceProviderVtbl *spVtbl;
	LONG ref_count;
	int id;
	long msaa_role;
	long ia2_role;
	long state;
	const wchar_t *name;
	wchar_t value[256];
	const wchar_t *attrs;
	const wchar_t *def_action;
	int action_kind; /* 1=status link, 2=toggle chk */
	DemoAcc *parent;
	DemoAcc *children[16];
	int child_count;
};

static DemoAcc *g_nodes[32];
static int g_node_count = 0;

static DemoAcc *acc_from_sp(void *sp) {
	return (DemoAcc *)((char *)sp - offsetof(DemoAcc, spVtbl));
}

static HRESULT STDMETHODCALLTYPE sp_qi(void *This, REFIID riid, void **ppv) {
	DemoAcc *d = acc_from_sp(This);
	return d->lpVtbl->QueryInterface(d, riid, ppv);
}
static ULONG STDMETHODCALLTYPE sp_addref(void *This) {
	DemoAcc *d = acc_from_sp(This);
	return d->lpVtbl->AddRef(d);
}
static ULONG STDMETHODCALLTYPE sp_release(void *This) {
	DemoAcc *d = acc_from_sp(This);
	return d->lpVtbl->Release(d);
}
static HRESULT STDMETHODCALLTYPE sp_query_service(
	void *This, REFGUID guidService, REFIID riid, void **ppv
) {
	DemoAcc *d = acc_from_sp(This);
	if (!ppv) return E_POINTER;
	*ppv = NULL;
	if (IsEqualGUID(guidService, &MY_IID_IAccessible2) || IsEqualGUID(guidService, &IID_IAccessible) ||
		IsEqualGUID(riid, &MY_IID_IAccessible2)) {
		return d->lpVtbl->QueryInterface(d, riid, ppv);
	}
	return E_NOINTERFACE;
}

static const MyServiceProviderVtbl g_sp_vtbl = {sp_qi, sp_addref, sp_release, sp_query_service};

static HRESULT STDMETHODCALLTYPE acc_qi(void *This, REFIID riid, void **ppv) {
	DemoAcc *d = (DemoAcc *)This;
	if (!ppv) return E_POINTER;
	*ppv = NULL;
	if (IsEqualIID(riid, &IID_IUnknown) || IsEqualIID(riid, &IID_IDispatch) ||
		IsEqualIID(riid, &IID_IAccessible) || IsEqualIID(riid, &MY_IID_IAccessible2)) {
		*ppv = d;
		d->lpVtbl->AddRef(d);
		return S_OK;
	}
	if (IsEqualIID(riid, &IID_IServiceProvider)) {
		*ppv = &d->spVtbl;
		d->lpVtbl->AddRef(d);
		return S_OK;
	}
	return E_NOINTERFACE;
}
static ULONG STDMETHODCALLTYPE acc_addref(void *This) {
	DemoAcc *d = (DemoAcc *)This;
	return (ULONG)InterlockedIncrement(&d->ref_count);
}
static ULONG STDMETHODCALLTYPE acc_release(void *This) {
	DemoAcc *d = (DemoAcc *)This;
	return (ULONG)InterlockedDecrement(&d->ref_count);
}
static HRESULT STDMETHODCALLTYPE acc_gtic(void *This, UINT *p) { (void)This; *p = 0; return S_OK; }
static HRESULT STDMETHODCALLTYPE acc_gti(void *This, UINT i, LCID l, ITypeInfo **p) {
	(void)This; (void)i; (void)l; *p = NULL; return E_NOTIMPL;
}
static HRESULT STDMETHODCALLTYPE acc_gidon(
	void *This, REFIID r, LPOLESTR *n, UINT c, LCID l, DISPID *d
) {
	(void)This; (void)r; (void)n; (void)c; (void)l; (void)d; return E_NOTIMPL;
}
static HRESULT STDMETHODCALLTYPE acc_invoke(
	void *This, DISPID d, REFIID r, LCID l, WORD w, DISPPARAMS *p, VARIANT *v, EXCEPINFO *e, UINT *u
) {
	(void)This; (void)d; (void)r; (void)l; (void)w; (void)p; (void)v; (void)e; (void)u; return E_NOTIMPL;
}
static HRESULT STDMETHODCALLTYPE acc_parent(void *This, IDispatch **pp) {
	DemoAcc *d = (DemoAcc *)This;
	if (!pp) return E_POINTER;
	*pp = NULL;
	if (d->parent) {
		*pp = (IDispatch *)d->parent;
		d->parent->lpVtbl->AddRef(d->parent);
		return S_OK;
	}
	return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_child_count(void *This, long *pc) {
	DemoAcc *d = (DemoAcc *)This;
	*pc = d->child_count;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_child(void *This, VARIANT v, IDispatch **pp) {
	DemoAcc *d = (DemoAcc *)This;
	*pp = NULL;
	if (v.vt == VT_I4 && v.lVal >= 1 && v.lVal <= d->child_count) {
		DemoAcc *c = d->children[v.lVal - 1];
		*pp = (IDispatch *)c;
		c->lpVtbl->AddRef(c);
		return S_OK;
	}
	return E_INVALIDARG;
}
static HRESULT STDMETHODCALLTYPE acc_name(void *This, VARIANT v, BSTR *pb) {
	DemoAcc *d = (DemoAcc *)This;
	(void)v;
	if (!d->name || !d->name[0]) return S_FALSE;
	*pb = SysAllocString(d->name);
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_value(void *This, VARIANT v, BSTR *pb) {
	DemoAcc *d = (DemoAcc *)This;
	(void)v;
	if (!d->value[0]) return S_FALSE;
	*pb = SysAllocString(d->value);
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_desc(void *This, VARIANT v, BSTR *pb) {
	(void)This; (void)v; *pb = NULL; return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_role(void *This, VARIANT v, VARIANT *pv) {
	DemoAcc *d = (DemoAcc *)This;
	(void)v;
	VariantInit(pv);
	pv->vt = VT_I4;
	pv->lVal = d->msaa_role;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_state(void *This, VARIANT v, VARIANT *pv) {
	DemoAcc *d = (DemoAcc *)This;
	(void)v;
	VariantInit(pv);
	pv->vt = VT_I4;
	long st = d->state;
	if (d->action_kind == 2 && g_checked) st |= STATE_SYSTEM_CHECKED;
	pv->lVal = st;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_help(void *This, VARIANT v, BSTR *pb) {
	(void)This; (void)v; *pb = NULL; return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_help_topic(void *This, BSTR *pb, VARIANT v, long *pl) {
	(void)This; (void)pb; (void)v; (void)pl; return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_shortcut(void *This, VARIANT v, BSTR *pb) {
	(void)This; (void)v; *pb = NULL; return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_focus(void *This, VARIANT *pv) {
	(void)This;
	VariantInit(pv);
	pv->vt = VT_I4;
	pv->lVal = CHILDID_SELF;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_selection(void *This, VARIANT *pv) {
	(void)This; VariantInit(pv); return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_def_action(void *This, VARIANT v, BSTR *pb) {
	DemoAcc *d = (DemoAcc *)This;
	(void)v;
	if (!d->def_action) return S_FALSE;
	*pb = SysAllocString(d->def_action);
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_select(void *This, long f, VARIANT v) {
	(void)This; (void)f; (void)v; return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_loc(
	void *This, long *x, long *y, long *w, long *h, VARIANT v
) {
	(void)This; (void)v;
	RECT r = {20, 20, 420, 80};
	if (g_hwnd) GetWindowRect(g_hwnd, &r);
	*x = r.left + 10; *y = r.top + 30; *w = 200; *h = 24;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_nav(void *This, long dir, VARIANT start, VARIANT *end) {
	(void)This; (void)dir; (void)start; VariantInit(end); return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_hittest(void *This, long x, long y, VARIANT *pv) {
	(void)This; (void)x; (void)y; VariantInit(pv); pv->vt = VT_I4; pv->lVal = CHILDID_SELF; return S_OK;
}
static HRESULT STDMETHODCALLTYPE acc_do_def(void *This, VARIANT v) {
	DemoAcc *d = (DemoAcc *)This;
	(void)v;
	if (d->action_kind == 1) {
		wcsncpy(g_status, L"IA2 Clicked", 127);
		return S_OK;
	}
	if (d->action_kind == 2) {
		g_checked = !g_checked;
		return S_OK;
	}
	return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE acc_put_name(void *This, VARIANT v, BSTR b) {
	(void)This; (void)v; (void)b; return E_NOTIMPL;
}
static HRESULT STDMETHODCALLTYPE acc_put_value(void *This, VARIANT v, BSTR b) {
	DemoAcc *d = (DemoAcc *)This;
	(void)v;
	if (b) wcsncpy(d->value, b, 255);
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE ia2_nrel(void *This, long *p) { (void)This; *p = 0; return S_OK; }
static HRESULT STDMETHODCALLTYPE ia2_rel(void *This, long i, IUnknown **p) {
	(void)This; (void)i; *p = NULL; return E_NOTIMPL;
}
static HRESULT STDMETHODCALLTYPE ia2_rels(void *This, long m, IUnknown **p, long *n) {
	(void)This; (void)m; (void)p; *n = 0; return S_OK;
}
static HRESULT STDMETHODCALLTYPE ia2_role(void *This, long *pr) {
	DemoAcc *d = (DemoAcc *)This;
	*pr = d->ia2_role ? d->ia2_role : d->msaa_role;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE ia2_scroll(void *This, long t) { (void)This; (void)t; return S_OK; }
static HRESULT STDMETHODCALLTYPE ia2_scroll_pt(void *This, long c, long x, long y) {
	(void)This; (void)c; (void)x; (void)y; return S_OK;
}
static HRESULT STDMETHODCALLTYPE ia2_grp(void *This, long *a, long *b, long *c) {
	(void)This; *a = 0; *b = 0; *c = 0; return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE ia2_states(void *This, long *p) {
	DemoAcc *d = (DemoAcc *)This;
	*p = (d->msaa_role == ROLE_SYSTEM_TEXT && (d->state & STATE_SYSTEM_FOCUSABLE)) ? 0x00000040L : 0;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE ia2_er(void *This, BSTR *p) { (void)This; *p = NULL; return S_FALSE; }
static HRESULT STDMETHODCALLTYPE ia2_ler(void *This, BSTR *p) { (void)This; *p = NULL; return S_FALSE; }
static HRESULT STDMETHODCALLTYPE ia2_nes(void *This, long *p) { (void)This; *p = 0; return S_OK; }
static HRESULT STDMETHODCALLTYPE ia2_es(void *This, long m, BSTR **p, long *n) {
	(void)This; (void)m; (void)p; *n = 0; return S_OK;
}
static HRESULT STDMETHODCALLTYPE ia2_les(void *This, long m, BSTR **p, long *n) {
	(void)This; (void)m; (void)p; *n = 0; return S_OK;
}
static HRESULT STDMETHODCALLTYPE ia2_uid(void *This, long *p) {
	DemoAcc *d = (DemoAcc *)This;
	*p = d->id;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE ia2_hwnd(void *This, HWND *p) { (void)This; *p = g_hwnd; return S_OK; }
static HRESULT STDMETHODCALLTYPE ia2_idx(void *This, long *p) { (void)This; *p = 0; return S_OK; }
static HRESULT STDMETHODCALLTYPE ia2_loc(void *This, void *loc) {
	(void)This; (void)loc; return E_NOTIMPL;
}
static HRESULT STDMETHODCALLTYPE ia2_attrs(void *This, BSTR *pb) {
	DemoAcc *d = (DemoAcc *)This;
	if (!d->attrs || !d->attrs[0]) return S_FALSE;
	*pb = SysAllocString(d->attrs);
	return S_OK;
}

static const MyIA2Vtbl g_ia2_vtbl = {
	acc_qi, acc_addref, acc_release, acc_gtic, acc_gti, acc_gidon, acc_invoke,
	acc_parent, acc_child_count, acc_child, acc_name, acc_value, acc_desc, acc_role,
	acc_state, acc_help, acc_help_topic, acc_shortcut, acc_focus, acc_selection,
	acc_def_action, acc_select, acc_loc, acc_nav, acc_hittest, acc_do_def,
	acc_put_name, acc_put_value,
	ia2_nrel, ia2_rel, ia2_rels, ia2_role, ia2_scroll, ia2_scroll_pt, ia2_grp,
	ia2_states, ia2_er, ia2_ler, ia2_nes, ia2_es, ia2_les, ia2_uid, ia2_hwnd, ia2_idx,
	ia2_loc, ia2_attrs
};

static DemoAcc *mk(
	long msaa_role,
	long ia2_role,
	long state,
	const wchar_t *name,
	const wchar_t *attrs,
	const wchar_t *def_act,
	int action_kind
) {
	DemoAcc *d = (DemoAcc *)calloc(1, sizeof(DemoAcc));
	d->lpVtbl = &g_ia2_vtbl;
	d->spVtbl = &g_sp_vtbl;
	d->ref_count = 1;
	d->id = g_node_count + 1;
	d->msaa_role = msaa_role;
	d->ia2_role = ia2_role;
	d->state = state;
	d->name = name;
	d->attrs = attrs;
	d->def_action = def_act;
	d->action_kind = action_kind;
	g_nodes[g_node_count++] = d;
	return d;
}

static void add_child(DemoAcc *p, DemoAcc *c) {
	c->parent = p;
	p->children[p->child_count++] = c;
}

static DemoAcc *build_ia2_tree(void) {
	DemoAcc *doc = mk(
		ROLE_SYSTEM_DOCUMENT, ROLE_SYSTEM_DOCUMENT, STATE_SYSTEM_FOCUSABLE | STATE_SYSTEM_FOCUSED,
		L"Wine Browse IA2 Demo", NULL, NULL, 0
	);
	DemoAcc *h1 = mk(ROLE_SYSTEM_TEXT, IA2_ROLE_HEADING, 0, L"IA2 Title", L"level:1;", NULL, 0);
	DemoAcc *main_sec = mk(ROLE_SYSTEM_GROUPING, IA2_ROLE_LANDMARK, 0, L"Main Section", L"xml-roles:main;", NULL, 0);
	DemoAcc *bq = mk(ROLE_SYSTEM_GROUPING, IA2_ROLE_BLOCK_QUOTE, 0, NULL, L"tag:blockquote;", NULL, 0);
	add_child(bq, mk(ROLE_SYSTEM_STATICTEXT, ROLE_SYSTEM_STATICTEXT, 0, L"IA2 Quote text.", NULL, NULL, 0));
	add_child(main_sec, bq);
	add_child(main_sec, mk(ROLE_SYSTEM_GRAPHIC, ROLE_SYSTEM_GRAPHIC, 0, L"IA2 Icon", NULL, NULL, 0));

	DemoAcc *lnk = mk(
		ROLE_SYSTEM_LINK, ROLE_SYSTEM_LINK, STATE_SYSTEM_LINKED | STATE_SYSTEM_FOCUSABLE,
		L"IA2 Link", NULL, L"jump", 1
	);
	DemoAcc *btn = mk(
		ROLE_SYSTEM_PUSHBUTTON, ROLE_SYSTEM_PUSHBUTTON, STATE_SYSTEM_FOCUSABLE,
		L"IA2 Button", NULL, L"press", 1
	);
	DemoAcc *edt = mk(
		ROLE_SYSTEM_TEXT, ROLE_SYSTEM_TEXT, STATE_SYSTEM_FOCUSABLE,
		L"IA2 Input", NULL, NULL, 0
	);
	DemoAcc *chk = mk(
		ROLE_SYSTEM_CHECKBUTTON, ROLE_SYSTEM_CHECKBUTTON, STATE_SYSTEM_FOCUSABLE,
		L"IA2 Agree", NULL, L"check", 2
	);
	DemoAcc *lst = mk(ROLE_SYSTEM_LIST, ROLE_SYSTEM_LIST, STATE_SYSTEM_READONLY, L"IA2 List", NULL, NULL, 0);
	add_child(lst, mk(ROLE_SYSTEM_LISTITEM, ROLE_SYSTEM_LISTITEM, STATE_SYSTEM_READONLY, L"IA2 Alpha", NULL, NULL, 0));
	add_child(lst, mk(ROLE_SYSTEM_LISTITEM, ROLE_SYSTEM_LISTITEM, STATE_SYSTEM_READONLY, L"IA2 Beta", NULL, NULL, 0));

	DemoAcc *tbl = mk(ROLE_SYSTEM_TABLE, ROLE_SYSTEM_TABLE, 0, L"IA2 Table", NULL, NULL, 0);
	DemoAcc *r0 = mk(ROLE_SYSTEM_ROW, ROLE_SYSTEM_ROW, 0, NULL, NULL, NULL, 0);
	add_child(r0, mk(ROLE_SYSTEM_COLUMNHEADER, ROLE_SYSTEM_COLUMNHEADER, 0, L"Col1", NULL, NULL, 0));
	add_child(r0, mk(ROLE_SYSTEM_COLUMNHEADER, ROLE_SYSTEM_COLUMNHEADER, 0, L"Col2", NULL, NULL, 0));
	DemoAcc *r1 = mk(ROLE_SYSTEM_ROW, ROLE_SYSTEM_ROW, 0, NULL, NULL, NULL, 0);
	add_child(r1, mk(ROLE_SYSTEM_CELL, ROLE_SYSTEM_CELL, 0, L"Cell A1", NULL, NULL, 0));
	add_child(r1, mk(ROLE_SYSTEM_CELL, ROLE_SYSTEM_CELL, 0, L"Cell B1", NULL, NULL, 0));
	add_child(tbl, r0);
	add_child(tbl, r1);

	add_child(doc, h1);
	add_child(doc, main_sec);
	add_child(doc, lnk);
	add_child(doc, btn);
	add_child(doc, edt);
	add_child(doc, chk);
	add_child(doc, lst);
	add_child(doc, tbl);
	return doc;
}

static LRESULT CALLBACK wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
	if (msg == WM_GETOBJECT && (LONG)lParam == OBJID_CLIENT && g_nodes[0]) {
		return LresultFromObject(&IID_IAccessible, wParam, (LPUNKNOWN)g_nodes[0]);
	}
	if (msg == WM_SETFOCUS) {
		NotifyWinEvent(EVENT_OBJECT_FOCUS, hwnd, OBJID_CLIENT, CHILDID_SELF);
		return 0;
	}
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wParam, lParam);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE hPrev, LPWSTR lpCmdLine, int nCmdShow) {
	(void)hPrev; (void)lpCmdLine;
	CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);
	build_ia2_tree();

	WNDCLASSEXW wc;
	memset(&wc, 0, sizeof(wc));
	wc.cbSize = sizeof(wc);
	wc.lpfnWndProc = wnd_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"LindaBrowseIa2Demo";
	RegisterClassExW(&wc);

	g_hwnd = CreateWindowExW(
		0, L"LindaBrowseIa2Demo", L"Wine Browse IA2 Demo Window",
		WS_OVERLAPPEDWINDOW, 40, 40, 720, 520, NULL, NULL, hInst, NULL
	);
	ShowWindow(g_hwnd, nCmdShow);
	UpdateWindow(g_hwnd);

	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	CoUninitialize();
	return 0;
}
"""


DRIVER_PLUGIN = r"""
import json
import os
from threading import Thread
import globalPluginHandler
import api
import config
from linuxPlatform.wine import manager as wineManager


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	def __init__(self):
		super().__init__()
		self._cmdPath = os.environ["LINDA_WINE_TEST_CMD"]
		self._replyPath = os.environ["LINDA_WINE_TEST_REPLY"]
		self._stop = False
		self._t = Thread(target=self._loop, daemon=True)
		self._t.start()

	def terminate(self):
		self._stop = True
		super().terminate()

	def _loop(self):
		import time
		lastSeq = 0
		while not self._stop:
			if os.path.isfile(self._cmdPath):
				try:
					req = json.loads(open(self._cmdPath, encoding="utf-8").read())
				except Exception:
					time.sleep(0.05)
					continue
				seq = int(req.get("seq") or 0)
				if seq > lastSeq:
					lastSeq = seq
					res = self._handle(req)
					tmp = self._replyPath + ".tmp"
					with open(tmp, "w", encoding="utf-8") as f:
						json.dump({"seq": seq, **res}, f)
					os.replace(tmp, self._replyPath)
			time.sleep(0.05)

	def _handle(self, req):
		op = req.get("op")
		if op == "getBufferInfo":
			focus = api.getFocusObject()
			ti = getattr(focus, "treeInterceptor", None)
			if ti is None:
				return {"ok": True, "hasBuffer": False}
			return {
				"ok": True,
				"hasBuffer": True,
				"className": ti.__class__.__name__,
				"isReady": bool(getattr(ti, "isReady", False)),
				"backend": getattr(ti, "_backend", None),
				"passThrough": bool(getattr(ti, "passThrough", False)),
				"docHandle": getattr(ti, "_docHandle", None),
				"text": ti.makeTextInfo("all").text if getattr(ti, "isReady", False) else "",
			}
		if op == "setConfig":
			sec = req["section"]
			key = req["key"]
			val = req["value"]
			config.conf[sec][key] = val
			return {"ok": True}
		if op == "getWineSessions":
			return {"ok": True, "hasActive": bool(wineManager.hasActiveSessions())}
		return {"ok": False, "error": f"Unknown op {op}"}
"""


def _compileFixture(
	sourceCode: str,
	outExe: Path,
	arch: str,
	*,
	cpp: bool,
	extraLibs: list[str] | None = None,
) -> Path:
	compiler = (
		("x86_64-w64-mingw32-g++" if cpp else "x86_64-w64-mingw32-gcc")
		if arch == "x64"
		else ("i686-w64-mingw32-g++" if cpp else "i686-w64-mingw32-gcc")
	)
	mcfgEnv = "LINDA_MINGW64_MCFGTHREAD_LIB" if arch == "x64" else "LINDA_MINGW32_MCFGTHREAD_LIB"
	mcfgIncEnv = "LINDA_MINGW64_MCFGTHREAD_INC" if arch == "x64" else "LINDA_MINGW32_MCFGTHREAD_INC"
	mcfgDir = os.environ.get(mcfgEnv, "")
	mcfgIncDir = os.environ.get(mcfgIncEnv, "")
	srcPath = outExe.with_suffix(".cpp" if cpp else ".c")
	srcPath.write_text(sourceCode, encoding="utf-8")
	cmd = [
		compiler,
		"-std=c++17" if cpp else "-std=c11",
		"-O2",
		"-Wall",
		"-Wextra",
		"-D_WIN32_WINNT=0x0601",
		"-m64" if arch == "x64" else "-m32",
		"-municode",
		"-static",
		"-static-libgcc",
		"-static-libstdc++",
		str(srcPath),
		"-o",
		str(outExe),
	]
	if mcfgIncDir:
		cmd.extend(["-isystem", mcfgIncDir])
	if mcfgDir:
		cmd.extend(["-L", mcfgDir])
	cmd.extend(extraLibs or ["-luser32", "-lgdi32", "-lole32", "-loleaut32", "-loleacc", "-luuid"])
	res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
	assert res.returncode == 0, f"Compile failed ({outExe.name}):\n{res.stdout}\n{res.stderr}"
	return outExe


@pytest.fixture(scope="module")
def wineBrowseBuild(tmp_path_factory: pytest.TempPathFactory) -> Path:
	prebuilt = harness.ROOT / "build" / "wine"
	needed = (
		prebuilt / "bin" / "linda_wine_bridge64.exe",
		prebuilt / "bin" / "linda_wine_helper32.exe",
		prebuilt / "bin" / "linda_hook64.dll",
		prebuilt / "bin" / "linda_hook32.dll",
		prebuilt / "bin" / "linda_browse64.dll",
		prebuilt / "bin" / "linda_browse32.dll",
	)
	if all(p.is_file() for p in needed):
		return prebuilt
	for tool in ("make", "wine", "x86_64-w64-mingw32-gcc", "i686-w64-mingw32-gcc"):
		assert shutil.which(tool), f"{tool} must be on PATH inside rig"
	buildDir = tmp_path_factory.mktemp("wine-browse-build")
	res = subprocess.run(
		["make", "-C", str(harness.ROOT / "wine"), f"BUILD_DIR={buildDir}", "browse", "bridge"],
		capture_output=True,
		text=True,
		timeout=180,
		check=False,
	)
	assert res.returncode == 0, f"wine browse/bridge build failed:\n{res.stdout}\n{res.stderr}"
	return buildDir


@pytest.fixture(scope="module")
def browseFixtures(tmp_path_factory: pytest.TempPathFactory) -> dict[tuple[str, str], Path]:
	outDir = tmp_path_factory.mktemp("wine-browse-fixtures")
	bins: dict[tuple[str, str], Path] = {}
	for arch in ("x64", "x86"):
		suffix = "64" if arch == "x64" else "32"
		bins[("uia", arch)] = _compileFixture(
			BROWSE_UIA_DEMO_CPP,
			outDir / f"browse_uia_demo{suffix}.exe",
			arch,
			cpp=True,
			extraLibs=[
				"-luuid",
				"-lole32",
				"-loleaut32",
				"-luiautomationcore",
				"-luser32",
				"-lgdi32",
			],
		)
		bins[("ia2", arch)] = _compileFixture(
			BROWSE_IA2_DEMO_C,
			outDir / f"browse_ia2_demo{suffix}.exe",
			arch,
			cpp=False,
		)
	return bins


@pytest.fixture(scope="module")
def wineBrowsePrefix(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
	prefix = tmp_path_factory.mktemp("wineprefix-browse")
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


@pytest.fixture(scope="module")
def marcoWorkspaceKeysOff(tmp_path_factory: pytest.TempPathFactory) -> Iterator[bool]:
	"""On X11 marco, ensure Ctrl+Alt+Arrows is unbound so table navigation reaches Linda."""
	if os.environ.get("LINDA_RIG_SESSION") == "wayland":
		yield True
		return
	if not desktopSession.windowManagerIsRunning():
		yield False
		return
	cfgDir = tmp_path_factory.mktemp("marco-workspace-off")
	keyfile = cfgDir / "glib-2.0" / "settings" / "keyfile"
	keyfile.parent.mkdir(parents=True)
	keyfile.write_text(WORKSPACE_KEYS_OFF, encoding="utf-8")
	wmProc = subprocess.Popen(
		["marco", "--replace", "--no-force-fullscreen"],
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
		env=dict(os.environ, GSETTINGS_BACKEND="keyfile", XDG_CONFIG_HOME=str(cfgDir)),
	)
	time.sleep(0.6)
	try:
		yield wmProc.poll() is None
	finally:
		if wmProc.poll() is None:
			wmProc.terminate()
			try:
				wmProc.wait(timeout=3)
			except subprocess.TimeoutExpired:
				wmProc.kill()


class _BrowseRigHarness:
	def __init__(
		self,
		desktop: DesktopSession,
		directory: Path,
		prefix: Path,
		buildDir: Path,
		*,
		extraEnv: dict[str, str] | None = None,
	) -> None:
		self.desktop = desktop
		self.directory = directory
		self.prefix = prefix
		self.buildDir = buildDir
		self.infoFile = directory / "wine-bridge.json"
		self.cmdFile = directory / "driver-cmd.json"
		self.replyFile = directory / "driver-reply.json"
		self._seq = 0
		self._procs: list[subprocess.Popen[str]] = []

		hooks = directory / "hooks"
		(hooks / "globalPlugins").mkdir(parents=True)
		(hooks / "synthDrivers").symlink_to(harness.HERE / "synthDrivers")
		(hooks / "globalPlugins" / "wineBrowseDriver.py").write_text(DRIVER_PLUGIN, encoding="utf-8")

		env = {
			"LINDA_TEST_HOOKS_DIR": str(hooks),
			"LINDA_WINE_BRIDGE_INFO": str(self.infoFile),
			"LINDA_WINE_TEST_CMD": str(self.cmdFile),
			"LINDA_WINE_TEST_REPLY": str(self.replyFile),
		}
		if desktop.standIn is not None:
			env["LINDA_TEST_KEYD_SOCKET"] = desktop.standIn.path
			env["XKB_DEFAULT_LAYOUT"] = "pl"
		if extraEnv:
			env.update(extraEnv)
		self.launch = desktop.startNVDA(webSession.BROWSE_CONFIG, env=env)
		deadline = time.monotonic() + STARTUP_TIMEOUT
		while not self.infoFile.is_file():
			assert time.monotonic() < deadline, "Linda did not write wine-bridge.json"
			time.sleep(0.05)
		if desktop.standIn is not None:
			desktop.standIn.waitFor(lambda: desktop.standIn.capturing, 10.0)

	def spawnWine(self, exe: Path, *args: str) -> subprocess.Popen[str]:
		env = {
			**os.environ,
			**WINE_ENV_DEFAULTS,
			"WINEPREFIX": str(self.prefix),
			"LINDA_WINE_BRIDGE_INFO": str(self.infoFile),
		}
		proc = subprocess.Popen(
			["wine", str(exe), *args],
			env=env,
			stdout=subprocess.PIPE,
			stderr=subprocess.PIPE,
			text=True,
		)
		self._procs.append(proc)
		return proc

	def startBridge(self) -> subprocess.Popen[str]:
		return self.spawnWine(self.buildDir / "bin" / "linda_wine_bridge64.exe")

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
					rep = json.loads(self.replyFile.read_text(encoding="utf-8"))
					if rep.get("seq") == seq:
						assert rep.get("ok"), f"driver op {op} failed: {rep}"
						return rep
				except json.JSONDecodeError:
					pass
			time.sleep(0.05)
		raise AssertionError(f"Timed out waiting for driver op {op}")

	def waitForBuffer(self, timeout: float = 20.0) -> dict[str, Any]:
		deadline = time.monotonic() + timeout
		lastInfo: dict[str, Any] = {}
		while time.monotonic() < deadline:
			lastInfo = self.query("getBufferInfo")
			if lastInfo.get("hasBuffer") and lastInfo.get("isReady"):
				if self.desktop.standIn is not None:
					while time.monotonic() < deadline:
						if "Keys captured for browse mode" in self.launch.text("nvda.log"):
							break
						time.sleep(0.05)
				time.sleep(0.35)
				return lastInfo
			time.sleep(0.1)
		raise AssertionError(
			f"Timed out waiting for ready WineBuffer (lastInfo={lastInfo!r})\n{self.launch.describe()}"
		)

	def close(self) -> None:
		for p in self._procs:
			if p.poll() is None:
				p.terminate()
				try:
					p.wait(timeout=4)
				except subprocess.TimeoutExpired:
					p.send_signal(signal.SIGKILL)
					p.wait()

	def finishClean(self) -> None:
		self.close()
		self.desktop.close()
		self.launch.assertClean()


# ---------------------------------------------------------------------------
# Unit Tests (no desktop session needed)
# ---------------------------------------------------------------------------
def _ensureSourceOnPath() -> None:
	import tempfile

	src = str(harness.ROOT / "source")
	if src not in sys.path:
		sys.path.insert(0, src)
	from linuxPlatform import bootstrap

	bootstrap.install()
	import globalVars

	globalVars.appDir = src
	if not globalVars.appArgs.configPath:
		globalVars.appArgs.configPath = tempfile.mkdtemp(prefix="linda-unit-wine-browse-")
	import config
	import languageHandler

	if not config.conf:
		config.initialize()
	languageHandler.setLanguage("en")
	import appModuleHandler

	appModuleHandler.initialize()
	import vision

	vision.initialize()
	import characterProcessing

	characterProcessing.initialize()
	import speech  # noqa: F401


def test_vbuf_stream_roundtrip_with_vbuf_lib() -> None:
	_ensureSourceOnPath()
	webSession.requireBrowseLibraries()
	from linuxPlatform import vbufLib
	from linuxPlatform.wine.vbuf import WineStream

	initial = ("C1,1,1,2;4:role2:524:name3:DocC1,2,1,2;4:role2:405:level1:1T15:Initial Heading0;EE").encode(
		"utf-16-le"
	)
	handle = vbufLib.create()
	assert handle
	try:
		vbufLib.build(handle, WineStream(initial))
		lib = vbufLib.lib()
		assert lib.VBuf_getTextLength(handle) == len("Initial Heading")
		anchor = vbufLib.anchor(handle, 8)
		assert anchor is not None

		updateBytes = ("S1,2;C1,2,1,2;4:role2:405:level1:1T15:Updated Heading0;E").encode("utf-16-le")
		stream = WineStream(updateBytes)
		assert vbufLib.update(handle, stream)
		assert lib.VBuf_getTextLength(handle) == len("Updated Heading")
		placed = vbufLib.place(handle, anchor)
		assert placed == 8
		txt = vbufLib.VBuf_getTextInRange(handle, 0, len("Updated Heading"), False)
		assert txt == "Updated Heading"
	finally:
		vbufLib.destroy(handle)


def test_decode_stream_payload_inline_and_shm(
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	_ensureSourceOnPath()
	from linuxPlatform.wine import server as wineServer
	from linuxPlatform.wine.vbuf import decodeStreamPayload

	monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
	rtDir = Path(wineServer.lindaRuntimeDir())
	rtDir.mkdir(parents=True, exist_ok=True)

	raw = "C1,1,1,1;role:52;THello0;E".encode("utf-16-le")
	sInline = decodeStreamPayload({"streamB64": base64.b64encode(raw).decode("ascii")})
	assert sInline.length == len(raw) // 2

	largeRaw = ("C1,1,1,1;role:52;T" + ("A" * 140000) + "0;E").encode("utf-16-le")
	assert len(largeRaw) > 256 * 1024
	shmFile = rtDir / "test-vbuf.bin"
	shmFile.write_bytes(largeRaw)
	sShm = decodeStreamPayload({"shmPath": str(shmFile), "shmBytes": len(largeRaw)})
	assert sShm.length == len(largeRaw) // 2
	assert not shmFile.exists()


def test_wine_buffer_textinfo_normalize_and_searchable_attribs() -> None:
	_ensureSourceOnPath()
	import config
	from controlTypes import IsCurrent, Role, State
	from linuxPlatform.wine.vbuf import WineBuffer, WineBufferTextInfo

	ti = WineBufferTextInfo.__new__(WineBufferTextInfo)
	ti._getOffsetsFromFieldIdentifier = lambda _dh, _nid: (0, 0)  # type: ignore[method-assign]
	attrs = {
		"controlIdentifier_docHandle": "1",
		"controlIdentifier_ID": "2",
		"role": str(Role.CHECKBOX.value),
		f"state_{State.CHECKED.value}": "1",
		"xml-roles": "switch",
		"current": "page",
		"placeholder-text": "Enter text",
	}
	norm = ti._normalizeControlField(attrs)
	assert norm["role"] == Role.SWITCH
	assert State.ON in norm["states"]
	assert State.CHECKED not in norm["states"]
	assert norm["current"] == IsCurrent.PAGE
	assert norm["placeholder"] == "Enter text"

	buf = WineBuffer.__new__(WineBuffer)
	if not config.conf:
		config.initialize()
	for nt in (
		"heading",
		"heading1",
		"heading6",
		"link",
		"unvisitedLink",
		"visitedLink",
		"formField",
		"button",
		"edit",
		"table",
		"list",
		"listItem",
		"landmark",
		"radioButton",
		"blockQuote",
		"checkBox",
		"comboBox",
		"embeddedObject",
		"graphic",
	):
		res = buf._searchableAttribsForNodeType(nt)
		assert res, f"Empty attribs for {nt}"


def test_wine_buffer_is_layout_table_distinguishes_layout_and_data_tables(
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	_ensureSourceOnPath()
	webSession.requireBrowseLibraries()
	import config
	from controlTypes import Role
	from linuxPlatform import vbufLib
	from linuxPlatform.wine.vbuf import WineBuffer, WineStream

	if not config.conf:
		config.initialize()

	def _kv(k: str, v: str) -> str:
		return f"{len(k)}:{k}{len(v)}:{v}"

	def _txt(s: str) -> str:
		return f"T{len(s)}:{s}0;"

	docAttrs = _kv("role", str(Role.DOCUMENT.value)) + _kv("name", "Doc")
	dataTblAttrs = _kv("role", str(Role.TABLE.value))
	layoutTblAttrs = _kv("role", str(Role.TABLE.value)) + _kv("table-layout", "1")
	cellAttrs = _kv("role", str(Role.TABLECELL.value))
	streamStr = (
		f"C1,1,1,2;{docAttrs}"
		f"C1,2,1,1;{dataTblAttrs}C1,3,1,1;{cellAttrs}{_txt('DataCell')}EE"
		f"C1,4,1,2;{layoutTblAttrs}C1,5,1,1;{cellAttrs}{_txt('LayoutCell')}EE"
		"E"
	)

	handle = vbufLib.create()
	assert handle
	try:
		vbufLib.build(handle, WineStream(streamStr.encode("utf-16-le")))
		buf = WineBuffer.__new__(WineBuffer)
		buf.VBufHandle = handle
		buf._handleLock = threading.RLock()

		monkeypatch.setitem(config.conf["documentFormatting"], "includeLayoutTables", True)
		allTables = list(buf._iterNodesByType("table"))
		byId = {item.vbufFieldIdentifier: item for item in allTables}
		assert (1, 2) in byId
		assert (1, 4) in byId
		assert buf._isLayoutTable(byId[(1, 2)]) is False
		assert buf._isLayoutTable(byId[(1, 4)]) is True

		monkeypatch.setitem(config.conf["documentFormatting"], "includeLayoutTables", False)
		dataTablesOnly = list(buf._iterNodesByType("table"))
		assert [item.vbufFieldIdentifier for item in dataTablesOnly] == [(1, 2)]
	finally:
		vbufLib.destroy(handle)


def test_wine_object_scroll_into_view_and_live_region(monkeypatch: pytest.MonkeyPatch) -> None:
	_ensureSourceOnPath()
	import aria
	import config
	import speech
	from linuxPlatform.wine import manager as wineManager
	from NVDAObjects.Wine import WineObject

	if not config.conf:
		config.initialize()
	calls: list[tuple[str, dict[str, Any]]] = []
	monkeypatch.setattr(
		wineManager,
		"callSessionVBuf",
		lambda sid, method, params=None, timeout=5.0: calls.append((method, params or {})) or {"ok": True},
	)
	spoken: list[tuple[str, Any]] = []
	monkeypatch.setattr(
		speech,
		"speakText",
		lambda text, *a, **kw: spoken.append((text, kw.get("priority"))),
	)

	obj = WineObject(
		sessionId=1,
		objectId="vb:7:42",
		snapshot={"id": "vb:7:42", "role": "STATICTEXT", "livePoliteness": "polite", "liveText": "New alert"},
	)
	obj.scrollIntoView()
	assert calls == [("vbuf.scrollToNode", {"docHandle": 7, "nodeId": 42})]
	assert obj.liveRegionPoliteness == aria.AriaLivePoliteness.POLITE

	config.conf["presentation"]["reportDynamicContentChanges"] = False
	obj.event_liveRegionChange()
	assert spoken == []

	config.conf["presentation"]["reportDynamicContentChanges"] = True
	obj.event_liveRegionChange()
	assert spoken == [("New alert", speech.priorities.Spri.NORMAL)]

	assertiveObj = WineObject(
		sessionId=1,
		objectId="vb:7:43",
		snapshot={
			"id": "vb:7:43",
			"role": "STATICTEXT",
			"livePoliteness": "assertive",
			"liveText": "Urgent alert",
		},
	)
	assertiveObj.event_liveRegionChange()
	assert spoken[-1] == ("Urgent alert", speech.priorities.Spri.NEXT)


def test_wine_editable_text_without_text_pattern_and_focus_dedup(monkeypatch: pytest.MonkeyPatch) -> None:
	_ensureSourceOnPath()
	import api
	import speech
	import textInfos
	from linuxPlatform.wine import arbitrator, manager
	from linuxPlatform.wine.vbuf import WineBuffer
	from NVDAObjects import NVDAObjectTextInfo
	from NVDAObjects.Wine import WineObject
	from NVDAObjects.Wine.textInfo import WineUIATextInfo

	uiaEditNoText = WineObject(
		sessionId=1,
		objectId="u:10:2",
		snapshot={"id": "u:10:2", "role": "EDITABLETEXT", "api": "uia", "hwnd": 0x10, "value": "alice"},
	)
	assert uiaEditNoText.TextInfo is NVDAObjectTextInfo
	assert uiaEditNoText.value == "alice"
	assert uiaEditNoText.makeTextInfo(textInfos.POSITION_ALL).text == "alice"

	uiaEditWithText = WineObject(
		sessionId=1,
		objectId="u:10:3",
		snapshot={"id": "u:10:3", "role": "EDITABLETEXT", "api": "uia", "hwnd": 0x10, "hasText": True},
	)
	assert uiaEditWithText.TextInfo is WineUIATextInfo
	assert uiaEditWithText.value is None

	# WineObject.event_foreground avoids speech.cancelSpeech when same hwnd already owns foreground & focus
	rootObj = WineObject(
		sessionId=1,
		objectId="u:10:1",
		snapshot={"id": "u:10:1", "role": "DOCUMENT", "api": "uia", "hwnd": 0x10, "isTopLevel": True},
	)
	monkeypatch.setattr(arbitrator, "isWineForeground", lambda: True)
	monkeypatch.setattr(manager, "getForegroundHwnd", lambda sid: 0x10)
	monkeypatch.setattr(api, "getForegroundObject", lambda: uiaEditNoText)
	monkeypatch.setattr(api, "getFocusObject", lambda: uiaEditNoText)
	setFg: list[Any] = []
	cancels: list[int] = []
	monkeypatch.setattr(api, "setForegroundObject", lambda o: setFg.append(o) or True)
	monkeypatch.setattr(speech, "cancelSpeech", lambda: cancels.append(1))
	rootObj.event_foreground()
	assert setFg == [rootObj]
	assert cancels == []

	# WineBuffer.event_gainFocus drops duplicate focus on _lastFocusObj == api.getFocusObject()
	buf = WineBuffer.__new__(WineBuffer)
	buf.rootNVDAObject = rootObj
	buf._passThrough = False
	buf._hadFirstGainFocus = False
	buf._enteringFromOutside = False
	buf._lastFocusObj = uiaEditNoText
	monkeypatch.setattr(api, "getFocusObject", lambda: uiaEditNoText)
	nextCalled: list[int] = []
	postCalled: list[Any] = []
	monkeypatch.setattr(buf, "_postGainFocus", lambda o: postCalled.append(o))
	buf.event_gainFocus(uiaEditNoText, lambda: nextCalled.append(1))
	assert buf._hadFirstGainFocus is True
	assert postCalled == [uiaEditNoText]
	assert nextCalled == []


def test_atspi_capture_feed_external_foreground() -> None:
	_ensureSourceOnPath()
	from linuxPlatform.keys.atspiCapture import AtspiCaptureFeed

	feed = AtspiCaptureFeed()
	feed._processKnown(":1.99", 9999)
	feed.setExternalForeground(4242)
	feed.setCapture("browse", 4242)
	assert feed.captureState.focused is True
	assert feed.captureState.windowProcess == 4242
	assert feed.captureState.mode == "browse"

	# Native AT-SPI window takes foreground -> external Wine window loses focus immediately
	nativeWin = (":1.99", "/org/a11y/atspi/accessible/1")
	feed._activated(nativeWin, feed._now())
	assert feed.captureState.focused is False
	feed.setCapture("off", None)

	# Closing native window while external foreground is restored -> Wine browse mode resumes
	feed.setExternalForeground(4242)
	feed.setCapture("browse", 4242)
	feed._deactivated(nativeWin, feed._now())
	assert feed.captureState.focused is True
	assert feed.captureState.windowProcess == 4242
	assert feed.captureState.mode == "browse"


@contextlib.contextmanager
def _browseSession(directory: Path) -> Iterator[DesktopSession]:
	if desktopSession.compositor() is None:
		with DesktopSession(directory / "desktop") as desktop:
			yield desktop
		return
	import keydStandIn

	sockDir = Path(tempfile.mkdtemp(prefix="keyd", dir="/tmp"))
	try:
		sink = keydStandIn.compositorSink()
		with (
			keydStandIn.StandIn(sockDir / "socket", sink=sink) as keyboard,
			DesktopSession(directory / "desktop", standIn=keyboard) as desktop,
		):
			yield desktop
	finally:
		shutil.rmtree(sockDir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Live Wine Browse Mode Rig Tests (UIA x64 & x86, IA2 x64 & x86)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_wine_uia_browse_mode_full(
	arch: str,
	tmp_path: Path,
	wineBrowseBuild: Path,
	browseFixtures: dict[tuple[str, str], Path],
	wineBrowsePrefix: Path,
	marcoWorkspaceKeysOff: bool,
) -> None:
	webSession.requireBrowseLibraries()
	d = tmp_path / f"uia-{arch}"
	d.mkdir()
	with _browseSession(d) as desktop:
		rig = _BrowseRigHarness(desktop, d, wineBrowsePrefix, wineBrowseBuild, extraEnv=TIMED_SPEECH)
		rig.startBridge()
		rig.spawnWine(browseFixtures[("uia", arch)])
		info = rig.waitForBuffer()
		assert info["className"] == "WineBuffer"
		assert info["backend"] == "uia"

		# Quick navigation across document
		_step(desktop, "Control_L+Home", "heading level 1", "Main Heading")
		_step(desktop, "h", "Sub Heading", "heading level 2")
		_step(desktop, "3", "Level 3 Heading", "heading level 3")
		_step(desktop, "4", "Level 4 Heading", "heading level 4")
		_step(desktop, "5", "Level 5 Heading", "heading level 5")
		_step(desktop, "6", "Level 6 Heading", "heading level 6")
		_step(desktop, "Shift+1", "Main Heading", "heading level 1")

		_step(desktop, "d", "Main Nav", "navigation")
		_step(desktop, "Control_L+Home", "Main Heading")
		_step(desktop, "k", "Example Link", "link")
		_step(desktop, "k", "Visited Link")
		_step(desktop, "Shift+k", "Example Link")
		_step(desktop, "Control_L+Home", "Main Heading")
		_step(desktop, "u", "Example Link")
		_step(desktop, "v", "Visited Link")
		_step(desktop, "Control_L+Home", "Main Heading")
		_step(desktop, "n", "Quoted wisdom from the document.")
		_step(desktop, "comma", "This paragraph has more than thirty characters")

		_step(desktop, "Control_L+Home", "Main Heading")
		_step(desktop, "d", "Main Nav")
		_step(desktop, "d", "Article Main", "main")
		_step(desktop, "Control_L+Home", "Main Heading")
		_step(desktop, "q", "Quoted wisdom from the document.")

		_step(desktop, "Control_L+Home", "Main Heading")
		_step(desktop, "g", "Demo Logo")
		_step(desktop, "l", "Demo List", "list", "First item")
		_step(desktop, "i", "Second item")
		_step(desktop, "Shift+i", "First item")

		_step(desktop, "e", "Username")
		_step(desktop, "Shift+i", "Second item")
		_step(desktop, "f", "Username")
		_step(desktop, "x", "Subscribe", "check box")
		_step(desktop, "space", "checked")
		_step(desktop, "r", "Option A", "radio button")
		_step(desktop, "c", "Color", "combo box")
		_step(desktop, "b", "Submit Form", "button")
		_step(desktop, "o", "Embedded Widget")

		# Table quicknav skips layout table & Ctrl+Alt+Arrows navigates data table
		_step(desktop, "Control_L+Home", "Main Heading")
		_step(desktop, "t", "Rooms", "table", "Room")
		if marcoWorkspaceKeysOff:
			_step(desktop, "Control_L+Alt_L+Right", "Monday")
			_step(desktop, "Control_L+Alt_L+Down", "Clean")
			_step(desktop, "Control_L+Alt_L+Down", "Paint all week")
			_step(desktop, "Control_L+Alt_L+Right", "Edge of table")
			_step(desktop, "Control_L+Alt_L+Left", "Hall")
		# Next table skips the presentation layout table
		_step(desktop, "t", "no next table")

		# Elements List dialog (Insert+F7)
		_step(desktop, "Control_L+Home", "Main Heading")
		_step(desktop, "Insert+F7", "Elements List dialog")
		_step(desktop, "Escape", "Main Heading")

		# Focus mode auto-switch + Insert+space back to Browse mode
		_step(desktop, "e", "Username")
		_step(desktop, "Insert+space", "Focus mode")
		_step(desktop, "Insert+space", "Browse mode")

		# SayAll reads cleanly
		_step(desktop, "Control_L+Home", "Main Heading")
		_step(desktop, "Insert+Down", "Main Heading", "Sub Heading", timeout=12.0)

		# Live region + incremental vbuf.update
		_step(desktop, "F9", "Live update ready", timeout=8.0)
		desktop.press("F10")
		deadline = time.monotonic() + 5.0
		while time.monotonic() < deadline:
			btxt = rig.query("getBufferInfo").get("text", "")
			if "Dynamic Heading" in btxt:
				break
			time.sleep(0.1)
		else:
			raise AssertionError("Incremental vbuf.update did not deliver Dynamic Heading")
		_step(desktop, "Control_L+End")
		_step(desktop, "Shift+h", "Dynamic Heading")

		# Link activation
		_step(desktop, "Control_L+Home", "Main Heading")
		_step(desktop, "k", "Example Link")
		_step(desktop, "Return", "Link activated")

		rig.finishClean()


def test_wine_uia_large_doc_shm_transfer(
	tmp_path: Path,
	wineBrowseBuild: Path,
	browseFixtures: dict[tuple[str, str], Path],
	wineBrowsePrefix: Path,
) -> None:
	webSession.requireBrowseLibraries()
	d = tmp_path / "uia-large-shm"
	d.mkdir()
	with _browseSession(d) as desktop:
		rig = _BrowseRigHarness(desktop, d, wineBrowsePrefix, wineBrowseBuild)
		rig.startBridge()
		rig.spawnWine(browseFixtures[("uia", "x64")], "--large")
		info = rig.waitForBuffer(timeout=25.0)
		assert info["className"] == "WineBuffer"
		txt = info["text"]
		assert "Large item #1 padding" in txt
		assert "Large item #1800 padding" in txt
		rig.finishClean()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_wine_ia2_browse_mode_core(
	arch: str,
	tmp_path: Path,
	wineBrowseBuild: Path,
	browseFixtures: dict[tuple[str, str], Path],
	wineBrowsePrefix: Path,
	marcoWorkspaceKeysOff: bool,
) -> None:
	webSession.requireBrowseLibraries()
	d = tmp_path / f"ia2-{arch}"
	d.mkdir()
	with _browseSession(d) as desktop:
		rig = _BrowseRigHarness(desktop, d, wineBrowsePrefix, wineBrowseBuild, extraEnv=TIMED_SPEECH)
		rig.startBridge()
		rig.spawnWine(browseFixtures[("ia2", arch)])
		info = rig.waitForBuffer()
		assert info["className"] == "WineBuffer"
		assert info["backend"] == "ia2"

		_step(desktop, "Control_L+Home", "heading level 1", "Title")
		_step(desktop, "d", "Main Section", "main")
		_step(desktop, "Control_L+Home", "Title")
		_step(desktop, "q", "Quote text.")
		_step(desktop, "g", "Icon", "graphic")
		_step(desktop, "k", "Link", "link")
		_step(desktop, "b", "Button", "button")
		_step(desktop, "e", "Input")
		_step(desktop, "x", "Agree", "check box")
		_step(desktop, "space", "checked")
		_step(desktop, "l", "List", "list", "Alpha")
		_step(desktop, "i", "Beta")
		_step(desktop, "t", "Table", "table", "Col 1")
		if marcoWorkspaceKeysOff:
			_step(desktop, "Control_L+Alt_L+Right", "Col 2")
			_step(desktop, "Control_L+Alt_L+Down", "Cell B 1")
			_step(desktop, "Control_L+Alt_L+Left", "Cell A 1")
		_step(desktop, "Control_L+Home", "Title")
		_step(desktop, "Insert+Down", "Title", "Quote text.", timeout=12.0)

		rig.finishClean()


# ---------------------------------------------------------------------------
# Iteration 2 Regression Tests (Defects 1-16)
# ---------------------------------------------------------------------------


def test_manager_has_snapshot_or_root_after_lru_eviction(
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	_ensureSourceOnPath()
	import threading
	from types import SimpleNamespace

	from linuxPlatform.wine import manager as wineManager
	from linuxPlatform.wine import server as wineServer
	from linuxPlatform.wine.vbuf import WineBuffer
	from NVDAObjects.Wine import WineObject

	sid = 9901
	dummySess = SimpleNamespace(
		sessionId=sid,
		isAlive=True,
		isClosed=lambda: False,
		arch="x64",
		exeName="evict.exe",
		winePid=9901,
		prefixId="p-evict",
		desktopNamespace="Default",
		sendEvent=lambda *_a, **_k: None,
	)
	monkeypatch.setattr(wineServer, "getSessions", lambda: [dummySess])
	sess = wineManager.BridgeSessionState(sessionId=sid, session=dummySess)
	with wineManager._lock:
		wineManager._sessions[sid] = sess
	try:
		rootId = "w:00001234:-4:0"
		wineManager._onForegroundWindowEvent(
			dummySess,
			"a11y.foregroundWindow",
			{
				"hwnd": 0x1234,
				"active": True,
				"winPid": 9901,
				"exeName": "evict.exe",
				"snapshot": {
					"id": rootId,
					"hwnd": 0x1234,
					"winPid": 9901,
					"name": "Evict Root",
					"isTopLevel": True,
				},
			},
		)
		for i in range(2150):
			wineManager._registerSnapshot(
				sid,
				{"id": f"evict_node_{i}", "winPid": 9901, "hwnd": 0x1234, "name": f"N{i}"},
			)

		with wineManager._lock:
			assert (sid, rootId) not in wineManager._snapshots
			assert sess.foregroundSnapshot is not None
			assert sess.foregroundSnapshot.get("id") == rootId

		assert wineManager.hasSnapshotOrRoot(sid, rootId) is True

		buf = WineBuffer.__new__(WineBuffer)
		buf._sessionId = sid
		buf._hwnd = 0x1234
		buf._docHandle = 1
		buf._terminated = False
		buf._unloaded = False
		buf._bridgeDestroyed = False
		buf._handleLock = threading.RLock()
		buf._objCache = {}
		buf.VBufHandle = 1
		buf.rootNVDAObject = WineObject(
			sessionId=sid,
			objectId=rootId,
			snapshot={"id": rootId, "hwnd": 0x1234, "winPid": 9901},
		)
		assert buf.isAlive is True

		wineManager._onA11yEvent(dummySess, "a11y.event", {"kind": "windowDestroy", "hwnd": 0x1234})
		assert wineManager.hasSnapshotOrRoot(sid, rootId) is False
		assert buf.isAlive is False
	finally:
		with wineManager._lock:
			wineManager._sessions.pop(sid, None)
			for key in [k for k in wineManager._snapshots if k[0] == sid]:
				wineManager._snapshots.pop(key, None)


def test_decode_stream_payload_rejects_traversal_and_outside_runtime_dir(
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	_ensureSourceOnPath()
	from linuxPlatform.wine import server as wineServer
	from linuxPlatform.wine.vbuf import decodeStreamPayload

	xdgRun = tmp_path / "rt"
	xdgRun.mkdir(mode=0o700)
	monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdgRun))
	rtDir = Path(wineServer.lindaRuntimeDir())
	rtDir.mkdir(parents=True, exist_ok=True)

	raw = ("C1,1,1,1;role:52;T" + ("B" * 200) + "0;E").encode("utf-16-le")
	outside = tmp_path / "outside.bin"
	outside.write_bytes(raw)
	sym = rtDir / "sym.bin"
	sym.symlink_to(outside)

	# Without active server: traversal, outside path, relative path, and symlink must fail without unlink
	for badPath in (
		str(outside),
		f"{rtDir}/../outside.bin",
		"relative.bin",
		str(sym),
		f"{rtDir}/bad\x00.bin",
	):
		with pytest.raises(ValueError):
			decodeStreamPayload({"shmPath": badPath, "shmBytes": len(raw)})
		assert outside.exists()
	assert sym.is_symlink()

	# With active server: unregistered files inside lindaRuntimeDir must also be rejected without unlink
	srv = wineServer.WineBridgeServer(infoPath=str(tmp_path / "srv.json"))
	srv.start()
	monkeypatch.setattr(wineServer, "_server", srv)
	try:
		unreg = rtDir / "unregistered.bin"
		unreg.write_bytes(raw)
		with pytest.raises(ValueError):
			decodeStreamPayload({"shmPath": str(unreg), "shmBytes": len(raw)})
		assert unreg.exists()

		regPath = srv.createShmFile(len(raw), tag="vbuf-ok")
		Path(regPath).write_bytes(raw)
		assert srv.hasShmFile(regPath) is True
		stream = decodeStreamPayload({"shmPath": regPath, "shmBytes": len(raw)})
		assert stream.length == len(raw) // 2
		assert srv.hasShmFile(regPath) is False
		assert not Path(regPath).exists()
	finally:
		monkeypatch.setattr(wineServer, "_server", None)
		srv.stop()


def test_vbuf_update_frees_replacement_and_rejects_stale_generation(
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	_ensureSourceOnPath()
	from types import SimpleNamespace

	import api
	import braille
	import queueHandler
	import wx
	from linuxPlatform import vbufLib
	from linuxPlatform.wine import manager as wineManager
	from linuxPlatform.wine import vbuf as wineVbuf
	from NVDAObjects.Wine import WineObject

	monkeypatch.setattr(
		braille,
		"handler",
		SimpleNamespace(
			handleGainFocus=lambda *_a, **_kw: None,
			handleCaretMove=lambda *_a, **_kw: None,
		),
	)
	monkeypatch.setattr(wx, "CallLater", lambda *_a, **_kw: SimpleNamespace(Stop=lambda: None))
	queued: list[tuple[Any, tuple[Any, ...], dict[str, Any]]] = []
	monkeypatch.setattr(
		queueHandler,
		"queueFunction",
		lambda _q, func, *args, **kwargs: queued.append((func, args, kwargs)),
	)

	def _drain() -> None:
		while queued:
			fn, args, kwargs = queued.pop(0)
			fn(*args, **kwargs)

	destroyed: list[int] = []
	origDestroy = vbufLib.destroy

	def _spyDestroy(handle: Any) -> None:
		val = int(handle.value) if hasattr(handle, "value") else int(handle)
		destroyed.append(val)
		origDestroy(handle)

	monkeypatch.setattr(vbufLib, "destroy", _spyDestroy)
	monkeypatch.setattr(wineManager, "hasSnapshotOrRoot", lambda s, _oid: s == 9902)
	monkeypatch.setattr(
		wineManager,
		"callSessionVBuf",
		lambda _sid, _method, params=None, timeout=5.0: {
			"ok": True,
			"backend": "uia",
			"streamB64": base64.b64encode(
				f"C{(params or {}).get('docHandle', 1)},1,1,1;4:role2:52T5:Hello0;E".encode("utf-16-le")
			).decode("ascii"),
		},
	)

	rootObj = WineObject(
		sessionId=9902,
		objectId="w:00004321:-4:0",
		snapshot={"id": "w:00004321:-4:0", "hwnd": 0x4321, "winPid": 9902, "role": "DOCUMENT"},
	)
	monkeypatch.setattr(api, "getFocusObject", lambda: rootObj)
	monkeypatch.setattr(api, "getNavigatorObject", lambda: rootObj)
	monkeypatch.setattr(api, "setNavigatorObject", lambda *_a, **_kw: True)
	monkeypatch.setattr(api, "setReviewPosition", lambda *_a, **_kw: True)
	buf = wineVbuf.WineBuffer(rootObj)
	try:
		if not buf.isLoading and buf.VBufHandle is None:
			buf.loadBuffer()
		deadline = time.monotonic() + 5.0
		while buf.VBufHandle is None:
			_drain()
			assert time.monotonic() < deadline
			time.sleep(0.01)

		dh = buf._docHandle
		assert buf.makeTextInfo("all").text.strip() == "Hello"

		# Apply generation 5
		upd5 = f"S{dh},1;C{dh},1,1,1;4:role2:52T5:World0;E".encode("utf-16-le")
		wineVbuf.handleVbufUpdate(
			9902,
			{
				"docHandle": dh,
				"generation": 5,
				"streamB64": base64.b64encode(upd5).decode("ascii"),
			},
		)
		_drain()
		info = buf.makeTextInfo("all")
		assert info.text.strip() == "World"
		assert len(destroyed) == 1

		# Out-of-order generation 3 must be dropped in handleVbufUpdate AND in applyUpdate
		upd3 = f"S{dh},1;C{dh},1,1,1;4:role2:52T5:Stale0;E".encode("utf-16-le")
		stalePayload = {"docHandle": dh, "generation": 3, "streamB64": base64.b64encode(upd3).decode("ascii")}
		wineVbuf.handleVbufUpdate(9902, stalePayload)
		assert queued == []
		staleStream = wineVbuf.decodeStreamPayload(stalePayload)
		staleStream.generation = 3
		buf.applyUpdate(staleStream)
		assert buf.makeTextInfo("all").text.strip() == "World"

		# If vbufLib.update raises, replacement handle must still be freed and cleared
		repStream = wineVbuf.decodeStreamPayload({"streamB64": base64.b64encode(upd5).decode("ascii")})
		repStream.generation = 6
		repStream.replacement = vbufLib.buildReplacement(repStream)
		assert repStream.replacement is not None
		repHandle = repStream.replacement[0]
		monkeypatch.setattr(
			vbufLib,
			"update",
			lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
		)
		with pytest.raises(RuntimeError, match="boom"):
			buf.applyUpdate(repStream)
		assert repStream.replacement is None
		assert repHandle in destroyed
	finally:
		buf.terminate()
		_drain()


def test_wine_buffer_load_unload_terminate_concurrency_race(
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	_ensureSourceOnPath()
	import threading
	from types import SimpleNamespace

	import wx
	from linuxPlatform import vbufLib
	from linuxPlatform.wine import manager as wineManager
	from linuxPlatform.wine import vbuf as wineVbuf
	from NVDAObjects.Wine import WineObject

	monkeypatch.setattr(wx, "CallLater", lambda *_a, **_kw: SimpleNamespace(Stop=lambda: None))
	buildEntered = threading.Event()
	allowFinishBuild = threading.Event()
	destroyedDone = threading.Event()
	origBuild = vbufLib.build
	destroyedHandles: list[int] = []
	origDestroy = vbufLib.destroy

	def _slowBuild(handle: int, stream: Any) -> None:
		origBuild(handle, stream)
		buildEntered.set()
		assert allowFinishBuild.wait(timeout=5.0)

	def _spyDestroy(handle: Any) -> None:
		val = int(handle.value) if hasattr(handle, "value") else int(handle)
		destroyedHandles.append(val)
		origDestroy(handle)
		destroyedDone.set()

	monkeypatch.setattr(vbufLib, "build", _slowBuild)
	monkeypatch.setattr(vbufLib, "destroy", _spyDestroy)
	monkeypatch.setattr(wineManager, "hasSnapshotOrRoot", lambda s, _oid: s == 9903)
	monkeypatch.setattr(
		wineManager,
		"callSessionVBuf",
		lambda _sid, _method, params=None, timeout=5.0: {
			"ok": True,
			"backend": "uia",
			"streamB64": base64.b64encode(
				f"C{(params or {}).get('docHandle', 1)},1,1,1;4:role2:52T4:Race0;E".encode("utf-16-le")
			).decode("ascii"),
		},
	)

	rootObj = WineObject(
		sessionId=9903,
		objectId="w:00005555:-4:0",
		snapshot={"id": "w:00005555:-4:0", "hwnd": 0x5555, "winPid": 9903, "role": "DOCUMENT"},
	)
	buf = wineVbuf.WineBuffer(rootObj)
	if not buf.isLoading and buf.VBufHandle is None:
		buf.loadBuffer()
	assert buildEntered.wait(timeout=5.0)

	# Terminate while _loadBuffer is paused mid-build and VBufHandle is still None
	buf.terminate()
	assert buf._unloaded is True
	assert (9903, buf._docHandle) not in wineVbuf._buffersByKey

	allowFinishBuild.set()
	assert destroyedDone.wait(timeout=5.0)

	assert buf.VBufHandle is None
	assert len(destroyedHandles) == 1


def test_wine_buffer_reloaded_keeps_its_updates(
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	"""A buffer loaded again after it was unloaded, as NVDA+F5 does, takes a handle of its own and is
	registered under it, so that the bridge's updates still reach it; the old one is destroyed."""
	_ensureSourceOnPath()
	from types import SimpleNamespace

	import wx
	from linuxPlatform.wine import manager as wineManager
	from linuxPlatform.wine import vbuf as wineVbuf
	from NVDAObjects.Wine import WineObject

	monkeypatch.setattr(wx, "CallLater", lambda *_a, **_kw: SimpleNamespace(Stop=lambda: None))
	monkeypatch.setattr(wineManager, "hasSnapshotOrRoot", lambda s, _oid: s == 9904)
	monkeypatch.setattr(wineManager, "isSessionClosed", lambda _s: False)
	sent: list[tuple[str, int]] = []
	monkeypatch.setattr(
		wineManager, "sendEvent", lambda _sid, name, params: sent.append((name, params["docHandle"]))
	)
	monkeypatch.setattr(wineManager, "callSessionVBuf", lambda *_a, **_kw: {"ok": False})
	rootObj = WineObject(
		sessionId=9904,
		objectId="w:00006666:-4:0",
		snapshot={"id": "w:00006666:-4:0", "hwnd": 0x6666, "winPid": 9904, "role": "DOCUMENT"},
	)
	buf = wineVbuf.WineBuffer(rootObj)
	first = buf._docHandle
	try:
		buf.unloadBuffer()
		buf.loadBuffer()
		assert buf._docHandle != first
		assert wineVbuf._buffersByKey.get((9904, buf._docHandle)) is buf
		assert (9904, first) not in wineVbuf._buffersByKey
		assert sent == [("vbuf.destroy", first)]
		assert rootObj._snapshot["vbufDocHandle"] == buf._docHandle
	finally:
		buf.terminate()


def test_wine_uia_bookmarks_are_equal_at_one_place(monkeypatch: pytest.MonkeyPatch) -> None:
	"""Two bookmarks of UIA ranges at one place are equal, though each holds a range id of its own, so
	that a caret that has not moved is found unmoved; one elsewhere, or in another object, is not."""
	_ensureSourceOnPath()
	from types import SimpleNamespace

	from NVDAObjects.Wine import textInfo as wineTextInfo

	places = {1: (3, 3), 2: (3, 3), 3: (4, 4)}

	def textInfoOp(_sessionId: int, _objectId: str, op: str, **kwargs: Any) -> dict[str, Any]:
		assert op == "compareEndpoints", op
		ends = {"start": 0, "end": 1}
		mine = places[kwargs["rangeId"]][ends[kwargs["endpoint"]]]
		theirs = places[kwargs["otherRangeId"]][ends[kwargs["otherEndpoint"]]]
		return {"cmp": (mine > theirs) - (mine < theirs)}

	monkeypatch.setattr(wineTextInfo.manager, "textInfoOp", textInfoOp)
	field = SimpleNamespace(sessionId=1, objectId="u:1")
	other = SimpleNamespace(sessionId=1, objectId="u:2")
	assert wineTextInfo._UIABookmark(field, 1) == wineTextInfo._UIABookmark(field, 2)
	assert wineTextInfo._UIABookmark(field, 1) != wineTextInfo._UIABookmark(field, 3)
	assert wineTextInfo._UIABookmark(field, 1) != wineTextInfo._UIABookmark(other, 2)


def test_wine_buffer_sayall_anchor_at_text_length(
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	_ensureSourceOnPath()
	from types import SimpleNamespace

	import api
	import braille
	import queueHandler
	import textInfos
	import wx
	from linuxPlatform import vbufLib
	from linuxPlatform.wine import manager as wineManager
	from linuxPlatform.wine import vbuf as wineVbuf
	from NVDAObjects.Wine import WineObject
	from speech import sayAll

	monkeypatch.setattr(
		braille,
		"handler",
		SimpleNamespace(
			handleGainFocus=lambda *_a, **_kw: None,
			handleCaretMove=lambda *_a, **_kw: None,
		),
	)
	monkeypatch.setattr(wx, "CallLater", lambda *_a, **_kw: SimpleNamespace(Stop=lambda: None))
	queued: list[tuple[Any, tuple[Any, ...], dict[str, Any]]] = []
	monkeypatch.setattr(
		queueHandler,
		"queueFunction",
		lambda _q, func, *args, **kwargs: queued.append((func, args, kwargs)),
	)

	def _drain() -> None:
		while queued:
			fn, args, kwargs = queued.pop(0)
			fn(*args, **kwargs)

	monkeypatch.setattr(wineManager, "hasSnapshotOrRoot", lambda s, _oid: s == 9904)
	monkeypatch.setattr(
		wineManager,
		"callSessionVBuf",
		lambda _sid, _method, params=None, timeout=5.0: {
			"ok": True,
			"backend": "uia",
			"streamB64": base64.b64encode(
				(
					f"C{(params or {}).get('docHandle', 1)},1,1,1;4:role2:52"
					f"C{(params or {}).get('docHandle', 1)},2,1,1;4:role2:52T5:Alpha0;E"
					f"C{(params or {}).get('docHandle', 1)},3,1,1;4:role2:52T5:Omega0;EE"
				).encode("utf-16-le")
			).decode("ascii"),
		},
	)

	rootObj = WineObject(
		sessionId=9904,
		objectId="w:00006666:-4:0",
		snapshot={"id": "w:00006666:-4:0", "hwnd": 0x6666, "winPid": 9904, "role": "DOCUMENT"},
	)
	monkeypatch.setattr(api, "getFocusObject", lambda: rootObj)
	monkeypatch.setattr(api, "getNavigatorObject", lambda: rootObj)
	monkeypatch.setattr(api, "setNavigatorObject", lambda *_a, **_kw: True)
	monkeypatch.setattr(api, "setReviewPosition", lambda *_a, **_kw: True)
	buf = wineVbuf.WineBuffer(rootObj)
	try:
		if not buf.isLoading and buf.VBufHandle is None:
			buf.loadBuffer()
		deadline = time.monotonic() + 5.0
		while buf.VBufHandle is None:
			_drain()
			assert time.monotonic() < deadline
			time.sleep(0.01)

		dh = buf._docHandle
		reader = buf.makeTextInfo(textInfos.POSITION_ALL)
		assert reader._startOffset == 0
		assert reader._endOffset == vbufLib.lib().VBuf_getTextLength(buf.VBufHandle.value)
		assert reader.text == "AlphaOmega"

		class _FakeSayAll:
			def __init__(self, ti: Any) -> None:
				self.reader = ti
				self.lastSayAllMode = sayAll.CURSOR.CARET

		fakeActive = _FakeSayAll(reader)

		class _FakeSayAllClass:
			@staticmethod
			def _getActiveSayAll() -> Any:
				return fakeActive

		monkeypatch.setattr(sayAll, "SayAllHandler", _FakeSayAllClass)

		# Shrink node 2 from "Alpha" (len 5) to "A" (len 1); endOffset was == textLength
		shrunk = f"S{dh},2;C{dh},2,1,1;4:role2:52T1:A0;E".encode("utf-16-le")
		s1 = wineVbuf.decodeStreamPayload({"streamB64": base64.b64encode(shrunk).decode("ascii")})
		s1.generation = 1
		buf.applyUpdate(s1)
		assert reader._startOffset == 0
		assert reader._endOffset == vbufLib.lib().VBuf_getTextLength(buf.VBufHandle.value)
		assert reader.text == "AOmega"

		# Also verify collapsed reader positioned exactly at end == textLength keeps end position
		endReader = buf.makeTextInfo(textInfos.POSITION_ALL)
		endReader.collapse(end=True)
		endLen = vbufLib.lib().VBuf_getTextLength(buf.VBufHandle.value)
		assert endReader._startOffset == endLen
		assert endReader._endOffset == endLen
		fakeActive.reader = endReader
		shrunk2 = f"S{dh},2;C{dh},2,1,1;4:role2:52T1:B0;E".encode("utf-16-le")
		s2 = wineVbuf.decodeStreamPayload({"streamB64": base64.b64encode(shrunk2).decode("ascii")})
		s2.generation = 2
		buf.applyUpdate(s2)
		endLen2 = vbufLib.lib().VBuf_getTextLength(buf.VBufHandle.value)
		assert endReader._startOffset == endLen2
		assert endReader._endOffset == endLen2
	finally:
		buf.terminate()
		_drain()


_SLOW_UIA_AND_SHM_PROBE_CPP = r"""
#define WIN32_LEAN_AND_MEAN
#define UNICODE
#define _UNICODE
#include <windows.h>
#include <uiautomation.h>
#include <stdio.h>
#include <wchar.h>

static HWND g_slow_hwnd = nullptr;
static HWND g_fast_hwnd = nullptr;
static HWND g_fast_btn = nullptr;
static volatile LONG g_slow_once = 0;
static bool g_slow_every = false;

static volatile LONG g_next_node_id = 500;

class SlowNode : public IRawElementProviderSimple,
                 public IRawElementProviderFragment,
                 public IRawElementProviderFragmentRoot,
                 public IInvokeProvider {
	LONG ref_ = 1;
public:
	int kind_; // 0=doc, 1=slow_child, 2=huge_child
	int uid_;
	SlowNode *parent_ = nullptr;
	SlowNode *children_[8] = {};
	int child_count_ = 0;

	explicit SlowNode(int kind) : kind_(kind), uid_((int)InterlockedIncrement(&g_next_node_id)) {}
	virtual ~SlowNode() = default;

	void add(SlowNode *c) {
		c->parent_ = this;
		if (child_count_ < 8) {
			children_[child_count_++] = c;
		}
	}

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		*ppv = nullptr;
		if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IRawElementProviderSimple)) {
			*ppv = static_cast<IRawElementProviderSimple *>(this);
		} else if (IsEqualIID(riid, IID_IRawElementProviderFragment)) {
			*ppv = static_cast<IRawElementProviderFragment *>(this);
		} else if (kind_ == 0 && IsEqualIID(riid, IID_IRawElementProviderFragmentRoot)) {
			*ppv = static_cast<IRawElementProviderFragmentRoot *>(this);
		} else if (kind_ == 1 && IsEqualIID(riid, IID_IInvokeProvider)) {
			*ppv = static_cast<IInvokeProvider *>(this);
		} else {
			return E_NOINTERFACE;
		}
		AddRef();
		return S_OK;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return (ULONG)InterlockedIncrement(&ref_); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG r = (ULONG)InterlockedDecrement(&ref_);
		if (r == 0) delete this;
		return r;
	}
	HRESULT STDMETHODCALLTYPE get_ProviderOptions(ProviderOptions *p) override {
		*p = ProviderOptions_ServerSideProvider;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPatternProvider(PATTERNID pid, IUnknown **pp) override {
		*pp = nullptr;
		if (kind_ == 1 && pid == UIA_InvokePatternId) {
			*pp = static_cast<IInvokeProvider *>(this);
			AddRef();
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Invoke() override;
	HRESULT STDMETHODCALLTYPE GetPropertyValue(PROPERTYID pid, VARIANT *p) override {
		VariantInit(p);
		if (pid == UIA_ControlTypePropertyId) {
			p->vt = VT_I4;
			p->lVal = (kind_ == 0) ? UIA_DocumentControlTypeId : UIA_TextControlTypeId;
		} else if (pid == UIA_NamePropertyId) {
			if (kind_ == 1 && (g_slow_every || InterlockedCompareExchange(&g_slow_once, 1, 0) == 0)) {
				Sleep(g_slow_every ? 450 : 900);
			}
			if (kind_ == 0) {
				p->vt = VT_BSTR;
				p->bstrVal = SysAllocString(L"Slow UIA Doc");
			} else if (kind_ == 1) {
				p->vt = VT_BSTR;
				p->bstrVal = SysAllocString(L"Slow Marker");
			} else {
				const size_t n = 150000;
				wchar_t *buf = (wchar_t *)HeapAlloc(GetProcessHeap(), 0, (n + 1) * sizeof(wchar_t));
				if (buf) {
					for (size_t i = 0; i < n; i++) buf[i] = L'Z';
					buf[n] = L'\0';
					p->vt = VT_BSTR;
					p->bstrVal = SysAllocString(buf);
					HeapFree(GetProcessHeap(), 0, buf);
				}
			}
		} else if (pid == UIA_IsContentElementPropertyId || pid == UIA_IsControlElementPropertyId) {
			p->vt = VT_BOOL;
			p->boolVal = VARIANT_TRUE;
		} else if (pid == UIA_AutomationIdPropertyId) {
			wchar_t buf[32];
			_snwprintf(buf, 32, L"slow_%d_%d", kind_, uid_);
			p->vt = VT_BSTR;
			p->bstrVal = SysAllocString(buf);
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(IRawElementProviderSimple **pp) override {
		*pp = nullptr;
		if (kind_ == 0 && g_slow_hwnd) {
			return UiaHostProviderFromHwnd(g_slow_hwnd, pp);
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Navigate(NavigateDirection dir, IRawElementProviderFragment **pp) override {
		*pp = nullptr;
		SlowNode *res = nullptr;
		if (dir == NavigateDirection_Parent) res = parent_;
		else if (dir == NavigateDirection_FirstChild && child_count_ > 0) res = children_[0];
		else if (dir == NavigateDirection_LastChild && child_count_ > 0) res = children_[child_count_ - 1];
		else if (parent_ && dir == NavigateDirection_NextSibling) {
			for (int i = 0; i + 1 < parent_->child_count_; i++) {
				if (parent_->children_[i] == this) { res = parent_->children_[i + 1]; break; }
			}
		} else if (parent_ && dir == NavigateDirection_PreviousSibling) {
			for (int i = 1; i < parent_->child_count_; i++) {
				if (parent_->children_[i] == this) { res = parent_->children_[i - 1]; break; }
			}
		}
		if (res) {
			res->AddRef();
			*pp = static_cast<IRawElementProviderFragment *>(res);
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetRuntimeId(SAFEARRAY **pp) override {
		SAFEARRAY *sa = SafeArrayCreateVector(VT_I4, 0, 2);
		LONG i0 = 0, i1 = 1;
		int v0 = UiaAppendRuntimeId, v1 = uid_;
		SafeArrayPutElement(sa, &i0, &v0);
		SafeArrayPutElement(sa, &i1, &v1);
		*pp = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_BoundingRectangle(UiaRect *r) override {
		r->left = 10; r->top = 10; r->width = 200; r->height = 40;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetEmbeddedFragmentRoots(SAFEARRAY **pp) override {
		*pp = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE SetFocus() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE get_FragmentRoot(IRawElementProviderFragmentRoot **pp) override {
		SlowNode *r = this;
		while (r->parent_) r = r->parent_;
		r->AddRef();
		*pp = static_cast<IRawElementProviderFragmentRoot *>(r);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE ElementProviderFromPoint(double, double, IRawElementProviderFragment **pp) override {
		AddRef();
		*pp = static_cast<IRawElementProviderFragment *>(this);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetFocus(IRawElementProviderFragment **pp) override {
		*pp = nullptr;
		return S_OK;
	}
};

static SlowNode *g_doc = nullptr;

HRESULT STDMETHODCALLTYPE SlowNode::Invoke() {
	if (g_slow_hwnd) {
		PostMessageW(g_slow_hwnd, WM_USER + 1, 0, 0);
	}
	return S_OK;
}

static LRESULT CALLBACK slow_wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_GETOBJECT && (LONG)lp == UiaRootObjectId && g_doc) {
		return UiaReturnRawElementProvider(hwnd, wp, lp, static_cast<IRawElementProviderSimple *>(g_doc));
	}
	if (msg == WM_USER + 1 && g_doc) {
		SlowNode *extra = new SlowNode(2);
		g_doc->add(extra);
		typedef HRESULT(WINAPI *pfn_raise_sc)(IRawElementProviderSimple *, StructureChangeType, int *, int);
		HMODULE uia = GetModuleHandleW(L"uiautomationcore.dll");
		pfn_raise_sc fn = uia ? (pfn_raise_sc)(void *)GetProcAddress(uia, "UiaRaiseStructureChangedEvent") : nullptr;
		if (fn) {
			fn(static_cast<IRawElementProviderSimple *>(g_doc), StructureChangeType_ChildrenInvalidated, nullptr, 0);
		} else {
			UiaRaiseStructureChangedEvent(
				static_cast<IRawElementProviderSimple *>(g_doc),
				StructureChangeType_ChildrenInvalidated,
				nullptr,
				0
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

static LRESULT CALLBACK fast_wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

static DWORD WINAPI fast_thread_proc(LPVOID param) {
	HINSTANCE hInst = (HINSTANCE)param;
	WNDCLASSW wc = {};
	wc.lpfnWndProc = fast_wnd_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"LindaFastProbeWin";
	RegisterClassW(&wc);
	g_fast_hwnd = CreateWindowExW(
		0, L"LindaFastProbeWin", L"Fast Probe", WS_OVERLAPPEDWINDOW | WS_VISIBLE,
		340, 40, 260, 180, nullptr, nullptr, hInst, nullptr
	);
	g_fast_btn = CreateWindowExW(
		0, L"Button", L"Fast Button", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
		16, 16, 140, 32, g_fast_hwnd, (HMENU)101, hInst, nullptr
	);
	SetFocus(g_fast_btn);
	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	return 0;
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE, LPWSTR cmd, int) {
	g_slow_every = (cmd && wcsstr(cmd, L"--slow-every") != nullptr);
	CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
	g_doc = new SlowNode(0);
	g_doc->add(new SlowNode(1));
	g_doc->add(new SlowNode(2));

	WNDCLASSW wc = {};
	wc.lpfnWndProc = slow_wnd_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"LindaSlowProbeDoc";
	RegisterClassW(&wc);
	g_slow_hwnd = CreateWindowExW(
		0, L"LindaSlowProbeDoc", L"Slow Probe", WS_OVERLAPPEDWINDOW | WS_VISIBLE,
		40, 40, 260, 180, nullptr, nullptr, hInst, nullptr
	);
	HANDLE th = CreateThread(nullptr, 0, fast_thread_proc, hInst, 0, nullptr);
	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	if (th) CloseHandle(th);
	CoUninitialize();
	return 0;
}
"""

_READONLY_EDIT_C = r"""
#define WIN32_LEAN_AND_MEAN
#define UNICODE
#define _UNICODE
#include <windows.h>

static HWND g_edit = NULL;

static LRESULT CALLBACK wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_SETFOCUS && g_edit) {
		SetFocus(g_edit);
		return 0;
	}
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE hPrev, LPWSTR cmd, int show) {
	(void)hPrev; (void)cmd; (void)show;
	WNDCLASSW wc = {0};
	wc.lpfnWndProc = wnd_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"LindaReadonlyEditHost";
	RegisterClassW(&wc);
	HWND mainHwnd = CreateWindowExW(
		0, L"LindaReadonlyEditHost", L"Readonly Edit Window",
		WS_OVERLAPPEDWINDOW | WS_VISIBLE, 40, 40, 420, 240, NULL, NULL, hInst, NULL
	);
	g_edit = CreateWindowExW(
		0, L"Edit", L"Line One\r\nLine Two",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_MULTILINE | ES_READONLY,
		10, 10, 380, 160, mainHwnd, (HMENU)201, hInst, NULL
	);
	SetFocus(g_edit);
	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	return 0;
}
"""

_MSHTML_DEEP_C = r"""
#define COBJMACROS
#define WIN32_LEAN_AND_MEAN
#define UNICODE
#define _UNICODE
#include <windows.h>
#include <oleacc.h>
#include <mshtml.h>
#include <stdlib.h>

typedef struct DeepDomNode {
	IHTMLDOMNode dom;
	IHTMLElement elem;
	LONG ref;
	int depth;
	struct DeepDomNode *child;
} DeepDomNode;

typedef struct DeepDoc {
	IHTMLDocument2 doc;
	IServiceProvider sp;
	LONG ref;
	DeepDomNode *body;
} DeepDoc;

static UINT g_wm_html_getobject = 0;

static DeepDomNode *node_from_elem(IHTMLElement *p) {
	return (DeepDomNode *)((char *)p - offsetof(DeepDomNode, elem));
}

static HRESULT STDMETHODCALLTYPE dom_qi(IHTMLDOMNode *This, REFIID riid, void **ppv) {
	DeepDomNode *n = (DeepDomNode *)This;
	if (!ppv) return E_POINTER;
	*ppv = NULL;
	if (IsEqualIID(riid, &IID_IUnknown) || IsEqualIID(riid, &IID_IDispatch) ||
		IsEqualIID(riid, &IID_IHTMLDOMNode)) {
		*ppv = &n->dom;
		n->dom.lpVtbl->AddRef(&n->dom);
		return S_OK;
	}
	if (IsEqualIID(riid, &IID_IHTMLElement)) {
		*ppv = &n->elem;
		n->dom.lpVtbl->AddRef(&n->dom);
		return S_OK;
	}
	return E_NOINTERFACE;
}
static ULONG STDMETHODCALLTYPE dom_addref(IHTMLDOMNode *This) {
	DeepDomNode *n = (DeepDomNode *)This;
	return (ULONG)InterlockedIncrement(&n->ref);
}
static ULONG STDMETHODCALLTYPE dom_release(IHTMLDOMNode *This) {
	DeepDomNode *n = (DeepDomNode *)This;
	return (ULONG)InterlockedDecrement(&n->ref);
}
static HRESULT STDMETHODCALLTYPE disp_gtic(IHTMLDOMNode *This, UINT *p) { (void)This; *p = 0; return S_OK; }
static HRESULT STDMETHODCALLTYPE disp_gti(IHTMLDOMNode *This, UINT i, LCID l, ITypeInfo **p) {
	(void)This; (void)i; (void)l; *p = NULL; return E_NOTIMPL;
}
static HRESULT STDMETHODCALLTYPE disp_gids(IHTMLDOMNode *This, REFIID r, LPOLESTR *n, UINT c, LCID l, DISPID *d) {
	(void)This; (void)r; (void)n; (void)c; (void)l; (void)d; return E_NOTIMPL;
}
static HRESULT STDMETHODCALLTYPE disp_inv(
	IHTMLDOMNode *This, DISPID d, REFIID r, LCID l, WORD w, DISPPARAMS *p, VARIANT *v, EXCEPINFO *e, UINT *u
) {
	(void)This; (void)d; (void)r; (void)l; (void)w; (void)p; (void)v; (void)e; (void)u; return E_NOTIMPL;
}
static HRESULT STDMETHODCALLTYPE dom_get_nodeType(IHTMLDOMNode *This, long *p) {
	(void)This; *p = 1; return S_OK;
}
static HRESULT STDMETHODCALLTYPE dom_get_nodeName(IHTMLDOMNode *This, BSTR *p) {
	DeepDomNode *n = (DeepDomNode *)This;
	*p = SysAllocString(n->depth == 0 ? L"BODY" : L"DIV");
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE dom_get_nodeValue(IHTMLDOMNode *This, VARIANT *p) {
	(void)This; VariantInit(p); return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE dom_get_firstChild(IHTMLDOMNode *This, IHTMLDOMNode **p) {
	DeepDomNode *n = (DeepDomNode *)This;
	*p = NULL;
	if (n->child) {
		*p = &n->child->dom;
		n->child->dom.lpVtbl->AddRef(&n->child->dom);
	}
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE dom_get_nextSibling(IHTMLDOMNode *This, IHTMLDOMNode **p) {
	(void)This; *p = NULL; return S_OK;
}
static HRESULT STDMETHODCALLTYPE dom_get_attributes(IHTMLDOMNode *This, IDispatch **p) {
	(void)This; *p = NULL; return E_NOTIMPL;
}

static IHTMLDOMNodeVtbl g_dom_vtbl = {
	.QueryInterface = dom_qi,
	.AddRef = dom_addref,
	.Release = dom_release,
	.GetTypeInfoCount = disp_gtic,
	.GetTypeInfo = disp_gti,
	.GetIDsOfNames = disp_gids,
	.Invoke = disp_inv,
	.get_nodeType = dom_get_nodeType,
	.get_nodeName = dom_get_nodeName,
	.get_nodeValue = dom_get_nodeValue,
	.get_firstChild = dom_get_firstChild,
	.get_nextSibling = dom_get_nextSibling,
	.get_attributes = dom_get_attributes,
};

static HRESULT STDMETHODCALLTYPE el_qi(IHTMLElement *This, REFIID riid, void **ppv) {
	return dom_qi(&node_from_elem(This)->dom, riid, ppv);
}
static ULONG STDMETHODCALLTYPE el_addref(IHTMLElement *This) {
	return dom_addref(&node_from_elem(This)->dom);
}
static ULONG STDMETHODCALLTYPE el_release(IHTMLElement *This) {
	return dom_release(&node_from_elem(This)->dom);
}
static HRESULT STDMETHODCALLTYPE el_get_tagName(IHTMLElement *This, BSTR *p) {
	DeepDomNode *n = node_from_elem(This);
	*p = SysAllocString(n->depth == 0 ? L"BODY" : L"DIV");
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE el_get_title(IHTMLElement *This, BSTR *p) {
	(void)This;
	*p = NULL;
	return S_FALSE;
}
static HRESULT STDMETHODCALLTYPE el_getAttribute(
	IHTMLElement *This, BSTR name, LONG flags, VARIANT *p
) {
	(void)This;
	(void)name;
	(void)flags;
	VariantInit(p);
	return S_FALSE;
}
static IHTMLElementVtbl g_elem_vtbl = {
	.QueryInterface = el_qi,
	.AddRef = el_addref,
	.Release = el_release,
	.GetTypeInfoCount = (HRESULT (STDMETHODCALLTYPE *)(IHTMLElement *, UINT *))disp_gtic,
	.GetTypeInfo = (HRESULT (STDMETHODCALLTYPE *)(IHTMLElement *, UINT, LCID, ITypeInfo **))disp_gti,
	.GetIDsOfNames = (HRESULT (STDMETHODCALLTYPE *)(
		IHTMLElement *, REFIID, LPOLESTR *, UINT, LCID, DISPID *
	))disp_gids,
	.Invoke = (HRESULT (STDMETHODCALLTYPE *)(
		IHTMLElement *, DISPID, REFIID, LCID, WORD, DISPPARAMS *, VARIANT *, EXCEPINFO *, UINT *
	))disp_inv,
	.getAttribute = el_getAttribute,
	.get_title = el_get_title,
	.get_tagName = el_get_tagName,
};

static HRESULT STDMETHODCALLTYPE doc_qi(IHTMLDocument2 *This, REFIID riid, void **ppv) {
	DeepDoc *d = (DeepDoc *)This;
	if (!ppv) return E_POINTER;
	*ppv = NULL;
	if (IsEqualIID(riid, &IID_IUnknown) || IsEqualIID(riid, &IID_IDispatch) ||
		IsEqualIID(riid, &IID_IHTMLDocument2)) {
		*ppv = &d->doc;
		d->doc.lpVtbl->AddRef(&d->doc);
		return S_OK;
	}
	if (IsEqualIID(riid, &IID_IServiceProvider)) {
		*ppv = &d->sp;
		d->doc.lpVtbl->AddRef(&d->doc);
		return S_OK;
	}
	return E_NOINTERFACE;
}
static ULONG STDMETHODCALLTYPE doc_addref(IHTMLDocument2 *This) {
	DeepDoc *d = (DeepDoc *)This;
	return (ULONG)InterlockedIncrement(&d->ref);
}
static ULONG STDMETHODCALLTYPE doc_release(IHTMLDocument2 *This) {
	DeepDoc *d = (DeepDoc *)This;
	return (ULONG)InterlockedDecrement(&d->ref);
}
static HRESULT STDMETHODCALLTYPE doc_get_body(IHTMLDocument2 *This, IHTMLElement **p) {
	DeepDoc *d = (DeepDoc *)This;
	*p = &d->body->elem;
	d->body->dom.lpVtbl->AddRef(&d->body->dom);
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE doc_get_title(IHTMLDocument2 *This, BSTR *p) {
	(void)This; *p = SysAllocString(L"Deep MSHTML"); return S_OK;
}
static HRESULT STDMETHODCALLTYPE doc_get_URL(IHTMLDocument2 *This, BSTR *p) {
	(void)This; *p = SysAllocString(L"about:deep"); return S_OK;
}
static IHTMLDocument2Vtbl g_doc_vtbl = {
	.QueryInterface = doc_qi,
	.AddRef = doc_addref,
	.Release = doc_release,
	.get_body = doc_get_body,
	.get_title = doc_get_title,
	.get_URL = doc_get_URL,
};

static DeepDoc *doc_from_sp(IServiceProvider *p) {
	return (DeepDoc *)((char *)p - offsetof(DeepDoc, sp));
}
static HRESULT STDMETHODCALLTYPE sp_deep_qi(IServiceProvider *This, REFIID riid, void **ppv) {
	return doc_qi(&doc_from_sp(This)->doc, riid, ppv);
}
static ULONG STDMETHODCALLTYPE sp_deep_addref(IServiceProvider *This) {
	return doc_addref(&doc_from_sp(This)->doc);
}
static ULONG STDMETHODCALLTYPE sp_deep_release(IServiceProvider *This) {
	return doc_release(&doc_from_sp(This)->doc);
}
static HRESULT STDMETHODCALLTYPE sp_deep_qs(
	IServiceProvider *This, REFGUID guidService, REFIID riid, void **ppv
) {
	DeepDoc *d = doc_from_sp(This);
	if (!ppv) return E_POINTER;
	*ppv = NULL;
	if (IsEqualGUID(guidService, &IID_IHTMLDocument2) || IsEqualIID(riid, &IID_IHTMLDocument2)) {
		*ppv = &d->doc;
		d->doc.lpVtbl->AddRef(&d->doc);
		return S_OK;
	}
	return E_NOINTERFACE;
}
static IServiceProviderVtbl g_deep_sp_vtbl = {
	sp_deep_qi, sp_deep_addref, sp_deep_release, sp_deep_qs
};

static DeepDoc g_deep_doc;

static void init_deep_doc(void) {
	DeepDomNode *prev = NULL;
	for (int d = 1040; d >= 0; d--) {
		DeepDomNode *n = (DeepDomNode *)calloc(1, sizeof(DeepDomNode));
		n->dom.lpVtbl = &g_dom_vtbl;
		n->elem.lpVtbl = &g_elem_vtbl;
		n->ref = 1;
		n->depth = d;
		n->child = prev;
		prev = n;
	}
	g_deep_doc.doc.lpVtbl = &g_doc_vtbl;
	g_deep_doc.sp.lpVtbl = &g_deep_sp_vtbl;
	g_deep_doc.ref = 1;
	g_deep_doc.body = prev;
}

static LRESULT CALLBACK ie_wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_GETOBJECT && (LONG)lp == OBJID_CLIENT) {
		return LresultFromObject(&IID_IServiceProvider, wp, (LPUNKNOWN)&g_deep_doc.sp);
	}
	if (msg == g_wm_html_getobject && g_wm_html_getobject != 0) {
		return LresultFromObject(&IID_IHTMLDocument2, wp, (LPUNKNOWN)&g_deep_doc.doc);
	}
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE hPrev, LPWSTR cmd, int show) {
	(void)hPrev; (void)cmd; (void)show;
	CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);
	g_wm_html_getobject = RegisterWindowMessageW(L"WM_HTML_GETOBJECT");
	init_deep_doc();
	WNDCLASSW wc = {0};
	wc.lpfnWndProc = ie_wnd_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"Internet Explorer_Server";
	RegisterClassW(&wc);
	CreateWindowExW(
		0, L"Internet Explorer_Server", L"Deep MSHTML Window",
		WS_OVERLAPPEDWINDOW | WS_VISIBLE, 40, 40, 400, 300, NULL, NULL, hInst, NULL
	);
	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	CoUninitialize();
	return 0;
}
"""


class _DirectWineBridge:
	def __init__(
		self,
		directory: Path,
		winePrefix: Path,
		wineBuildDir: Path,
	) -> None:
		_ensureSourceOnPath()
		from linuxPlatform.wine import server as wineServer

		self.directory = directory
		self.prefix = winePrefix
		self.buildDir = wineBuildDir
		self.infoFile = directory / "direct-bridge.json"
		self.srv = wineServer.WineBridgeServer(infoPath=str(self.infoFile))
		self.srv.registerRequestHandler("vbuf.allocShm", self._onAllocShm)
		self.vbufUpdates: list[dict[str, Any]] = []
		self.a11yEvents: list[dict[str, Any]] = []
		self.srv.registerEventListener("vbuf.update", lambda _s, _m, p: self.vbufUpdates.append(dict(p)))
		self.srv.registerEventListener("a11y.event", lambda _s, _m, p: self.a11yEvents.append(dict(p)))
		self.srv.registerEventListener("a11y.focus", lambda _s, _m, p: self.a11yEvents.append(dict(p)))
		self.srv.registerEventListener(
			"a11y.foregroundWindow",
			lambda _s, _m, p: self.a11yEvents.append({"kind": "foregroundWindow", **p}),
		)
		self.srv.start()
		self._procs: list[subprocess.Popen[str]] = []

	def _onAllocShm(
		self,
		sess: Any,
		_method: str,
		params: dict[str, Any],
		respond: Any,
	) -> None:
		minBytes = int(params.get("minBytes") or 0)
		if minBytes <= 0:
			respond(False, None, 400, "minBytes must be > 0")
			return
		docHandle = int(params.get("docHandle") or 0)
		shmPath = self.srv.createShmFile(minBytes, tag=f"vbuf-{sess.sessionId}-{docHandle}")
		if not shmPath:
			respond(False, None, 500, "Failed to create SHM file")
			return
		respond(True, {"shmPath": shmPath, "shmBytes": minBytes}, 0, "")

	def spawn(self, exe: Path, *args: str) -> subprocess.Popen[str]:
		env = {
			**os.environ,
			**WINE_ENV_DEFAULTS,
			"WINEPREFIX": str(self.prefix),
			"LINDA_WINE_BRIDGE_INFO": str(self.infoFile),
		}
		proc = subprocess.Popen(
			["wine", str(exe), *args],
			env=env,
			stdout=subprocess.PIPE,
			stderr=subprocess.PIPE,
			text=True,
		)
		self._procs.append(proc)
		return proc

	def waitSession(self, timeout: float = 20.0) -> Any:
		self.spawn(self.buildDir / "bin" / "linda_wine_bridge64.exe")
		deadline = time.monotonic() + timeout
		while time.monotonic() < deadline:
			self.srv.pumpAll()
			sessions = self.srv.getSessions()
			if sessions and any(e.get("kind") == "bridgeReady" for e in self.a11yEvents):
				return sessions[0]
			time.sleep(0.05)
		raise AssertionError("Wine bridge session did not connect in time")

	def pumpUntil(self, predicate, timeout: float = 15.0) -> Any:
		deadline = time.monotonic() + timeout
		while time.monotonic() < deadline:
			self.srv.pumpAll()
			val = predicate()
			if val:
				return val
			time.sleep(0.05)
		raise AssertionError("DirectWineBridge condition timed out")

	def close(self) -> None:
		for p in reversed(self._procs):
			if p.poll() is None:
				p.terminate()
				try:
					p.wait(3)
				except subprocess.TimeoutExpired:
					p.kill()
					p.wait()
		self.srv.stop()


_FAST_BTN_C = r"""
#define WIN32_LEAN_AND_MEAN
#include <windows.h>

static HWND g_btn = NULL;

static LRESULT CALLBACK wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_SETFOCUS && g_btn) {
		SetFocus(g_btn);
		return 0;
	}
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE hPrev, LPWSTR cmd, int show) {
	(void)hPrev; (void)cmd; (void)show;
	WNDCLASSW wc = {0};
	wc.lpfnWndProc = wnd_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"LindaFastBtnHost";
	RegisterClassW(&wc);
	HWND hw = CreateWindowExW(
		0, L"LindaFastBtnHost", L"Fast Btn Host",
		WS_OVERLAPPEDWINDOW | WS_VISIBLE, 360, 40, 260, 160, NULL, NULL, hInst, NULL
	);
	g_btn = CreateWindowExW(
		0, L"Button", L"Fast Process Button",
		WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
		16, 16, 180, 32, hw, (HMENU)101, hInst, NULL
	);
	SetFocus(g_btn);
	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	return 0;
}
"""


def test_wine_bridge_non_starvation_and_alloc_shm_no_deadlock(
	tmp_path: Path,
	wineBrowsePrefix: Path,
	wineBrowseBuild: Path,
) -> None:
	_ensureSourceOnPath()
	import ctypes
	import threading

	from linuxPlatform import vbufLib
	from linuxPlatform.wine.vbuf import decodeStreamPayload

	probeExe = _compileFixture(
		_SLOW_UIA_AND_SHM_PROBE_CPP,
		tmp_path / "slow_uia_shm64.exe",
		"x64",
		cpp=True,
		extraLibs=[
			"-luser32",
			"-lgdi32",
			"-lole32",
			"-loleaut32",
			"-loleacc",
			"-luuid",
			"-luiautomationcore",
		],
	)
	fastExe = _compileFixture(_FAST_BTN_C, tmp_path / "fast_btn64.exe", "x64", cpp=False)

	with _browseSession(tmp_path / "desktop"):
		bridge = _DirectWineBridge(tmp_path, wineBrowsePrefix, wineBrowseBuild)
		try:
			sess = bridge.waitSession()
			bridge.spawn(probeExe)
			bridge.spawn(fastExe)

			fastSnap = bridge.pumpUntil(
				lambda: next(
					(
						e.get("snapshot")
						for e in reversed(bridge.a11yEvents)
						if (e.get("snapshot") or {}).get("name") == "Fast Process Button"
					),
					None,
				),
			)
			fastId = fastSnap["id"]

			slowEv = bridge.pumpUntil(
				lambda: next(
					(
						e
						for e in reversed(bridge.a11yEvents)
						if "Slow Probe" in ((e.get("snapshot") or {}).get("name") or "")
						or (e.get("snapshot") or {}).get("windowClassName") == "LindaSlowProbeDoc"
					),
					None,
				),
			)
			slowHwnd = int(slowEv.get("hwnd") or slowEv["snapshot"]["hwnd"])

			# Warm up fast button snapshot before starting slow vbuf.render
			baselineProps = sess.call("a11y.getObjectProps", {"id": fastId}, timeout=5.0)
			assert baselineProps["snapshot"]["name"] == "Fast Process Button"

			# Fire slow vbuf.render in worker thread and verify concurrent a11y.getObjectProps < 150ms
			renderResult: dict[str, Any] = {}
			renderErr: list[Exception] = []

			def _doRender() -> None:
				try:
					rt0 = time.monotonic()
					res = sess.call("vbuf.render", {"hwnd": slowHwnd, "api": "uia"}, timeout=15.0)
					renderResult["elapsed"] = time.monotonic() - rt0
					renderResult["res"] = res
				except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
					renderErr.append(exc)

			t = threading.Thread(target=_doRender)
			t.start()
			time.sleep(0.15)
			t0 = time.monotonic()
			fastProps = sess.call("a11y.getObjectProps", {"id": fastId}, timeout=5.0)
			a11yElapsed = time.monotonic() - t0
			assert fastProps["snapshot"]["name"] == "Fast Process Button"
			assert a11yElapsed < 0.15, f"a11y.getObjectProps starved by vbuf.render: {a11yElapsed:.3f}s"

			t.join(timeout=15.0)
			assert not renderErr, f"vbuf.render failed: {renderErr!r}"
			assert renderResult.get("elapsed", 0.0) >= 0.75
			res = renderResult["res"]
			assert res["ok"] is True
			dh = int(res["docHandle"])
			if int(res.get("needsShmBytes") or 0) > 0:
				needBytes = int(res["needsShmBytes"])
				shmPath = bridge.srv.createShmFile(needBytes, tag="test-fetch")
				fetchRes = sess.call(
					"vbuf.fetchStream",
					{"docHandle": dh, "shmPath": shmPath, "shmBytes": needBytes},
					timeout=5.0,
				)
				assert fetchRes["ok"] is True
				stream = decodeStreamPayload(
					{"shmPath": shmPath, "shmBytes": int(fetchRes.get("shmBytes") or needBytes)}
				)
			else:
				stream = decodeStreamPayload(res)
			assert stream.length > 100000

			# Find "Slow Marker" node ID in rendered tree to invoke StructureChanged (>256 KiB -> vbuf.allocShm)
			h = vbufLib.create()
			assert h
			try:
				vbufLib.build(h, stream)
				lib = vbufLib.lib()
				txt = vbufLib.VBuf_getTextInRange(h, 0, lib.VBuf_getTextLength(h), False) or ""
				markerOff = txt.index("Slow Marker")
				sOff = ctypes.c_int()
				eOff = ctypes.c_int()
				dhOut = ctypes.c_int()
				idOut = ctypes.c_int()
				nodeOut = ctypes.c_uint64()
				assert lib.VBuf_locateControlFieldNodeAtOffset(
					h,
					markerOff,
					ctypes.byref(sOff),
					ctypes.byref(eOff),
					ctypes.byref(dhOut),
					ctypes.byref(idOut),
					ctypes.byref(nodeOut),
				)
				markerNodeId = int(idOut.value)
			finally:
				vbufLib.destroy(h)

			# Trigger >256 KiB dynamic update (vbuf.allocShm on vbuf_thread_proc) + concurrent vbuf.getObject
			updCountBefore = len(bridge.vbufUpdates)
			actRes = sess.call("a11y.doAction", {"id": f"vb:{dh}:{markerNodeId}"}, timeout=5.0)
			assert actRes["ok"] is True
			objRes = sess.call("vbuf.getObject", {"docHandle": dh, "nodeId": 1}, timeout=5.0)
			assert objRes["ok"] is True
			upd = bridge.pumpUntil(
				lambda: (
					bridge.vbufUpdates[updCountBefore] if len(bridge.vbufUpdates) > updCountBefore else None
				),
				timeout=10.0,
			)
			assert int(upd.get("generation") or 0) >= 1
			assert upd.get("shmPath")
			updStream = decodeStreamPayload(upd)
			assert updStream.length > 100000

			# Verify vbuf.destroy notification cleans up doc and subsequent getNodeId returns ok=False
			assert sess.sendEvent("vbuf.destroy", {"docHandle": dh, "hwnd": slowHwnd}) is True
			deadline = time.monotonic() + 5.0
			afterDestroy: dict[str, Any] = {}
			while time.monotonic() < deadline:
				afterDestroy = sess.call("vbuf.getNodeId", {"docHandle": dh}, timeout=5.0)
				if not afterDestroy.get("ok"):
					break
				time.sleep(0.05)
			assert afterDestroy.get("ok") is False, f"vbuf.destroy left doc {dh} alive: {afterDestroy!r}"
		finally:
			bridge.close()


def test_wine_vbuf_get_node_id_and_ia2_materialize(
	tmp_path: Path,
	wineBrowsePrefix: Path,
	wineBrowseBuild: Path,
	browseFixtures: dict[tuple[str, str], Path],
) -> None:
	_ensureSourceOnPath()
	from linuxPlatform import vbufLib
	from linuxPlatform.wine.vbuf import decodeStreamPayload

	with _browseSession(tmp_path / "desktop"):
		bridge = _DirectWineBridge(tmp_path, wineBrowsePrefix, wineBrowseBuild)
		try:
			sess = bridge.waitSession()
			bridge.spawn(browseFixtures[("ia2", "x64")])

			fgSnap = bridge.pumpUntil(
				lambda: next(
					(
						e
						for e in reversed(bridge.a11yEvents)
						if (e.get("snapshot") or {}).get("windowClassName") == "LindaBrowseIa2Demo"
						or "Wine Browse IA2 Demo" in ((e.get("snapshot") or {}).get("name") or "")
					),
					None,
				),
			)
			ia2Hwnd = int(fgSnap.get("hwnd") or fgSnap["snapshot"]["hwnd"])

			res = sess.call("vbuf.render", {"hwnd": ia2Hwnd, "api": "ia2"}, timeout=10.0)
			assert res["ok"] is True
			dh = int(res["docHandle"])
			stream = decodeStreamPayload(res)
			handle = vbufLib.create()
			assert handle
			try:
				import ctypes

				vbufLib.build(handle, stream)
				lib = vbufLib.lib()
				fullText = vbufLib.VBuf_getTextInRange(handle, 0, lib.VBuf_getTextLength(handle), False) or ""
				linkStart = fullText.index("IA2 Link")
				sOff = ctypes.c_int()
				eOff = ctypes.c_int()
				dhOut = ctypes.c_int()
				idOut = ctypes.c_int()
				nodeOut = ctypes.c_uint64()
				assert lib.VBuf_locateControlFieldNodeAtOffset(
					handle,
					linkStart,
					ctypes.byref(sOff),
					ctypes.byref(eOff),
					ctypes.byref(dhOut),
					ctypes.byref(idOut),
					ctypes.byref(nodeOut),
				)
				linkNodeId = int(idOut.value)
			finally:
				vbufLib.destroy(handle)

			# Unknown objectId must NOT fall back to focus
			badRes = sess.call(
				"vbuf.getNodeId",
				{"docHandle": dh, "objectId": "nonexistent:99999"},
				timeout=5.0,
			)
			assert badRes["ok"] is False

			# vb:<dh>:<nid> resolves directly
			vbId = f"vb:{dh}:{linkNodeId}"
			vbRes = sess.call("vbuf.getNodeId", {"docHandle": dh, "objectId": vbId}, timeout=5.0)
			assert vbRes["ok"] is True
			assert int(vbRes["nodeId"]) == linkNodeId

			# Materialize IA2 vb:<dh>:<nid> via getObjectProps & navigate
			props = sess.call("a11y.getObjectProps", {"id": vbId}, timeout=5.0)
			assert props["snapshot"]["name"] == "IA2 Link"
			matId = props["snapshot"]["id"]
			assert matId and not matId.startswith("vb:")

			nav = sess.call("a11y.navigate", {"id": vbId, "direction": "parent"}, timeout=5.0)
			assert nav["snapshot"]["name"] == "Wine Browse IA2 Demo"

			# Exercise doAction on vb:<dh>:<nid> directly (IA2 materialize path)
			actRes = sess.call("a11y.doAction", {"id": vbId}, timeout=5.0)
			assert actRes["ok"] is True

			# Materialized ID resolves back to linkNodeId via vbuf.getNodeId (IA2 uniqueID/IUnknown match)
			roundtrip = sess.call(
				"vbuf.getNodeId",
				{"docHandle": dh, "objectId": matId},
				timeout=5.0,
			)
			assert roundtrip["ok"] is True
			assert int(roundtrip["nodeId"]) == linkNodeId
		finally:
			bridge.close()


def test_wine_readonly_edit_uses_richedit_and_mshtml_depth_truncated(
	tmp_path: Path,
	wineBrowsePrefix: Path,
	wineBrowseBuild: Path,
) -> None:
	_ensureSourceOnPath()
	from linuxPlatform import vbufLib
	from linuxPlatform.wine.vbuf import decodeStreamPayload

	editExe = _compileFixture(_READONLY_EDIT_C, tmp_path / "readonly_edit64.exe", "x64", cpp=False)
	mshtmlExe = _compileFixture(_MSHTML_DEEP_C, tmp_path / "mshtml_deep64.exe", "x64", cpp=False)

	with _browseSession(tmp_path / "desktop"):
		bridge = _DirectWineBridge(tmp_path, wineBrowsePrefix, wineBrowseBuild)
		try:
			sess = bridge.waitSession()

			# 1) Read-only multiline Win32 Edit must use richedit backend, not walk_ia2_render
			bridge.spawn(editExe)
			editEv = bridge.pumpUntil(
				lambda: next(
					(
						e
						for e in reversed(bridge.a11yEvents)
						if (e.get("snapshot") or {}).get("windowClassName") == "Edit"
					),
					None,
				),
			)
			editHwnd = int(editEv.get("hwnd") or editEv["snapshot"]["hwnd"])
			editRes = sess.call("vbuf.render", {"hwnd": editHwnd}, timeout=10.0)
			assert editRes["ok"] is True
			assert editRes["backend"] == "richedit"
			editStream = decodeStreamPayload(editRes)
			eh = vbufLib.create()
			assert eh
			try:
				vbufLib.build(eh, editStream)
				rendered = (
					vbufLib.VBuf_getTextInRange(eh, 0, vbufLib.lib().VBuf_getTextLength(eh), False) or ""
				)
				assert "Line One" in rendered
				assert "Line Two" in rendered
			finally:
				vbufLib.destroy(eh)

			# 2) MSHTML depth > 1000 must set truncated=True
			bridge.a11yEvents.clear()
			bridge.spawn(mshtmlExe)
			ieEv = bridge.pumpUntil(
				lambda: next(
					(
						e
						for e in reversed(bridge.a11yEvents)
						if "Deep MSHTML" in ((e.get("snapshot") or {}).get("name") or "")
						or (e.get("snapshot") or {}).get("windowClassName") == "Internet Explorer_Server"
					),
					None,
				),
			)
			ieHwnd = int(ieEv.get("hwnd") or ieEv["snapshot"]["hwnd"])
			ieRes = sess.call("vbuf.render", {"hwnd": ieHwnd, "api": "mshtml"}, timeout=10.0)
			assert ieRes["ok"] is True
			assert ieRes["backend"] == "mshtml"
			assert ieRes["truncated"] is True
		finally:
			bridge.close()


def test_wine_remote_mutation_no_update_storm(
	tmp_path: Path,
	wineBrowsePrefix: Path,
	wineBrowseBuild: Path,
) -> None:
	_ensureSourceOnPath()
	import ctypes

	from linuxPlatform import vbufLib
	from linuxPlatform.wine.vbuf import decodeStreamPayload

	probeExe = _compileFixture(
		_SLOW_UIA_AND_SHM_PROBE_CPP,
		tmp_path / "slow_uia_every64.exe",
		"x64",
		cpp=True,
		extraLibs=[
			"-luser32",
			"-lgdi32",
			"-lole32",
			"-loleaut32",
			"-loleacc",
			"-luuid",
			"-luiautomationcore",
		],
	)

	with _browseSession(tmp_path / "desktop"):
		bridge = _DirectWineBridge(tmp_path, wineBrowsePrefix, wineBrowseBuild)
		try:
			sess = bridge.waitSession()
			bridge.spawn(probeExe, "--slow-every")

			slowEv = bridge.pumpUntil(
				lambda: next(
					(
						e
						for e in reversed(bridge.a11yEvents)
						if "Slow Probe" in ((e.get("snapshot") or {}).get("name") or "")
						or (e.get("snapshot") or {}).get("windowClassName") == "LindaSlowProbeDoc"
					),
					None,
				),
			)
			slowHwnd = int(slowEv.get("hwnd") or slowEv["snapshot"]["hwnd"])

			res = sess.call("vbuf.render", {"hwnd": slowHwnd, "api": "uia"}, timeout=15.0)
			assert res["ok"] is True
			dh = int(res["docHandle"])
			if int(res.get("needsShmBytes") or 0) > 0:
				needBytes = int(res["needsShmBytes"])
				shmPath = bridge.srv.createShmFile(needBytes, tag="storm-fetch")
				fetchRes = sess.call(
					"vbuf.fetchStream",
					{"docHandle": dh, "shmPath": shmPath, "shmBytes": needBytes},
					timeout=5.0,
				)
				assert fetchRes["ok"] is True
				stream = decodeStreamPayload(
					{"shmPath": shmPath, "shmBytes": int(fetchRes.get("shmBytes") or needBytes)}
				)
			else:
				stream = decodeStreamPayload(res)

			h = vbufLib.create()
			assert h
			try:
				vbufLib.build(h, stream)
				lib = vbufLib.lib()
				txt = vbufLib.VBuf_getTextInRange(h, 0, lib.VBuf_getTextLength(h), False) or ""
				markerOff = txt.index("Slow Marker")
				sOff = ctypes.c_int()
				eOff = ctypes.c_int()
				dhOut = ctypes.c_int()
				idOut = ctypes.c_int()
				nodeOut = ctypes.c_uint64()
				assert lib.VBuf_locateControlFieldNodeAtOffset(
					h,
					markerOff,
					ctypes.byref(sOff),
					ctypes.byref(eOff),
					ctypes.byref(dhOut),
					ctypes.byref(idOut),
					ctypes.byref(nodeOut),
				)
				markerNodeId = int(idOut.value)
			finally:
				vbufLib.destroy(h)

			updCountBefore = len(bridge.vbufUpdates)
			actRes = sess.call("a11y.doAction", {"id": f"vb:{dh}:{markerNodeId}"}, timeout=5.0)
			assert actRes["ok"] is True
			upd = bridge.pumpUntil(
				lambda: (
					bridge.vbufUpdates[updCountBefore] if len(bridge.vbufUpdates) > updCountBefore else None
				),
				timeout=10.0,
			)
			assert upd.get("shmPath")
			updStream = decodeStreamPayload(upd)
			assert updStream.length > 100000

			# Pump for 0.85s (>= 17 x 50ms timer ticks) and issue vb: getObjectProps calls:
			# zero unsolicited repeat vbuf.update events may occur and a11y RPCs stay fast (< 1.0s).
			endAt = time.monotonic() + 0.85
			for _ in range(3):
				t0 = time.monotonic()
				props = sess.call("a11y.getObjectProps", {"id": f"vb:{dh}:{markerNodeId}"}, timeout=3.0)
				elapsed = time.monotonic() - t0
				assert props["snapshot"]["name"] == "Slow Marker"
				assert elapsed < 1.0, f"a11y.getObjectProps('vb:...') starved: {elapsed:.3f}s"
				bridge.srv.pumpAll()
				time.sleep(0.1)
			while time.monotonic() < endAt:
				bridge.srv.pumpAll()
				time.sleep(0.05)

			assert len(bridge.vbufUpdates) == updCountBefore + 1, (
				f"Unexpected repeat vbuf.update storm: expected {updCountBefore + 1}, got {len(bridge.vbufUpdates)}"
			)
		finally:
			bridge.close()


_MSHTML_TD_SUBTREE_PROBE_CPP = r"""
#define WIN32_LEAN_AND_MEAN
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#include <windows.h>
#include <oleacc.h>
#include <mshtml.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

#include "browse.h"
#include "doc_registry.h"
#include "role_map.h"
#include "walkers.h"

using namespace linda_browse;

namespace {

struct DomNode : public IHTMLDOMNode, public IHTMLElement {
	LONG ref = 1;
	long node_type = 1;
	std::wstring tag;
	std::wstring text;
	DomNode *first_child = nullptr;
	DomNode *next_sibling = nullptr;

	DomNode(long nt, const wchar_t *t, const wchar_t *txt = L"")
		: node_type(nt), tag(t ? t : L""), text(txt ? txt : L"") {}
	virtual ~DomNode() = default;

	void add(DomNode *ch) {
		if (!first_child) {
			first_child = ch;
			return;
		}
		DomNode *cur = first_child;
		while (cur->next_sibling) cur = cur->next_sibling;
		cur->next_sibling = ch;
	}

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		*ppv = nullptr;
		if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IDispatch) ||
			IsEqualIID(riid, IID_IHTMLDOMNode)) {
			*ppv = static_cast<IHTMLDOMNode *>(this);
		} else if (IsEqualIID(riid, IID_IHTMLElement)) {
			*ppv = static_cast<IHTMLElement *>(this);
		} else {
			return E_NOINTERFACE;
		}
		AddRef();
		return S_OK;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return (ULONG)InterlockedIncrement(&ref); }
	ULONG STDMETHODCALLTYPE Release() override { return (ULONG)InterlockedDecrement(&ref); }
	HRESULT STDMETHODCALLTYPE GetTypeInfoCount(UINT *p) override { *p = 0; return S_OK; }
	HRESULT STDMETHODCALLTYPE GetTypeInfo(UINT, LCID, ITypeInfo **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE GetIDsOfNames(REFIID, LPOLESTR *, UINT, LCID, DISPID *) override {
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE Invoke(
		DISPID, REFIID, LCID, WORD, DISPPARAMS *, VARIANT *, EXCEPINFO *, UINT *
	) override {
		return E_NOTIMPL;
	}

	/* IHTMLDOMNode */
	HRESULT STDMETHODCALLTYPE get_nodeType(long *p) override { *p = node_type; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_parentNode(IHTMLDOMNode **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE hasChildNodes(VARIANT_BOOL *p) override {
		*p = first_child ? VARIANT_TRUE : VARIANT_FALSE;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_childNodes(IDispatch **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_attributes(IDispatch **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE insertBefore(IHTMLDOMNode *, VARIANT, IHTMLDOMNode **p) override {
		*p = nullptr;
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE replaceChild(IHTMLDOMNode *, IHTMLDOMNode *, IHTMLDOMNode **p) override {
		*p = nullptr;
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE removeChild(IHTMLDOMNode *, IHTMLDOMNode **p) override {
		*p = nullptr;
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE appendChild(IHTMLDOMNode *, IHTMLDOMNode **p) override {
		*p = nullptr;
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE cloneNode(VARIANT_BOOL, IHTMLDOMNode **p) override {
		*p = nullptr;
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE removeNode(VARIANT_BOOL, IHTMLDOMNode **p) override {
		*p = nullptr;
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE swapNode(IHTMLDOMNode *, IHTMLDOMNode **p) override {
		*p = nullptr;
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE replaceNode(IHTMLDOMNode *, IHTMLDOMNode **p) override {
		*p = nullptr;
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE get_nodeName(BSTR *p) override {
		*p = SysAllocString(node_type == 3 ? L"#text" : tag.c_str());
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE put_nodeValue(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_nodeValue(VARIANT *p) override {
		VariantInit(p);
		if (node_type == 3) {
			p->vt = VT_BSTR;
			p->bstrVal = SysAllocString(text.c_str());
			return S_OK;
		}
		return S_FALSE;
	}
	HRESULT STDMETHODCALLTYPE get_firstChild(IHTMLDOMNode **p) override {
		*p = first_child ? static_cast<IHTMLDOMNode *>(first_child) : nullptr;
		if (*p) (*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_lastChild(IHTMLDOMNode **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_previousSibling(IHTMLDOMNode **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_nextSibling(IHTMLDOMNode **p) override {
		*p = next_sibling ? static_cast<IHTMLDOMNode *>(next_sibling) : nullptr;
		if (*p) (*p)->AddRef();
		return S_OK;
	}

	/* IHTMLElement */
	HRESULT STDMETHODCALLTYPE setAttribute(BSTR, VARIANT, LONG) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE getAttribute(BSTR, LONG, VARIANT *p) override {
		VariantInit(p);
		return S_FALSE;
	}
	HRESULT STDMETHODCALLTYPE removeAttribute(BSTR, LONG, VARIANT_BOOL *) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_className(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_className(BSTR *p) override { *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE put_id(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_id(BSTR *p) override { *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE get_tagName(BSTR *p) override {
		*p = SysAllocString(tag.c_str());
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_parentElement(IHTMLElement **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_style(IHTMLStyle **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onhelp(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onhelp(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onclick(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onclick(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_ondblclick(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_ondblclick(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onkeydown(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onkeydown(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onkeyup(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onkeyup(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onkeypress(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onkeypress(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onmouseout(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onmouseout(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onmouseover(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onmouseover(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onmousemove(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onmousemove(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onmousedown(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onmousedown(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onmouseup(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onmouseup(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_document(IDispatch **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_title(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_title(BSTR *p) override { *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE put_language(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_language(BSTR *p) override { *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE put_onselectstart(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onselectstart(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE scrollIntoView(VARIANT) override { return S_OK; }
	HRESULT STDMETHODCALLTYPE contains(IHTMLElement *, VARIANT_BOOL *p) override { *p = VARIANT_FALSE; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_sourceIndex(long *p) override { *p = 0; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_recordNumber(VARIANT *p) override { VariantInit(p); return S_FALSE; }
	HRESULT STDMETHODCALLTYPE put_lang(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_lang(BSTR *p) override { *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE get_offsetLeft(long *p) override { *p = 0; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_offsetTop(long *p) override { *p = 0; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_offsetWidth(long *p) override { *p = 100; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_offsetHeight(long *p) override { *p = 20; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_offsetParent(IHTMLElement **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE put_innerHTML(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_innerHTML(BSTR *p) override { *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE put_innerText(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_innerText(BSTR *p) override { *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE put_outerHTML(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_outerHTML(BSTR *p) override { *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE put_outerText(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_outerText(BSTR *p) override { *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE insertAdjacentHTML(BSTR, BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE insertAdjacentText(BSTR, BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_parentTextEdit(IHTMLElement **p) override { *p = nullptr; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_isTextEdit(VARIANT_BOOL *p) override { *p = VARIANT_FALSE; return S_OK; }
	HRESULT STDMETHODCALLTYPE click() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE get_filters(IHTMLFiltersCollection **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_ondragstart(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_ondragstart(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE toString(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onbeforeupdate(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onbeforeupdate(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onafterupdate(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onafterupdate(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onerrorupdate(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onerrorupdate(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onrowexit(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onrowexit(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onrowenter(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onrowenter(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_ondatasetchanged(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_ondatasetchanged(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_ondataavailable(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_ondataavailable(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_ondatasetcomplete(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_ondatasetcomplete(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onfilterchange(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onfilterchange(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_children(IDispatch **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_all(IDispatch **p) override { *p = nullptr; return E_NOTIMPL; }
};

struct HtmlDoc : public IHTMLDocument2 {
	LONG ref = 1;
	DomNode *body = nullptr;
	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		*ppv = nullptr;
		if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IDispatch) ||
			IsEqualIID(riid, IID_IHTMLDocument2)) {
			*ppv = static_cast<IHTMLDocument2 *>(this);
			AddRef();
			return S_OK;
		}
		return E_NOINTERFACE;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return (ULONG)InterlockedIncrement(&ref); }
	ULONG STDMETHODCALLTYPE Release() override { return (ULONG)InterlockedDecrement(&ref); }
	HRESULT STDMETHODCALLTYPE GetTypeInfoCount(UINT *p) override { *p = 0; return S_OK; }
	HRESULT STDMETHODCALLTYPE GetTypeInfo(UINT, LCID, ITypeInfo **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE GetIDsOfNames(REFIID, LPOLESTR *, UINT, LCID, DISPID *) override {
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE Invoke(
		DISPID, REFIID, LCID, WORD, DISPPARAMS *, VARIANT *, EXCEPINFO *, UINT *
	) override {
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE get_Script(IDispatch **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_all(IHTMLElementCollection **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_body(IHTMLElement **p) override {
		*p = static_cast<IHTMLElement *>(body);
		(*p)->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_activeElement(IHTMLElement **p) override { *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE get_images(IHTMLElementCollection **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_applets(IHTMLElementCollection **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_links(IHTMLElementCollection **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_forms(IHTMLElementCollection **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_anchors(IHTMLElementCollection **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_title(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_title(BSTR *p) override { *p = SysAllocString(L"TableDoc"); return S_OK; }
	HRESULT STDMETHODCALLTYPE get_scripts(IHTMLElementCollection **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_designMode(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_designMode(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_selection(IHTMLSelectionObject **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_readyState(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_frames(IHTMLFramesCollection2 **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_embeds(IHTMLElementCollection **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_plugins(IHTMLElementCollection **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_alinkColor(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_alinkColor(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_bgColor(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_bgColor(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_fgColor(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_fgColor(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_linkColor(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_linkColor(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_vlinkColor(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_vlinkColor(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_referrer(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_location(IHTMLLocation **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_lastModified(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_URL(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_URL(BSTR *p) override { *p = SysAllocString(L"about:tbl"); return S_OK; }
	HRESULT STDMETHODCALLTYPE put_domain(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_domain(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_cookie(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_cookie(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_expando(VARIANT_BOOL) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_expando(VARIANT_BOOL *p) override { *p = VARIANT_FALSE; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_charset(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_charset(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_defaultCharset(BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_defaultCharset(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_mimeType(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_fileSize(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_fileCreatedDate(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_fileModifiedDate(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_fileUpdatedDate(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_security(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_protocol(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_nameProp(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE write(SAFEARRAY *) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE writeln(SAFEARRAY *) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE open(BSTR, VARIANT, VARIANT, VARIANT, IDispatch **p) override {
		*p = nullptr;
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE close() override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE clear() override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE queryCommandSupported(BSTR, VARIANT_BOOL *) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE queryCommandEnabled(BSTR, VARIANT_BOOL *) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE queryCommandState(BSTR, VARIANT_BOOL *) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE queryCommandIndeterm(BSTR, VARIANT_BOOL *) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE queryCommandText(BSTR, BSTR *) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE queryCommandValue(BSTR, VARIANT *) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE execCommand(BSTR, VARIANT_BOOL, VARIANT, VARIANT_BOOL *) override {
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE execCommandShowHelp(BSTR, VARIANT_BOOL *) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE createElement(BSTR, IHTMLElement **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onhelp(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onhelp(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onclick(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onclick(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_ondblclick(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_ondblclick(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onkeyup(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onkeyup(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onkeydown(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onkeydown(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onkeypress(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onkeypress(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onmouseup(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onmouseup(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onmousedown(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onmousedown(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onmousemove(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onmousemove(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onmouseout(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onmouseout(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onmouseover(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onmouseover(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onreadystatechange(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onreadystatechange(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onafterupdate(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onafterupdate(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onrowexit(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onrowexit(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onrowenter(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onrowenter(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_ondragstart(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_ondragstart(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onselectstart(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onselectstart(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE elementFromPoint(long, long, IHTMLElement **p) override {
		*p = nullptr;
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE get_parentWindow(IHTMLWindow2 **p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_styleSheets(IHTMLStyleSheetsCollection **p) override {
		*p = nullptr;
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE put_onbeforeupdate(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onbeforeupdate(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_onerrorupdate(VARIANT) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_onerrorupdate(VARIANT *p) override { VariantInit(p); return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE toString(BSTR *p) override { *p = nullptr; return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE createStyleSheet(BSTR, long, IHTMLStyleSheet **p) override {
		*p = nullptr;
		return E_NOTIMPL;
	}
};

static UINT g_wm_html = 0;
static HtmlDoc g_doc;

static LRESULT CALLBACK wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == g_wm_html && g_wm_html != 0) {
		return LresultFromObject(IID_IHTMLDocument2, wp, static_cast<IHTMLDocument2 *>(&g_doc));
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

static bool write_stream_file(const wchar_t *path, const linda_browse::StreamBuffer &sb) {
	FILE *f = _wfopen(path, L"wb");
	if (!f) return false;
	size_t n = sb.unit_count();
	bool ok = (n == 0 || fwrite(sb.data(), sizeof(uint16_t), n, f) == n);
	fclose(f);
	return ok;
}

}  // namespace

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE, LPWSTR cmd, int) {
	CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
	g_wm_html = RegisterWindowMessageW(L"WM_HTML_GETOBJECT");

	DomNode *body = new DomNode(1, L"BODY");
	DomNode *tbl = new DomNode(1, L"TABLE");
	DomNode *tr1 = new DomNode(1, L"TR");
	DomNode *td1 = new DomNode(1, L"TD");
	DomNode *txt1 = new DomNode(3, L"#text", L"Cell1");
	DomNode *td2 = new DomNode(1, L"TD");
	DomNode *txt2 = new DomNode(3, L"#text", L"Cell2");
	td1->add(txt1);
	td2->add(txt2);
	tr1->add(td1);
	tr1->add(td2);
	tbl->add(tr1);
	body->add(tbl);
	g_doc.body = body;

	WNDCLASSW wc = {};
	wc.lpfnWndProc = wnd_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"Internet Explorer_Server";
	RegisterClassW(&wc);
	HWND hwnd = CreateWindowExW(
		0, L"Internet Explorer_Server", L"MSHTML Td Probe",
		WS_OVERLAPPEDWINDOW, 0, 0, 200, 120, nullptr, nullptr, hInst, nullptr
	);

	linda_browse::BrowseDoc doc;
	doc.doc_handle = 1;
	doc.hwnd = hwnd;
	doc.backend = "mshtml";

	linda_browse::StreamBuffer init_stream;
	if (!linda_browse::walk_mshtml_render(hwnd, doc, init_stream, 0, false)) {
		return 2;
	}

	int32_t table_id = 0, tr_id = 0, td1_id = 0, td2_id = 0;
	for (const auto &kv : doc.nodes) {
		if (!kv.second) continue;
		if (kv.second->role == NVDA_ROLE_TABLE) table_id = kv.first;
		else if (kv.second->role == NVDA_ROLE_TABLEROW) tr_id = kv.first;
		else if (kv.second->role == NVDA_ROLE_TABLECELL) {
			if (kv.second->table_col_idx == 1) td1_id = kv.first;
			else if (kv.second->table_col_idx == 2) td2_id = kv.first;
		}
	}
	if (table_id <= 1 || tr_id <= 1 || td1_id <= 1 || td2_id <= 1) {
		return 3;
	}

	txt2->text = L"UpdatedCell2";
	doc.mark_dirty(td2_id);
	linda_browse::StreamBuffer td_upd;
	if (!linda_browse::mutations_build_update(doc, td_upd)) {
		return 4;
	}

	txt1->text = L"UpdatedRowCell1";
	doc.mark_dirty(tr_id);
	linda_browse::StreamBuffer tr_upd;
	if (!linda_browse::mutations_build_update(doc, tr_upd)) {
		return 5;
	}

	std::wstring dir = (cmd && cmd[0]) ? cmd : L".";
	if (!write_stream_file((dir + L"\\init.bin").c_str(), init_stream) ||
		!write_stream_file((dir + L"\\td_upd.bin").c_str(), td_upd) ||
		!write_stream_file((dir + L"\\tr_upd.bin").c_str(), tr_upd)) {
		return 6;
	}
	printf("IDS table=%d tr=%d td1=%d td2=%d\n", table_id, tr_id, td1_id, td2_id);
	DestroyWindow(hwnd);
	CoUninitialize();
	return 0;
}
"""


def test_wine_mshtml_td_subtree_update_preserves_table_attrs(
	tmp_path: Path,
	wineBrowsePrefix: Path,
	wineBrowseBuild: Path,
) -> None:
	_ensureSourceOnPath()
	import xml.etree.ElementTree as ET

	from linuxPlatform import vbufLib
	from linuxPlatform.wine.vbuf import decodeStreamPayload

	libBrowse = wineBrowseBuild / "lib64" / "liblinda_browse64.a"
	assert libBrowse.is_file(), f"Missing {libBrowse}"
	probeExe = _compileFixture(
		_MSHTML_TD_SUBTREE_PROBE_CPP,
		tmp_path / "mshtml_td_probe64.exe",
		"x64",
		cpp=True,
		extraLibs=[
			f"-I{harness.ROOT / 'wine' / 'browse'}",
			f"-I{harness.ROOT / 'wine' / 'common'}",
			str(libBrowse),
			"-luser32",
			"-lole32",
			"-loleaut32",
			"-loleacc",
			"-luuid",
			"-lkernel32",
		],
	)

	outDir = tmp_path / "streams"
	outDir.mkdir()
	zDir = "Z:" + str(outDir).replace("/", "\\")
	env = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(wineBrowsePrefix)}
	proc = subprocess.run(
		["wine", str(probeExe), zDir],
		env=env,
		capture_output=True,
		text=True,
		timeout=30,
		check=False,
	)
	assert proc.returncode == 0, (
		f"mshtml_td_probe64 failed ({proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
	)
	ids: dict[str, int] = {}
	for tok in proc.stdout.strip().split():
		if "=" in tok:
			k, v = tok.split("=", 1)
			ids[k] = int(v)
	assert ids.get("table", 0) > 1
	assert ids.get("td1", 0) > 1
	assert ids.get("td2", 0) > 1

	def _loadStream(rawBytes: bytes) -> Any:
		return decodeStreamPayload({"streamB64": base64.b64encode(rawBytes).decode("ascii")})

	h = vbufLib.create()
	assert h
	try:
		initStream = _loadStream((outDir / "init.bin").read_bytes())
		vbufLib.build(h, initStream)

		tdStream = _loadStream((outDir / "td_upd.bin").read_bytes())
		assert vbufLib.update(h, tdStream)

		xmlStr = vbufLib.VBuf_getTextInRange(h, 0, vbufLib.lib().VBuf_getTextLength(h), True)
		assert xmlStr and "UpdatedCell2" in xmlStr
		root = ET.fromstring(f"<root>{xmlStr}</root>")
		td2Elem = next(
			(el for el in root.iter("control") if el.attrib.get("controlIdentifier_ID") == str(ids["td2"])),
			None,
		)
		assert td2Elem is not None, f"Missing td2 node in XML: {xmlStr}"
		assert td2Elem.attrib.get("tag") == "td"
		assert td2Elem.attrib.get("table-id") == str(ids["table"])
		assert td2Elem.attrib.get("table-rownumber") == "1"
		assert td2Elem.attrib.get("table-columnnumber") == "2"

		trStream = _loadStream((outDir / "tr_upd.bin").read_bytes())
		assert vbufLib.update(h, trStream)
		xmlStr2 = vbufLib.VBuf_getTextInRange(h, 0, vbufLib.lib().VBuf_getTextLength(h), True)
		assert xmlStr2 and "UpdatedRowCell1" in xmlStr2
		root2 = ET.fromstring(f"<root>{xmlStr2}</root>")
		td1Elem = next(
			(el for el in root2.iter("control") if el.attrib.get("controlIdentifier_ID") == str(ids["td1"])),
			None,
		)
		td2Elem2 = next(
			(el for el in root2.iter("control") if el.attrib.get("controlIdentifier_ID") == str(ids["td2"])),
			None,
		)
		assert td1Elem is not None and td2Elem2 is not None
		assert td1Elem.attrib.get("table-id") == str(ids["table"])
		assert td1Elem.attrib.get("table-rownumber") == "1"
		assert td1Elem.attrib.get("table-columnnumber") == "1"
		assert td2Elem2.attrib.get("table-id") == str(ids["table"])
		assert td2Elem2.attrib.get("table-rownumber") == "1"
		assert td2Elem2.attrib.get("table-columnnumber") == "2"
	finally:
		vbufLib.destroy(h)
