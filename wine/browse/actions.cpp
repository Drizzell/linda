#include "walkers.h"
#include "browse_uia_defs.h"
#include "role_map.h"

#include <cstdio>
#include <cstring>

namespace linda_browse {

namespace {

void refresh_live_node_props(BrowseNode &node) {
	if (node.backend == NodeBackend::UiaProvider && node.com_ptr) {
		auto *raw = static_cast<IRawElementProviderSimple *>(node.com_ptr);
		VARIANT v;
		VariantInit(&v);
		if (SUCCEEDED(raw->GetPropertyValue(UIA_NamePropertyId, &v)) && v.vt == VT_BSTR && v.bstrVal) {
			node.name.assign(v.bstrVal, SysStringLen(v.bstrVal));
		}
		VariantClear(&v);
		if (!node.is_password) {
			IUnknown *pat = nullptr;
			if (SUCCEEDED(raw->GetPatternProvider(UIA_ValuePatternId, &pat)) && pat) {
				IValueProvider *vp = nullptr;
				if (SUCCEEDED(pat->QueryInterface(IID_IValueProvider, reinterpret_cast<void **>(&vp))) && vp) {
					BSTR bv = nullptr;
					if (SUCCEEDED(vp->get_Value(&bv)) && bv) {
						node.value.assign(bv, SysStringLen(bv));
						SysFreeString(bv);
					}
					vp->Release();
				}
				pat->Release();
			}
		}
		IUnknown *tpat = nullptr;
		if (SUCCEEDED(raw->GetPatternProvider(UIA_TogglePatternId, &tpat)) && tpat) {
			IToggleProvider *tp = nullptr;
			if (SUCCEEDED(tpat->QueryInterface(IID_IToggleProvider, reinterpret_cast<void **>(&tp))) && tp) {
				ToggleState ts = ToggleState_Off;
				if (SUCCEEDED(tp->get_ToggleState(&ts))) {
					node.states_mask &= ~(NVDA_STATE_CHECKED | NVDA_STATE_HALFCHECKED | NVDA_STATE_ON | NVDA_STATE_PRESSED);
					if (node.role == NVDA_ROLE_SWITCH) {
						if (ts == ToggleState_On) node.states_mask |= NVDA_STATE_ON;
					} else if (node.role == NVDA_ROLE_TOGGLEBUTTON) {
						if (ts == ToggleState_On) node.states_mask |= NVDA_STATE_PRESSED;
					} else {
						if (ts == ToggleState_On) node.states_mask |= NVDA_STATE_CHECKED;
						else if (ts == ToggleState_Indeterminate) node.states_mask |= NVDA_STATE_HALFCHECKED;
					}
				}
				tp->Release();
			}
			tpat->Release();
		}
	} else if (node.backend == NodeBackend::Ia2 && node.com_ptr) {
		auto *pacc = static_cast<IAccessible *>(node.com_ptr);
		VARIANT vc;
		VariantInit(&vc);
		vc.vt = VT_I4;
		vc.lVal = node.child_id;
		BSTR bs = nullptr;
		if (pacc->get_accName(vc, &bs) == S_OK && bs) {
			node.name.assign(bs, SysStringLen(bs));
			SysFreeString(bs);
		}
		if (!node.is_password && pacc->get_accValue(vc, &bs) == S_OK && bs) {
			node.value.assign(bs, SysStringLen(bs));
			SysFreeString(bs);
		}
		VARIANT vst;
		VariantInit(&vst);
		if (pacc->get_accState(vc, &vst) == S_OK && vst.vt == VT_I4) {
			node.states_mask &= ~(NVDA_STATE_CHECKED | NVDA_STATE_HALFCHECKED | NVDA_STATE_FOCUSED | NVDA_STATE_SELECTED);
			if (vst.lVal & STATE_SYSTEM_CHECKED) node.states_mask |= NVDA_STATE_CHECKED;
			if (vst.lVal & STATE_SYSTEM_MIXED) node.states_mask |= NVDA_STATE_HALFCHECKED;
			if (vst.lVal & STATE_SYSTEM_FOCUSED) node.states_mask |= NVDA_STATE_FOCUSED;
			if (vst.lVal & STATE_SYSTEM_SELECTED) node.states_mask |= NVDA_STATE_SELECTED;
		}
		VariantClear(&vst);
	}
}

}  // namespace

bool actions_activate_node(BrowseDoc &doc, int32_t node_id, char *out_method, size_t method_cap) {
	if (out_method && method_cap > 0) out_method[0] = '\0';
	BrowseNode *node = doc.find_node(node_id);
	if (!node || !node->com_ptr) return false;

	if (node->backend == NodeBackend::UiaProvider) {
		auto *raw = static_cast<IRawElementProviderSimple *>(node->com_ptr);
		IUnknown *pat = nullptr;
		if (SUCCEEDED(raw->GetPatternProvider(UIA_InvokePatternId, &pat)) && pat) {
			IInvokeProvider *inv = nullptr;
			bool ok = SUCCEEDED(pat->QueryInterface(IID_IInvokeProvider, reinterpret_cast<void **>(&inv))) &&
				inv && SUCCEEDED(inv->Invoke());
			if (inv) inv->Release();
			pat->Release();
			if (ok) {
				if (out_method && method_cap > 0) std::snprintf(out_method, method_cap, "%s", "invoke");
				return true;
			}
		}
		if (SUCCEEDED(raw->GetPatternProvider(UIA_TogglePatternId, &pat)) && pat) {
			IToggleProvider *tp = nullptr;
			bool ok = SUCCEEDED(pat->QueryInterface(IID_IToggleProvider, reinterpret_cast<void **>(&tp))) &&
				tp && SUCCEEDED(tp->Toggle());
			if (tp) tp->Release();
			pat->Release();
			if (ok) {
				if (out_method && method_cap > 0) std::snprintf(out_method, method_cap, "%s", "toggle");
				return true;
			}
		}
		if (SUCCEEDED(raw->GetPatternProvider(UIA_SelectionItemPatternId, &pat)) && pat) {
			ISelectionItemProvider *si = nullptr;
			bool ok = SUCCEEDED(pat->QueryInterface(IID_ISelectionItemProvider, reinterpret_cast<void **>(&si))) &&
				si && SUCCEEDED(si->Select());
			if (si) si->Release();
			pat->Release();
			if (ok) {
				if (out_method && method_cap > 0) std::snprintf(out_method, method_cap, "%s", "select");
				return true;
			}
		}
		if (SUCCEEDED(raw->GetPatternProvider(UIA_ExpandCollapsePatternId, &pat)) && pat) {
			IExpandCollapseProvider *ec = nullptr;
			bool ok = false;
			if (SUCCEEDED(pat->QueryInterface(IID_IExpandCollapseProvider, reinterpret_cast<void **>(&ec))) && ec) {
				ExpandCollapseState ecs = ExpandCollapseState_Collapsed;
				if (SUCCEEDED(ec->get_ExpandCollapseState(&ecs))) {
					ok = (ecs == ExpandCollapseState_Expanded)
						? SUCCEEDED(ec->Collapse())
						: SUCCEEDED(ec->Expand());
				}
				ec->Release();
			}
			pat->Release();
			if (ok) {
				if (out_method && method_cap > 0) std::snprintf(out_method, method_cap, "%s", "expandCollapse");
				return true;
			}
		}
		return false;
	}

	if (node->backend == NodeBackend::UiaElement) {
		auto *elem = static_cast<IUIAutomationElement *>(node->com_ptr);
		IUnknown *pat = nullptr;
		if (SUCCEEDED(elem->GetCurrentPattern(UIA_InvokePatternId, &pat)) && pat) {
			IUIAutomationInvokePattern *inv = nullptr;
			bool ok = SUCCEEDED(pat->QueryInterface(IID_IUIAutomationInvokePattern, reinterpret_cast<void **>(&inv))) &&
				inv && SUCCEEDED(inv->Invoke());
			if (inv) inv->Release();
			pat->Release();
			if (ok) {
				if (out_method && method_cap > 0) std::snprintf(out_method, method_cap, "%s", "invoke");
				return true;
			}
		}
		if (SUCCEEDED(elem->GetCurrentPattern(UIA_TogglePatternId, &pat)) && pat) {
			IUIAutomationTogglePattern *tp = nullptr;
			bool ok = SUCCEEDED(pat->QueryInterface(IID_IUIAutomationTogglePattern, reinterpret_cast<void **>(&tp))) &&
				tp && SUCCEEDED(tp->Toggle());
			if (tp) tp->Release();
			pat->Release();
			if (ok) {
				if (out_method && method_cap > 0) std::snprintf(out_method, method_cap, "%s", "toggle");
				return true;
			}
		}
		if (SUCCEEDED(elem->GetCurrentPattern(UIA_SelectionItemPatternId, &pat)) && pat) {
			IUIAutomationSelectionItemPattern *si = nullptr;
			bool ok = SUCCEEDED(
						  pat->QueryInterface(IID_IUIAutomationSelectionItemPattern, reinterpret_cast<void **>(&si))
					  ) &&
				si && SUCCEEDED(si->Select());
			if (si) si->Release();
			pat->Release();
			if (ok) {
				if (out_method && method_cap > 0) std::snprintf(out_method, method_cap, "%s", "select");
				return true;
			}
		}
		return false;
	}

	if (node->backend == NodeBackend::Ia2) {
		if (node->ia2_action_ptr) {
			auto *act = static_cast<LindaIA2Action *>(node->ia2_action_ptr);
			if (SUCCEEDED(act->doAction(0))) {
				if (out_method && method_cap > 0) std::snprintf(out_method, method_cap, "%s", "doAction");
				return true;
			}
		}
		auto *pacc = static_cast<IAccessible *>(node->com_ptr);
		VARIANT vc;
		VariantInit(&vc);
		vc.vt = VT_I4;
		vc.lVal = node->child_id;
		if (pacc->accDoDefaultAction(vc) == S_OK) {
			if (out_method && method_cap > 0) std::snprintf(out_method, method_cap, "%s", "doDefaultAction");
			return true;
		}
		return false;
	}

	if (node->backend == NodeBackend::Mshtml) {
		auto *el = static_cast<IHTMLElement *>(node->com_ptr);
		if (SUCCEEDED(el->click())) {
			if (out_method && method_cap > 0) std::snprintf(out_method, method_cap, "%s", "click");
			return true;
		}
		return false;
	}

	return false;
}

bool actions_set_focus(BrowseDoc &doc, int32_t node_id) {
	BrowseNode *node = doc.find_node(node_id);
	if (!node) return false;
	if (node->backend == NodeBackend::UiaProvider && node->com_ptr) {
		auto *raw = static_cast<IRawElementProviderSimple *>(node->com_ptr);
		IRawElementProviderFragment *frag = nullptr;
		if (SUCCEEDED(raw->QueryInterface(IID_IRawElementProviderFragment, reinterpret_cast<void **>(&frag))) &&
			frag) {
			HRESULT hr = frag->SetFocus();
			if (SUCCEEDED(hr)) {
				frag->Release();
				return true;
			}
			/* Non-focusable containers (e.g. embedded role="application"): focus first focusable descendant. */
			IRawElementProviderFragment *queue[64];
			size_t head = 0, tail = 0;
			IRawElementProviderFragment *first_child = nullptr;
			if (SUCCEEDED(frag->Navigate(NavigateDirection_FirstChild, &first_child)) && first_child) {
				queue[tail++] = first_child;
			}
			bool focused_child = false;
			while (head < tail && !focused_child) {
				IRawElementProviderFragment *cur = queue[head++];
				if (SUCCEEDED(cur->SetFocus())) {
					focused_child = true;
					break;
				}
				IRawElementProviderFragment *c = nullptr;
				if (SUCCEEDED(cur->Navigate(NavigateDirection_FirstChild, &c)) && c) {
					if (tail < 64) queue[tail++] = c;
					else c->Release();
				}
				IRawElementProviderFragment *s = nullptr;
				if (SUCCEEDED(cur->Navigate(NavigateDirection_NextSibling, &s)) && s) {
					if (tail < 64) queue[tail++] = s;
					else s->Release();
				}
			}
			for (size_t i = 0; i < tail; ++i) {
				queue[i]->Release();
			}
			frag->Release();
			if (focused_child) return true;
		}
	} else if (node->backend == NodeBackend::UiaElement && node->com_ptr) {
		auto *elem = static_cast<IUIAutomationElement *>(node->com_ptr);
		if (SUCCEEDED(elem->SetFocus())) return true;
	} else if (node->backend == NodeBackend::Ia2 && node->com_ptr) {
		auto *pacc = static_cast<IAccessible *>(node->com_ptr);
		VARIANT vc;
		VariantInit(&vc);
		vc.vt = VT_I4;
		vc.lVal = node->child_id;
		if (pacc->accSelect(SELFLAG_TAKEFOCUS, vc) == S_OK) return true;
	} else if (node->backend == NodeBackend::Mshtml && node->com_ptr) {
		auto *el = static_cast<IHTMLElement *>(node->com_ptr);
		IHTMLElement2 *el2 = nullptr;
		if (SUCCEEDED(el->QueryInterface(IID_IHTMLElement2, reinterpret_cast<void **>(&el2))) && el2) {
			HRESULT hr = el2->focus();
			el2->Release();
			if (SUCCEEDED(hr)) return true;
		}
	}
	if (doc.hwnd && IsWindow(doc.hwnd)) {
		SetFocus(doc.hwnd);
		return true;
	}
	return false;
}

bool actions_set_selection(
	BrowseDoc &doc,
	int32_t start_id,
	int32_t start_offset,
	int32_t end_id,
	int32_t end_offset
) {
	BrowseNode *node = doc.find_node(start_id);
	if (!node) return false;
	BrowseNode *end_node = (end_id > 0 && end_id != start_id) ? doc.find_node(end_id) : nullptr;
	if (node->backend == NodeBackend::UiaProvider && node->com_ptr) {
		auto *raw = static_cast<IRawElementProviderSimple *>(node->com_ptr);
		IUnknown *pat = nullptr;
		if (SUCCEEDED(raw->GetPatternProvider(UIA_TextPatternId, &pat)) && pat) {
			ITextProvider *tp = nullptr;
			bool ok = false;
			if (SUCCEEDED(pat->QueryInterface(IID_ITextProvider, reinterpret_cast<void **>(&tp))) && tp) {
				ITextRangeProvider *rp = nullptr;
				if (SUCCEEDED(tp->get_DocumentRange(&rp)) && rp) {
					ITextRangeProvider *er = nullptr;
					bool got_end = false;
					if (end_node && end_node->backend == NodeBackend::UiaProvider && end_node->com_ptr) {
						auto *eraw = static_cast<IRawElementProviderSimple *>(end_node->com_ptr);
						if (SUCCEEDED(tp->RangeFromChild(eraw, &er)) && er) {
							got_end = true;
						} else {
							IUnknown *epat = nullptr;
							if (SUCCEEDED(eraw->GetPatternProvider(UIA_TextPatternId, &epat)) && epat) {
								ITextProvider *etp = nullptr;
								if (SUCCEEDED(epat->QueryInterface(
										IID_ITextProvider, reinterpret_cast<void **>(&etp)
									)) &&
									etp) {
									got_end = SUCCEEDED(etp->get_DocumentRange(&er)) && er != nullptr;
									etp->Release();
								}
								epat->Release();
							}
						}
					}
					if (!got_end) {
						got_end = SUCCEEDED(rp->Clone(&er)) && er != nullptr;
					}
					if (got_end && er) {
						int moved = 0;
						rp->MoveEndpointByRange(
							TextPatternRangeEndpoint_End, rp, TextPatternRangeEndpoint_Start
						);
						rp->Move(TextUnit_Character, start_offset, &moved);
						er->MoveEndpointByRange(
							TextPatternRangeEndpoint_End, er, TextPatternRangeEndpoint_Start
						);
						er->Move(TextUnit_Character, end_offset, &moved);
						rp->MoveEndpointByRange(
							TextPatternRangeEndpoint_End, er, TextPatternRangeEndpoint_End
						);
						ok = SUCCEEDED(rp->Select());
						er->Release();
					}
					rp->Release();
				}
				tp->Release();
			}
			pat->Release();
			return ok;
		}
		BrowseNode *root = doc.find_node(1);
		if (root && root != node && root->backend == NodeBackend::UiaProvider && root->com_ptr) {
			auto *rraw = static_cast<IRawElementProviderSimple *>(root->com_ptr);
			IUnknown *rpat = nullptr;
			if (SUCCEEDED(rraw->GetPatternProvider(UIA_TextPatternId, &rpat)) && rpat) {
				ITextProvider *rtp = nullptr;
				bool ok = false;
				if (SUCCEEDED(rpat->QueryInterface(IID_ITextProvider, reinterpret_cast<void **>(&rtp))) && rtp) {
					ITextRangeProvider *rp = nullptr;
					ITextRangeProvider *er = nullptr;
					if (SUCCEEDED(rtp->RangeFromChild(raw, &rp)) && rp) {
						bool got_end = false;
						if (end_node && end_node->backend == NodeBackend::UiaProvider && end_node->com_ptr) {
							got_end = SUCCEEDED(rtp->RangeFromChild(
										  static_cast<IRawElementProviderSimple *>(end_node->com_ptr), &er
									  )) &&
								er != nullptr;
						} else {
							got_end = SUCCEEDED(rp->Clone(&er)) && er != nullptr;
						}
						if (got_end && er) {
							int moved = 0;
							rp->MoveEndpointByRange(
								TextPatternRangeEndpoint_End, rp, TextPatternRangeEndpoint_Start
							);
							rp->Move(TextUnit_Character, start_offset, &moved);
							er->MoveEndpointByRange(
								TextPatternRangeEndpoint_End, er, TextPatternRangeEndpoint_Start
							);
							er->Move(TextUnit_Character, end_offset, &moved);
							rp->MoveEndpointByRange(
								TextPatternRangeEndpoint_End, er, TextPatternRangeEndpoint_End
							);
							ok = SUCCEEDED(rp->Select());
							er->Release();
						}
						rp->Release();
					}
					rtp->Release();
				}
				rpat->Release();
				if (ok) return true;
			}
		}
	} else if (node->backend == NodeBackend::Ia2 && node->ia2_text_ptr) {
		auto *txt = static_cast<LindaIA2Text *>(node->ia2_text_ptr);
		if (!end_node) {
			if (start_offset == end_offset) {
				return SUCCEEDED(txt->setCaretOffset(start_offset));
			}
			return SUCCEEDED(txt->setSelection(0, start_offset, end_offset));
		}
		long n_chars = 0;
		bool ok = false;
		if (SUCCEEDED(txt->get_nCharacters(&n_chars)) && n_chars >= start_offset) {
			ok = SUCCEEDED(txt->setSelection(0, start_offset, n_chars));
		}
		if (end_node->ia2_text_ptr && end_offset > 0) {
			auto *etxt = static_cast<LindaIA2Text *>(end_node->ia2_text_ptr);
			if (SUCCEEDED(etxt->setSelection(0, 0, end_offset))) {
				ok = true;
			}
		}
		if (ok) return true;
	}
	return actions_set_focus(doc, start_id);
}

bool actions_scroll_to_node(BrowseDoc &doc, int32_t node_id) {
	BrowseNode *node = doc.find_node(node_id);
	if (!node || !node->com_ptr) return false;
	if (node->backend == NodeBackend::UiaProvider) {
		auto *raw = static_cast<IRawElementProviderSimple *>(node->com_ptr);
		IUnknown *pat = nullptr;
		if (SUCCEEDED(raw->GetPatternProvider(UIA_ScrollItemPatternId, &pat)) && pat) {
			IScrollItemProvider *si = nullptr;
			bool ok = SUCCEEDED(pat->QueryInterface(IID_IScrollItemProvider, reinterpret_cast<void **>(&si))) &&
				si && SUCCEEDED(si->ScrollIntoView());
			if (si) si->Release();
			pat->Release();
			return ok;
		}
	} else if (node->backend == NodeBackend::UiaElement) {
		auto *elem = static_cast<IUIAutomationElement *>(node->com_ptr);
		IUnknown *pat = nullptr;
		if (SUCCEEDED(elem->GetCurrentPattern(UIA_ScrollItemPatternId, &pat)) && pat) {
			IUIAutomationScrollItemPattern *si = nullptr;
			bool ok = SUCCEEDED(
						  pat->QueryInterface(IID_IUIAutomationScrollItemPattern, reinterpret_cast<void **>(&si))
					  ) &&
				si && SUCCEEDED(si->ScrollIntoView());
			if (si) si->Release();
			pat->Release();
			return ok;
		}
	} else if (node->backend == NodeBackend::Ia2 && node->ia2_ptr) {
		auto *ia2 = static_cast<LindaIA2 *>(node->ia2_ptr);
		return SUCCEEDED(ia2->scrollTo(LINDA_IA2_SCROLL_TYPE_ANYWHERE));
	} else if (node->backend == NodeBackend::Mshtml) {
		auto *el = static_cast<IHTMLElement *>(node->com_ptr);
		VARIANT vt;
		VariantInit(&vt);
		vt.vt = VT_BOOL;
		vt.boolVal = VARIANT_TRUE;
		return SUCCEEDED(el->scrollIntoView(vt));
	}
	return false;
}

bool actions_set_value(BrowseDoc &doc, int32_t node_id, const wchar_t *val) {
	if (!val) return false;
	BrowseNode *node = doc.find_node(node_id);
	if (!node || !node->com_ptr) return false;
	if (node->backend == NodeBackend::UiaProvider) {
		auto *raw = static_cast<IRawElementProviderSimple *>(node->com_ptr);
		IUnknown *pat = nullptr;
		if (SUCCEEDED(raw->GetPatternProvider(UIA_ValuePatternId, &pat)) && pat) {
			IValueProvider *vp = nullptr;
			bool ok = false;
			if (SUCCEEDED(pat->QueryInterface(IID_IValueProvider, reinterpret_cast<void **>(&vp))) && vp) {
				BSTR b = SysAllocString(val);
				if (b) {
					ok = SUCCEEDED(vp->SetValue(b));
					SysFreeString(b);
				}
				vp->Release();
			}
			pat->Release();
			if (ok) node->value = val;
			return ok;
		}
	} else if (node->backend == NodeBackend::UiaElement) {
		auto *elem = static_cast<IUIAutomationElement *>(node->com_ptr);
		IUnknown *pat = nullptr;
		if (SUCCEEDED(elem->GetCurrentPattern(UIA_ValuePatternId, &pat)) && pat) {
			IUIAutomationValuePattern *vp = nullptr;
			bool ok = false;
			if (SUCCEEDED(pat->QueryInterface(IID_IUIAutomationValuePattern, reinterpret_cast<void **>(&vp))) && vp) {
				BSTR b = SysAllocString(val);
				if (b) {
					ok = SUCCEEDED(vp->SetValue(b));
					SysFreeString(b);
				}
				vp->Release();
			}
			pat->Release();
			if (ok) node->value = val;
			return ok;
		}
	} else if (node->backend == NodeBackend::Ia2) {
		auto *pacc = static_cast<IAccessible *>(node->com_ptr);
		VARIANT vc;
		VariantInit(&vc);
		vc.vt = VT_I4;
		vc.lVal = node->child_id;
		BSTR b = SysAllocString(val);
		if (b) {
			HRESULT hr = pacc->put_accValue(vc, b);
			SysFreeString(b);
			if (hr == S_OK) {
				node->value = val;
				return true;
			}
		}
	}
	return false;
}

bool actions_get_object(
	BrowseDoc &doc,
	int32_t node_id,
	linda_vbuf_result_t *out_res
) {
	if (!out_res) return false;
	BrowseNode *node = doc.find_node(node_id);
	if (!node) return false;
	refresh_live_node_props(*node);
	out_res->ok = 1;
	out_res->doc_handle = doc.doc_handle;
	out_res->node_id = node->id;
	out_res->has_snap = 1;
	fill_wire_snap_from_node(doc, *node, &out_res->snap);
	if (node->backend == NodeBackend::UiaProvider && node->com_ptr) {
		out_res->provider_kind = 1;
		out_res->provider_lres = static_cast<int64_t>(LresultFromObject(
			IID_IRawElementProviderSimple, 0, static_cast<LPUNKNOWN>(node->com_ptr)
		));
	} else if (node->backend == NodeBackend::Ia2 && node->com_ptr) {
		out_res->provider_kind = 2;
		out_res->provider_child_id = node->child_id;
		out_res->provider_lres = static_cast<int64_t>(LresultFromObject(
			IID_IAccessible, 0, static_cast<LPUNKNOWN>(node->com_ptr)
		));
	}
	return true;
}

int32_t actions_get_focus_node(BrowseDoc &doc) {
	if (!doc.hwnd || !IsWindow(doc.hwnd)) return 0;
	BrowseNode *root = doc.find_node(1);
	if (!root) return 0;

	if (root->backend == NodeBackend::UiaProvider && root->com_ptr) {
		auto *raw = static_cast<IRawElementProviderSimple *>(root->com_ptr);
		IRawElementProviderFragmentRoot *froot = nullptr;
		if (SUCCEEDED(raw->QueryInterface(IID_IRawElementProviderFragmentRoot, reinterpret_cast<void **>(&froot))) &&
			froot) {
			IRawElementProviderFragment *ffrag = nullptr;
			int32_t found_id = 0;
			if (SUCCEEDED(froot->GetFocus(&ffrag)) && ffrag) {
				IRawElementProviderSimple *fraw = nullptr;
				if (SUCCEEDED(ffrag->QueryInterface(
						IID_IRawElementProviderSimple, reinterpret_cast<void **>(&fraw)
					)) &&
					fraw) {
					std::string key = uia_provider_stable_key(fraw, 0);
					found_id = doc.find_id_by_key(key);
					fraw->Release();
				}
				ffrag->Release();
			}
			froot->Release();
			if (found_id > 0) return found_id;
		}
	} else if (root->backend == NodeBackend::Ia2 && root->com_ptr) {
		auto *pacc = static_cast<IAccessible *>(root->com_ptr);
		VARIANT vf;
		VariantInit(&vf);
		if (pacc->get_accFocus(&vf) == S_OK) {
			int32_t found_id = 0;
			if (vf.vt == VT_DISPATCH && vf.pdispVal) {
				LindaIA2 *ia2 = nullptr;
				if (SUCCEEDED(vf.pdispVal->QueryInterface(
						LINDA_BROWSE_IID_IAccessible2, reinterpret_cast<void **>(&ia2)
					)) &&
					ia2) {
					long uid = 0;
					if (SUCCEEDED(ia2->get_uniqueID(&uid)) && uid != 0) {
						char kbuf[32];
						std::snprintf(kbuf, sizeof(kbuf), "ia2uid:%ld", uid);
						found_id = doc.find_id_by_key(kbuf);
					}
					ia2->Release();
				}
				if (found_id == 0) {
					IUnknown *unk = nullptr;
					if (SUCCEEDED(vf.pdispVal->QueryInterface(IID_IUnknown, reinterpret_cast<void **>(&unk))) && unk) {
						for (const auto &kv : doc.nodes) {
							if (kv.second && kv.second->com_ptr) {
								IUnknown *nunk = nullptr;
								if (SUCCEEDED(static_cast<IUnknown *>(kv.second->com_ptr)->QueryInterface(
										IID_IUnknown, reinterpret_cast<void **>(&nunk)
									)) &&
									nunk) {
									bool match = (nunk == unk);
									nunk->Release();
									if (match) {
										found_id = kv.first;
										break;
									}
								}
							}
						}
						unk->Release();
					}
				}
			} else if (vf.vt == VT_I4 && vf.lVal > 0) {
				/* A child id is the root's own simple element: other objects' elements have the same ids */
				for (const auto &kv : doc.nodes) {
					if (kv.second && kv.second->child_id == vf.lVal && kv.second->com_ptr == root->com_ptr) {
						found_id = kv.first;
						break;
					}
				}
			}
			VariantClear(&vf);
			if (found_id > 0) return found_id;
		}
	} else if (root->backend == NodeBackend::Mshtml && doc.doc_com_ptr) {
		auto *hdoc = static_cast<IHTMLDocument2 *>(doc.doc_com_ptr);
		IHTMLElement *act = nullptr;
		if (SUCCEEDED(hdoc->get_activeElement(&act)) && act) {
			IHTMLDOMNode *dnode = nullptr;
			int32_t found_id = 0;
			if (SUCCEEDED(act->QueryInterface(IID_IHTMLDOMNode, reinterpret_cast<void **>(&dnode))) && dnode) {
				char kbuf[48];
				std::snprintf(
					kbuf,
					sizeof(kbuf),
					"mshtml:%llx",
					static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(dnode))
				);
				found_id = doc.find_id_by_key(kbuf);
				dnode->Release();
			}
			act->Release();
			if (found_id > 0) return found_id;
		}
	}

	if (GetFocus() == doc.hwnd) {
		return 1;
	}
	return 0;
}

int32_t actions_get_node_id_for_lres(BrowseDoc &doc, int64_t lres) {
	return actions_get_node_id(doc, nullptr, 1, lres, 0, nullptr);
}

int32_t actions_get_node_id(
	BrowseDoc &doc,
	HWND hwnd,
	uint32_t provider_kind,
	int64_t lres,
	int32_t child_id,
	const char *stable_key_hint
) {
	int32_t found_id = 0;
	if (stable_key_hint && stable_key_hint[0]) {
		found_id = doc.find_id_by_key(stable_key_hint);
	}
	if (lres != 0 && (provider_kind == 0 || provider_kind == 1)) {
		IRawElementProviderSimple *raw = nullptr;
		if (SUCCEEDED(ObjectFromLresult(
				static_cast<LRESULT>(lres), IID_IRawElementProviderSimple, 0, reinterpret_cast<void **>(&raw)
			)) &&
			raw) {
			if (found_id <= 0) {
				std::string key = uia_provider_stable_key(raw, 0);
				found_id = doc.find_id_by_key(key);
			}
			raw->Release();
		}
	} else if (lres != 0 && provider_kind == 2) {
		IAccessible *pacc = nullptr;
		if (SUCCEEDED(ObjectFromLresult(
				static_cast<LRESULT>(lres), IID_IAccessible, 0, reinterpret_cast<void **>(&pacc)
			)) &&
			pacc) {
			if (found_id <= 0) {
				LindaIA2 *ia2 = nullptr;
				IServiceProvider *psp = nullptr;
				if (SUCCEEDED(pacc->QueryInterface(IID_IServiceProvider, reinterpret_cast<void **>(&psp))) && psp) {
					IUnknown *raw_ia2 = nullptr;
					if (SUCCEEDED(psp->QueryService(
							LINDA_BROWSE_IID_IAccessible2,
							LINDA_BROWSE_IID_IAccessible2,
							reinterpret_cast<void **>(&raw_ia2)
						)) &&
						raw_ia2) {
						if (FAILED(raw_ia2->QueryInterface(
								LINDA_BROWSE_IID_IAccessible2, reinterpret_cast<void **>(&ia2)
							))) {
							ia2 = nullptr;
						}
						raw_ia2->Release();
					}
					psp->Release();
				}
				if (!ia2) {
					pacc->QueryInterface(LINDA_BROWSE_IID_IAccessible2, reinterpret_cast<void **>(&ia2));
				}
				if (ia2) {
					long uid = 0;
					if (SUCCEEDED(ia2->get_uniqueID(&uid)) && uid != 0) {
						char kbuf[32];
						std::snprintf(kbuf, sizeof(kbuf), "ia2uid:%ld", uid);
						found_id = doc.find_id_by_key(kbuf);
					}
					ia2->Release();
				}
				if (found_id <= 0) {
					IUnknown *unk = nullptr;
					if (SUCCEEDED(pacc->QueryInterface(IID_IUnknown, reinterpret_cast<void **>(&unk))) && unk) {
						for (const auto &kv : doc.nodes) {
							if (kv.second && kv.second->backend == NodeBackend::Ia2 &&
								kv.second->child_id == child_id && kv.second->com_ptr) {
								IUnknown *nunk = nullptr;
								if (SUCCEEDED(static_cast<IUnknown *>(kv.second->com_ptr)->QueryInterface(
										IID_IUnknown, reinterpret_cast<void **>(&nunk)
									)) &&
									nunk) {
									bool match = (nunk == unk);
									nunk->Release();
									if (match) {
										found_id = kv.first;
										break;
									}
								}
							}
						}
						unk->Release();
					}
				}
			}
			pacc->Release();
		}
	}
	if (found_id > 0) {
		return found_id;
	}
	if (provider_kind == 3 && hwnd && hwnd == doc.hwnd && child_id == 0) {
		return 1;
	}
	return 0;
}

}  // namespace linda_browse
