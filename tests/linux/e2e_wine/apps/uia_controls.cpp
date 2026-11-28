#include "common.h"

#include <ole2.h>
#include <uiautomation.h>

#include <algorithm>
#include <atomic>
#include <cmath>
#include <map>
#include <memory>
#include <string>
#include <vector>

#ifndef UIA_LiveSettingPropertyId
#define UIA_LiveSettingPropertyId 30135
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
#ifndef UIA_SelectionItem_ElementSelectedEventId
#define UIA_SelectionItem_ElementSelectedEventId 20012
#endif
#ifndef UIA_Text_TextSelectionChangedEventId
#define UIA_Text_TextSelectionChangedEventId 20014
#endif
#ifndef UIA_Text_TextChangedEventId
#define UIA_Text_TextChangedEventId 20015
#endif

static void raise_notification_safe(
	IRawElementProviderSimple *provider,
	enum NotificationKind kind,
	enum NotificationProcessing processing,
	const wchar_t *text
) {
	using Fn = HRESULT(WINAPI *)(
		IRawElementProviderSimple *,
		enum NotificationKind,
		enum NotificationProcessing,
		BSTR,
		BSTR
	);
	HMODULE mod = GetModuleHandleW(L"uiautomationcore.dll");
	if (!mod) {
		mod = LoadLibraryW(L"uiautomationcore.dll");
	}
	if (mod) {
		auto fn = reinterpret_cast<Fn>(
			reinterpret_cast<void *>(GetProcAddress(mod, "UiaRaiseNotificationEvent"))
		);
		if (fn) {
			BSTR msg = SysAllocString(text);
			BSTR act = SysAllocString(L"e2e-notify");
			fn(provider, kind, processing, msg, act);
			SysFreeString(msg);
			SysFreeString(act);
			return;
		}
	}
	UiaRaiseAutomationEvent(provider, UIA_LiveRegionChangedEventId);
}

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

enum class CtrlKind {
	Root,
	Button,
	CheckBox,
	Edit,
	Slider,
	ComboBox,
	List,
	ListItem,
	Table,
	HeaderItem,
	DataItem,
	StatusBar,
	Group,
};

struct CtrlNode;
class CtrlProvider;

struct CtrlNode {
	int id = 0;
	std::string key;
	CtrlKind kind = CtrlKind::Group;
	long control_type = UIA_GroupControlTypeId;
	std::wstring name;
	std::wstring automation_id;
	std::wstring value;
	bool enabled = true;
	bool focusable = false;
	bool read_only = false;
	ToggleState toggle_state = ToggleState_Off;
	double range_val = 50.0;
	double range_min = 0.0;
	double range_max = 100.0;
	ExpandCollapseState expand_state = ExpandCollapseState_Collapsed;
	bool selected = false;
	int row = 0;
	int col = 0;
	int row_count = 0;
	int col_count = 0;
	int live_setting = 0;
	int invoke_count = 0;
	RECT local_rc{0, 0, 100, 24};

	int parent_id = -1;
	std::vector<int> children;
	CtrlProvider *provider = nullptr;
};

struct UiaAppModel {
	HWND hwnd = nullptr;
	int root_id = 0;
	int focused_id = -1;
	bool disconnected = false;
	std::vector<std::unique_ptr<CtrlNode>> nodes;
	std::map<std::string, int> by_key;

	CtrlNode *get(int id) const {
		if (id < 0 || id >= static_cast<int>(nodes.size())) {
			return nullptr;
		}
		return nodes[static_cast<size_t>(id)].get();
	}

	CtrlNode *find(const std::string &id_or_key) const {
		auto it = by_key.find(id_or_key);
		if (it != by_key.end()) {
			return get(it->second);
		}
		char *endp = nullptr;
		long num = strtol(id_or_key.c_str(), &endp, 10);
		if (endp && *endp == '\0' && num >= 0 && num < static_cast<long>(nodes.size())) {
			return get(static_cast<int>(num));
		}
		return nullptr;
	}
};

static UiaAppModel g_model;

class CtrlTextRangeProvider;
class CtrlTextProvider;

class CtrlProvider :
	public IRawElementProviderSimple,
	public IRawElementProviderFragment,
	public IRawElementProviderFragmentRoot,
	public IInvokeProvider,
	public IToggleProvider,
	public IValueProvider,
	public IRangeValueProvider,
	public IExpandCollapseProvider,
	public ISelectionProvider,
	public ISelectionItemProvider,
	public IGridProvider,
	public ITableProvider,
	public IGridItemProvider,
	public ITableItemProvider {
public:
	CtrlProvider(UiaAppModel *model, int node_id)
		: m_ref(1), m_model(model), m_node_id(node_id) {}
	virtual ~CtrlProvider() = default;

	CtrlNode *node() const { return m_model->get(m_node_id); }
	ITextProvider *make_text_provider();

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) {
			return E_POINTER;
		}
		CtrlNode *n = node();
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
		if (riid == IID_IRawElementProviderFragmentRoot && n && n->kind == CtrlKind::Root) {
			*ppv = static_cast<IRawElementProviderFragmentRoot *>(this);
			AddRef();
			return S_OK;
		}
		if (n) {
			if (riid == IID_IInvokeProvider && n->kind == CtrlKind::Button) {
				*ppv = static_cast<IInvokeProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_IToggleProvider && n->kind == CtrlKind::CheckBox) {
				*ppv = static_cast<IToggleProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_IValueProvider &&
			    (n->kind == CtrlKind::Edit || n->kind == CtrlKind::ComboBox ||
			     n->kind == CtrlKind::StatusBar)) {
				*ppv = static_cast<IValueProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_IRangeValueProvider && n->kind == CtrlKind::Slider) {
				*ppv = static_cast<IRangeValueProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_IExpandCollapseProvider && n->kind == CtrlKind::ComboBox) {
				*ppv = static_cast<IExpandCollapseProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_ISelectionProvider &&
			    (n->kind == CtrlKind::List || n->kind == CtrlKind::ComboBox)) {
				*ppv = static_cast<ISelectionProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_ISelectionItemProvider && n->kind == CtrlKind::ListItem) {
				*ppv = static_cast<ISelectionItemProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_IGridProvider && n->kind == CtrlKind::Table) {
				*ppv = static_cast<IGridProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_ITableProvider && n->kind == CtrlKind::Table) {
				*ppv = static_cast<ITableProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_IGridItemProvider &&
			    (n->kind == CtrlKind::DataItem || n->kind == CtrlKind::HeaderItem)) {
				*ppv = static_cast<IGridItemProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_ITableItemProvider &&
			    (n->kind == CtrlKind::DataItem || n->kind == CtrlKind::HeaderItem)) {
				*ppv = static_cast<ITableItemProvider *>(this);
				AddRef();
				return S_OK;
			}
			if (riid == IID_ITextProvider && n->kind == CtrlKind::Edit) {
				*ppv = make_text_provider();
				return S_OK;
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

	// IRawElementProviderSimple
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
		CtrlNode *n = node();
		if (!n) {
			return S_OK;
		}
		switch (patternId) {
			case UIA_InvokePatternId:
				if (n->kind == CtrlKind::Button) {
					*pRetVal = static_cast<IInvokeProvider *>(this);
				}
				break;
			case UIA_TogglePatternId:
				if (n->kind == CtrlKind::CheckBox) {
					*pRetVal = static_cast<IToggleProvider *>(this);
				}
				break;
			case UIA_ValuePatternId:
				if (n->kind == CtrlKind::Edit || n->kind == CtrlKind::ComboBox ||
				    n->kind == CtrlKind::StatusBar) {
					*pRetVal = static_cast<IValueProvider *>(this);
				}
				break;
			case UIA_RangeValuePatternId:
				if (n->kind == CtrlKind::Slider) {
					*pRetVal = static_cast<IRangeValueProvider *>(this);
				}
				break;
			case UIA_ExpandCollapsePatternId:
				if (n->kind == CtrlKind::ComboBox) {
					*pRetVal = static_cast<IExpandCollapseProvider *>(this);
				}
				break;
			case UIA_SelectionPatternId:
				if (n->kind == CtrlKind::List || n->kind == CtrlKind::ComboBox) {
					*pRetVal = static_cast<ISelectionProvider *>(this);
				}
				break;
			case UIA_SelectionItemPatternId:
				if (n->kind == CtrlKind::ListItem) {
					*pRetVal = static_cast<ISelectionItemProvider *>(this);
				}
				break;
			case UIA_GridPatternId:
				if (n->kind == CtrlKind::Table) {
					*pRetVal = static_cast<IGridProvider *>(this);
				}
				break;
			case UIA_TablePatternId:
				if (n->kind == CtrlKind::Table) {
					*pRetVal = static_cast<ITableProvider *>(this);
				}
				break;
			case UIA_GridItemPatternId:
				if (n->kind == CtrlKind::DataItem || n->kind == CtrlKind::HeaderItem) {
					*pRetVal = static_cast<IGridItemProvider *>(this);
				}
				break;
			case UIA_TableItemPatternId:
				if (n->kind == CtrlKind::DataItem || n->kind == CtrlKind::HeaderItem) {
					*pRetVal = static_cast<ITableItemProvider *>(this);
				}
				break;
			case UIA_TextPatternId:
				if (n->kind == CtrlKind::Edit) {
					*pRetVal = make_text_provider();
					return S_OK;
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
		CtrlNode *n = node();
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
				if (!n->automation_id.empty()) {
					pRetVal->vt = VT_BSTR;
					pRetVal->bstrVal = SysAllocString(n->automation_id.c_str());
				}
				break;
			case UIA_IsEnabledPropertyId:
				pRetVal->vt = VT_BOOL;
				pRetVal->boolVal = n->enabled ? VARIANT_TRUE : VARIANT_FALSE;
				break;
			case UIA_IsKeyboardFocusablePropertyId:
				pRetVal->vt = VT_BOOL;
				pRetVal->boolVal = (n->focusable && n->enabled) ? VARIANT_TRUE : VARIANT_FALSE;
				break;
			case UIA_HasKeyboardFocusPropertyId:
				pRetVal->vt = VT_BOOL;
				pRetVal->boolVal = (m_model->focused_id == m_node_id) ? VARIANT_TRUE : VARIANT_FALSE;
				break;
			case UIA_IsControlElementPropertyId:
			case UIA_IsContentElementPropertyId:
				pRetVal->vt = VT_BOOL;
				pRetVal->boolVal = VARIANT_TRUE;
				break;
			case UIA_NativeWindowHandlePropertyId:
				if (n->kind == CtrlKind::Root) {
					pRetVal->vt = VT_I4;
					pRetVal->lVal = static_cast<LONG>(reinterpret_cast<intptr_t>(m_model->hwnd));
				}
				break;
			case UIA_LiveSettingPropertyId:
				if (n->live_setting > 0) {
					pRetVal->vt = VT_I4;
					pRetVal->lVal = n->live_setting;
				}
				break;
			case UIA_ValueValuePropertyId:
				if (n->kind == CtrlKind::Edit || n->kind == CtrlKind::ComboBox ||
				    n->kind == CtrlKind::StatusBar) {
					pRetVal->vt = VT_BSTR;
					pRetVal->bstrVal = SysAllocString(n->value.c_str());
				}
				break;
			case UIA_ValueIsReadOnlyPropertyId:
				if (n->kind == CtrlKind::Edit) {
					pRetVal->vt = VT_BOOL;
					pRetVal->boolVal = n->read_only ? VARIANT_TRUE : VARIANT_FALSE;
				}
				break;
			case UIA_ToggleToggleStatePropertyId:
				if (n->kind == CtrlKind::CheckBox) {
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
		CtrlNode *n = node();
		if (n && n->kind == CtrlKind::Root && m_model->hwnd) {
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
		CtrlNode *n = node();
		if (!n) {
			return S_OK;
		}
		CtrlNode *target = nullptr;
		if (direction == NavigateDirection_Parent) {
			if (n->parent_id >= 0) {
				target = m_model->get(n->parent_id);
			}
		} else if (direction == NavigateDirection_FirstChild) {
			if (!n->children.empty()) {
				target = m_model->get(n->children.front());
			}
		} else if (direction == NavigateDirection_LastChild) {
			if (!n->children.empty()) {
				target = m_model->get(n->children.back());
			}
		} else if (direction == NavigateDirection_NextSibling ||
		           direction == NavigateDirection_PreviousSibling) {
			CtrlNode *parent = m_model->get(n->parent_id);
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
		CtrlNode *n = node();
		if (!n || n->kind == CtrlKind::Root) {
			return S_OK;
		}
		SAFEARRAY *sa = SafeArrayCreateVector(VT_I4, 0, 2);
		LONG idx0 = 0;
		LONG idx1 = 1;
		int v0 = UiaAppendRuntimeId;
		int v1 = m_node_id + 1;
		SafeArrayPutElement(sa, &idx0, &v0);
		SafeArrayPutElement(sa, &idx1, &v1);
		*pRetVal = sa;
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE get_BoundingRectangle(struct UiaRect *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		RECT rc = n ? n->local_rc : RECT{0, 0, 100, 24};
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
		CtrlNode *n = node();
		if (!n || !n->focusable || !n->enabled) {
			return E_INVALIDARG;
		}
		m_model->focused_id = m_node_id;
		InvalidateRect(m_model->hwnd, nullptr, TRUE);
		UiaRaiseAutomationEvent(static_cast<IRawElementProviderSimple *>(this), UIA_AutomationFocusChangedEventId);
		return S_OK;
	}

	HRESULT STDMETHODCALLTYPE get_FragmentRoot(IRawElementProviderFragmentRoot **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *root = m_model->get(m_model->root_id);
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
			CtrlNode *n = it->get();
			if (n->kind != CtrlKind::Root && PtInRect(&n->local_rc, pt) && n->provider) {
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
		CtrlNode *n = m_model->get(m_model->focused_id);
		if (n && n->provider) {
			*pRetVal = static_cast<IRawElementProviderFragment *>(n->provider);
			(*pRetVal)->AddRef();
		}
		return S_OK;
	}

	// IInvokeProvider
	HRESULT STDMETHODCALLTYPE Invoke() override {
		CtrlNode *n = node();
		if (!n || !n->enabled) {
			return UIA_E_ELEMENTNOTENABLED;
		}
		++n->invoke_count;
		InvalidateRect(m_model->hwnd, nullptr, TRUE);
		UiaRaiseAutomationEvent(static_cast<IRawElementProviderSimple *>(this), UIA_Invoke_InvokedEventId);
		return S_OK;
	}

	// IToggleProvider
	HRESULT STDMETHODCALLTYPE Toggle() override {
		CtrlNode *n = node();
		if (!n) {
			return E_FAIL;
		}
		VARIANT old_v{}, new_v{};
		VariantInit(&old_v);
		VariantInit(&new_v);
		old_v.vt = VT_I4;
		old_v.lVal = n->toggle_state;
		n->toggle_state = (n->toggle_state == ToggleState_On) ? ToggleState_Off : ToggleState_On;
		new_v.vt = VT_I4;
		new_v.lVal = n->toggle_state;
		InvalidateRect(m_model->hwnd, nullptr, TRUE);
		UiaRaiseAutomationPropertyChangedEvent(
			static_cast<IRawElementProviderSimple *>(this), UIA_ToggleToggleStatePropertyId, old_v, new_v
		);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ToggleState(enum ToggleState *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		*pRetVal = n ? n->toggle_state : ToggleState_Off;
		return S_OK;
	}

	// IValueProvider
	HRESULT STDMETHODCALLTYPE SetValue(LPCWSTR val) override {
		CtrlNode *n = node();
		if (!n) {
			return E_FAIL;
		}
		if (n->read_only) {
			return UIA_E_INVALIDOPERATION;
		}
		VARIANT old_v{}, new_v{};
		old_v.vt = VT_BSTR;
		old_v.bstrVal = SysAllocString(n->value.c_str());
		n->value = val ? val : L"";
		new_v.vt = VT_BSTR;
		new_v.bstrVal = SysAllocString(n->value.c_str());
		InvalidateRect(m_model->hwnd, nullptr, TRUE);
		UiaRaiseAutomationPropertyChangedEvent(
			static_cast<IRawElementProviderSimple *>(this), UIA_ValueValuePropertyId, old_v, new_v
		);
		VariantClear(&old_v);
		VariantClear(&new_v);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_Value(BSTR *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		*pRetVal = SysAllocString(n ? n->value.c_str() : L"");
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_IsReadOnly(WINBOOL *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		*pRetVal = (n && n->read_only) ? TRUE : FALSE;
		return S_OK;
	}

	// IRangeValueProvider
	HRESULT STDMETHODCALLTYPE SetValue(double val) override {
		CtrlNode *n = node();
		if (!n) {
			return E_FAIL;
		}
		if (val < n->range_min || val > n->range_max) {
			return E_INVALIDARG;
		}
		VARIANT old_v{}, new_v{};
		old_v.vt = VT_R8;
		old_v.dblVal = n->range_val;
		n->range_val = val;
		new_v.vt = VT_R8;
		new_v.dblVal = n->range_val;
		InvalidateRect(m_model->hwnd, nullptr, TRUE);
		UiaRaiseAutomationPropertyChangedEvent(
			static_cast<IRawElementProviderSimple *>(this), UIA_RangeValueValuePropertyId, old_v, new_v
		);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_Value(double *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		*pRetVal = n ? n->range_val : 0.0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_Maximum(double *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		*pRetVal = n ? n->range_max : 100.0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_Minimum(double *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		*pRetVal = n ? n->range_min : 0.0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_LargeChange(double *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = 10.0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_SmallChange(double *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = 1.0;
		return S_OK;
	}

	// IExpandCollapseProvider
	HRESULT STDMETHODCALLTYPE Expand() override {
		CtrlNode *n = node();
		if (!n) {
			return E_FAIL;
		}
		VARIANT old_v{}, new_v{};
		old_v.vt = VT_I4;
		old_v.lVal = n->expand_state;
		n->expand_state = ExpandCollapseState_Expanded;
		new_v.vt = VT_I4;
		new_v.lVal = n->expand_state;
		UiaRaiseAutomationPropertyChangedEvent(
			static_cast<IRawElementProviderSimple *>(this),
			UIA_ExpandCollapseExpandCollapseStatePropertyId,
			old_v,
			new_v
		);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Collapse() override {
		CtrlNode *n = node();
		if (!n) {
			return E_FAIL;
		}
		VARIANT old_v{}, new_v{};
		old_v.vt = VT_I4;
		old_v.lVal = n->expand_state;
		n->expand_state = ExpandCollapseState_Collapsed;
		new_v.vt = VT_I4;
		new_v.lVal = n->expand_state;
		UiaRaiseAutomationPropertyChangedEvent(
			static_cast<IRawElementProviderSimple *>(this),
			UIA_ExpandCollapseExpandCollapseStatePropertyId,
			old_v,
			new_v
		);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ExpandCollapseState(enum ExpandCollapseState *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		*pRetVal = n ? n->expand_state : ExpandCollapseState_Collapsed;
		return S_OK;
	}

	// ISelectionProvider
	HRESULT STDMETHODCALLTYPE GetSelection(SAFEARRAY **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		std::vector<IRawElementProviderSimple *> sel;
		if (n) {
			for (int cid : n->children) {
				CtrlNode *c = m_model->get(cid);
				if (c && c->selected && c->provider) {
					sel.push_back(static_cast<IRawElementProviderSimple *>(c->provider));
				}
			}
		}
		SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, static_cast<ULONG>(sel.size()));
		for (LONG i = 0; i < static_cast<LONG>(sel.size()); ++i) {
			SafeArrayPutElement(sa, &i, sel[static_cast<size_t>(i)]);
		}
		*pRetVal = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_CanSelectMultiple(WINBOOL *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = FALSE;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_IsSelectionRequired(WINBOOL *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = TRUE;
		return S_OK;
	}

	// ISelectionItemProvider
	HRESULT STDMETHODCALLTYPE Select() override {
		CtrlNode *n = node();
		if (!n) {
			return E_FAIL;
		}
		CtrlNode *parent = m_model->get(n->parent_id);
		if (parent) {
			for (int cid : parent->children) {
				CtrlNode *sib = m_model->get(cid);
				if (sib) {
					sib->selected = (cid == m_node_id);
				}
			}
			if (parent->kind == CtrlKind::ComboBox) {
				parent->value = n->name;
			}
		}
		n->selected = true;
		InvalidateRect(m_model->hwnd, nullptr, TRUE);
		UiaRaiseAutomationEvent(
			static_cast<IRawElementProviderSimple *>(this), UIA_SelectionItem_ElementSelectedEventId
		);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE AddToSelection() override { return Select(); }
	HRESULT STDMETHODCALLTYPE RemoveFromSelection() override {
		CtrlNode *n = node();
		if (n) {
			n->selected = false;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_IsSelected(WINBOOL *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		*pRetVal = (n && n->selected) ? TRUE : FALSE;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_SelectionContainer(
		IRawElementProviderSimple **pRetVal
	) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = nullptr;
		CtrlNode *n = node();
		CtrlNode *parent = n ? m_model->get(n->parent_id) : nullptr;
		if (parent && parent->provider) {
			*pRetVal = static_cast<IRawElementProviderSimple *>(parent->provider);
			(*pRetVal)->AddRef();
		}
		return S_OK;
	}

	// IGridProvider
	HRESULT STDMETHODCALLTYPE GetItem(
		int row, int column, IRawElementProviderSimple **pRetVal
	) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = nullptr;
		CtrlNode *n = node();
		if (!n) {
			return E_FAIL;
		}
		for (int cid : n->children) {
			CtrlNode *c = m_model->get(cid);
			if (c && c->row == row && c->col == column && c->provider) {
				*pRetVal = static_cast<IRawElementProviderSimple *>(c->provider);
				(*pRetVal)->AddRef();
				return S_OK;
			}
		}
		return E_INVALIDARG;
	}
	HRESULT STDMETHODCALLTYPE get_RowCount(int *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		*pRetVal = n ? n->row_count : 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ColumnCount(int *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		*pRetVal = n ? n->col_count : 0;
		return S_OK;
	}

	// ITableProvider
	HRESULT STDMETHODCALLTYPE GetRowHeaders(SAFEARRAY **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = SafeArrayCreateVector(VT_UNKNOWN, 0, 0);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetColumnHeaders(SAFEARRAY **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		std::vector<IRawElementProviderSimple *> hdrs;
		if (n) {
			for (int cid : n->children) {
				CtrlNode *c = m_model->get(cid);
				if (c && c->kind == CtrlKind::HeaderItem && c->provider) {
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
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = RowOrColumnMajor_RowMajor;
		return S_OK;
	}

	// IGridItemProvider
	HRESULT STDMETHODCALLTYPE get_Row(int *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		*pRetVal = n ? n->row : 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_Column(int *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		*pRetVal = n ? n->col : 0;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_RowSpan(int *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = 1;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ColumnSpan(int *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = 1;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_ContainingGrid(IRawElementProviderSimple **pRetVal) override {
		return get_SelectionContainer(pRetVal);
	}

	// ITableItemProvider
	HRESULT STDMETHODCALLTYPE GetRowHeaderItems(SAFEARRAY **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = SafeArrayCreateVector(VT_UNKNOWN, 0, 0);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetColumnHeaderItems(SAFEARRAY **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = node();
		CtrlNode *table = n ? m_model->get(n->parent_id) : nullptr;
		std::vector<IRawElementProviderSimple *> hdrs;
		if (table && n && n->kind == CtrlKind::DataItem) {
			for (int cid : table->children) {
				CtrlNode *c = m_model->get(cid);
				if (c && c->kind == CtrlKind::HeaderItem && c->col == n->col && c->provider) {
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

private:
	std::atomic<LONG> m_ref;
	UiaAppModel *m_model;
	int m_node_id;
};

class CtrlTextRangeProvider : public ITextRangeProvider {
public:
	CtrlTextRangeProvider(UiaAppModel *model, int node_id, int start, int end)
		: m_ref(1), m_model(model), m_node_id(node_id), m_start(start), m_end(end) {}
	virtual ~CtrlTextRangeProvider() = default;

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) {
			return E_POINTER;
		}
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

	std::wstring text_buf() const {
		CtrlNode *n = m_model->get(m_node_id);
		return n ? n->value : std::wstring();
	}

	HRESULT STDMETHODCALLTYPE Clone(ITextRangeProvider **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = new CtrlTextRangeProvider(m_model, m_node_id, m_start, m_end);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Compare(ITextRangeProvider *range, WINBOOL *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		auto *other = static_cast<CtrlTextRangeProvider *>(range);
		*pRetVal = (other && other->m_node_id == m_node_id &&
		            other->m_start == m_start && other->m_end == m_end)
		               ? TRUE
		               : FALSE;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE CompareEndpoints(
		enum TextPatternRangeEndpoint endpoint,
		ITextRangeProvider *targetRange,
		enum TextPatternRangeEndpoint targetEndpoint,
		int *pRetVal
	) override {
		if (!pRetVal || !targetRange) {
			return E_POINTER;
		}
		auto *other = static_cast<CtrlTextRangeProvider *>(targetRange);
		int a = (endpoint == TextPatternRangeEndpoint_Start) ? m_start : m_end;
		int b = (targetEndpoint == TextPatternRangeEndpoint_Start) ? other->m_start : other->m_end;
		*pRetVal = (a < b) ? -1 : (a > b ? 1 : 0);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE ExpandToEnclosingUnit(enum TextUnit unit) override {
		int len = static_cast<int>(text_buf().size());
		m_start = std::clamp(m_start, 0, len);
		m_end = std::clamp(m_end, m_start, len);
		if (unit == TextUnit_Character) {
			if (m_start < len) {
				m_end = m_start + 1;
			}
		} else if (unit == TextUnit_Word) {
			std::wstring t = text_buf();
			int s = m_start;
			while (s > 0 && t[static_cast<size_t>(s - 1)] != L' ') --s;
			int e = m_start;
			while (e < len && t[static_cast<size_t>(e)] != L' ') ++e;
			if (e < len && t[static_cast<size_t>(e)] == L' ') ++e;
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
		if (pRetVal) {
			*pRetVal = nullptr;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE FindText(
		BSTR text, WINBOOL backward, WINBOOL ignoreCase, ITextRangeProvider **pRetVal
	) override {
		(void)backward;
		(void)ignoreCase;
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = nullptr;
		if (!text) {
			return S_OK;
		}
		std::wstring t = text_buf();
		size_t pos = t.find(text, static_cast<size_t>(m_start));
		if (pos != std::wstring::npos && static_cast<int>(pos) <= m_end) {
			*pRetVal = new CtrlTextRangeProvider(
				m_model, m_node_id, static_cast<int>(pos), static_cast<int>(pos + wcslen(text))
			);
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetAttributeValue(
		TEXTATTRIBUTEID attributeId, VARIANT *pRetVal
	) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		VariantInit(pRetVal);
		if (attributeId == UIA_IsReadOnlyAttributeId) {
			CtrlNode *n = m_model->get(m_node_id);
			pRetVal->vt = VT_BOOL;
			pRetVal->boolVal = (n && n->read_only) ? VARIANT_TRUE : VARIANT_FALSE;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetBoundingRectangles(SAFEARRAY **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = m_model->get(m_node_id);
		RECT rc = n ? n->local_rc : RECT{0, 0, 100, 24};
		POINT pt{rc.left, rc.top};
		ClientToScreen(m_model->hwnd, &pt);
		SAFEARRAY *sa = SafeArrayCreateVector(VT_R8, 0, 4);
		double vals[4] = {
			static_cast<double>(pt.x),
			static_cast<double>(pt.y),
			static_cast<double>(rc.right - rc.left),
			static_cast<double>(rc.bottom - rc.top),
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
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = m_model->get(m_node_id);
		if (n && n->provider) {
			*pRetVal = static_cast<IRawElementProviderSimple *>(n->provider);
			(*pRetVal)->AddRef();
		} else {
			*pRetVal = nullptr;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetText(int maxLength, BSTR *pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		std::wstring t = text_buf();
		int len = static_cast<int>(t.size());
		int s = std::clamp(m_start, 0, len);
		int e = std::clamp(m_end, s, len);
		std::wstring sub = t.substr(static_cast<size_t>(s), static_cast<size_t>(e - s));
		if (maxLength >= 0 && static_cast<int>(sub.size()) > maxLength) {
			sub.resize(static_cast<size_t>(maxLength));
		}
		*pRetVal = SysAllocStringLen(sub.data(), static_cast<UINT>(sub.size()));
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Move(enum TextUnit unit, int count, int *pRetVal) override {
		(void)unit;
		int len = static_cast<int>(text_buf().size());
		int moved = 0;
		if (count > 0 && m_start < len) {
			int step = std::min(count, len - m_start);
			m_start += step;
			m_end = std::min(len, m_start + 1);
			moved = step;
		} else if (count < 0 && m_start > 0) {
			int step = std::min(-count, m_start);
			m_start -= step;
			m_end = std::min(len, m_start + 1);
			moved = -step;
		}
		if (pRetVal) {
			*pRetVal = moved;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE MoveEndpointByUnit(
		enum TextPatternRangeEndpoint endpoint, enum TextUnit unit, int count, int *pRetVal
	) override {
		(void)unit;
		int len = static_cast<int>(text_buf().size());
		int &pos = (endpoint == TextPatternRangeEndpoint_Start) ? m_start : m_end;
		int next = std::clamp(pos + count, 0, len);
		int moved = next - pos;
		pos = next;
		if (m_start > m_end) {
			if (endpoint == TextPatternRangeEndpoint_Start) {
				m_end = m_start;
			} else {
				m_start = m_end;
			}
		}
		if (pRetVal) {
			*pRetVal = moved;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE MoveEndpointByRange(
		enum TextPatternRangeEndpoint endpoint,
		ITextRangeProvider *targetRange,
		enum TextPatternRangeEndpoint targetEndpoint
	) override {
		if (!targetRange) {
			return E_POINTER;
		}
		auto *other = static_cast<CtrlTextRangeProvider *>(targetRange);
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
		CtrlNode *n = m_model->get(m_node_id);
		if (n && n->provider) {
			UiaRaiseAutomationEvent(
				static_cast<IRawElementProviderSimple *>(n->provider),
				UIA_Text_TextSelectionChangedEventId
			);
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE AddToSelection() override { return Select(); }
	HRESULT STDMETHODCALLTYPE RemoveFromSelection() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE ScrollIntoView(WINBOOL) override { return S_OK; }
	HRESULT STDMETHODCALLTYPE GetChildren(SAFEARRAY **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = SafeArrayCreateVector(VT_UNKNOWN, 0, 0);
		return S_OK;
	}

private:
	std::atomic<LONG> m_ref;
	UiaAppModel *m_model;
	int m_node_id;
	int m_start;
	int m_end;
};

class CtrlTextProvider : public ITextProvider {
public:
	CtrlTextProvider(UiaAppModel *model, int node_id)
		: m_ref(1), m_model(model), m_node_id(node_id) {}
	virtual ~CtrlTextProvider() = default;

	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) {
			return E_POINTER;
		}
		if (riid == IID_IUnknown || riid == IID_ITextProvider) {
			*ppv = static_cast<ITextProvider *>(this);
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

	HRESULT STDMETHODCALLTYPE GetSelection(SAFEARRAY **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, 1);
		LONG idx = 0;
		ITextRangeProvider *r = new CtrlTextRangeProvider(m_model, m_node_id, 0, 0);
		SafeArrayPutElement(sa, &idx, r);
		r->Release();
		*pRetVal = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetVisibleRanges(SAFEARRAY **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = m_model->get(m_node_id);
		int len = n ? static_cast<int>(n->value.size()) : 0;
		SAFEARRAY *sa = SafeArrayCreateVector(VT_UNKNOWN, 0, 1);
		LONG idx = 0;
		ITextRangeProvider *r = new CtrlTextRangeProvider(m_model, m_node_id, 0, len);
		SafeArrayPutElement(sa, &idx, r);
		r->Release();
		*pRetVal = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE RangeFromChild(
		IRawElementProviderSimple *, ITextRangeProvider **pRetVal
	) override {
		return get_DocumentRange(pRetVal);
	}
	HRESULT STDMETHODCALLTYPE RangeFromPoint(
		struct UiaPoint, ITextRangeProvider **pRetVal
	) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = new CtrlTextRangeProvider(m_model, m_node_id, 0, 0);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_DocumentRange(ITextRangeProvider **pRetVal) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		CtrlNode *n = m_model->get(m_node_id);
		int len = n ? static_cast<int>(n->value.size()) : 0;
		*pRetVal = new CtrlTextRangeProvider(m_model, m_node_id, 0, len);
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_SupportedTextSelection(
		enum SupportedTextSelection *pRetVal
	) override {
		if (!pRetVal) {
			return E_POINTER;
		}
		*pRetVal = SupportedTextSelection_Single;
		return S_OK;
	}

private:
	std::atomic<LONG> m_ref;
	UiaAppModel *m_model;
	int m_node_id;
};

ITextProvider *CtrlProvider::make_text_provider() {
	return new CtrlTextProvider(m_model, m_node_id);
}

static void clear_model() {
	std::vector<IRawElementProviderSimple *> provs;
	for (auto &n : g_model.nodes) {
		if (n->provider) {
			provs.push_back(static_cast<IRawElementProviderSimple *>(n->provider));
		}
	}
	if (!g_model.disconnected && !provs.empty()) {
		disconnect_all_safe(provs);
	}
	for (auto &n : g_model.nodes) {
		if (n->provider) {
			n->provider->Release();
			n->provider = nullptr;
		}
	}
	g_model.nodes.clear();
	g_model.by_key.clear();
	g_model.focused_id = -1;
	g_model.disconnected = false;
}

static int add_node(
	int parent_id,
	const std::string &key,
	CtrlKind kind,
	long ctrl_type,
	const std::wstring &name,
	RECT rc,
	bool focusable = false
) {
	auto node = std::make_unique<CtrlNode>();
	int id = static_cast<int>(g_model.nodes.size());
	node->id = id;
	node->key = key;
	node->kind = kind;
	node->control_type = ctrl_type;
	node->name = name;
	node->automation_id = e2e::utf8_to_wide(key);
	node->local_rc = rc;
	node->focusable = focusable;
	node->parent_id = parent_id;
	node->provider = new CtrlProvider(&g_model, id);
	if (parent_id >= 0) {
		g_model.nodes[static_cast<size_t>(parent_id)]->children.push_back(id);
	}
	g_model.by_key[key] = id;
	g_model.nodes.push_back(std::move(node));
	return id;
}

static void build_default_tree() {
	clear_model();
	g_model.root_id = add_node(-1, "root", CtrlKind::Root, UIA_WindowControlTypeId, L"UIA Controls Window", {0, 0, 760, 460}, false);
	add_node(0, "btn", CtrlKind::Button, UIA_ButtonControlTypeId, L"Submit", {16, 16, 140, 44}, true);
	add_node(0, "chk", CtrlKind::CheckBox, UIA_CheckBoxControlTypeId, L"Accept terms", {160, 16, 320, 44}, true);

	int edit = add_node(0, "edit", CtrlKind::Edit, UIA_EditControlTypeId, L"Username", {16, 56, 260, 84}, true);
	g_model.nodes[static_cast<size_t>(edit)]->value = L"alice";

	int ro = add_node(0, "ro_edit", CtrlKind::Edit, UIA_EditControlTypeId, L"Readonly Info", {280, 56, 520, 84}, true);
	g_model.nodes[static_cast<size_t>(ro)]->read_only = true;
	g_model.nodes[static_cast<size_t>(ro)]->value = L"Locked value";

	int dis = add_node(0, "disabled_btn", CtrlKind::Button, UIA_ButtonControlTypeId, L"Disabled Action", {540, 56, 700, 84}, true);
	g_model.nodes[static_cast<size_t>(dis)]->enabled = false;

	add_node(0, "slider", CtrlKind::Slider, UIA_SliderControlTypeId, L"Volume", {16, 98, 260, 126}, true);

	int combo = add_node(0, "combo", CtrlKind::ComboBox, UIA_ComboBoxControlTypeId, L"Theme", {280, 98, 480, 126}, true);
	g_model.nodes[static_cast<size_t>(combo)]->value = L"Light";
	int c1 = add_node(combo, "combo_light", CtrlKind::ListItem, UIA_ListItemControlTypeId, L"Light", {280, 128, 480, 148}, true);
	g_model.nodes[static_cast<size_t>(c1)]->selected = true;
	add_node(combo, "combo_dark", CtrlKind::ListItem, UIA_ListItemControlTypeId, L"Dark", {280, 148, 480, 168}, true);

	int list = add_node(0, "list", CtrlKind::List, UIA_ListControlTypeId, L"Fruits", {16, 140, 240, 230}, true);
	int l1 = add_node(list, "list_apple", CtrlKind::ListItem, UIA_ListItemControlTypeId, L"Apple", {20, 144, 236, 168}, true);
	g_model.nodes[static_cast<size_t>(l1)]->selected = true;
	add_node(list, "list_banana", CtrlKind::ListItem, UIA_ListItemControlTypeId, L"Banana", {20, 170, 236, 194}, true);
	add_node(list, "list_cherry", CtrlKind::ListItem, UIA_ListItemControlTypeId, L"Cherry", {20, 196, 236, 220}, true);

	int table = add_node(0, "table", CtrlKind::Table, UIA_TableControlTypeId, L"Metrics", {280, 180, 680, 310}, true);
	g_model.nodes[static_cast<size_t>(table)]->row_count = 3;
	g_model.nodes[static_cast<size_t>(table)]->col_count = 2;
	auto add_cell = [&](const std::string &key, CtrlKind kind, long ct, const std::wstring &name, int r, int c) {
		int cid = add_node(table, key, kind, ct, name, {284 + c * 180, 184 + r * 32, 460 + c * 180, 214 + r * 32}, true);
		g_model.nodes[static_cast<size_t>(cid)]->row = r;
		g_model.nodes[static_cast<size_t>(cid)]->col = c;
	};
	add_cell("hdr_metric", CtrlKind::HeaderItem, UIA_HeaderItemControlTypeId, L"Metric", 0, 0);
	add_cell("hdr_score", CtrlKind::HeaderItem, UIA_HeaderItemControlTypeId, L"Score", 0, 1);
	add_cell("cell_0_0", CtrlKind::DataItem, UIA_DataItemControlTypeId, L"CPU", 1, 0);
	add_cell("cell_0_1", CtrlKind::DataItem, UIA_DataItemControlTypeId, L"95", 1, 1);
	add_cell("cell_1_0", CtrlKind::DataItem, UIA_DataItemControlTypeId, L"RAM", 2, 0);
	add_cell("cell_1_1", CtrlKind::DataItem, UIA_DataItemControlTypeId, L"80", 2, 1);

	int sb = add_node(0, "statusbar", CtrlKind::StatusBar, UIA_StatusBarControlTypeId, L"Status", {16, 400, 740, 430}, false);
	g_model.nodes[static_cast<size_t>(sb)]->live_setting = 1;
	g_model.nodes[static_cast<size_t>(sb)]->value = L"Ready";

	g_model.focused_id = 1;
}

static void build_nested_50_tree() {
	clear_model();
	g_model.root_id = add_node(-1, "root", CtrlKind::Root, UIA_WindowControlTypeId, L"UIA Nested 50 Window", {0, 0, 760, 460}, false);
	int parent = g_model.root_id;
	for (int i = 0; i < 50; ++i) {
		char key[32];
		wchar_t name[64];
		sprintf(key, "group_%d", i);
		wsprintfW(name, L"Nested Group %d", i);
		parent = add_node(parent, key, CtrlKind::Group, UIA_GroupControlTypeId, name, {16, 16, 600, 300}, false);
	}
	int leaf = add_node(parent, "leaf_btn", CtrlKind::Button, UIA_ButtonControlTypeId, L"Deep Leaf Button", {24, 24, 220, 56}, true);
	g_model.focused_id = leaf;
}

static void move_focus(int delta) {
	std::vector<int> focusables;
	for (const auto &n : g_model.nodes) {
		if (n->focusable && n->enabled) {
			focusables.push_back(n->id);
		}
	}
	if (focusables.empty()) {
		return;
	}
	auto it = std::find(focusables.begin(), focusables.end(), g_model.focused_id);
	size_t idx = (it == focusables.end()) ? 0 : static_cast<size_t>(it - focusables.begin());
	idx = (idx + focusables.size() + static_cast<size_t>(delta)) % focusables.size();
	CtrlNode *target = g_model.get(focusables[idx]);
	if (target && target->provider) {
		target->provider->SetFocus();
	}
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
		reply = (GetForegroundWindow() == g_model.hwnd) ? "OK 1" : "OK 0";
	} else if (cmd == "focus") {
		CtrlNode *n = g_model.find(arg);
		if (!n || !n->provider) {
			reply = "ERR unknown_node " + arg;
		} else {
			HRESULT hr = n->provider->SetFocus();
			reply = SUCCEEDED(hr) ? "OK" : "ERR set_focus_failed";
		}
	} else if (cmd == "invoke") {
		CtrlNode *n = g_model.find(arg);
		if (!n || !n->provider || n->kind != CtrlKind::Button) {
			reply = "ERR invalid_invoke_target " + arg;
		} else {
			HRESULT hr = n->provider->Invoke();
			reply = SUCCEEDED(hr) ? "OK" : "ERR disabled";
		}
	} else if (cmd == "toggle") {
		CtrlNode *n = g_model.find(arg);
		if (!n || !n->provider || n->kind != CtrlKind::CheckBox) {
			reply = "ERR invalid_toggle_target " + arg;
		} else {
			n->provider->Toggle();
			reply = (n->toggle_state == ToggleState_On) ? "OK on" : "OK off";
		}
	} else if (cmd == "set-value") {
		std::string id_str;
		std::string val_str;
		e2e::split_command(arg, id_str, val_str);
		CtrlNode *n = g_model.find(id_str);
		if (!n || !n->provider) {
			reply = "ERR unknown_node " + id_str;
		} else {
			std::wstring wval = e2e::utf8_to_wide(val_str);
			HRESULT hr = n->provider->SetValue(wval.c_str());
			reply = SUCCEEDED(hr) ? "OK" : "ERR read_only";
		}
	} else if (cmd == "range") {
		std::string id_str;
		std::string num_str;
		e2e::split_command(arg, id_str, num_str);
		CtrlNode *n = g_model.find(id_str);
		if (!n || !n->provider || n->kind != CtrlKind::Slider) {
			reply = "ERR invalid_slider " + id_str;
		} else {
			double v = atof(num_str.c_str());
			HRESULT hr = n->provider->SetValue(v);
			reply = SUCCEEDED(hr) ? "OK" : "ERR out_of_range";
		}
	} else if (cmd == "expand" || cmd == "collapse") {
		CtrlNode *n = g_model.find(arg);
		if (!n || !n->provider || n->kind != CtrlKind::ComboBox) {
			reply = "ERR invalid_expand_target " + arg;
		} else {
			if (cmd == "expand") n->provider->Expand();
			else n->provider->Collapse();
			reply = "OK";
		}
	} else if (cmd == "select") {
		CtrlNode *n = g_model.find(arg);
		if (!n || !n->provider || n->kind != CtrlKind::ListItem) {
			reply = "ERR invalid_select_target " + arg;
		} else {
			n->provider->Select();
			reply = "OK";
		}
	} else if (cmd == "notify") {
		std::string lvl;
		std::string txt;
		e2e::split_command(arg, lvl, txt);
		CtrlNode *sb = g_model.find("statusbar");
		if (!sb) sb = g_model.get(g_model.root_id);
		std::wstring wtxt = e2e::utf8_to_wide(txt.empty() ? "Notification" : txt);
		if (sb && sb->kind == CtrlKind::StatusBar) {
			sb->live_setting = (lvl == "assertive") ? 2 : 1;
			sb->value = wtxt;
		}
		NotificationProcessing proc = (lvl == "assertive")
		                                  ? NotificationProcessing_ImportantMostRecent
		                                  : NotificationProcessing_All;
		raise_notification_safe(
			static_cast<IRawElementProviderSimple *>(sb->provider),
			NotificationKind_ActionCompleted,
			proc,
			wtxt.c_str()
		);
		InvalidateRect(g_model.hwnd, nullptr, TRUE);
		reply = "OK";
	} else if (cmd == "nested-50") {
		build_nested_50_tree();
		InvalidateRect(g_model.hwnd, nullptr, TRUE);
		reply = "OK";
	} else if (cmd == "default-tree") {
		build_default_tree();
		InvalidateRect(g_model.hwnd, nullptr, TRUE);
		reply = "OK";
	} else if (cmd == "disconnect") {
		std::vector<IRawElementProviderSimple *> provs;
		for (auto &n : g_model.nodes) {
			if (n->provider) {
				provs.push_back(static_cast<IRawElementProviderSimple *>(n->provider));
			}
		}
		disconnect_all_safe(provs);
		g_model.disconnected = true;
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
		case WM_GETOBJECT:
			if (static_cast<long>(lParam) == UiaRootObjectId) {
				CtrlNode *root = g_model.get(g_model.root_id);
				if (root && root->provider) {
					return UiaReturnRawElementProvider(
						hwnd, wParam, lParam, static_cast<IRawElementProviderSimple *>(root->provider)
					);
				}
			}
			break;
		case WM_KEYDOWN:
			switch (wParam) {
				case VK_TAB:
					move_focus((GetKeyState(VK_SHIFT) & 0x8000) ? -1 : 1);
					return 0;
				case VK_DOWN:
				case VK_RIGHT:
					move_focus(1);
					return 0;
				case VK_UP:
				case VK_LEFT:
					move_focus(-1);
					return 0;
				case VK_SPACE:
				case VK_RETURN: {
					CtrlNode *cur = g_model.get(g_model.focused_id);
					if (cur && cur->provider) {
						if (cur->kind == CtrlKind::Button) cur->provider->Invoke();
						else if (cur->kind == CtrlKind::CheckBox) cur->provider->Toggle();
						else if (cur->kind == CtrlKind::ListItem) cur->provider->Select();
					}
					return 0;
				}
			}
			break;
		case WM_PAINT: {
			PAINTSTRUCT ps{};
			HDC hdc = BeginPaint(hwnd, &ps);
			RECT rc{};
			GetClientRect(hwnd, &rc);
			FillRect(hdc, &rc, reinterpret_cast<HBRUSH>(COLOR_WINDOW + 1));
			for (const auto &n : g_model.nodes) {
				if (n->kind == CtrlKind::Root || n->kind == CtrlKind::Group) {
					continue;
				}
				FrameRect(
					hdc,
					&n->local_rc,
					GetSysColorBrush(n->id == g_model.focused_id ? COLOR_HIGHLIGHT : COLOR_BTNSHADOW)
				);
				DrawTextW(hdc, n->name.c_str(), -1, &n->local_rc, DT_LEFT | DT_VCENTER | DT_SINGLELINE);
			}
			EndPaint(hwnd, &ps);
			return 0;
		}
		case E2E_WM_APP_CMD:
			e2e::StdinHarness::handle_wm_cmd(lParam, handle_stdin_command, nullptr);
			return 0;
		case WM_DESTROY:
			clear_model();
			PostQuitMessage(0);
			return 0;
	}
	return DefWindowProcW(hwnd, msg, wParam, lParam);
}

int wmain(int argc, wchar_t **argv) {
	e2e::init_stdio();
	bool nested_50 = false;
	for (int i = 1; i < argc; ++i) {
		if (wcscmp(argv[i], L"--nested-50") == 0) {
			nested_50 = true;
		}
	}

	CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);

	WNDCLASSEXW wc{};
	wc.cbSize = sizeof(wc);
	wc.lpfnWndProc = main_wnd_proc;
	wc.hInstance = GetModuleHandleW(nullptr);
	wc.lpszClassName = L"E2E_UIA_CONTROLS";
	wc.hbrBackground = reinterpret_cast<HBRUSH>(COLOR_WINDOW + 1);
	wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
	RegisterClassExW(&wc);

	g_model.hwnd = CreateWindowExW(
		0, L"E2E_UIA_CONTROLS", L"UIA Controls Test App",
		WS_OVERLAPPEDWINDOW,
		CW_USEDEFAULT, CW_USEDEFAULT, 780, 490,
		nullptr, nullptr, wc.hInstance, nullptr
	);
	if (nested_50) {
		build_nested_50_tree();
	} else {
		build_default_tree();
	}

	ShowWindow(g_model.hwnd, SW_SHOW);
	UpdateWindow(g_model.hwnd);
	SetFocus(g_model.hwnd);

	e2e::StdinHarness harness(g_model.hwnd);
	harness.start();
	e2e::emit_ready(g_model.hwnd);

	MSG msg{};
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}

	clear_model();
	CoUninitialize();
	return 0;
}
