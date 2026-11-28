#include "common.h"

#include <ole2.h>
#include <uiautomation.h>

#include <algorithm>
#include <atomic>
#include <cwctype>
#include <map>
#include <memory>
#include <string>
#include <vector>

#ifndef UIA_DocumentControlTypeId
#define UIA_DocumentControlTypeId 50030
#endif
#ifndef UIA_GroupControlTypeId
#define UIA_GroupControlTypeId 50026
#endif
#ifndef UIA_PaneControlTypeId
#define UIA_PaneControlTypeId 50033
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
#ifndef UIA_PositionInSetPropertyId
#define UIA_PositionInSetPropertyId 30152
#endif
#ifndef UIA_SizeOfSetPropertyId
#define UIA_SizeOfSetPropertyId 30153
#endif
#ifndef UIA_LevelPropertyId
#define UIA_LevelPropertyId 30154
#endif
#ifndef UIA_LandmarkTypePropertyId
#define UIA_LandmarkTypePropertyId 30157
#endif
#ifndef UIA_LocalizedLandmarkTypePropertyId
#define UIA_LocalizedLandmarkTypePropertyId 30158
#endif
#ifndef UIA_HeadingLevelPropertyId
#define UIA_HeadingLevelPropertyId 30173
#endif
#ifndef HeadingLevel_None
#define HeadingLevel_None 80050
#endif
#ifndef HeadingLevel1
#define HeadingLevel1 80051
#endif
#ifndef HeadingLevel2
#define HeadingLevel2 80052
#endif
#ifndef HeadingLevel3
#define HeadingLevel3 80053
#endif
#ifndef UIA_CustomLandmarkTypeId
#define UIA_CustomLandmarkTypeId 80000
#endif
#ifndef UIA_FormLandmarkTypeId
#define UIA_FormLandmarkTypeId 80001
#endif
#ifndef UIA_MainLandmarkTypeId
#define UIA_MainLandmarkTypeId 80002
#endif
#ifndef UIA_NavigationLandmarkTypeId
#define UIA_NavigationLandmarkTypeId 80003
#endif
#ifndef UIA_SearchLandmarkTypeId
#define UIA_SearchLandmarkTypeId 80004
#endif
#ifndef UIA_StyleIdAttributeId
#define UIA_StyleIdAttributeId 40034
#endif
#ifndef StyleId_Normal
#define StyleId_Normal 70000
#endif
#ifndef StyleId_Heading1
#define StyleId_Heading1 70001
#endif
#ifndef StyleId_Heading2
#define StyleId_Heading2 70002
#endif
#ifndef StyleId_Heading3
#define StyleId_Heading3 70003
#endif
#ifndef UIA_CultureAttributeId
#define UIA_CultureAttributeId 40004
#endif
#ifndef UIA_FontWeightAttributeId
#define UIA_FontWeightAttributeId 40007
#endif
#ifndef UIA_ForegroundColorAttributeId
#define UIA_ForegroundColorAttributeId 40008
#endif
#ifndef UIA_IsItalicAttributeId
#define UIA_IsItalicAttributeId 40014
#endif
#ifndef UIA_IsReadOnlyAttributeId
#define UIA_IsReadOnlyAttributeId 40015
#endif
#ifndef UIA_LiveRegionChangedEventId
#define UIA_LiveRegionChangedEventId 20024
#endif
#ifndef UIA_AutomationFocusChangedEventId
#define UIA_AutomationFocusChangedEventId 20005
#endif
#ifndef UIA_Invoke_InvokedEventId
#define UIA_Invoke_InvokedEventId 20009
#endif
#ifndef UIA_Text_TextSelectionChangedEventId
#define UIA_Text_TextSelectionChangedEventId 20014
#endif
#ifndef UIA_Text_TextChangedEventId
#define UIA_Text_TextChangedEventId 20015
#endif

static inline bool is_high_surrogate(wchar_t c) { return c >= 0xD800 && c <= 0xDBFF; }
static inline bool is_low_surrogate(wchar_t c) { return c >= 0xDC00 && c <= 0xDFFF; }

static void disconnect_all_safe(const std::vector<IRawElementProviderSimple *> &providers) {
	using FnAll = HRESULT(WINAPI *)(void);
	HMODULE mod = GetModuleHandleW(L"uiautomationcore.dll");
	if (mod) {
		auto fn_all = reinterpret_cast<FnAll>(
			reinterpret_cast<void *>(GetProcAddress(mod, "UiaDisconnectAllProviders"))
		);
		if (fn_all) {
			fn_all();
			return;
		}
	}
	for (auto *p : providers) {
		if (p) {
			UiaDisconnectProvider(p);
		}
	}
}

enum class DocRole {
	Document,
	Landmark,
	Heading,
	Paragraph,
	Hyperlink,
	List,
	ListItem,
	DataTable,
	LayoutTable,
	HeaderCell,
	DataCell,
	Edit,
	CheckBox,
	ComboBox,
	Button,
	AppEmbed,
	LiveRegion,
};

struct DocNode;
class DocProvider;

struct DocNode {
	int id = 0;
	std::string key;
	DocRole role = DocRole::Paragraph;
	long control_type = UIA_TextControlTypeId;
	std::wstring name;
	std::wstring value;
	std::wstring aria_role;
	std::wstring aria_props;
	std::wstring localized_landmark;
	long landmark_type = 0;
	int heading_level = 0;  // 1..3
	long style_id = StyleId_Normal;
	long lcid = 0x0409;
	bool bold = false;
	bool italic = false;
	COLORREF fg_color = RGB(0, 0, 0);
	bool visited = false;
	bool focusable = false;
	bool read_only = true;
	bool is_table_pattern = false;
	ToggleState toggle_state = ToggleState_Off;
	ExpandCollapseState expand_state = ExpandCollapseState_Collapsed;
	int size_of_set = 0;
	int pos_in_set = 0;
	int row = 0;
	int col = 0;
	int row_span = 1;
	int col_span = 1;
	int row_count = 0;
	int col_count = 0;
	int live_setting = 0;
	int text_start = 0;
	int text_end = 0;
	RECT local_rc{16, 16, 700, 40};

	int parent_id = -1;
	std::vector<int> children;
	DocProvider *provider = nullptr;
	bool removed = false;
};

struct DocModel {
	HWND hwnd = nullptr;
	int root_id = 0;
	int focused_id = 0;
	int sel_start = 0;
	int sel_end = 0;
	std::wstring buffer;
	std::vector<std::unique_ptr<DocNode>> nodes;
	std::map<std::string, int> by_key;

	DocNode *get(int id) const {
		if (id < 0 || id >= static_cast<int>(nodes.size())) {
			return nullptr;
		}
		DocNode *n = nodes[static_cast<size_t>(id)].get();
		return (n && !n->removed) ? n : nullptr;
	}

	DocNode *find(const std::string &key_or_id) const {
		auto it = by_key.find(key_or_id);
		if (it != by_key.end()) {
			return get(it->second);
		}
		char *endp = nullptr;
		long n = strtol(key_or_id.c_str(), &endp, 10);
		if (endp && *endp == '\0' && n >= 0 && n < static_cast<long>(nodes.size())) {
			return get(static_cast<int>(n));
		}
		return nullptr;
	}

	const DocNode *tightest_at(int pos) const {
		const DocNode *best = get(root_id);
		int best_len = INT_MAX;
		for (const auto &n : nodes) {
			if (n->removed || n->id == root_id || n->text_end <= n->text_start) {
				continue;
			}
			if (pos >= n->text_start && pos <= n->text_end && (n->text_end - n->text_start) <= best_len) {
				best = n.get();
				best_len = n->text_end - n->text_start;
			}
		}
		return best;
	}
};

static DocModel g_doc;

class DocTextRangeProvider;

class DocProvider :
	public IRawElementProviderSimple,
	public IRawElementProviderFragment,
	public IRawElementProviderFragmentRoot,
	public ITextProvider,
	public IInvokeProvider,
	public IToggleProvider,
	public IValueProvider,
	public IExpandCollapseProvider,
	public IGridProvider,
	public ITableProvider,
	public IGridItemProvider,
	public ITableItemProvider {
public:
	DocProvider(DocModel *model, int node_id)
		: m_ref(1), m_model(model), m_node_id(node_id) {}
	virtual ~DocProvider() = default;

	DocNode *node() const { return m_model->get(m_node_id); }

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) {
			return E_POINTER;
		}
		DocNode *n = node();
		if (riid == IID_IUnknown || riid == IID_IRawElementProviderSimple) {
			*ppv = static_cast<IRawElementProviderSimple *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_IRawElementProviderFragment) {
			*ppv = static_cast<IRawElementProviderFragment *>(this);
			AddRef();
			return S_OK;
		}
		if (riid == IID_IRawElementProviderFragmentRoot && n && n->role == DocRole::Document) {
			*ppv = static_cast<IRawElementProviderFragmentRoot *>(this);
			AddRef();
			return S_OK;
		}
		if (n) {
			if (riid == IID_ITextProvider && n->role == DocRole::Document) {
				*ppv = static_cast<ITextProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_IInvokeProvider &&
			    (n->role == DocRole::Hyperlink || n->role == DocRole::Button)) {
				*ppv = static_cast<IInvokeProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_IToggleProvider && n->role == DocRole::CheckBox) {
				*ppv = static_cast<IToggleProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_IValueProvider &&
			    (n->role == DocRole::Edit || n->role == DocRole::ComboBox)) {
				*ppv = static_cast<IValueProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_IExpandCollapseProvider && n->role == DocRole::ComboBox) {
				*ppv = static_cast<IExpandCollapseProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_IGridProvider && n->is_table_pattern) {
				*ppv = static_cast<IGridProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_ITableProvider && n->is_table_pattern) {
				*ppv = static_cast<ITableProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_IGridItemProvider &&
			    (n->role == DocRole::HeaderCell || n->role == DocRole::DataCell)) {
				DocNode *parent = m_model->get(n->parent_id);
				if (parent && parent->is_table_pattern) {
					*ppv = static_cast<IGridItemProvider *>(this);
					AddRef();
					return S_OK;
				}
			}
			if (riid == IID_ITableItemProvider &&
			    (n->role == DocRole::HeaderCell || n->role == DocRole::DataCell)) {
				DocNode *parent = m_model->get(n->parent_id);
				if (parent && parent->is_table_pattern) {
					*ppv = static_cast<ITableItemProvider *>(this);
					AddRef();
					return S_OK;
				}
			}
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

	HRESULT STDMETHODCALLTYPE get_ProviderOptions(enum ProviderOptions *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = static_cast<enum ProviderOptions>(
			ProviderOptions_ServerSideProvider | ProviderOptions_UseComThreading
		);
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE GetPatternProvider(PATTERNID patternId, IUnknown **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = nullptr;
		DocNode *n = node();
		if (!n) {
			return S_OK;
		}
		switch (patternId) {
			case UIA_TextPatternId:
				if (n->role == DocRole::Document) *pRetVal = static_cast<ITextProvider *>(this);
				break;
			case UIA_InvokePatternId:
				if (n->role == DocRole::Hyperlink || n->role == DocRole::Button) {
					*pRetVal = static_cast<IInvokeProvider *>(this);
				}
				break;
			case UIA_TogglePatternId:
				if (n->role == DocRole::CheckBox) *pRetVal = static_cast<IToggleProvider *>(this);
				break;
			case UIA_ValuePatternId:
				if (n->role == DocRole::Edit || n->role == DocRole::ComboBox) {
					*pRetVal = static_cast<IValueProvider *>(this);
				}
				break;
			case UIA_ExpandCollapsePatternId:
				if (n->role == DocRole::ComboBox) *pRetVal = static_cast<IExpandCollapseProvider *>(this);
				break;
			case UIA_GridPatternId:
				if (n->is_table_pattern) *pRetVal = static_cast<IGridProvider *>(this);
				break;
			case UIA_TablePatternId:
				if (n->is_table_pattern) *pRetVal = static_cast<ITableProvider *>(this);
				break;
			case UIA_GridItemPatternId:
				if ((n->role == DocRole::HeaderCell || n->role == DocRole::DataCell) &&
				    m_model->get(n->parent_id) && m_model->get(n->parent_id)->is_table_pattern) {
					*pRetVal = static_cast<IGridItemProvider *>(this);
				}
				break;
			case UIA_TableItemPatternId:
				if ((n->role == DocRole::HeaderCell || n->role == DocRole::DataCell) &&
				    m_model->get(n->parent_id) && m_model->get(n->parent_id)->is_table_pattern) {
					*pRetVal = static_cast<ITableItemProvider *>(this);
				}
				break;
			default:
				break;
		}
		if (*pRetVal) {
			(*pRetVal)->AddRef();
		}
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE GetPropertyValue(PROPERTYID propertyId, VARIANT *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		VariantInit(pRetVal);
		DocNode *n = node();
		if (!n) {
			return S_OK;
		}
		switch (propertyId) {
			case UIA_ControlTypePropertyId:
				pRetVal->vt = VT_I4;
				pRetVal->lVal = n->control_type;
				break;
			case UIA_NamePropertyId:
				pRetVal->vt = VT_BSTR;
				pRetVal->bstrVal = SysAllocString(n->name.c_str());
				break;
			case UIA_AutomationIdPropertyId:
				pRetVal->vt = VT_BSTR;
				pRetVal->bstrVal = SysAllocString(e2e::utf8_to_wide(n->key).c_str());
				break;
			case UIA_IsContentElementPropertyId:
			case UIA_IsControlElementPropertyId:
			case UIA_IsEnabledPropertyId:
				pRetVal->vt = VT_BOOL;
				pRetVal->boolVal = VARIANT_TRUE;
				break;
			case UIA_IsKeyboardFocusablePropertyId:
				pRetVal->vt = VT_BOOL;
				pRetVal->boolVal = n->focusable ? VARIANT_TRUE : VARIANT_FALSE;
				break;
			case UIA_HasKeyboardFocusPropertyId:
				pRetVal->vt = VT_BOOL;
				pRetVal->boolVal = (m_model->focused_id == m_node_id) ? VARIANT_TRUE : VARIANT_FALSE;
				break;
			case UIA_NativeWindowHandlePropertyId:
				if (n->role == DocRole::Document) {
					pRetVal->vt = VT_I4;
					pRetVal->lVal = static_cast<LONG>(reinterpret_cast<intptr_t>(m_model->hwnd));
				}
				break;
			case UIA_HeadingLevelPropertyId:
				pRetVal->vt = VT_I4;
				pRetVal->lVal = (n->heading_level >= 1 && n->heading_level <= 3)
				                   ? (HeadingLevel_None + n->heading_level)
				                   : HeadingLevel_None;
				break;
			case UIA_LevelPropertyId:
				if (n->heading_level > 0) {
					pRetVal->vt = VT_I4;
					pRetVal->lVal = n->heading_level;
				}
				break;
			case UIA_LandmarkTypePropertyId:
				if (n->landmark_type != 0) {
					pRetVal->vt = VT_I4;
					pRetVal->lVal = n->landmark_type;
				}
				break;
			case UIA_LocalizedLandmarkTypePropertyId:
				if (!n->localized_landmark.empty()) {
					pRetVal->vt = VT_BSTR;
					pRetVal->bstrVal = SysAllocString(n->localized_landmark.c_str());
				}
				break;
			case UIA_AriaRolePropertyId:
				if (!n->aria_role.empty()) {
					pRetVal->vt = VT_BSTR;
					pRetVal->bstrVal = SysAllocString(n->aria_role.c_str());
				}
				break;
			case UIA_AriaPropertiesPropertyId:
				if (n->role == DocRole::Hyperlink) {
					pRetVal->vt = VT_BSTR;
					pRetVal->bstrVal = SysAllocString(n->visited ? L"visited=true" : L"visited=false");
				} else if (!n->aria_props.empty()) {
					pRetVal->vt = VT_BSTR;
					pRetVal->bstrVal = SysAllocString(n->aria_props.c_str());
				}
				break;
			case UIA_PositionInSetPropertyId:
				if (n->pos_in_set > 0) {
					pRetVal->vt = VT_I4;
					pRetVal->lVal = n->pos_in_set;
				}
				break;
			case UIA_SizeOfSetPropertyId:
				if (n->size_of_set > 0) {
					pRetVal->vt = VT_I4;
					pRetVal->lVal = n->size_of_set;
				}
				break;
			case UIA_LiveSettingPropertyId:
				if (n->live_setting > 0) {
					pRetVal->vt = VT_I4;
					pRetVal->lVal = n->live_setting;
				}
				break;
			case UIA_ValueValuePropertyId:
				if (n->role == DocRole::Edit || n->role == DocRole::ComboBox) {
					pRetVal->vt = VT_BSTR;
					pRetVal->bstrVal = SysAllocString(n->value.c_str());
				}
				break;
			case UIA_ValueIsReadOnlyPropertyId:
				if (n->role == DocRole::Edit) {
					pRetVal->vt = VT_BOOL;
					pRetVal->boolVal = n->read_only ? VARIANT_TRUE : VARIANT_FALSE;
				}
				break;
			case UIA_ToggleToggleStatePropertyId:
				if (n->role == DocRole::CheckBox) {
					pRetVal->vt = VT_I4;
					pRetVal->lVal = n->toggle_state;
				}
				break;
			default:
				break;
		}
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(
		IRawElementProviderSimple **pRetVal
	) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = nullptr;
		DocNode *n = node();
		if (n && n->role == DocRole::Document && m_model->hwnd) {
			return UiaHostProviderFromHwnd(m_model->hwnd, pRetVal);
		}
		return S_OK;
	}

	// IRawElementProviderFragment
	HRESULT STDMETHODCALLTYPE Navigate(
		enum NavigateDirection direction, IRawElementProviderFragment **pRetVal
	) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = nullptr;
		DocNode *n = node();
		if (!n) {
			return S_OK;
		}
		DocNode *target = nullptr;
		if (direction == NavigateDirection_Parent) {
			target = m_model->get(n->parent_id);
		} else if (direction == NavigateDirection_FirstChild) {
			if (!n->children.empty()) target = m_model->get(n->children.front());
		} else if (direction == NavigateDirection_LastChild) {
			if (!n->children.empty()) target = m_model->get(n->children.back());
		} else {
			DocNode *parent = m_model->get(n->parent_id);
			if (parent) {
				auto it = std::find(parent->children.begin(), parent->children.end(), m_node_id);
				if (it != parent->children.end()) {
					if (direction == NavigateDirection_NextSibling && (it + 1) != parent->children.end()) {
						target = m_model->get(*(it + 1));
					} else if (direction == NavigateDirection_PreviousSibling && it != parent->children.begin()) {
						target = m_model->get(*(it - 1));
					}
				}
			}
		}
		if (target && target->provider) {
			*pRetVal = static_cast<IRawElementProviderFragment *>(target->provider);
			(*pRetVal)->AddRef();
		}
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE GetRuntimeId(SAFEARRAY **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = nullptr;
		DocNode *n = node();
		if (!n || n->role == DocRole::Document) {
			return S_OK;
		}
		SAFEARRAY *sa = SafeArrayCreateVector(VT_I4, 0, 2);
		LONG i0 = 0;
		LONG i1 = 1;
		int v0 = UiaAppendRuntimeId;
		int v1 = 1000 + m_node_id;
		SafeArrayPutElement(sa, &i0, &v0);
		SafeArrayPutElement(sa, &i1, &v1);
		*pRetVal = sa;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE get_BoundingRectangle(struct UiaRect *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		DocNode *n = node();
		RECT rc = n ? n->local_rc : RECT{0, 0, 700, 40};
		POINT pt{rc.left, rc.top};
		ClientToScreen(m_model->hwnd, &pt);
		pRetVal->left = static_cast<double>(pt.x);
		pRetVal->top = static_cast<double>(pt.y);
		pRetVal->width = static_cast<double>(rc.right - rc.left);
		pRetVal->height = static_cast<double>(rc.bottom - rc.top);
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE GetEmbeddedFragmentRoots(SAFEARRAY **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = nullptr;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE SetFocus() override {
		DocNode *n = node();
		if (!n || !n->focusable) {
			return E_INVALIDARG;
		}
		m_model->focused_id = m_node_id;
		InvalidateRect(m_model->hwnd, nullptr, TRUE);
		UiaRaiseAutomationEvent(
			static_cast<IRawElementProviderSimple *>(this), UIA_AutomationFocusChangedEventId
		);
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE get_FragmentRoot(IRawElementProviderFragmentRoot **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		DocNode *root = m_model->get(m_model->root_id);
		if (root && root->provider) {
			*pRetVal = static_cast<IRawElementProviderFragmentRoot *>(root->provider);
			(*pRetVal)->AddRef();
		} else {
			*pRetVal = nullptr;
		}
		return S_OK;
	}

	// IRawElementProviderFragmentRoot
	HRESULT STDMETHODCALLTYPE ElementProviderFromPoint(
		double x, double y, IRawElementProviderFragment **pRetVal
	) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = nullptr;
		POINT pt{static_cast<LONG>(x), static_cast<LONG>(y)};
		ScreenToClient(m_model->hwnd, &pt);
		for (auto it = m_model->nodes.rbegin(); it != m_model->nodes.rend(); ++it) {
			DocNode *n = it->get();
			if (!n->removed && n->role != DocRole::Document && PtInRect(&n->local_rc, pt) && n->provider) {
				*pRetVal = static_cast<IRawElementProviderFragment *>(n->provider);
				(*pRetVal)->AddRef();
				return S_OK;
			}
		}
		*pRetVal = static_cast<IRawElementProviderFragment *>(this);
		AddRef();
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE GetFocus(IRawElementProviderFragment **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = nullptr;
		DocNode *n = m_model->get(m_model->focused_id);
		if (n && n->provider) {
			*pRetVal = static_cast<IRawElementProviderFragment *>(n->provider);
			(*pRetVal)->AddRef();
		}
		return S_OK;
	}

	// IInvokeProvider
	HRESULT STDMETHODCALLTYPE Invoke() override {
		DocNode *n = node();
		if (!n) {
			return E_FAIL;
		}
		if (n->role == DocRole::Hyperlink && !n->visited) {
			VARIANT old_v{}, new_v{};
			old_v.vt = VT_BSTR;
			old_v.bstrVal = SysAllocString(L"visited=false");
			n->visited = true;
			new_v.vt = VT_BSTR;
			new_v.bstrVal = SysAllocString(L"visited=true");
			UiaRaiseAutomationPropertyChangedEvent(
				static_cast<IRawElementProviderSimple *>(this),
				UIA_AriaPropertiesPropertyId,
				old_v,
				new_v
			);
			VariantClear(&old_v);
			VariantClear(&new_v);
		}
		UiaRaiseAutomationEvent(static_cast<IRawElementProviderSimple *>(this), UIA_Invoke_InvokedEventId);
		return S_OK;
	}

	// IToggleProvider
	HRESULT STDMETHODCALLTYPE Toggle() override {
		DocNode *n = node();
		if (!n) {
			return E_FAIL;
		}
		VARIANT old_v{}, new_v{};
		old_v.vt = VT_I4;
		old_v.lVal = n->toggle_state;
		n->toggle_state = (n->toggle_state == ToggleState_On) ? ToggleState_Off : ToggleState_On;
		new_v.vt = VT_I4;
		new_v.lVal = n->toggle_state;
		UiaRaiseAutomationPropertyChangedEvent(
			static_cast<IRawElementProviderSimple *>(this), UIA_ToggleToggleStatePropertyId, old_v, new_v
		);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ToggleState(enum ToggleState *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		DocNode *n = node();
		*pRetVal = n ? n->toggle_state : ToggleState_Off;
		return S_OK;
	}

	// IValueProvider
	HRESULT STDMETHODCALLTYPE SetValue(LPCWSTR val) override {
		DocNode *n = node();
		if (!n) {
			return E_FAIL;
		}
		n->value = val ? val : L"";
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_Value(BSTR *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		DocNode *n = node();
		*pRetVal = SysAllocString(n ? n->value.c_str() : L"");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_IsReadOnly(WINBOOL *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		DocNode *n = node();
		*pRetVal = (n && n->read_only) ? TRUE : FALSE;
		return S_OK;
	}

	// IExpandCollapseProvider
	HRESULT STDMETHODCALLTYPE Expand() override {
		DocNode *n = node();
		if (n) n->expand_state = ExpandCollapseState_Expanded;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Collapse() override {
		DocNode *n = node();
		if (n) n->expand_state = ExpandCollapseState_Collapsed;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ExpandCollapseState(enum ExpandCollapseState *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		DocNode *n = node();
		*pRetVal = n ? n->expand_state : ExpandCollapseState_Collapsed;
		return S_OK;
	}

	// IGridProvider / ITableProvider
	HRESULT STDMETHODCALLTYPE GetItem(
		int row, int column, IRawElementProviderSimple **pRetVal
	) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = nullptr;
		DocNode *n = node();
		if (!n) {
			return E_FAIL;
		}
		for (int cid : n->children) {
			DocNode *c = m_model->get(cid);
			if (c && c->row == row && column >= c->col && column < (c->col + c->col_span) && c->provider) {
				*pRetVal = static_cast<IRawElementProviderSimple *>(c->provider);
				(*pRetVal)->AddRef();
				return S_OK;
			}
		}
		return E_INVALIDARG;
	}
	HRESULT STDMETHODCALLTYPE get_RowCount(int *pRetVal) override {
		if (!pRetVal) return E_POINTER;
		DocNode *n = node();
		*pRetVal = n ? n->row_count : 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ColumnCount(int *pRetVal) override {
		if (!pRetVal) return E_POINTER;
		DocNode *n = node();
		*pRetVal = n ? n->col_count : 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetRowHeaders(SAFEARRAY **pRetVal) override {
		if (!pRetVal) return E_POINTER;
		*pRetVal = SafeArrayCreateVector(VT_UNKNOWN, 0, 0);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetColumnHeaders(SAFEARRAY **pRetVal) override {
		if (!pRetVal) return E_POINTER;
		DocNode *n = node();
		std::vector<IRawElementProviderSimple *> hdrs;
		if (n) {
			for (int cid : n->children) {
				DocNode *c = m_model->get(cid);
				if (c && c->role == DocRole::HeaderCell && c->provider) {
					hdrs.push_back(static_cast<IRawElementProviderSimple *>(c->provider));
				}
			}
		}
		SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, static_cast<ULONG>(hdrs.size()));
		for (LONG i = 0; i < static_cast<LONG>(hdrs.size()); ++i) {
			SafeArrayPutElement(sa, &i, hdrs[static_cast<size_t>(i)]);
		}
		*pRetVal = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_RowOrColumnMajor(enum RowOrColumnMajor *pRetVal) override {
		if (!pRetVal) return E_POINTER;
		*pRetVal = RowOrColumnMajor_RowMajor;
		return S_OK;
	}

	// IGridItemProvider / ITableItemProvider
	HRESULT STDMETHODCALLTYPE get_Row(int *pRetVal) override {
		if (!pRetVal) return E_POINTER;
		DocNode *n = node();
		*pRetVal = n ? n->row : 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_Column(int *pRetVal) override {
		if (!pRetVal) return E_POINTER;
		DocNode *n = node();
		*pRetVal = n ? n->col : 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_RowSpan(int *pRetVal) override {
		if (!pRetVal) return E_POINTER;
		DocNode *n = node();
		*pRetVal = n ? n->row_span : 1;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ColumnSpan(int *pRetVal) override {
		if (!pRetVal) return E_POINTER;
		DocNode *n = node();
		*pRetVal = n ? n->col_span : 1;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ContainingGrid(IRawElementProviderSimple **pRetVal) override {
		if (!pRetVal) return E_POINTER;
		*pRetVal = nullptr;
		DocNode *n = node();
		DocNode *p = n ? m_model->get(n->parent_id) : nullptr;
		if (p && p->provider) {
			*pRetVal = static_cast<IRawElementProviderSimple *>(p->provider);
			(*pRetVal)->AddRef();
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetRowHeaderItems(SAFEARRAY **pRetVal) override {
		if (!pRetVal) return E_POINTER;
		*pRetVal = SafeArrayCreateVector(VT_UNKNOWN, 0, 0);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetColumnHeaderItems(SAFEARRAY **pRetVal) override {
		if (!pRetVal) return E_POINTER;
		DocNode *n = node();
		DocNode *table = n ? m_model->get(n->parent_id) : nullptr;
		std::vector<IRawElementProviderSimple *> hdrs;
		if (table && n && n->role == DocRole::DataCell) {
			for (int cid : table->children) {
				DocNode *c = m_model->get(cid);
				if (c && c->role == DocRole::HeaderCell && c->col == n->col && c->provider) {
					hdrs.push_back(static_cast<IRawElementProviderSimple *>(c->provider));
				}
			}
		}
		SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, static_cast<ULONG>(hdrs.size()));
		for (LONG i = 0; i < static_cast<LONG>(hdrs.size()); ++i) {
			SafeArrayPutElement(sa, &i, hdrs[static_cast<size_t>(i)]);
		}
		*pRetVal = sa;
		return S_OK;
	}

	// ITextProvider
	HRESULT STDMETHODCALLTYPE GetSelection(SAFEARRAY **pRetVal) override;
	HRESULT STDMETHODCALLTYPE GetVisibleRanges(SAFEARRAY **pRetVal) override;
	HRESULT STDMETHODCALLTYPE RangeFromChild(
		IRawElementProviderSimple *childElement, ITextRangeProvider **pRetVal
	) override;
	HRESULT STDMETHODCALLTYPE RangeFromPoint(
		struct UiaPoint screenLocation, ITextRangeProvider **pRetVal
	) override;
	HRESULT STDMETHODCALLTYPE get_DocumentRange(ITextRangeProvider **pRetVal) override;
	HRESULT STDMETHODCALLTYPE get_SupportedTextSelection(
		enum SupportedTextSelection *pRetVal
	) override {
		if (!pRetVal) return E_POINTER;
		*pRetVal = SupportedTextSelection_Single;
		return S_OK;
	}

private:
	std::atomic<LONG> m_ref;
	DocModel *m_model;
	int m_node_id;
};

class DocTextRangeProvider : public ITextRangeProvider {
public:
	DocTextRangeProvider(DocModel *model, int start, int end)
		: m_ref(1), m_model(model), m_start(start), m_end(end) {
		clamp_bounds();
	}
	virtual ~DocTextRangeProvider() = default;

	void clamp_bounds() {
		int len = static_cast<int>(m_model->buffer.size());
		m_start = std::clamp(m_start, 0, len);
		m_end = std::clamp(m_end, m_start, len);
	}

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
	ULONG STDMETHODCALLTYPE AddRef() override { return static_cast<ULONG>(++m_ref); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG c = static_cast<ULONG>(--m_ref);
		if (c == 0) {
			delete this;
		}
		return c;
	}

	HRESULT STDMETHODCALLTYPE Clone(ITextRangeProvider **pRetVal) override {
		if (!pRetVal) return E_POINTER;
		*pRetVal = new DocTextRangeProvider(m_model, m_start, m_end);
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE Compare(ITextRangeProvider *range, WINBOOL *pRetVal) override {
		if (!pRetVal) return E_POINTER;
		auto *other = static_cast<DocTextRangeProvider *>(range);
		*pRetVal = (other && other->m_start == m_start && other->m_end == m_end) ? TRUE : FALSE;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE CompareEndpoints(
		enum TextPatternRangeEndpoint endpoint,
		ITextRangeProvider *targetRange,
		enum TextPatternRangeEndpoint targetEndpoint,
		int *pRetVal
	) override {
		if (!pRetVal || !targetRange) return E_POINTER;
		auto *other = static_cast<DocTextRangeProvider *>(targetRange);
		int a = (endpoint == TextPatternRangeEndpoint_Start) ? m_start : m_end;
		int b = (targetEndpoint == TextPatternRangeEndpoint_Start) ? other->m_start : other->m_end;
		*pRetVal = (a < b) ? -1 : (a > b ? 1 : 0);
		return S_OK;
	}

	int step_char_forward(int pos) const {
		int len = static_cast<int>(m_model->buffer.size());
		if (pos >= len) return len;
		if (is_high_surrogate(m_model->buffer[static_cast<size_t>(pos)]) && pos + 1 < len &&
		    is_low_surrogate(m_model->buffer[static_cast<size_t>(pos + 1)])) {
			return pos + 2;
		}
		return pos + 1;
	}

	int step_char_backward(int pos) const {
		if (pos <= 0) return 0;
		int p = pos - 1;
		if (p > 0 && is_low_surrogate(m_model->buffer[static_cast<size_t>(p)]) &&
		    is_high_surrogate(m_model->buffer[static_cast<size_t>(p - 1)])) {
			return p - 1;
		}
		return p;
	}

	HRESULT STDMETHODCALLTYPE ExpandToEnclosingUnit(enum TextUnit unit) override {
		clamp_bounds();
		const std::wstring &buf = m_model->buffer;
		int len = static_cast<int>(buf.size());
		if (len == 0) {
			m_start = 0;
			m_end = 0;
			return S_OK;
		}
		if (unit == TextUnit_Character) {
			if (m_start >= len) m_start = step_char_backward(len);
			if (m_start > 0 && is_low_surrogate(buf[static_cast<size_t>(m_start)]) &&
			    is_high_surrogate(buf[static_cast<size_t>(m_start - 1)])) {
				--m_start;
			}
			m_end = step_char_forward(m_start);
		} else if (unit == TextUnit_Word) {
			int s = std::min(m_start, len - 1);
			if (iswspace(buf[static_cast<size_t>(s)])) {
				while (s > 0 && iswspace(buf[static_cast<size_t>(s - 1)])) --s;
				while (s > 0 && !iswspace(buf[static_cast<size_t>(s - 1)])) --s;
			} else {
				while (s > 0 && !iswspace(buf[static_cast<size_t>(s - 1)])) --s;
			}
			int e = s;
			while (e < len && !iswspace(buf[static_cast<size_t>(e)])) ++e;
			while (e < len && iswspace(buf[static_cast<size_t>(e)])) ++e;
			m_start = s;
			m_end = e;
		} else if (unit == TextUnit_Line || unit == TextUnit_Paragraph) {
			int s = std::min(m_start, len);
			while (s > 0 && buf[static_cast<size_t>(s - 1)] != L'\n') --s;
			int e = s;
			while (e < len && buf[static_cast<size_t>(e)] != L'\n') ++e;
			if (e < len && buf[static_cast<size_t>(e)] == L'\n') ++e;
			m_start = s;
			m_end = e;
		} else {
			m_start = 0;
			m_end = len;
		}
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE FindAttribute(
		TEXTATTRIBUTEID, VARIANT, WINBOOL, ITextRangeProvider **pRetVal
	) override {
		if (pRetVal) *pRetVal = nullptr;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE FindText(
		BSTR text, WINBOOL backward, WINBOOL ignoreCase, ITextRangeProvider **pRetVal
	) override {
		if (!pRetVal) return E_POINTER;
		*pRetVal = nullptr;
		if (!text || wcslen(text) == 0) return S_OK;

		std::wstring hay = m_model->buffer;
		std::wstring needle = text;
		if (ignoreCase) {
			for (wchar_t &c : hay) c = static_cast<wchar_t>(towlower(c));
			for (wchar_t &c : needle) c = static_cast<wchar_t>(towlower(c));
		}
		int len = static_cast<int>(needle.size());
		if (backward) {
			size_t pos = hay.rfind(needle, static_cast<size_t>(m_end));
			if (pos != std::wstring::npos && static_cast<int>(pos) >= m_start &&
			    static_cast<int>(pos) + len <= m_end) {
				*pRetVal = new DocTextRangeProvider(
					m_model, static_cast<int>(pos), static_cast<int>(pos) + len
				);
			}
		} else {
			size_t pos = hay.find(needle, static_cast<size_t>(m_start));
			if (pos != std::wstring::npos && static_cast<int>(pos) + len <= m_end) {
				*pRetVal = new DocTextRangeProvider(
					m_model, static_cast<int>(pos), static_cast<int>(pos) + len
				);
			}
		}
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE GetAttributeValue(
		TEXTATTRIBUTEID attributeId, VARIANT *pRetVal
	) override {
		if (!pRetVal) return E_POINTER;
		VariantInit(pRetVal);
		const DocNode *n = m_model->tightest_at(m_start);
		if (!n) return S_OK;
		switch (attributeId) {
			case UIA_StyleIdAttributeId:
				pRetVal->vt = VT_I4;
				pRetVal->lVal = n->style_id;
				break;
			case UIA_CultureAttributeId:
				pRetVal->vt = VT_I4;
				pRetVal->lVal = n->lcid;
				break;
			case UIA_FontWeightAttributeId:
				pRetVal->vt = VT_I4;
				pRetVal->lVal = n->bold ? 700 : 400;
				break;
			case UIA_IsItalicAttributeId:
				pRetVal->vt = VT_BOOL;
				pRetVal->boolVal = n->italic ? VARIANT_TRUE : VARIANT_FALSE;
				break;
			case UIA_ForegroundColorAttributeId:
				pRetVal->vt = VT_I4;
				pRetVal->lVal = static_cast<LONG>(n->fg_color);
				break;
			case UIA_IsReadOnlyAttributeId:
				pRetVal->vt = VT_BOOL;
				pRetVal->boolVal = n->read_only ? VARIANT_TRUE : VARIANT_FALSE;
				break;
			default:
				break;
		}
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE GetBoundingRectangles(SAFEARRAY **pRetVal) override {
		if (!pRetVal) return E_POINTER;
		const DocNode *n = m_model->tightest_at(m_start);
		RECT rc = n ? n->local_rc : RECT{16, 16, 400, 40};
		POINT pt{rc.left, rc.top};
		ClientToScreen(m_model->hwnd, &pt);
		SAFEARRAY *sa = SafeArrayCreateVector(VT_R8, 0, 4);
		double vals[4] = {
			static_cast<double>(pt.x),
			static_cast<double>(pt.y),
			static_cast<double>(std::max<LONG>(10, rc.right - rc.left)),
			static_cast<double>(std::max<LONG>(16, rc.bottom - rc.top)),
		};
		for (LONG i = 0; i < 4; ++i) {
			SafeArrayPutElement(sa, &i, &vals[i]);
		}
		*pRetVal = sa;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE GetEnclosingElement(
		IRawElementProviderSimple **pRetVal
	) override {
		if (!pRetVal) return E_POINTER;
		const DocNode *n = m_model->tightest_at(m_start);
		if (n && n->provider) {
			*pRetVal = static_cast<IRawElementProviderSimple *>(n->provider);
			(*pRetVal)->AddRef();
		} else {
			*pRetVal = nullptr;
		}
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE GetText(int maxLength, BSTR *pRetVal) override {
		if (!pRetVal) return E_POINTER;
		clamp_bounds();
		std::wstring sub = m_model->buffer.substr(
			static_cast<size_t>(m_start), static_cast<size_t>(m_end - m_start)
		);
		if (maxLength >= 0 && static_cast<int>(sub.size()) > maxLength) {
			sub.resize(static_cast<size_t>(maxLength));
		}
		*pRetVal = SysAllocStringLen(sub.data(), static_cast<UINT>(sub.size()));
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE Move(enum TextUnit unit, int count, int *pRetVal) override {
		int moved = 0;
		if (unit == TextUnit_Character) {
			if (count > 0) {
				for (int i = 0; i < count && m_start < static_cast<int>(m_model->buffer.size()); ++i) {
					m_start = step_char_forward(m_start);
					++moved;
				}
			} else if (count < 0) {
				for (int i = 0; i < -count && m_start > 0; ++i) {
					m_start = step_char_backward(m_start);
					--moved;
				}
			}
			m_end = m_start;
			ExpandToEnclosingUnit(TextUnit_Character);
		} else {
			int len = static_cast<int>(m_model->buffer.size());
			int dir = (count >= 0) ? 1 : -1;
			int steps = std::abs(count);
			for (int s = 0; s < steps; ++s) {
				int prev_start = m_start;
				int prev_end = m_end;
				if (dir > 0) {
					if (m_end >= len) break;
					m_start = m_end;
					ExpandToEnclosingUnit(unit);
					if (m_start == prev_start && m_end == prev_end) {
						break;
					}
					++moved;
				} else {
					if (m_start <= 0) break;
					m_start = m_start - 1;
					ExpandToEnclosingUnit(unit);
					if (m_start == prev_start && m_end == prev_end) {
						break;
					}
					--moved;
				}
			}
		}
		if (pRetVal) *pRetVal = moved;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE MoveEndpointByUnit(
		enum TextPatternRangeEndpoint endpoint, enum TextUnit unit, int count, int *pRetVal
	) override {
		int &pos = (endpoint == TextPatternRangeEndpoint_Start) ? m_start : m_end;
		int len = static_cast<int>(m_model->buffer.size());
		int moved = 0;
		if (unit == TextUnit_Character) {
			if (count > 0) {
				for (int i = 0; i < count && pos < len; ++i) {
					pos = step_char_forward(pos);
					++moved;
				}
			} else if (count < 0) {
				for (int i = 0; i < -count && pos > 0; ++i) {
					pos = step_char_backward(pos);
					--moved;
				}
			}
		} else {
			int next = std::clamp(pos + count, 0, len);
			moved = next - pos;
			pos = next;
		}
		if (m_start > m_end) {
			if (endpoint == TextPatternRangeEndpoint_Start) m_end = m_start;
			else m_start = m_end;
		}
		if (pRetVal) *pRetVal = moved;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE MoveEndpointByRange(
		enum TextPatternRangeEndpoint endpoint,
		ITextRangeProvider *targetRange,
		enum TextPatternRangeEndpoint targetEndpoint
	) override {
		if (!targetRange) return E_POINTER;
		auto *other = static_cast<DocTextRangeProvider *>(targetRange);
		int val = (targetEndpoint == TextPatternRangeEndpoint_Start) ? other->m_start : other->m_end;
		if (endpoint == TextPatternRangeEndpoint_Start) {
			m_start = val;
			if (m_end < m_start) m_end = m_start;
		} else {
			m_end = val;
			if (m_start > m_end) m_start = m_end;
		}
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE Select() override {
		m_model->sel_start = m_start;
		m_model->sel_end = m_end;
		DocNode *root = m_model->get(m_model->root_id);
		if (root && root->provider) {
			UiaRaiseAutomationEvent(
				static_cast<IRawElementProviderSimple *>(root->provider),
				UIA_Text_TextSelectionChangedEventId
			);
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE AddToSelection() override { return Select(); }
	HRESULT STDMETHODCALLTYPE RemoveFromSelection() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE ScrollIntoView(WINBOOL) override { return S_OK; }

	HRESULT STDMETHODCALLTYPE GetChildren(SAFEARRAY **pRetVal) override {
		if (!pRetVal) return E_POINTER;
		std::vector<IRawElementProviderSimple *> kids;
		for (const auto &n : m_model->nodes) {
			if (!n->removed && n->id != m_model->root_id && n->text_start >= m_start && n->text_end <= m_end && n->provider) {
				kids.push_back(static_cast<IRawElementProviderSimple *>(n->provider));
			}
		}
		SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, static_cast<ULONG>(kids.size()));
		for (LONG i = 0; i < static_cast<LONG>(kids.size()); ++i) {
			SafeArrayPutElement(sa, &i, kids[static_cast<size_t>(i)]);
		}
		*pRetVal = sa;
		return S_OK;
	}

private:
	std::atomic<LONG> m_ref;
	DocModel *m_model;
	int m_start;
	int m_end;
};

HRESULT STDMETHODCALLTYPE DocProvider::GetSelection(SAFEARRAY **pRetVal) {
	if (!pRetVal) return E_POINTER;
	SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, 1);
	LONG idx = 0;
	ITextRangeProvider *r = new DocTextRangeProvider(m_model, m_model->sel_start, m_model->sel_end);
	SafeArrayPutElement(sa, &idx, r);
	r->Release();
	*pRetVal = sa;
	return S_OK;
}
HRESULT STDMETHODCALLTYPE DocProvider::GetVisibleRanges(SAFEARRAY **pRetVal) {
	if (!pRetVal) return E_POINTER;
	SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, 1);
	LONG idx = 0;
	ITextRangeProvider *r = new DocTextRangeProvider(
		m_model, 0, static_cast<int>(m_model->buffer.size())
	);
	SafeArrayPutElement(sa, &idx, r);
	r->Release();
	*pRetVal = sa;
	return S_OK;
}
HRESULT STDMETHODCALLTYPE DocProvider::RangeFromChild(
	IRawElementProviderSimple *childElement, ITextRangeProvider **pRetVal
) {
	if (!pRetVal) return E_POINTER;
	*pRetVal = nullptr;
	if (!childElement) return E_POINTER;
	for (const auto &n : m_model->nodes) {
		if (!n->removed && n->provider && static_cast<IRawElementProviderSimple *>(n->provider) == childElement) {
			*pRetVal = new DocTextRangeProvider(m_model, n->text_start, n->text_end);
			return S_OK;
		}
	}
	*pRetVal = new DocTextRangeProvider(m_model, 0, static_cast<int>(m_model->buffer.size()));
	return S_OK;
}
HRESULT STDMETHODCALLTYPE DocProvider::RangeFromPoint(
	struct UiaPoint pt, ITextRangeProvider **pRetVal
) {
	if (!pRetVal) return E_POINTER;
	POINT client{static_cast<LONG>(pt.x), static_cast<LONG>(pt.y)};
	ScreenToClient(m_model->hwnd, &client);
	for (auto it = m_model->nodes.rbegin(); it != m_model->nodes.rend(); ++it) {
		const auto &n = *it;
		if (!n->removed && n->id != m_model->root_id && PtInRect(&n->local_rc, client)) {
			*pRetVal = new DocTextRangeProvider(m_model, n->text_start, n->text_end);
			return S_OK;
		}
	}
	*pRetVal = new DocTextRangeProvider(m_model, 0, 0);
	return S_OK;
}
HRESULT STDMETHODCALLTYPE DocProvider::get_DocumentRange(ITextRangeProvider **pRetVal) {
	if (!pRetVal) return E_POINTER;
	*pRetVal = new DocTextRangeProvider(
		m_model, 0, static_cast<int>(m_model->buffer.size())
	);
	return S_OK;
}

static void clear_doc() {
	std::vector<IRawElementProviderSimple *> provs;
	for (auto &n : g_doc.nodes) {
		if (n->provider) {
			provs.push_back(static_cast<IRawElementProviderSimple *>(n->provider));
		}
	}
	if (!provs.empty()) {
		disconnect_all_safe(provs);
	}
	for (auto &n : g_doc.nodes) {
		if (n->provider) {
			n->provider->Release();
			n->provider = nullptr;
		}
	}
	g_doc.nodes.clear();
	g_doc.by_key.clear();
	g_doc.buffer.clear();
	g_doc.focused_id = 0;
	g_doc.sel_start = 0;
	g_doc.sel_end = 0;
}

static int push_doc_node(
	int parent_id,
	const std::string &key,
	DocRole role,
	long ctrl_type,
	const std::wstring &name,
	const std::wstring &text_chunk,
	int y_pos,
	bool append_newline = true
) {
	auto node = std::make_unique<DocNode>();
	int id = static_cast<int>(g_doc.nodes.size());
	node->id = id;
	node->key = key;
	node->role = role;
	node->control_type = ctrl_type;
	node->name = name;
	node->parent_id = parent_id;
	node->local_rc = {16, y_pos, 720, y_pos + 24};
	node->text_start = static_cast<int>(g_doc.buffer.size());
	if (!text_chunk.empty()) {
		g_doc.buffer += text_chunk;
	}
	node->text_end = static_cast<int>(g_doc.buffer.size());
	if (append_newline && !text_chunk.empty()) {
		g_doc.buffer.push_back(L'\n');
	}
	node->provider = new DocProvider(&g_doc, id);
	if (parent_id >= 0) {
		g_doc.nodes[static_cast<size_t>(parent_id)]->children.push_back(id);
	}
	g_doc.by_key[key] = id;
	g_doc.nodes.push_back(std::move(node));
	return id;
}

static void build_default_doc() {
	clear_doc();
	int root = push_doc_node(
		-1, "doc", DocRole::Document, UIA_DocumentControlTypeId, L"Sample Accessible Document", L"", 0, false
	);
	g_doc.root_id = root;
	g_doc.nodes[0]->focusable = true;

	int main_lm = push_doc_node(root, "lm_main", DocRole::Landmark, UIA_GroupControlTypeId, L"Main content", L"", 16, false);
	g_doc.nodes[main_lm]->landmark_type = UIA_MainLandmarkTypeId;
	g_doc.nodes[main_lm]->localized_landmark = L"main";
	g_doc.nodes[main_lm]->aria_role = L"main";

	int y = 20;
	int h1 = push_doc_node(main_lm, "h1", DocRole::Heading, UIA_TextControlTypeId, L"Welcome Document", L"Welcome Document", y);
	g_doc.nodes[h1]->heading_level = 1;
	g_doc.nodes[h1]->style_id = StyleId_Heading1;
	g_doc.nodes[h1]->bold = true;
	y += 28;

	int p1 = push_doc_node(
		main_lm, "p1", DocRole::Paragraph, UIA_TextControlTypeId,
		L"English paragraph", L"This is an English paragraph with bold text.", y
	);
	g_doc.nodes[p1]->bold = true;
	g_doc.nodes[p1]->fg_color = RGB(10, 40, 120);
	y += 26;

	int lnk1 = push_doc_node(
		main_lm, "link_unvisited", DocRole::Hyperlink, UIA_HyperlinkControlTypeId, L"Read More", L"Read More", y
	);
	g_doc.nodes[lnk1]->focusable = true;
	g_doc.nodes[lnk1]->visited = false;
	y += 24;

	int lnk2 = push_doc_node(
		main_lm, "link_visited", DocRole::Hyperlink, UIA_HyperlinkControlTypeId, L"Visited Guide", L"Visited Guide", y
	);
	g_doc.nodes[lnk2]->focusable = true;
	g_doc.nodes[lnk2]->visited = true;
	y += 24;

	int h2 = push_doc_node(main_lm, "h2", DocRole::Heading, UIA_TextControlTypeId, L"Polish & Unicode Section", L"Polish & Unicode Section", y);
	g_doc.nodes[h2]->heading_level = 2;
	g_doc.nodes[h2]->style_id = StyleId_Heading2;
	y += 26;

	int p_pl = push_doc_node(
		main_lm, "p_pl", DocRole::Paragraph, UIA_TextControlTypeId,
		L"Polish text", L"Za\u017c\u00f3\u0142\u0107 g\u0119\u015bl\u0105 ja\u017a\u0144 \u4e2d\u6587 \U0001f600", y
	);
	g_doc.nodes[p_pl]->lcid = 0x0415;
	g_doc.nodes[p_pl]->italic = true;
	y += 26;

	int h3 = push_doc_node(main_lm, "h3", DocRole::Heading, UIA_TextControlTypeId, L"Navigation & Lists", L"Navigation & Lists", y);
	g_doc.nodes[h3]->heading_level = 3;
	g_doc.nodes[h3]->style_id = StyleId_Heading3;
	y += 26;

	int nav_lm = push_doc_node(root, "lm_nav", DocRole::Landmark, UIA_GroupControlTypeId, L"Site navigation", L"", y, false);
	g_doc.nodes[nav_lm]->landmark_type = UIA_NavigationLandmarkTypeId;
	g_doc.nodes[nav_lm]->localized_landmark = L"navigation";
	g_doc.nodes[nav_lm]->aria_role = L"navigation";

	int lst = push_doc_node(nav_lm, "list", DocRole::List, UIA_ListControlTypeId, L"Links list", L"", y, false);
	const wchar_t *items[3] = {L"Home", L"Docs", L"Settings"};
	for (int i = 0; i < 3; ++i) {
		char key[16];
		sprintf(key, "li_%d", i + 1);
		int li = push_doc_node(lst, key, DocRole::ListItem, UIA_ListItemControlTypeId, items[i], items[i], y);
		g_doc.nodes[li]->size_of_set = 3;
		g_doc.nodes[li]->pos_in_set = i + 1;
		y += 22;
	}

	int dt = push_doc_node(root, "data_table", DocRole::DataTable, UIA_TableControlTypeId, L"Users Table", L"", y, false);
	g_doc.nodes[dt]->is_table_pattern = true;
	g_doc.nodes[dt]->row_count = 3;
	g_doc.nodes[dt]->col_count = 2;
	auto add_tcell = [&](const std::string &key, DocRole r, long ct, const wchar_t *txt, int row, int col, int cspan) {
		int c = push_doc_node(dt, key, r, ct, txt, txt, y);
		g_doc.nodes[c]->row = row;
		g_doc.nodes[c]->col = col;
		g_doc.nodes[c]->col_span = cspan;
		y += 20;
	};
	add_tcell("dt_h0", DocRole::HeaderCell, UIA_HeaderItemControlTypeId, L"Name", 0, 0, 1);
	add_tcell("dt_h1", DocRole::HeaderCell, UIA_HeaderItemControlTypeId, L"Role", 0, 1, 1);
	add_tcell("dt_c10", DocRole::DataCell, UIA_DataItemControlTypeId, L"Alice", 1, 0, 1);
	add_tcell("dt_c11", DocRole::DataCell, UIA_DataItemControlTypeId, L"Admin", 1, 1, 1);
	add_tcell("dt_c20", DocRole::DataCell, UIA_DataItemControlTypeId, L"Merged Note", 2, 0, 2);

	int lt = push_doc_node(root, "layout_table", DocRole::LayoutTable, UIA_TableControlTypeId, L"Layout Grid", L"", y, false);
	g_doc.nodes[lt]->is_table_pattern = false;
	g_doc.nodes[lt]->aria_role = L"presentation";
	push_doc_node(lt, "lt_c0", DocRole::DataCell, UIA_DataItemControlTypeId, L"Left Cell", L"Left Cell", y);
	push_doc_node(lt, "lt_c1", DocRole::DataCell, UIA_DataItemControlTypeId, L"Right Cell", L"Right Cell", y);
	y += 24;

	int form_lm = push_doc_node(root, "lm_form", DocRole::Landmark, UIA_GroupControlTypeId, L"Contact Form", L"", y, false);
	g_doc.nodes[form_lm]->landmark_type = UIA_FormLandmarkTypeId;
	g_doc.nodes[form_lm]->localized_landmark = L"form";
	g_doc.nodes[form_lm]->aria_role = L"form";

	int f_edit = push_doc_node(form_lm, "form_edit", DocRole::Edit, UIA_EditControlTypeId, L"Email", L"user@example.com", y);
	g_doc.nodes[f_edit]->focusable = true;
	g_doc.nodes[f_edit]->read_only = false;
	g_doc.nodes[f_edit]->value = L"user@example.com";
	y += 24;

	int f_chk = push_doc_node(form_lm, "form_chk", DocRole::CheckBox, UIA_CheckBoxControlTypeId, L"Subscribe", L"Subscribe", y);
	g_doc.nodes[f_chk]->focusable = true;
	y += 24;

	int f_cmb = push_doc_node(form_lm, "form_combo", DocRole::ComboBox, UIA_ComboBoxControlTypeId, L"Country", L"Poland", y);
	g_doc.nodes[f_cmb]->focusable = true;
	g_doc.nodes[f_cmb]->value = L"Poland";
	y += 24;

	int f_btn = push_doc_node(form_lm, "form_btn", DocRole::Button, UIA_ButtonControlTypeId, L"Send Form", L"Send Form", y);
	g_doc.nodes[f_btn]->focusable = true;
	y += 24;

	int srch_lm = push_doc_node(root, "lm_search", DocRole::Landmark, UIA_GroupControlTypeId, L"Search Box", L"", y, false);
	g_doc.nodes[srch_lm]->landmark_type = UIA_SearchLandmarkTypeId;
	g_doc.nodes[srch_lm]->localized_landmark = L"search";
	g_doc.nodes[srch_lm]->aria_role = L"search";
	int s_edit = push_doc_node(srch_lm, "search_edit", DocRole::Edit, UIA_EditControlTypeId, L"Search query", L"", y);
	g_doc.nodes[s_edit]->focusable = true;
	g_doc.nodes[s_edit]->read_only = false;
	y += 24;

	int app_embed = push_doc_node(root, "app_embed", DocRole::AppEmbed, UIA_PaneControlTypeId, L"Embedded Application", L"", y, false);
	g_doc.nodes[app_embed]->aria_role = L"application";
	int app_btn = push_doc_node(app_embed, "app_widget", DocRole::Button, UIA_ButtonControlTypeId, L"Canvas Widget", L"Canvas Widget", y);
	g_doc.nodes[app_btn]->focusable = true;
	y += 24;

	int live = push_doc_node(root, "live", DocRole::LiveRegion, UIA_TextControlTypeId, L"Live Status", L"Initial live status", y);
	g_doc.nodes[live]->live_setting = 1;

	// Fix landmark text spans to cover descendants.
	for (auto it = g_doc.nodes.rbegin(); it != g_doc.nodes.rend(); ++it) {
		auto &n = *it;
		if (!n->children.empty()) {
			int s = INT_MAX;
			int e = 0;
			for (int cid : n->children) {
				DocNode *c = g_doc.get(cid);
				if (c) {
					s = std::min(s, c->text_start);
					e = std::max(e, c->text_end);
				}
			}
			if (s <= e) {
				n->text_start = s;
				n->text_end = e;
			}
		}
	}
	g_doc.nodes[0]->text_start = 0;
	g_doc.nodes[0]->text_end = static_cast<int>(g_doc.buffer.size());
	g_doc.focused_id = 0;
}

static void build_1000_doc() {
	clear_doc();
	int root = push_doc_node(
		-1, "doc", DocRole::Document, UIA_DocumentControlTypeId, L"Large 1000-Node Document", L"", 0, false
	);
	g_doc.root_id = root;
	g_doc.nodes[0]->focusable = true;
	for (int i = 0; i < 1000; ++i) {
		char key[32];
		wchar_t txt[64];
		sprintf(key, "node_%04d", i);
		wsprintfW(txt, L"Document paragraph item %04d", i);
		int nid = push_doc_node(root, key, DocRole::Paragraph, UIA_TextControlTypeId, txt, txt, 16 + i * 20);
		if (i % 20 == 0) {
			g_doc.nodes[nid]->role = DocRole::Heading;
			g_doc.nodes[nid]->heading_level = 2;
			g_doc.nodes[nid]->style_id = StyleId_Heading2;
		}
	}
	g_doc.nodes[0]->text_end = static_cast<int>(g_doc.buffer.size());
	g_doc.focused_id = 0;
}

static void build_blank_doc() {
	clear_doc();
	int root = push_doc_node(
		-1, "doc", DocRole::Document, UIA_DocumentControlTypeId, L"Blank Document", L"", 0, false
	);
	g_doc.root_id = root;
	g_doc.nodes[0]->focusable = true;
	g_doc.focused_id = 0;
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
		reply = (GetForegroundWindow() == g_doc.hwnd) ? "OK 1" : "OK 0";
	} else if (cmd == "focus") {
		DocNode *n = g_doc.find(arg);
		if (!n || !n->provider) {
			reply = "ERR unknown_node " + arg;
		} else {
			HRESULT hr = n->provider->SetFocus();
			reply = SUCCEEDED(hr) ? "OK" : "ERR not_focusable";
		}
	} else if (cmd == "invoke") {
		DocNode *n = g_doc.find(arg);
		if (!n || !n->provider) reply = "ERR unknown_node " + arg;
		else {
			n->provider->Invoke();
			reply = "OK";
		}
	} else if (cmd == "toggle") {
		DocNode *n = g_doc.find(arg);
		if (!n || !n->provider || n->role != DocRole::CheckBox) reply = "ERR unknown_checkbox " + arg;
		else {
			n->provider->Toggle();
			reply = (n->toggle_state == ToggleState_On) ? "OK on" : "OK off";
		}
	} else if (cmd == "set-value") {
		std::string id_str;
		std::string val_str;
		e2e::split_command(arg, id_str, val_str);
		DocNode *n = g_doc.find(id_str);
		if (!n || !n->provider) reply = "ERR unknown_node " + id_str;
		else {
			n->provider->SetValue(e2e::utf8_to_wide(val_str).c_str());
			reply = "OK";
		}
	} else if (cmd == "live-update") {
		DocNode *live = g_doc.find("live");
		if (!live || !live->provider) {
			reply = "ERR no_live_region";
		} else {
			std::wstring w = e2e::utf8_to_wide(arg.empty() ? "Updated live alert" : arg);
			live->name = w;
			live->text_start = static_cast<int>(g_doc.buffer.size());
			g_doc.buffer += w;
			live->text_end = static_cast<int>(g_doc.buffer.size());
			g_doc.buffer.push_back(L'\n');
			g_doc.nodes[0]->text_end = static_cast<int>(g_doc.buffer.size());
			UiaRaiseAutomationEvent(
				static_cast<IRawElementProviderSimple *>(live->provider),
				UIA_LiveRegionChangedEventId
			);
			InvalidateRect(g_doc.hwnd, nullptr, TRUE);
			reply = "OK";
		}
	} else if (cmd == "add-node") {
		std::wstring w = e2e::utf8_to_wide(arg.empty() ? "Dynamic paragraph" : arg);
		char key[32];
		sprintf(key, "dyn_%zu", g_doc.nodes.size());
		int y = 480 + static_cast<int>(g_doc.nodes.size()) * 20;
		int nid = push_doc_node(g_doc.root_id, key, DocRole::Paragraph, UIA_TextControlTypeId, w, w, y);
		g_doc.nodes[0]->text_end = static_cast<int>(g_doc.buffer.size());
		int rid[2] = {UiaAppendRuntimeId, 1000 + nid};
		UiaRaiseStructureChangedEvent(
			static_cast<IRawElementProviderSimple *>(g_doc.nodes[static_cast<size_t>(nid)]->provider),
			StructureChangeType_ChildAdded,
			rid,
			2
		);
		UiaRaiseAutomationEvent(
			static_cast<IRawElementProviderSimple *>(g_doc.nodes[0]->provider),
			UIA_Text_TextChangedEventId
		);
		reply = "OK " + std::string(key);
	} else if (cmd == "remove-node") {
		DocNode *target = g_doc.find(arg);
		if (!target || target->id == g_doc.root_id) {
			reply = "ERR cannot_remove " + arg;
		} else {
			int target_id = target->id;
			DocNode *parent = g_doc.get(target->parent_id);
			if (parent) {
				auto &ch = parent->children;
				ch.erase(std::remove(ch.begin(), ch.end(), target_id), ch.end());
			}
			int span_start = target->text_start;
			int span_end = target->text_end;
			int buf_len = static_cast<int>(g_doc.buffer.size());
			if (span_end > span_start && span_end < buf_len &&
			    g_doc.buffer[static_cast<size_t>(span_end)] == L'\n') {
				++span_end;
			}
			std::vector<int> stack{target_id};
			while (!stack.empty()) {
				int nid = stack.back();
				stack.pop_back();
				if (nid < 0 || nid >= static_cast<int>(g_doc.nodes.size())) continue;
				DocNode *dn = g_doc.nodes[static_cast<size_t>(nid)].get();
				if (!dn || dn->removed) continue;
				for (int cid : dn->children) {
					stack.push_back(cid);
				}
				dn->children.clear();
				dn->removed = true;
				g_doc.by_key.erase(dn->key);
				if (g_doc.focused_id == nid) {
					g_doc.focused_id = g_doc.root_id;
				}
				if (dn->text_end > dn->text_start) {
					if (span_end == span_start || dn->text_start < span_start) {
						span_start = dn->text_start;
					}
					if (dn->text_end > span_end) {
						span_end = dn->text_end;
						if (span_end < buf_len &&
						    g_doc.buffer[static_cast<size_t>(span_end)] == L'\n') {
							++span_end;
						}
					}
				}
				dn->text_start = 0;
				dn->text_end = 0;
				if (dn->provider) {
					UiaDisconnectProvider(static_cast<IRawElementProviderSimple *>(dn->provider));
					dn->provider->Release();
					dn->provider = nullptr;
				}
			}
			if (span_end > span_start && span_start >= 0 &&
			    span_end <= static_cast<int>(g_doc.buffer.size())) {
				int delta = span_end - span_start;
				g_doc.buffer.erase(static_cast<size_t>(span_start), static_cast<size_t>(delta));
				for (auto &n : g_doc.nodes) {
					if (n->removed) continue;
					if (n->text_start >= span_end) {
						n->text_start -= delta;
						n->text_end -= delta;
					} else if (n->text_end > span_start) {
						n->text_end = std::max(n->text_start, n->text_end - delta);
					}
				}
				int new_len = static_cast<int>(g_doc.buffer.size());
				g_doc.sel_start = std::clamp(g_doc.sel_start, 0, new_len);
				g_doc.sel_end = std::clamp(g_doc.sel_end, g_doc.sel_start, new_len);
			}
			int rid[2] = {UiaAppendRuntimeId, 1000 + target_id};
			if (parent && parent->provider) {
				UiaRaiseStructureChangedEvent(
					static_cast<IRawElementProviderSimple *>(parent->provider),
					StructureChangeType_ChildRemoved,
					rid,
					2
				);
			}
			DocNode *root = g_doc.get(g_doc.root_id);
			if (root && root->provider) {
				UiaRaiseAutomationEvent(
					static_cast<IRawElementProviderSimple *>(root->provider),
					UIA_Text_TextChangedEventId
				);
			}
			InvalidateRect(g_doc.hwnd, nullptr, TRUE);
			reply = "OK";
		}
	} else if (cmd == "load-1000") {
		build_1000_doc();
		InvalidateRect(g_doc.hwnd, nullptr, TRUE);
		reply = "OK";
	} else if (cmd == "load-blank") {
		build_blank_doc();
		InvalidateRect(g_doc.hwnd, nullptr, TRUE);
		reply = "OK";
	} else if (cmd == "load-default") {
		build_default_doc();
		InvalidateRect(g_doc.hwnd, nullptr, TRUE);
		reply = "OK";
	} else if (cmd == "quit") {
		quit_flag = true;
		reply = "OK";
	} else {
		reply = "ERR unknown_command " + cmd;
	}
	return reply;
}

static void move_focus(int delta) {
	std::vector<DocNode *> focusables;
	for (const auto &np : g_doc.nodes) {
		if (!np->removed && np->focusable && np->id != g_doc.root_id) {
			focusables.push_back(np.get());
		}
	}
	if (focusables.empty()) {
		return;
	}
	int cur_idx = -1;
	for (size_t i = 0; i < focusables.size(); ++i) {
		if (focusables[i]->id == g_doc.focused_id) {
			cur_idx = static_cast<int>(i);
			break;
		}
	}
	int n = static_cast<int>(focusables.size());
	int next_idx = (cur_idx < 0)
		? ((delta >= 0) ? 0 : n - 1)
		: ((cur_idx + delta + n) % n);
	DocNode *target = focusables[static_cast<size_t>(next_idx)];
	if (target && target->provider) {
		target->provider->SetFocus();
	}
}

static LRESULT CALLBACK main_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
	switch (msg) {
		case WM_GETOBJECT:
			if (static_cast<long>(lParam) == UiaRootObjectId) {
				DocNode *root = g_doc.get(g_doc.root_id);
				if (root && root->provider) {
					return UiaReturnRawElementProvider(
						hwnd, wParam, lParam, static_cast<IRawElementProviderSimple *>(root->provider)
					);
				}
			}
			break;
		case WM_KEYDOWN:
			if (wParam == VK_TAB) {
				move_focus((GetKeyState(VK_SHIFT) & 0x8000) ? -1 : 1);
				return 0;
			}
			if (wParam == VK_BACK) {
				DocNode *cur = g_doc.get(g_doc.focused_id);
				if (cur && cur->role == DocRole::Edit && !cur->read_only && !cur->value.empty() && cur->provider) {
					VARIANT old_v{}, new_v{};
					old_v.vt = VT_BSTR;
					old_v.bstrVal = SysAllocString(cur->value.c_str());
					cur->value.pop_back();
					new_v.vt = VT_BSTR;
					new_v.bstrVal = SysAllocString(cur->value.c_str());
					UiaRaiseAutomationPropertyChangedEvent(
						static_cast<IRawElementProviderSimple *>(cur->provider),
						UIA_ValueValuePropertyId,
						old_v,
						new_v
					);
					VariantClear(&old_v);
					VariantClear(&new_v);
					InvalidateRect(hwnd, nullptr, TRUE);
				}
				return 0;
			}
			break;
		case WM_CHAR:
			if (wParam >= 32) {
				DocNode *cur = g_doc.get(g_doc.focused_id);
				if (cur && cur->role == DocRole::Edit && !cur->read_only && cur->provider) {
					VARIANT old_v{}, new_v{};
					old_v.vt = VT_BSTR;
					old_v.bstrVal = SysAllocString(cur->value.c_str());
					cur->value.push_back(static_cast<wchar_t>(wParam));
					new_v.vt = VT_BSTR;
					new_v.bstrVal = SysAllocString(cur->value.c_str());
					UiaRaiseAutomationPropertyChangedEvent(
						static_cast<IRawElementProviderSimple *>(cur->provider),
						UIA_ValueValuePropertyId,
						old_v,
						new_v
					);
					VariantClear(&old_v);
					VariantClear(&new_v);
					InvalidateRect(hwnd, nullptr, TRUE);
				}
				return 0;
			}
			break;
		case WM_PAINT: {
			PAINTSTRUCT ps{};
			HDC hdc = BeginPaint(hwnd, &ps);
			RECT rc{};
			GetClientRect(hwnd, &rc);
			FillRect(hdc, &rc, reinterpret_cast<HBRUSH>(COLOR_WINDOW + 1));
			DrawTextW(hdc, g_doc.buffer.c_str(), -1, &rc, DT_LEFT | DT_TOP | DT_WORDBREAK);
			EndPaint(hwnd, &ps);
			return 0;
		}
		case E2E_WM_APP_CMD:
			e2e::StdinHarness::handle_wm_cmd(lParam, handle_stdin_command, nullptr);
			return 0;
		case WM_DESTROY:
			clear_doc();
			PostQuitMessage(0);
			return 0;
	}
	return DefWindowProcW(hwnd, msg, wParam, lParam);
}

int wmain(int argc, wchar_t **argv) {
	e2e::init_stdio();
	enum { ModeDefault, Mode1000, ModeBlank } mode = ModeDefault;
	for (int i = 1; i < argc; ++i) {
		if (wcscmp(argv[i], L"--1000-nodes") == 0) mode = Mode1000;
		else if (wcscmp(argv[i], L"--blank") == 0) mode = ModeBlank;
	}

	CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);

	WNDCLASSEXW wc{};
	wc.cbSize = sizeof(wc);
	wc.lpfnWndProc = main_wnd_proc;
	wc.hInstance = GetModuleHandleW(nullptr);
	wc.lpszClassName = L"E2E_UIA_DOCUMENT";
	wc.hbrBackground = reinterpret_cast<HBRUSH>(COLOR_WINDOW + 1);
	wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
	RegisterClassExW(&wc);

	g_doc.hwnd = CreateWindowExW(
		0, L"E2E_UIA_DOCUMENT", L"UIA Document Test App",
		WS_OVERLAPPEDWINDOW,
		CW_USEDEFAULT, CW_USEDEFAULT, 760, 520,
		nullptr, nullptr, wc.hInstance, nullptr
	);
	if (mode == Mode1000) build_1000_doc();
	else if (mode == ModeBlank) build_blank_doc();
	else build_default_doc();

	ShowWindow(g_doc.hwnd, SW_SHOW);
	UpdateWindow(g_doc.hwnd);
	SetFocus(g_doc.hwnd);

	e2e::StdinHarness harness(g_doc.hwnd);
	harness.start();
	e2e::emit_ready(g_doc.hwnd);

	MSG msg{};
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}

	clear_doc();
	CoUninitialize();
	return 0;
}
