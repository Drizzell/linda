#include "common.h"

#include <commctrl.h>
#include <ole2.h>
#include <oleacc.h>
#include <richedit.h>
#include <richole.h>
#include <servprov.h>
#include <tom.h>

#include <algorithm>
#include <atomic>
#include <cstring>
#include <string>
#include <vector>

#ifndef EVENT_OBJECT_LIVEREGIONCHANGED
#define EVENT_OBJECT_LIVEREGIONCHANGED 0x8019
#endif

// Local IA2 & TOM GUIDs (MinGW-w64 14.0.0 omits Accessible2.h and IID_ITextDocument).
static const GUID kIID_IAccessible2 = {
	0xE89F726E, 0xC4F4, 0x4C19, {0xBB, 0x19, 0xB6, 0x47, 0xD7, 0xFA, 0x84, 0x78}
};
static const GUID kIID_IAccessible2_2 = {
	0x6C9430E9, 0x299D, 0x4E6F, {0xBD, 0x01, 0xA8, 0x2A, 0x1E, 0x88, 0xD3, 0xFF}
};
static const GUID kIID_IAccessibleRelation = {
	0x7CDF86EE, 0xC3DA, 0x496A, {0xBD, 0xA4, 0x28, 0x1B, 0x33, 0x6E, 0x1F, 0xDC}
};
static const GUID kIID_IAccessibleText = {
	0x24FD2FFB, 0x3AAD, 0x4A08, {0x83, 0x35, 0xA3, 0xAD, 0x89, 0xC0, 0xFB, 0x4B}
};
static const GUID kIID_ITextDocument = {
	0x8CC497C0, 0xA1DF, 0x11CE, {0x80, 0x98, 0x00, 0xAA, 0x00, 0x47, 0xBE, 0x5D}
};

struct IA2Locale {
	BSTR language;
	BSTR country;
	BSTR variant;
};

struct IA2TextSegment {
	BSTR text;
	long start;
	long end;
};

struct IA2RelationIface : public IUnknown {
	virtual HRESULT STDMETHODCALLTYPE get_relationType(BSTR *relationType) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_localizedRelationType(BSTR *localizedRelationType) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_nTargets(long *nTargets) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_target(long targetIndex, IUnknown **target) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_targets(
		long maxTargets, IUnknown **targets, long *nTargets
	) = 0;
};

struct IAccessible2Iface : public IAccessible {
	virtual HRESULT STDMETHODCALLTYPE get_nRelations(long *nRelations) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_relation(
		long relationIndex, IA2RelationIface **relation
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_relations(
		long maxRelations, IA2RelationIface **relations, long *nRelations
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE role(long *role) = 0;
	virtual HRESULT STDMETHODCALLTYPE scrollTo(long scrollType) = 0;
	virtual HRESULT STDMETHODCALLTYPE scrollToPoint(long coordinateType, long x, long y) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_groupPosition(
		long *groupLevel, long *similarItemsInGroup, long *positionInGroup
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_states(long *states) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_extendedRole(BSTR *extendedRole) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_localizedExtendedRole(BSTR *localizedExtendedRole) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_nExtendedStates(long *nExtendedStates) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_extendedStates(
		long maxExtendedStates, BSTR **extendedStates, long *nExtendedStates
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_localizedExtendedStates(
		long maxLocalizedExtendedStates,
		BSTR **localizedExtendedStates,
		long *nLocalizedExtendedStates
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_uniqueID(long *uniqueID) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_windowHandle(HWND *windowHandle) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_indexInParent(long *indexInParent) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_locale(IA2Locale *locale) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_attributes(BSTR *attributes) = 0;
};

struct IAccessible2_2Iface : public IAccessible2Iface {
	virtual HRESULT STDMETHODCALLTYPE get_attribute(BSTR name, VARIANT *attribute) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_accessibleWithCaret(
		IUnknown **accessible, long *caretOffset
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_relationTargetsOfType(
		BSTR type, long maxTargets, IUnknown ***targets, long *nTargets
	) = 0;
};

struct IAccessibleTextIface : public IUnknown {
	virtual HRESULT STDMETHODCALLTYPE addSelection(long startOffset, long endOffset) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_attributes(
		long offset, long *startOffset, long *endOffset, BSTR *textAttributes
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_caretOffset(long *offset) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_characterExtents(
		long offset, long coordType, long *x, long *y, long *width, long *height
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_nSelections(long *nSelections) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_offsetAtPoint(
		long x, long y, long coordType, long *offset
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_selection(
		long selectionIndex, long *startOffset, long *endOffset
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_text(long startOffset, long endOffset, BSTR *text) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_textBeforeOffset(
		long offset, long boundaryType, long *startOffset, long *endOffset, BSTR *text
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_textAfterOffset(
		long offset, long boundaryType, long *startOffset, long *endOffset, BSTR *text
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_textAtOffset(
		long offset, long boundaryType, long *startOffset, long *endOffset, BSTR *text
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE removeSelection(long selectionIndex) = 0;
	virtual HRESULT STDMETHODCALLTYPE setCaretOffset(long offset) = 0;
	virtual HRESULT STDMETHODCALLTYPE setSelection(
		long selectionIndex, long startOffset, long endOffset
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_nCharacters(long *nCharacters) = 0;
	virtual HRESULT STDMETHODCALLTYPE scrollSubstringTo(
		long startIndex, long endIndex, long scrollType
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE scrollSubstringToPoint(
		long startIndex, long endIndex, long coordinateType, long x, long y
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_newText(IA2TextSegment *newText) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_oldText(IA2TextSegment *oldText) = 0;
};

enum class IA2Mode {
	Normal,
	NotImpl,
	Cjk,
	Rtl,
	TenKb,
	SimpleChildren,
};

struct AppState;

static constexpr UINT kWmAppModal = WM_APP + 102;
static constexpr UINT kWmAppHung = WM_APP + 103;

static constexpr int kIdFileOpen = 1001;
static constexpr int kIdFileExit = 1002;
static constexpr int kIdEditAlert = 1003;
static constexpr int kIdEditModal = 1004;

static constexpr int kIdButton = 2001;
static constexpr int kIdCheckbox = 2002;
static constexpr int kIdRadioSmall = 2003;
static constexpr int kIdRadioMedium = 2004;
static constexpr int kIdRadioLarge = 2005;
static constexpr int kIdStaticName = 2006;
static constexpr int kIdEditName = 2007;
static constexpr int kIdEditMulti = 2008;
static constexpr int kIdEditPass = 2009;
static constexpr int kIdRichEdit = 2010;
static constexpr int kIdListBox = 2011;
static constexpr int kIdComboBox = 2012;
static constexpr int kIdTabCtrl = 2013;
static constexpr int kIdTreeView = 2014;
static constexpr int kIdListView = 2015;
static constexpr int kIdTrackbar = 2016;
static constexpr int kIdUpDownBuddy = 2017;
static constexpr int kIdUpDown = 2018;
static constexpr int kIdStatusBar = 2019;
static constexpr int kIdIA2Widget = 2020;

static constexpr int kIdModalEdit = 3001;

struct IA2SharedState {
	HWND hwnd = nullptr;
	HWND label_hwnd = nullptr;
	IA2Mode mode = IA2Mode::Normal;
	std::wstring text = L"Hello IA2 widget za\u017c\u00f3\u0142\u0107";
	long caret = 0;
	long sel_start = 0;
	long sel_end = 0;
	bool has_selection = false;
	bool focused = false;
};

class CustomIA2Relation : public IA2RelationIface {
public:
	explicit CustomIA2Relation(HWND target_hwnd) : m_ref(1), m_target_hwnd(target_hwnd) {}
	virtual ~CustomIA2Relation() = default;

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) {
			return E_POINTER;
		}
		if (riid == IID_IUnknown || riid == kIID_IAccessibleRelation) {
			*ppv = static_cast<IA2RelationIface *>(this);
			AddRef();
			return S_OK;
		}
		*ppv = nullptr;
		return E_NOINTERFACE;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return static_cast<ULONG>(++m_ref); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG c = static_cast<ULONG>(--m_ref);
		if (c == 0) {
			delete this;
		}
		return c;
	}

	HRESULT STDMETHODCALLTYPE get_relationType(BSTR *relationType) override {
		if (!relationType) {
			return E_POINTER;
		}
		*relationType = SysAllocString(L"labelledBy");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_localizedRelationType(BSTR *localizedRelationType) override {
		if (!localizedRelationType) {
			return E_POINTER;
		}
		*localizedRelationType = SysAllocString(L"labelled by");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_nTargets(long *nTargets) override {
		if (!nTargets) {
			return E_POINTER;
		}
		*nTargets = (m_target_hwnd != nullptr) ? 1 : 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_target(long targetIndex, IUnknown **target) override {
		if (!target) {
			return E_POINTER;
		}
		*target = nullptr;
		if (targetIndex != 0 || m_target_hwnd == nullptr) {
			return E_INVALIDARG;
		}
		IAccessible *acc = nullptr;
		HRESULT hr = AccessibleObjectFromWindow(
			m_target_hwnd, OBJID_CLIENT, IID_IAccessible, reinterpret_cast<void **>(&acc)
		);
		if (FAILED(hr) || !acc) {
			return FAILED(hr) ? hr : E_FAIL;
		}
		*target = acc;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_targets(
		long maxTargets, IUnknown **targets, long *nTargets
	) override {
		if (!targets || !nTargets) {
			return E_POINTER;
		}
		*nTargets = 0;
		if (maxTargets < 1 || m_target_hwnd == nullptr) {
			return S_OK;
		}
		IUnknown *t = nullptr;
		HRESULT hr = get_target(0, &t);
		if (SUCCEEDED(hr) && t) {
			targets[0] = t;
			*nTargets = 1;
		}
		return hr;
	}

private:
	std::atomic<LONG> m_ref;
	HWND m_target_hwnd;
};

class CustomIA2Text : public IAccessibleTextIface {
public:
	explicit CustomIA2Text(IA2SharedState *state) : m_ref(1), m_state(state) {}
	virtual ~CustomIA2Text() = default;

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) {
			return E_POINTER;
		}
		if (riid == IID_IUnknown || riid == kIID_IAccessibleText) {
			*ppv = static_cast<IAccessibleTextIface *>(this);
			AddRef();
			return S_OK;
		}
		*ppv = nullptr;
		return E_NOINTERFACE;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return static_cast<ULONG>(++m_ref); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG c = static_cast<ULONG>(--m_ref);
		if (c == 0) {
			delete this;
		}
		return c;
	}

	std::wstring active_text() const {
		switch (m_state->mode) {
			case IA2Mode::Cjk:
				return L"\u4e2d\u6587\u6d4b\u8bd5 \u65e5\u672c\u8a9e";
			case IA2Mode::Rtl:
				return L"\u0645\u0631\u062d\u0628\u0627 \u05e9\u05dc\u05d5\u05dd";
			case IA2Mode::TenKb:
				return std::wstring(10240, L'X');
			default:
				return m_state->text;
		}
	}

	HRESULT STDMETHODCALLTYPE addSelection(long startOffset, long endOffset) override {
		m_state->sel_start = startOffset;
		m_state->sel_end = endOffset;
		m_state->has_selection = true;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_attributes(
		long offset, long *startOffset, long *endOffset, BSTR *textAttributes
	) override {
		if (!startOffset || !endOffset || !textAttributes) {
			return E_POINTER;
		}
		std::wstring t = active_text();
		long len = static_cast<long>(t.size());
		if (offset < 0 || offset > len) {
			return E_INVALIDARG;
		}
		*startOffset = 0;
		*endOffset = len;
		*textAttributes = SysAllocString(L"font-family:DejaVu Sans;font-weight:bold;");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_caretOffset(long *offset) override {
		if (!offset) {
			return E_POINTER;
		}
		*offset = m_state->caret;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_characterExtents(
		long offset, long coordType, long *x, long *y, long *width, long *height
	) override {
		if (!x || !y || !width || !height) {
			return E_POINTER;
		}
		RECT rc{};
		GetWindowRect(m_state->hwnd, &rc);
		long base_x = (coordType == 0) ? rc.left : 0;
		long base_y = (coordType == 0) ? rc.top : 0;
		*x = base_x + 4 + offset * 8;
		*y = base_y + 4;
		*width = 8;
		*height = 16;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_nSelections(long *nSelections) override {
		if (!nSelections) {
			return E_POINTER;
		}
		*nSelections = m_state->has_selection ? 1 : 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_offsetAtPoint(
		long x, long y, long coordType, long *offset
	) override {
		(void)y;
		if (!offset) {
			return E_POINTER;
		}
		RECT rc{};
		GetWindowRect(m_state->hwnd, &rc);
		long rel_x = (coordType == 0) ? (x - rc.left) : x;
		long len = static_cast<long>(active_text().size());
		*offset = std::clamp((rel_x - 4) / 8, 0L, len);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_selection(
		long selectionIndex, long *startOffset, long *endOffset
	) override {
		if (!startOffset || !endOffset) {
			return E_POINTER;
		}
		if (!m_state->has_selection || selectionIndex != 0) {
			return E_INVALIDARG;
		}
		*startOffset = m_state->sel_start;
		*endOffset = m_state->sel_end;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_text(long startOffset, long endOffset, BSTR *text) override {
		if (!text) {
			return E_POINTER;
		}
		std::wstring t = active_text();
		long len = static_cast<long>(t.size());
		if (endOffset == -1) {
			endOffset = len;
		}
		if (startOffset == -2) {
			startOffset = m_state->caret;
		}
		if (startOffset < 0 || endOffset < startOffset || endOffset > len) {
			return E_INVALIDARG;
		}
		std::wstring sub = t.substr(static_cast<size_t>(startOffset), static_cast<size_t>(endOffset - startOffset));
		*text = SysAllocStringLen(sub.data(), static_cast<UINT>(sub.size()));
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_textBeforeOffset(
		long offset, long boundaryType, long *startOffset, long *endOffset, BSTR *text
	) override {
		(void)boundaryType;
		if (!startOffset || !endOffset || !text) {
			return E_POINTER;
		}
		std::wstring t = active_text();
		long len = static_cast<long>(t.size());
		if (offset <= 0 || offset > len) {
			*startOffset = 0;
			*endOffset = 0;
			*text = SysAllocString(L"");
			return S_FALSE;
		}
		*startOffset = offset - 1;
		*endOffset = offset;
		return get_text(*startOffset, *endOffset, text);
	}
	HRESULT STDMETHODCALLTYPE get_textAfterOffset(
		long offset, long boundaryType, long *startOffset, long *endOffset, BSTR *text
	) override {
		(void)boundaryType;
		if (!startOffset || !endOffset || !text) {
			return E_POINTER;
		}
		std::wstring t = active_text();
		long len = static_cast<long>(t.size());
		if (offset < 0 || offset + 1 >= len) {
			*startOffset = len;
			*endOffset = len;
			*text = SysAllocString(L"");
			return S_FALSE;
		}
		*startOffset = offset + 1;
		*endOffset = offset + 2;
		return get_text(*startOffset, *endOffset, text);
	}
	HRESULT STDMETHODCALLTYPE get_textAtOffset(
		long offset, long boundaryType, long *startOffset, long *endOffset, BSTR *text
	) override {
		if (!startOffset || !endOffset || !text) {
			return E_POINTER;
		}
		std::wstring t = active_text();
		long len = static_cast<long>(t.size());
		if (offset < 0 || offset >= len) {
			*startOffset = 0;
			*endOffset = 0;
			*text = SysAllocString(L"");
			return S_FALSE;
		}
		if (boundaryType == 5 /* ALL */ || boundaryType == 3 /* PARAGRAPH */ || boundaryType == 4 /* LINE */) {
			*startOffset = 0;
			*endOffset = len;
		} else if (boundaryType == 1 /* WORD */) {
			long s = offset;
			while (s > 0 && t[static_cast<size_t>(s - 1)] != L' ') {
				--s;
			}
			long e = offset;
			while (e < len && t[static_cast<size_t>(e)] != L' ') {
				++e;
			}
			if (e < len && t[static_cast<size_t>(e)] == L' ') {
				++e;
			}
			*startOffset = s;
			*endOffset = e;
		} else {
			*startOffset = offset;
			*endOffset = offset + 1;
		}
		return get_text(*startOffset, *endOffset, text);
	}
	HRESULT STDMETHODCALLTYPE removeSelection(long selectionIndex) override {
		if (selectionIndex != 0) {
			return E_INVALIDARG;
		}
		m_state->has_selection = false;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE setCaretOffset(long offset) override {
		long len = static_cast<long>(active_text().size());
		if (offset < 0 || offset > len) {
			return E_INVALIDARG;
		}
		m_state->caret = offset;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE setSelection(
		long selectionIndex, long startOffset, long endOffset
	) override {
		if (selectionIndex != 0) {
			return E_INVALIDARG;
		}
		m_state->sel_start = startOffset;
		m_state->sel_end = endOffset;
		m_state->has_selection = true;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_nCharacters(long *nCharacters) override {
		if (!nCharacters) {
			return E_POINTER;
		}
		*nCharacters = static_cast<long>(active_text().size());
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE scrollSubstringTo(
		long startIndex, long endIndex, long scrollType
	) override {
		(void)startIndex;
		(void)endIndex;
		(void)scrollType;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE scrollSubstringToPoint(
		long startIndex, long endIndex, long coordinateType, long x, long y
	) override {
		(void)startIndex;
		(void)endIndex;
		(void)coordinateType;
		(void)x;
		(void)y;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_newText(IA2TextSegment *newText) override {
		if (!newText) {
			return E_POINTER;
		}
		newText->text = SysAllocString(L"");
		newText->start = 0;
		newText->end = 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_oldText(IA2TextSegment *oldText) override {
		if (!oldText) {
			return E_POINTER;
		}
		oldText->text = SysAllocString(L"");
		oldText->start = 0;
		oldText->end = 0;
		return S_OK;
	}

private:
	std::atomic<LONG> m_ref;
	IA2SharedState *m_state;
};

class CustomIA2Object : public IAccessible2_2Iface, public IServiceProvider {
public:
	explicit CustomIA2Object(IA2SharedState *state) : m_ref(1), m_state(state) {}
	virtual ~CustomIA2Object() = default;

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) {
			return E_POINTER;
		}
		if (riid == IID_IUnknown || riid == IID_IDispatch || riid == IID_IAccessible ||
		    riid == kIID_IAccessible2 || riid == kIID_IAccessible2_2) {
			*ppv = static_cast<IAccessible2_2Iface *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_IServiceProvider) {
			*ppv = static_cast<IServiceProvider *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == kIID_IAccessibleText) {
			*ppv = new CustomIA2Text(m_state);
			return S_OK;
		}
		*ppv = nullptr;
		return E_NOINTERFACE;
	}

	ULONG STDMETHODCALLTYPE AddRef() override { return static_cast<ULONG>(++m_ref); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG c = static_cast<ULONG>(--m_ref);
		if (c == 0) {
			delete this;
		}
		return c;
	}

	// IServiceProvider
	HRESULT STDMETHODCALLTYPE QueryService(
		REFGUID guidService, REFIID riid, void **ppvObject
	) override {
		if (!ppvObject) {
			return E_POINTER;
		}
		if (guidService == IID_IAccessible || guidService == kIID_IAccessible2 ||
		    guidService == kIID_IAccessible2_2 || guidService == kIID_IAccessibleText) {
			return QueryInterface(riid, ppvObject);
		}
		*ppvObject = nullptr;
		return E_NOINTERFACE;
	}

	// IDispatch
	HRESULT STDMETHODCALLTYPE GetTypeInfoCount(UINT *pctinfo) override {
		if (pctinfo) {
			*pctinfo = 0;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetTypeInfo(UINT, LCID, ITypeInfo **) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE GetIDsOfNames(
		REFIID, LPOLESTR *, UINT, LCID, DISPID *
	) override {
		return E_NOTIMPL;
	}
	HRESULT STDMETHODCALLTYPE Invoke(
		DISPID, REFIID, LCID, WORD, DISPPARAMS *, VARIANT *, EXCEPINFO *, UINT *
	) override {
		return E_NOTIMPL;
	}

	// IAccessible
	HRESULT STDMETHODCALLTYPE get_accParent(IDispatch **ppdispParent) override {
		if (!ppdispParent) {
			return E_POINTER;
		}
		*ppdispParent = nullptr;
		HWND parent = GetParent(m_state->hwnd);
		if (!parent) {
			return S_FALSE;
		}
		return AccessibleObjectFromWindow(
			parent, OBJID_CLIENT, IID_IDispatch, reinterpret_cast<void **>(ppdispParent)
		);
	}
	HRESULT STDMETHODCALLTYPE get_accChildCount(long *pcountChildren) override {
		if (!pcountChildren) {
			return E_POINTER;
		}
		*pcountChildren = (m_state->mode == IA2Mode::SimpleChildren) ? 3 : 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_accChild(VARIANT varChild, IDispatch **ppdispChild) override {
		if (!ppdispChild) {
			return E_POINTER;
		}
		*ppdispChild = nullptr;
		if (m_state->mode == IA2Mode::SimpleChildren && varChild.vt == VT_I4 &&
		    varChild.lVal >= 1 && varChild.lVal <= 3) {
			return S_FALSE;  // Simple child IDs have no separate IDispatch.
		}
		return E_INVALIDARG;
	}
	HRESULT STDMETHODCALLTYPE get_accName(VARIANT varChild, BSTR *pszName) override {
		if (!pszName) {
			return E_POINTER;
		}
		*pszName = nullptr;
		if (m_state->mode == IA2Mode::NotImpl) {
			return E_NOTIMPL;
		}
		if (varChild.vt != VT_I4) {
			return E_INVALIDARG;
		}
		if (varChild.lVal != CHILDID_SELF) {
			if (m_state->mode == IA2Mode::SimpleChildren && varChild.lVal >= 1 && varChild.lVal <= 3) {
				wchar_t buf[64];
				wsprintfW(buf, L"Simple Item %ld", varChild.lVal);
				*pszName = SysAllocString(buf);
				return S_OK;
			}
			return E_INVALIDARG;
		}
		switch (m_state->mode) {
			case IA2Mode::Cjk:
				*pszName = SysAllocString(L"\u4e2d\u6587\u63a7\u4ef6 \u65e5\u672c\u8a9e");
				return S_OK;
			case IA2Mode::Rtl:
				*pszName = SysAllocString(L"\u0645\u0631\u062d\u0628\u0627 \u05e9\u05dc\u05d5\u05dd");
				return S_OK;
			case IA2Mode::TenKb: {
				std::wstring big(10240, L'A');
				for (size_t i = 0; i < big.size(); ++i) {
					big[i] = static_cast<wchar_t>(L'A' + (i % 26));
				}
				*pszName = SysAllocStringLen(big.data(), static_cast<UINT>(big.size()));
				return S_OK;
			}
			case IA2Mode::SimpleChildren:
				*pszName = SysAllocString(L"Simple List Widget");
				return S_OK;
			default:
				*pszName = SysAllocString(L"Custom IA2 Widget");
				return S_OK;
		}
	}
	HRESULT STDMETHODCALLTYPE get_accValue(VARIANT varChild, BSTR *pszValue) override {
		if (!pszValue) {
			return E_POINTER;
		}
		*pszValue = nullptr;
		if (m_state->mode == IA2Mode::NotImpl) {
			return E_NOTIMPL;
		}
		if (varChild.vt != VT_I4) {
			return E_INVALIDARG;
		}
		if (varChild.lVal != CHILDID_SELF) {
			return S_FALSE;
		}
		switch (m_state->mode) {
			case IA2Mode::Cjk:
				*pszValue = SysAllocString(L"\u503c: \u4e2d\u6587");
				return S_OK;
			case IA2Mode::Rtl:
				*pszValue = SysAllocString(L"\u0642\u064a\u0645\u0629 \u05e2\u05e8\u05da");
				return S_OK;
			default:
				*pszValue = SysAllocString(m_state->text.c_str());
				return S_OK;
		}
	}
	HRESULT STDMETHODCALLTYPE get_accDescription(VARIANT varChild, BSTR *pszDescription) override {
		(void)varChild;
		if (!pszDescription) {
			return E_POINTER;
		}
		*pszDescription = nullptr;
		if (m_state->mode == IA2Mode::NotImpl) {
			return E_NOTIMPL;
		}
		*pszDescription = SysAllocString(L"IA2 custom accessible widget");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_accRole(VARIANT varChild, VARIANT *pvarRole) override {
		if (!pvarRole) {
			return E_POINTER;
		}
		VariantInit(pvarRole);
		if (varChild.vt != VT_I4) {
			return E_INVALIDARG;
		}
		pvarRole->vt = VT_I4;
		if (m_state->mode == IA2Mode::SimpleChildren) {
			pvarRole->lVal = (varChild.lVal == CHILDID_SELF) ? ROLE_SYSTEM_LIST : ROLE_SYSTEM_LISTITEM;
		} else {
			pvarRole->lVal = ROLE_SYSTEM_TEXT;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_accState(VARIANT varChild, VARIANT *pvarState) override {
		if (!pvarState) {
			return E_POINTER;
		}
		VariantInit(pvarState);
		if (varChild.vt != VT_I4) {
			return E_INVALIDARG;
		}
		pvarState->vt = VT_I4;
		LONG st = STATE_SYSTEM_FOCUSABLE;
		if (m_state->focused && varChild.lVal == CHILDID_SELF) {
			st |= STATE_SYSTEM_FOCUSED;
		}
		if (m_state->mode == IA2Mode::SimpleChildren && varChild.lVal != CHILDID_SELF) {
			st = STATE_SYSTEM_SELECTABLE | STATE_SYSTEM_FOCUSABLE;
			if (varChild.lVal == 1) {
				st |= STATE_SYSTEM_SELECTED;
			}
		}
		pvarState->lVal = st;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_accHelp(VARIANT varChild, BSTR *pszHelp) override {
		(void)varChild;
		if (!pszHelp) {
			return E_POINTER;
		}
		*pszHelp = nullptr;
		return S_FALSE;
	}
	HRESULT STDMETHODCALLTYPE get_accHelpTopic(
		BSTR *pszHelpFile, VARIANT varChild, long *pidTopic
	) override {
		(void)varChild;
		if (pszHelpFile) {
			*pszHelpFile = nullptr;
		}
		if (pidTopic) {
			*pidTopic = 0;
		}
		return S_FALSE;
	}
	HRESULT STDMETHODCALLTYPE get_accKeyboardShortcut(
		VARIANT varChild, BSTR *pszKeyboardShortcut
	) override {
		(void)varChild;
		if (!pszKeyboardShortcut) {
			return E_POINTER;
		}
		*pszKeyboardShortcut = SysAllocString(L"Alt+I");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_accFocus(VARIANT *pvarChild) override {
		if (!pvarChild) {
			return E_POINTER;
		}
		VariantInit(pvarChild);
		if (!m_state->focused) {
			pvarChild->vt = VT_EMPTY;
			return S_FALSE;
		}
		pvarChild->vt = VT_I4;
		pvarChild->lVal = (m_state->mode == IA2Mode::SimpleChildren) ? 1 : CHILDID_SELF;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_accSelection(VARIANT *pvarChildren) override {
		if (!pvarChildren) {
			return E_POINTER;
		}
		VariantInit(pvarChildren);
		if (m_state->mode == IA2Mode::SimpleChildren) {
			pvarChildren->vt = VT_I4;
			pvarChildren->lVal = 1;
			return S_OK;
		}
		return S_FALSE;
	}
	HRESULT STDMETHODCALLTYPE get_accDefaultAction(
		VARIANT varChild, BSTR *pszDefaultAction
	) override {
		(void)varChild;
		if (!pszDefaultAction) {
			return E_POINTER;
		}
		*pszDefaultAction = nullptr;
		if (m_state->mode == IA2Mode::NotImpl) {
			return E_NOTIMPL;
		}
		*pszDefaultAction = SysAllocString(L"activate");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE accSelect(long flagsSelect, VARIANT varChild) override {
		(void)flagsSelect;
		(void)varChild;
		SetFocus(m_state->hwnd);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE accLocation(
		long *pxLeft, long *pyTop, long *pcxWidth, long *pcyHeight, VARIANT varChild
	) override {
		if (!pxLeft || !pyTop || !pcxWidth || !pcyHeight) {
			return E_POINTER;
		}
		RECT rc{};
		GetWindowRect(m_state->hwnd, &rc);
		if (m_state->mode == IA2Mode::SimpleChildren && varChild.vt == VT_I4 &&
		    varChild.lVal >= 1 && varChild.lVal <= 3) {
			*pxLeft = rc.left;
			*pyTop = rc.top + (varChild.lVal - 1) * 18;
			*pcxWidth = rc.right - rc.left;
			*pcyHeight = 18;
			return S_OK;
		}
		*pxLeft = rc.left;
		*pyTop = rc.top;
		*pcxWidth = rc.right - rc.left;
		*pcyHeight = rc.bottom - rc.top;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE accNavigate(
		long navDir, VARIANT varStart, VARIANT *pvarEndUpAt
	) override {
		if (!pvarEndUpAt) {
			return E_POINTER;
		}
		VariantInit(pvarEndUpAt);
		if (m_state->mode == IA2Mode::SimpleChildren && varStart.vt == VT_I4) {
			if (navDir == NAVDIR_FIRSTCHILD && varStart.lVal == CHILDID_SELF) {
				pvarEndUpAt->vt = VT_I4;
				pvarEndUpAt->lVal = 1;
				return S_OK;
			}
			if (navDir == NAVDIR_NEXT && varStart.lVal >= 1 && varStart.lVal < 3) {
				pvarEndUpAt->vt = VT_I4;
				pvarEndUpAt->lVal = varStart.lVal + 1;
				return S_OK;
			}
			if (navDir == NAVDIR_PREVIOUS && varStart.lVal > 1 && varStart.lVal <= 3) {
				pvarEndUpAt->vt = VT_I4;
				pvarEndUpAt->lVal = varStart.lVal - 1;
				return S_OK;
			}
		}
		return S_FALSE;
	}
	HRESULT STDMETHODCALLTYPE accHitTest(long xLeft, long yTop, VARIANT *pvarChild) override {
		if (!pvarChild) {
			return E_POINTER;
		}
		VariantInit(pvarChild);
		RECT rc{};
		GetWindowRect(m_state->hwnd, &rc);
		POINT pt{xLeft, yTop};
		if (!PtInRect(&rc, pt)) {
			return S_FALSE;
		}
		pvarChild->vt = VT_I4;
		pvarChild->lVal = (m_state->mode == IA2Mode::SimpleChildren) ? 1 : CHILDID_SELF;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE accDoDefaultAction(VARIANT varChild) override {
		(void)varChild;
		m_state->text = L"Activated IA2 Widget";
		InvalidateRect(m_state->hwnd, nullptr, TRUE);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE put_accName(VARIANT, BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_accValue(VARIANT, BSTR szValue) override {
		if (!szValue) {
			return E_INVALIDARG;
		}
		m_state->text = szValue;
		return S_OK;
	}

	// IAccessible2
	HRESULT STDMETHODCALLTYPE get_nRelations(long *nRelations) override {
		if (!nRelations) {
			return E_POINTER;
		}
		*nRelations = (m_state->label_hwnd != nullptr) ? 1 : 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_relation(
		long relationIndex, IA2RelationIface **relation
	) override {
		if (!relation) {
			return E_POINTER;
		}
		*relation = nullptr;
		if (relationIndex != 0 || m_state->label_hwnd == nullptr) {
			return E_INVALIDARG;
		}
		*relation = new CustomIA2Relation(m_state->label_hwnd);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_relations(
		long maxRelations, IA2RelationIface **relations, long *nRelations
	) override {
		if (!relations || !nRelations) {
			return E_POINTER;
		}
		*nRelations = 0;
		if (maxRelations < 1 || m_state->label_hwnd == nullptr) {
			return S_OK;
		}
		relations[0] = new CustomIA2Relation(m_state->label_hwnd);
		*nRelations = 1;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE role(long *role) override {
		if (!role) {
			return E_POINTER;
		}
		*role = (m_state->mode == IA2Mode::SimpleChildren) ? ROLE_SYSTEM_LIST : 1011 /* IA2_ROLE_TEXT_FRAME */;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE scrollTo(long) override { return S_OK; }
	HRESULT STDMETHODCALLTYPE scrollToPoint(long, long, long) override { return S_OK; }
	HRESULT STDMETHODCALLTYPE get_groupPosition(
		long *groupLevel, long *similarItemsInGroup, long *positionInGroup
	) override {
		if (groupLevel) {
			*groupLevel = 1;
		}
		if (similarItemsInGroup) {
			*similarItemsInGroup = 1;
		}
		if (positionInGroup) {
			*positionInGroup = 1;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_states(long *states) override {
		if (!states) {
			return E_POINTER;
		}
		*states = 0x200 /* IA2_STATE_EDITABLE */ | 0x4000 /* IA2_STATE_SINGLE_LINE */;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_extendedRole(BSTR *extendedRole) override {
		if (!extendedRole) {
			return E_POINTER;
		}
		*extendedRole = SysAllocString(L"custom-ia2-editor");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_localizedExtendedRole(BSTR *localizedExtendedRole) override {
		if (!localizedExtendedRole) {
			return E_POINTER;
		}
		*localizedExtendedRole = SysAllocString(L"custom IA2 editor");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_nExtendedStates(long *nExtendedStates) override {
		if (!nExtendedStates) {
			return E_POINTER;
		}
		*nExtendedStates = 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_extendedStates(long, BSTR **, long *n) override {
		if (n) {
			*n = 0;
		}
		return S_FALSE;
	}
	HRESULT STDMETHODCALLTYPE get_localizedExtendedStates(long, BSTR **, long *n) override {
		if (n) {
			*n = 0;
		}
		return S_FALSE;
	}
	HRESULT STDMETHODCALLTYPE get_uniqueID(long *uniqueID) override {
		if (!uniqueID) {
			return E_POINTER;
		}
		*uniqueID = 42020;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_windowHandle(HWND *windowHandle) override {
		if (!windowHandle) {
			return E_POINTER;
		}
		*windowHandle = m_state->hwnd;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_indexInParent(long *indexInParent) override {
		if (!indexInParent) {
			return E_POINTER;
		}
		*indexInParent = 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_locale(IA2Locale *locale) override {
		if (!locale) {
			return E_POINTER;
		}
		locale->language = SysAllocString(L"en");
		locale->country = SysAllocString(L"US");
		locale->variant = SysAllocString(L"");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_attributes(BSTR *attributes) override {
		if (!attributes) {
			return E_POINTER;
		}
		*attributes = nullptr;
		if (m_state->mode == IA2Mode::NotImpl) {
			return E_NOTIMPL;
		}
		*attributes = SysAllocString(L"display:block;tag:div;ia2-test:1;");
		return S_OK;
	}

	// IAccessible2_2
	HRESULT STDMETHODCALLTYPE get_attribute(BSTR name, VARIANT *attribute) override {
		if (!attribute) {
			return E_POINTER;
		}
		VariantInit(attribute);
		if (m_state->mode == IA2Mode::NotImpl) {
			return E_NOTIMPL;
		}
		if (name && wcscmp(name, L"ia2-test") == 0) {
			attribute->vt = VT_BSTR;
			attribute->bstrVal = SysAllocString(L"1");
			return S_OK;
		}
		return S_FALSE;
	}
	HRESULT STDMETHODCALLTYPE get_accessibleWithCaret(
		IUnknown **accessible, long *caretOffset
	) override {
		if (!accessible || !caretOffset) {
			return E_POINTER;
		}
		*accessible = static_cast<IAccessible2_2Iface *>(this);
		AddRef();
		*caretOffset = m_state->caret;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_relationTargetsOfType(
		BSTR type, long maxTargets, IUnknown ***targets, long *nTargets
	) override {
		if (!targets || !nTargets) {
			return E_POINTER;
		}
		*targets = nullptr;
		*nTargets = 0;
		if (!type || wcscmp(type, L"labelledBy") != 0 || maxTargets == 0 ||
		    m_state->label_hwnd == nullptr) {
			return S_FALSE;
		}
		IAccessible *acc = nullptr;
		HRESULT hr = AccessibleObjectFromWindow(
			m_state->label_hwnd, OBJID_CLIENT, IID_IAccessible, reinterpret_cast<void **>(&acc)
		);
		if (FAILED(hr) || !acc) {
			return S_FALSE;
		}
		auto **arr = static_cast<IUnknown **>(CoTaskMemAlloc(sizeof(IUnknown *)));
		arr[0] = acc;
		*targets = arr;
		*nTargets = 1;
		return S_OK;
	}

private:
	std::atomic<LONG> m_ref;
	IA2SharedState *m_state;
};

struct AppState {
	HINSTANCE hinst = nullptr;
	HWND main_hwnd = nullptr;
	HWND button = nullptr;
	HWND checkbox = nullptr;
	HWND radio_small = nullptr;
	HWND radio_medium = nullptr;
	HWND radio_large = nullptr;
	HWND static_name = nullptr;
	HWND edit_name = nullptr;
	HWND edit_multi = nullptr;
	HWND edit_pass = nullptr;
	HWND richedit = nullptr;
	HWND listbox = nullptr;
	HWND combobox = nullptr;
	HWND tabctrl = nullptr;
	HWND treeview = nullptr;
	HWND listview = nullptr;
	HWND trackbar = nullptr;
	HWND updown_buddy = nullptr;
	HWND updown = nullptr;
	HWND statusbar = nullptr;
	HWND ia2_hwnd = nullptr;
	HWND last_focus = nullptr;

	IA2SharedState ia2_state;
	std::wstring modal_result;
	int click_count = 0;
};

static AppState g_app;

static void populate_listbox_default(HWND lb) {
	SendMessageW(lb, LB_RESETCONTENT, 0, 0);
	SendMessageW(lb, LB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"Apples"));
	SendMessageW(lb, LB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"Pears"));
	SendMessageW(lb, LB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"Plums"));
	SendMessageW(lb, LB_SETCURSEL, 0, 0);
}

static void populate_listbox_2000(HWND lb) {
	SendMessageW(lb, LB_RESETCONTENT, 0, 0);
	SendMessageW(lb, LB_INITSTORAGE, 2000, 2000 * 24);
	wchar_t buf[32];
	for (int i = 0; i < 2000; ++i) {
		wsprintfW(buf, L"Item %04d", i);
		SendMessageW(lb, LB_ADDSTRING, 0, reinterpret_cast<LPARAM>(buf));
	}
	SendMessageW(lb, LB_SETCURSEL, 0, 0);
}

static void setup_richedit(HWND re) {
	const std::wstring text =
		L"Bold Normal Italic Red za\u017c\u00f3\u0142\u0107 g\u0119\u015bl\u0105 ja\u017a\u0144 "
		L"\u4e2d\u6587 \u65e5\u672c\u8a9e \U0001f600";
	SetWindowTextW(re, text.c_str());

	auto apply_fmt = [&](LONG start, LONG end, DWORD mask, DWORD effects, COLORREF color) {
		CHARRANGE cr{start, end};
		SendMessageW(re, EM_EXSETSEL, 0, reinterpret_cast<LPARAM>(&cr));
		CHARFORMAT2W cf{};
		cf.cbSize = sizeof(cf);
		cf.dwMask = mask;
		cf.dwEffects = effects;
		cf.crTextColor = color;
		SendMessageW(re, EM_SETCHARFORMAT, SCF_SELECTION, reinterpret_cast<LPARAM>(&cf));
	};
	apply_fmt(0, 4, CFM_BOLD, CFE_BOLD, 0);
	apply_fmt(12, 18, CFM_ITALIC, CFE_ITALIC, 0);
	apply_fmt(19, 22, CFM_COLOR, 0, RGB(200, 0, 0));

	CHARRANGE end_cr{0, 0};
	SendMessageW(re, EM_EXSETSEL, 0, reinterpret_cast<LPARAM>(&end_cr));

	// Probe ITextDocument via EM_GETOLEINTERFACE to keep TOM path active when supported.
	IUnknown *ole = nullptr;
	if (SendMessageW(re, EM_GETOLEINTERFACE, 0, reinterpret_cast<LPARAM>(&ole)) && ole) {
		ITextDocument *doc = nullptr;
		if (SUCCEEDED(ole->QueryInterface(kIID_ITextDocument, reinterpret_cast<void **>(&doc))) && doc) {
			doc->Release();
		}
		ole->Release();
	}
}

static INT_PTR CALLBACK modal_dlg_proc(HWND dlg, UINT msg, WPARAM wParam, LPARAM lParam) {
	(void)lParam;
	switch (msg) {
		case WM_INITDIALOG:
			SetDlgItemTextW(dlg, kIdModalEdit, L"Modal input");
			SetFocus(GetDlgItem(dlg, kIdModalEdit));
			return FALSE;
		case WM_COMMAND:
			switch (LOWORD(wParam)) {
				case IDOK: {
					wchar_t buf[256] = {};
					GetDlgItemTextW(dlg, kIdModalEdit, buf, 255);
					g_app.modal_result = buf;
					EndDialog(dlg, IDOK);
					return TRUE;
				}
				case IDCANCEL:
					EndDialog(dlg, IDCANCEL);
					return TRUE;
			}
			break;
	}
	return FALSE;
}

static void show_in_memory_modal_dialog(HWND owner) {
	// Align on 4-byte boundary for DLGTEMPLATE + DLGITEMTEMPLATE in memory.
	std::vector<BYTE> buf(4096, 0);
	size_t off = 0;
	auto align4 = [&]() { off = (off + 3) & ~static_cast<size_t>(3); };
	auto push_word = [&](WORD w) {
		memcpy(buf.data() + off, &w, sizeof(w));
		off += sizeof(w);
	};
	auto push_wstr = [&](const wchar_t *s) {
		size_t bytes = (wcslen(s) + 1) * sizeof(wchar_t);
		memcpy(buf.data() + off, s, bytes);
		off += bytes;
	};
	auto push_dlg_item = [&](DWORD style, short x, short y, short cx, short cy, WORD id, WORD cls_atom, const wchar_t *text) {
		align4();
		DLGITEMTEMPLATE item{};
		item.style = style | WS_CHILD | WS_VISIBLE;
		item.x = x;
		item.y = y;
		item.cx = cx;
		item.cy = cy;
		item.id = id;
		memcpy(buf.data() + off, &item, sizeof(item));
		off += sizeof(item);
		push_word(0xFFFF);
		push_word(cls_atom);
		push_wstr(text);
		push_word(0);  // extra data length
	};

	DLGTEMPLATE tpl{};
	tpl.style = WS_POPUP | WS_CAPTION | WS_SYSMENU | DS_MODALFRAME | WS_VISIBLE;
	tpl.cdit = 4;
	tpl.x = 20;
	tpl.y = 20;
	tpl.cx = 180;
	tpl.cy = 80;
	memcpy(buf.data() + off, &tpl, sizeof(tpl));
	off += sizeof(tpl);
	push_word(0);  // menu
	push_word(0);  // class
	push_wstr(L"Win32 Modal Settings");

	push_dlg_item(SS_LEFT, 8, 8, 160, 12, 3000, 0x0082 /* Static */, L"Enter value:");
	push_dlg_item(WS_BORDER | WS_TABSTOP | ES_AUTOHSCROLL, 8, 24, 160, 14, kIdModalEdit, 0x0081 /* Edit */, L"");
	push_dlg_item(BS_DEFPUSHBUTTON | WS_TABSTOP, 36, 52, 48, 14, IDOK, 0x0080 /* Button */, L"OK");
	push_dlg_item(BS_PUSHBUTTON | WS_TABSTOP, 96, 52, 48, 14, IDCANCEL, 0x0080 /* Button */, L"Cancel");

	DialogBoxIndirectParamW(
		g_app.hinst,
		reinterpret_cast<LPCDLGTEMPLATEW>(buf.data()),
		owner,
		modal_dlg_proc,
		0
	);
}

static LRESULT CALLBACK ia2_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
	switch (msg) {
		case WM_GETOBJECT:
			if (static_cast<LONG>(lParam) == OBJID_CLIENT) {
				auto *obj = new CustomIA2Object(&g_app.ia2_state);
				LRESULT lr = LresultFromObject(IID_IAccessible, wParam, static_cast<IAccessible *>(obj));
				obj->Release();
				return lr;
			}
			break;
		case WM_SETFOCUS:
			g_app.ia2_state.focused = true;
			NotifyWinEvent(EVENT_OBJECT_FOCUS, hwnd, OBJID_CLIENT, CHILDID_SELF);
			InvalidateRect(hwnd, nullptr, TRUE);
			return 0;
		case WM_KILLFOCUS:
			g_app.ia2_state.focused = false;
			InvalidateRect(hwnd, nullptr, TRUE);
			return 0;
		case WM_GETDLGCODE:
			return DLGC_WANTCHARS | DLGC_WANTARROWS;
		case WM_PAINT: {
			PAINTSTRUCT ps{};
			HDC hdc = BeginPaint(hwnd, &ps);
			RECT rc{};
			GetClientRect(hwnd, &rc);
			FillRect(hdc, &rc, reinterpret_cast<HBRUSH>(COLOR_WINDOW + 1));
			FrameRect(hdc, &rc, GetSysColorBrush(g_app.ia2_state.focused ? COLOR_HIGHLIGHT : COLOR_WINDOWFRAME));
			DrawTextW(hdc, g_app.ia2_state.text.c_str(), -1, &rc, DT_LEFT | DT_VCENTER | DT_SINGLELINE);
			EndPaint(hwnd, &ps);
			return 0;
		}
	}
	return DefWindowProcW(hwnd, msg, wParam, lParam);
}

static HWND resolve_target_hwnd(const std::string &target) {
	if (target == "button" || target == "2001") return g_app.button;
	if (target == "checkbox" || target == "2002") return g_app.checkbox;
	if (target == "radio1" || target == "small" || target == "2003") return g_app.radio_small;
	if (target == "radio2" || target == "medium" || target == "2004") return g_app.radio_medium;
	if (target == "radio3" || target == "large" || target == "2005") return g_app.radio_large;
	if (target == "edit" || target == "name" || target == "2007") return g_app.edit_name;
	if (target == "multiline" || target == "2008") return g_app.edit_multi;
	if (target == "password" || target == "2009") return g_app.edit_pass;
	if (target == "richedit" || target == "2010") return g_app.richedit;
	if (target == "listbox" || target == "2011") return g_app.listbox;
	if (target == "combobox" || target == "2012") return g_app.combobox;
	if (target == "tab" || target == "2013") return g_app.tabctrl;
	if (target == "treeview" || target == "2014") return g_app.treeview;
	if (target == "listview" || target == "2015") return g_app.listview;
	if (target == "trackbar" || target == "2016") return g_app.trackbar;
	if (target == "updown" || target == "2017") return g_app.updown_buddy;
	if (target == "ia2" || target == "2020") return g_app.ia2_hwnd;
	return nullptr;
}

static const std::string &handle_stdin_command(const std::string &line, bool &quit_flag, void *ctx) {
	(void)ctx;
	static std::string reply;
	std::string cmd;
	std::string arg;
	e2e::split_command(line, cmd, arg);

	if (cmd == "ping") {
		reply = "OK";
	} else if (cmd == "is_foreground") {
		reply = (GetForegroundWindow() == g_app.main_hwnd) ? "OK 1" : "OK 0";
	} else if (cmd == "focus") {
		HWND target = resolve_target_hwnd(arg);
		if (!target) {
			reply = "ERR unknown_target " + arg;
		} else {
			g_app.last_focus = target;
			SetFocus(target);
			reply = "OK";
		}
	} else if (cmd == "churn") {
		int count = arg.empty() ? 50 : std::clamp(atoi(arg.c_str()), 1, 2000);
		for (int i = 0; i < count; ++i) {
			wchar_t buf[64];
			wsprintfW(buf, L"Churn %d", i);
			SetWindowTextW(g_app.button, buf);
			NotifyWinEvent(EVENT_OBJECT_NAMECHANGE, g_app.button, OBJID_CLIENT, CHILDID_SELF);
			NotifyWinEvent(EVENT_OBJECT_STATECHANGE, g_app.checkbox, OBJID_CLIENT, CHILDID_SELF);
		}
		SetWindowTextW(g_app.button, L"Push me");
		reply = "OK";
	} else if (cmd == "hung") {
		DWORD ms = arg.empty() ? 5000 : static_cast<DWORD>(std::clamp(atoi(arg.c_str()), 50, 30000));
		PostMessageW(g_app.main_hwnd, kWmAppHung, static_cast<WPARAM>(ms), 0);
		reply = "OK";
	} else if (cmd == "alert") {
		std::wstring text = arg.empty() ? L"System Alert Message" : e2e::utf8_to_wide(arg);
		SendMessageW(g_app.statusbar, SB_SETTEXTW, 0, reinterpret_cast<LPARAM>(text.c_str()));
		NotifyWinEvent(EVENT_SYSTEM_ALERT, g_app.main_hwnd, OBJID_CLIENT, CHILDID_SELF);
		NotifyWinEvent(EVENT_OBJECT_LIVEREGIONCHANGED, g_app.statusbar, OBJID_CLIENT, CHILDID_SELF);
		reply = "OK";
	} else if (cmd == "2000-items") {
		populate_listbox_2000(g_app.listbox);
		reply = "OK";
	} else if (cmd == "empty-list") {
		SendMessageW(g_app.listbox, LB_RESETCONTENT, 0, 0);
		reply = "OK";
	} else if (cmd == "default-list") {
		populate_listbox_default(g_app.listbox);
		reply = "OK";
	} else if (cmd == "modal") {
		PostMessageW(g_app.main_hwnd, kWmAppModal, 0, 0);
		reply = "OK";
	} else if (cmd == "ia2-mode") {
		if (arg == "normal") g_app.ia2_state.mode = IA2Mode::Normal;
		else if (arg == "notimpl") g_app.ia2_state.mode = IA2Mode::NotImpl;
		else if (arg == "cjk") g_app.ia2_state.mode = IA2Mode::Cjk;
		else if (arg == "rtl") g_app.ia2_state.mode = IA2Mode::Rtl;
		else if (arg == "10kb") g_app.ia2_state.mode = IA2Mode::TenKb;
		else if (arg == "simple_children") g_app.ia2_state.mode = IA2Mode::SimpleChildren;
		else {
			reply = "ERR unknown_ia2_mode " + arg;
			return reply;
		}
		NotifyWinEvent(EVENT_OBJECT_NAMECHANGE, g_app.ia2_hwnd, OBJID_CLIENT, CHILDID_SELF);
		InvalidateRect(g_app.ia2_hwnd, nullptr, TRUE);
		reply = "OK";
	} else if (cmd == "quit") {
		quit_flag = true;
		reply = "OK";
	} else {
		reply = "ERR unknown_command " + cmd;
	}
	return reply;
}

static LRESULT CALLBACK main_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
	switch (msg) {
		case WM_CREATE: {
			HINSTANCE hi = g_app.hinst;
			g_app.button = CreateWindowExW(
				0, L"BUTTON", L"Push me",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
				12, 12, 100, 26, hwnd, reinterpret_cast<HMENU>(kIdButton), hi, nullptr
			);
			g_app.last_focus = g_app.button;
			g_app.checkbox = CreateWindowExW(
				0, L"BUTTON", L"Enable sound",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_AUTOCHECKBOX,
				124, 12, 130, 26, hwnd, reinterpret_cast<HMENU>(kIdCheckbox), hi, nullptr
			);
			CreateWindowExW(
				0, L"BUTTON", L"Size",
				WS_CHILD | WS_VISIBLE | BS_GROUPBOX,
				12, 46, 260, 48, hwnd, nullptr, hi, nullptr
			);
			g_app.radio_small = CreateWindowExW(
				0, L"BUTTON", L"Small",
				WS_CHILD | WS_VISIBLE | WS_GROUP | WS_TABSTOP | BS_AUTORADIOBUTTON,
				20, 64, 70, 22, hwnd, reinterpret_cast<HMENU>(kIdRadioSmall), hi, nullptr
			);
			g_app.radio_medium = CreateWindowExW(
				0, L"BUTTON", L"Medium",
				WS_CHILD | WS_VISIBLE | BS_AUTORADIOBUTTON,
				96, 64, 80, 22, hwnd, reinterpret_cast<HMENU>(kIdRadioMedium), hi, nullptr
			);
			g_app.radio_large = CreateWindowExW(
				0, L"BUTTON", L"Large",
				WS_CHILD | WS_VISIBLE | BS_AUTORADIOBUTTON,
				182, 64, 76, 22, hwnd, reinterpret_cast<HMENU>(kIdRadioLarge), hi, nullptr
			);
			SendMessageW(g_app.radio_small, BM_SETCHECK, BST_CHECKED, 0);

			g_app.static_name = CreateWindowExW(
				0, L"STATIC", L"&Name:",
				WS_CHILD | WS_VISIBLE,
				12, 104, 60, 22, hwnd, reinterpret_cast<HMENU>(kIdStaticName), hi, nullptr
			);
			g_app.edit_name = CreateWindowExW(
				WS_EX_CLIENTEDGE, L"EDIT", L"Alice",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_AUTOHSCROLL,
				76, 102, 196, 24, hwnd, reinterpret_cast<HMENU>(kIdEditName), hi, nullptr
			);
			g_app.edit_multi = CreateWindowExW(
				WS_EX_CLIENTEDGE, L"EDIT", L"Line one\r\nLine two\r\nLine three",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP | WS_VSCROLL | ES_MULTILINE | ES_AUTOVSCROLL,
				12, 134, 260, 62, hwnd, reinterpret_cast<HMENU>(kIdEditMulti), hi, nullptr
			);
			g_app.edit_pass = CreateWindowExW(
				WS_EX_CLIENTEDGE, L"EDIT", L"SecretPass99",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_PASSWORD | ES_AUTOHSCROLL,
				12, 204, 260, 24, hwnd, reinterpret_cast<HMENU>(kIdEditPass), hi, nullptr
			);
			g_app.richedit = CreateWindowExW(
				WS_EX_CLIENTEDGE, MSFTEDIT_CLASS, L"",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP | WS_VSCROLL | ES_MULTILINE | ES_AUTOVSCROLL,
				12, 236, 260, 72, hwnd, reinterpret_cast<HMENU>(kIdRichEdit), hi, nullptr
			);
			setup_richedit(g_app.richedit);

			g_app.listbox = CreateWindowExW(
				WS_EX_CLIENTEDGE, L"LISTBOX", L"",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP | WS_VSCROLL | LBS_NOTIFY | LBS_NOINTEGRALHEIGHT,
				284, 12, 160, 88, hwnd, reinterpret_cast<HMENU>(kIdListBox), hi, nullptr
			);
			populate_listbox_default(g_app.listbox);

			g_app.combobox = CreateWindowExW(
				0, L"COMBOBOX", L"",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP | WS_VSCROLL | CBS_DROPDOWNLIST,
				284, 108, 160, 120, hwnd, reinterpret_cast<HMENU>(kIdComboBox), hi, nullptr
			);
			SendMessageW(g_app.combobox, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"Red"));
			SendMessageW(g_app.combobox, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"Green"));
			SendMessageW(g_app.combobox, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"Blue"));
			SendMessageW(g_app.combobox, CB_SETCURSEL, 0, 0);

			g_app.tabctrl = CreateWindowExW(
				0, WC_TABCONTROLW, L"",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP,
				284, 140, 240, 44, hwnd, reinterpret_cast<HMENU>(kIdTabCtrl), hi, nullptr
			);
			TCITEMW tie{};
			tie.mask = TCIF_TEXT;
			wchar_t tab1[] = L"General";
			tie.pszText = tab1;
			SendMessageW(g_app.tabctrl, TCM_INSERTITEMW, 0, reinterpret_cast<LPARAM>(&tie));
			wchar_t tab2[] = L"Advanced";
			tie.pszText = tab2;
			SendMessageW(g_app.tabctrl, TCM_INSERTITEMW, 1, reinterpret_cast<LPARAM>(&tie));
			SendMessageW(g_app.tabctrl, TCM_SETCURSEL, 0, 0);

			g_app.treeview = CreateWindowExW(
				WS_EX_CLIENTEDGE, WC_TREEVIEWW, L"",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP | TVS_HASBUTTONS | TVS_HASLINES | TVS_LINESATROOT,
				284, 192, 240, 116, hwnd, reinterpret_cast<HMENU>(kIdTreeView), hi, nullptr
			);
			auto add_tv = [&](HTREEITEM parent, const wchar_t *text) -> HTREEITEM {
				TVINSERTSTRUCTW tvis{};
				tvis.hParent = parent;
				tvis.hInsertAfter = TVI_LAST;
				tvis.item.mask = TVIF_TEXT;
				tvis.item.pszText = const_cast<LPWSTR>(text);
				return reinterpret_cast<HTREEITEM>(
					SendMessageW(g_app.treeview, TVM_INSERTITEMW, 0, reinterpret_cast<LPARAM>(&tvis))
				);
			};
			HTREEITEM folder_a = add_tv(TVI_ROOT, L"Folder A");
			HTREEITEM file_a1 = add_tv(folder_a, L"File A1");
			add_tv(folder_a, L"File A2");
			HTREEITEM folder_b = add_tv(TVI_ROOT, L"Folder B");
			add_tv(folder_b, L"File B1");
			SendMessageW(g_app.treeview, TVM_EXPAND, TVE_EXPAND, reinterpret_cast<LPARAM>(folder_a));
			SendMessageW(g_app.treeview, TVM_SELECTITEM, TVGN_CARET, reinterpret_cast<LPARAM>(file_a1));

			g_app.listview = CreateWindowExW(
				WS_EX_CLIENTEDGE, WC_LISTVIEWW, L"",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP | LVS_REPORT | LVS_SINGLESEL,
				536, 12, 230, 140, hwnd, reinterpret_cast<HMENU>(kIdListView), hi, nullptr
			);
			LVCOLUMNW lvc{};
			lvc.mask = LVCF_TEXT | LVCF_WIDTH;
			wchar_t col1[] = L"Name";
			lvc.pszText = col1;
			lvc.cx = 120;
			SendMessageW(g_app.listview, LVM_INSERTCOLUMNW, 0, reinterpret_cast<LPARAM>(&lvc));
			wchar_t col2[] = L"Value";
			lvc.pszText = col2;
			lvc.cx = 90;
			SendMessageW(g_app.listview, LVM_INSERTCOLUMNW, 1, reinterpret_cast<LPARAM>(&lvc));
			const wchar_t *lv_rows[3][2] = {{L"Alpha", L"1"}, {L"Beta", L"2"}, {L"Gamma", L"3"}};
			for (int r = 0; r < 3; ++r) {
				LVITEMW lvi{};
				lvi.mask = LVIF_TEXT;
				lvi.iItem = r;
				lvi.pszText = const_cast<LPWSTR>(lv_rows[r][0]);
				SendMessageW(g_app.listview, LVM_INSERTITEMW, 0, reinterpret_cast<LPARAM>(&lvi));
				LVITEMW sub{};
				sub.iSubItem = 1;
				sub.pszText = const_cast<LPWSTR>(lv_rows[r][1]);
				SendMessageW(g_app.listview, LVM_SETITEMTEXTW, r, reinterpret_cast<LPARAM>(&sub));
			}
			LVITEMW sel{};
			sel.stateMask = LVIS_FOCUSED | LVIS_SELECTED;
			sel.state = LVIS_FOCUSED | LVIS_SELECTED;
			SendMessageW(g_app.listview, LVM_SETITEMSTATE, 0, reinterpret_cast<LPARAM>(&sel));

			g_app.trackbar = CreateWindowExW(
				0, TRACKBAR_CLASSW, L"Volume",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP | TBS_AUTOTICKS,
				536, 162, 230, 32, hwnd, reinterpret_cast<HMENU>(kIdTrackbar), hi, nullptr
			);
			SendMessageW(g_app.trackbar, TBM_SETRANGE, TRUE, MAKELPARAM(0, 100));
			SendMessageW(g_app.trackbar, TBM_SETPOS, TRUE, 50);

			g_app.updown_buddy = CreateWindowExW(
				WS_EX_CLIENTEDGE, L"EDIT", L"10",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_NUMBER,
				536, 204, 100, 24, hwnd, reinterpret_cast<HMENU>(kIdUpDownBuddy), hi, nullptr
			);
			g_app.updown = CreateWindowExW(
				0, UPDOWN_CLASSW, L"",
				WS_CHILD | WS_VISIBLE | UDS_SETBUDDYINT | UDS_ALIGNRIGHT | UDS_AUTOBUDDY | UDS_ARROWKEYS,
				0, 0, 0, 0, hwnd, reinterpret_cast<HMENU>(kIdUpDown), hi, nullptr
			);
			SendMessageW(g_app.updown, UDM_SETBUDDY, reinterpret_cast<WPARAM>(g_app.updown_buddy), 0);
			SendMessageW(g_app.updown, UDM_SETRANGE32, 0, 99);
			SendMessageW(g_app.updown, UDM_SETPOS32, 0, 10);

			g_app.ia2_state.label_hwnd = g_app.static_name;
			g_app.ia2_hwnd = CreateWindowExW(
				0, L"E2E_IA2_WIDGET", L"",
				WS_CHILD | WS_VISIBLE | WS_TABSTOP,
				536, 240, 230, 68, hwnd, reinterpret_cast<HMENU>(kIdIA2Widget), hi, nullptr
			);
			g_app.ia2_state.hwnd = g_app.ia2_hwnd;

			g_app.statusbar = CreateWindowExW(
				0, STATUSCLASSNAMEW, L"",
				WS_CHILD | WS_VISIBLE,
				0, 0, 0, 0, hwnd, reinterpret_cast<HMENU>(kIdStatusBar), hi, nullptr
			);
			int parts[2] = {300, -1};
			SendMessageW(g_app.statusbar, SB_SETPARTS, 2, reinterpret_cast<LPARAM>(parts));
			SendMessageW(g_app.statusbar, SB_SETTEXTW, 0, reinterpret_cast<LPARAM>(L"Ready"));
			SendMessageW(g_app.statusbar, SB_SETTEXTW, 1, reinterpret_cast<LPARAM>(L"Line 1"));
			return 0;
		}
		case WM_ACTIVATE:
			if (LOWORD(wParam) == WA_INACTIVE) {
				HWND cur = GetFocus();
				if (cur && IsWindow(cur) && IsChild(hwnd, cur)) {
					g_app.last_focus = cur;
				}
			} else {
				HWND target = (g_app.last_focus && IsWindow(g_app.last_focus) && IsChild(hwnd, g_app.last_focus))
					? g_app.last_focus
					: g_app.button;
				if (target && IsWindow(target) && GetFocus() != target) {
					SetFocus(target);
				}
			}
			return 0;
		case WM_SETFOCUS: {
			HWND target = (g_app.last_focus && IsWindow(g_app.last_focus) && IsChild(hwnd, g_app.last_focus))
				? g_app.last_focus
				: g_app.button;
			if (target && IsWindow(target)) {
				SetFocus(target);
				return 0;
			}
			break;
		}
		case WM_SIZE:
			if (g_app.statusbar) {
				SendMessageW(g_app.statusbar, WM_SIZE, 0, 0);
			}
			return 0;
		case WM_COMMAND:
			switch (LOWORD(wParam)) {
				case kIdButton:
					++g_app.click_count;
					SendMessageW(g_app.statusbar, SB_SETTEXTW, 0, reinterpret_cast<LPARAM>(L"Button clicked"));
					return 0;
				case kIdEditAlert:
					NotifyWinEvent(EVENT_SYSTEM_ALERT, hwnd, OBJID_CLIENT, CHILDID_SELF);
					return 0;
				case kIdEditModal:
					show_in_memory_modal_dialog(hwnd);
					return 0;
				case kIdFileExit:
					PostQuitMessage(0);
					return 0;
			}
			break;
		case E2E_WM_APP_CMD:
			e2e::StdinHarness::handle_wm_cmd(lParam, handle_stdin_command, nullptr);
			return 0;
		case kWmAppModal:
			show_in_memory_modal_dialog(hwnd);
			return 0;
		case kWmAppHung:
			Sleep(static_cast<DWORD>(wParam));
			return 0;
		case WM_DESTROY:
			PostQuitMessage(0);
			return 0;
	}
	return DefWindowProcW(hwnd, msg, wParam, lParam);
}

static void parse_args(int argc, wchar_t **argv) {
	for (int i = 1; i < argc; ++i) {
		if (wcscmp(argv[i], L"--ia2-mode") == 0 && i + 1 < argc) {
			const wchar_t *m = argv[++i];
			if (wcscmp(m, L"notimpl") == 0) g_app.ia2_state.mode = IA2Mode::NotImpl;
			else if (wcscmp(m, L"cjk") == 0) g_app.ia2_state.mode = IA2Mode::Cjk;
			else if (wcscmp(m, L"rtl") == 0) g_app.ia2_state.mode = IA2Mode::Rtl;
			else if (wcscmp(m, L"10kb") == 0) g_app.ia2_state.mode = IA2Mode::TenKb;
			else if (wcscmp(m, L"simple_children") == 0) g_app.ia2_state.mode = IA2Mode::SimpleChildren;
		}
	}
}

int wmain(int argc, wchar_t **argv) {
	e2e::init_stdio();
	parse_args(argc, argv);

	CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
	INITCOMMONCONTROLSEX icc{sizeof(icc), ICC_WIN95_CLASSES | ICC_TAB_CLASSES | ICC_LISTVIEW_CLASSES | ICC_TREEVIEW_CLASSES | ICC_BAR_CLASSES | ICC_UPDOWN_CLASS};
	InitCommonControlsEx(&icc);
	LoadLibraryW(L"msftedit.dll");

	g_app.hinst = GetModuleHandleW(nullptr);

	WNDCLASSEXW ia2_wc{};
	ia2_wc.cbSize = sizeof(ia2_wc);
	ia2_wc.lpfnWndProc = ia2_wnd_proc;
	ia2_wc.hInstance = g_app.hinst;
	ia2_wc.lpszClassName = L"E2E_IA2_WIDGET";
	ia2_wc.hCursor = LoadCursorW(nullptr, IDC_IBEAM);
	RegisterClassExW(&ia2_wc);

	WNDCLASSEXW main_wc{};
	main_wc.cbSize = sizeof(main_wc);
	main_wc.lpfnWndProc = main_wnd_proc;
	main_wc.hInstance = g_app.hinst;
	main_wc.lpszClassName = L"E2E_WIN32_MSAA";
	main_wc.hbrBackground = reinterpret_cast<HBRUSH>(COLOR_BTNFACE + 1);
	main_wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
	RegisterClassExW(&main_wc);

	HMENU menubar = CreateMenu();
	HMENU file_menu = CreatePopupMenu();
	AppendMenuW(file_menu, MF_STRING, kIdFileOpen, L"&Open");
	AppendMenuW(file_menu, MF_STRING, kIdFileExit, L"E&xit");
	AppendMenuW(menubar, MF_POPUP, reinterpret_cast<UINT_PTR>(file_menu), L"&File");

	HMENU edit_menu = CreatePopupMenu();
	AppendMenuW(edit_menu, MF_STRING, kIdEditAlert, L"&Alert");
	AppendMenuW(edit_menu, MF_STRING, kIdEditModal, L"&Modal Dialog");
	AppendMenuW(menubar, MF_POPUP, reinterpret_cast<UINT_PTR>(edit_menu), L"&Edit");

	g_app.main_hwnd = CreateWindowExW(
		0, L"E2E_WIN32_MSAA", L"Win32 MSAA Test App",
		WS_OVERLAPPEDWINDOW,
		CW_USEDEFAULT, CW_USEDEFAULT, 800, 420,
		nullptr, menubar, g_app.hinst, nullptr
	);
	ShowWindow(g_app.main_hwnd, SW_SHOW);
	UpdateWindow(g_app.main_hwnd);
	SetFocus(g_app.button);

	e2e::StdinHarness harness(g_app.main_hwnd);
	harness.start();
	e2e::emit_ready(g_app.main_hwnd);

	MSG msg{};
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		if (!IsDialogMessageW(g_app.main_hwnd, &msg)) {
			TranslateMessage(&msg);
			DispatchMessageW(&msg);
		}
	}

	CoUninitialize();
	return 0;
}
