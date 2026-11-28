#include "doc_registry.h"
#include "role_map.h"

#include <unknwn.h>
#include <algorithm>
#include <cstdio>
#include <cstring>

namespace linda_browse {

void BrowseNode::add_child(int32_t cid) {
	if (cid <= 0 || cid == id) {
		return;
	}
	if (std::find(children.begin(), children.end(), cid) == children.end()) {
		children.push_back(cid);
	}
}

void release_node_com(BrowseNode &node) {
	if (node.ia2_action_ptr) {
		static_cast<IUnknown *>(node.ia2_action_ptr)->Release();
		node.ia2_action_ptr = nullptr;
	}
	if (node.ia2_table_cell_ptr) {
		static_cast<IUnknown *>(node.ia2_table_cell_ptr)->Release();
		node.ia2_table_cell_ptr = nullptr;
	}
	if (node.ia2_table2_ptr) {
		static_cast<IUnknown *>(node.ia2_table2_ptr)->Release();
		node.ia2_table2_ptr = nullptr;
	}
	if (node.ia2_text_ptr) {
		static_cast<IUnknown *>(node.ia2_text_ptr)->Release();
		node.ia2_text_ptr = nullptr;
	}
	if (node.ia2_ptr) {
		static_cast<IUnknown *>(node.ia2_ptr)->Release();
		node.ia2_ptr = nullptr;
	}
	if (node.com_ptr) {
		static_cast<IUnknown *>(node.com_ptr)->Release();
		node.com_ptr = nullptr;
	}
}

BrowseDoc::~BrowseDoc() {
	clear_nodes();
	if (doc_com_ptr) {
		static_cast<IUnknown *>(doc_com_ptr)->Release();
		doc_com_ptr = nullptr;
	}
}

void BrowseDoc::clear_nodes() {
	for (auto &kv : nodes) {
		if (kv.second) {
			release_node_com(*kv.second);
		}
	}
	nodes.clear();
	key_to_id.clear();
	dirty_nodes.clear();
}

int32_t BrowseDoc::alloc_node_id(const std::string &stable_key) {
	if (!stable_key.empty()) {
		auto it = key_to_id.find(stable_key);
		if (it != key_to_id.end() && nodes.count(it->second) == 0) {
			return it->second;
		}
	}
	int32_t id = next_node_id++;
	if (next_node_id <= 0) {
		next_node_id = 2;
	}
	while (nodes.count(id) != 0 || id <= 0) {
		id = next_node_id++;
		if (next_node_id <= 0) {
			next_node_id = 2;
		}
	}
	return id;
}

int32_t BrowseDoc::reserve_node_id(const std::string &stable_key) {
	if (!stable_key.empty()) {
		auto it = key_to_id.find(stable_key);
		if (it != key_to_id.end() && it->second > 0) {
			return it->second;
		}
	}
	int32_t id = alloc_node_id(stable_key);
	if (!stable_key.empty()) {
		key_to_id[stable_key] = id;
	}
	return id;
}

BrowseNode *BrowseDoc::add_node(std::unique_ptr<BrowseNode> node) {
	if (!node || node->id <= 0) {
		return nullptr;
	}
	int32_t id = node->id;
	if (!node->stable_key.empty()) {
		key_to_id[node->stable_key] = id;
	}
	auto it = nodes.find(id);
	if (it != nodes.end() && it->second) {
		release_node_com(*it->second);
	}
	BrowseNode *raw = node.get();
	nodes[id] = std::move(node);
	return raw;
}

BrowseNode *BrowseDoc::find_node(int32_t id) const {
	auto it = nodes.find(id);
	return (it != nodes.end()) ? it->second.get() : nullptr;
}

int32_t BrowseDoc::find_id_by_key(const std::string &key) const {
	if (key.empty()) return 0;
	auto it = key_to_id.find(key);
	return (it != key_to_id.end()) ? it->second : 0;
}

void BrowseDoc::remove_subtree_nodes(int32_t root_id) {
	BrowseNode *root = find_node(root_id);
	if (!root) return;
	std::vector<int32_t> stack;
	stack.push_back(root_id);
	while (!stack.empty()) {
		int32_t cur_id = stack.back();
		stack.pop_back();
		auto it = nodes.find(cur_id);
		if (it == nodes.end() || !it->second) continue;
		for (int32_t cid : it->second->children) {
			stack.push_back(cid);
		}
		if (!it->second->stable_key.empty()) {
			auto kit = key_to_id.find(it->second->stable_key);
			if (kit != key_to_id.end() && kit->second == cur_id) {
				key_to_id.erase(kit);
			}
		}
		release_node_com(*it->second);
		nodes.erase(it);
	}
}

void BrowseDoc::mark_dirty(int32_t node_id) {
	if (node_id <= 0) node_id = 1;
	dirty_nodes.insert(node_id);
	last_mutation_tick = GetTickCount64();
}

DocRegistry &DocRegistry::instance() {
	static DocRegistry *reg = new DocRegistry();
	return *reg;
}

int32_t DocRegistry::allocate_handle(int32_t requested) {
	if (requested > 0 && docs_.count(requested) == 0) {
		return requested;
	}
	while (next_handle_ <= 0 || docs_.count(next_handle_) != 0) {
		next_handle_++;
		if (next_handle_ <= 0) next_handle_ = 1;
	}
	return next_handle_++;
}

BrowseDoc *DocRegistry::create_doc(int32_t doc_handle, HWND hwnd, const std::string &backend, bool is_remote) {
	int32_t h = allocate_handle(doc_handle);
	auto doc = std::make_unique<BrowseDoc>();
	doc->doc_handle = h;
	doc->hwnd = hwnd;
	doc->backend = backend;
	doc->is_remote = is_remote;
	doc->next_node_id = 1;
	BrowseDoc *raw = doc.get();
	docs_[h] = std::move(doc);
	return raw;
}

BrowseDoc *DocRegistry::find_doc(int32_t doc_handle) {
	auto it = docs_.find(doc_handle);
	return (it != docs_.end()) ? it->second.get() : nullptr;
}

BrowseDoc *DocRegistry::find_doc_by_hwnd(HWND hwnd) {
	if (!hwnd) return nullptr;
	for (auto &kv : docs_) {
		if (kv.second && kv.second->hwnd == hwnd) {
			return kv.second.get();
		}
	}
	return nullptr;
}

std::vector<int32_t> DocRegistry::find_docs_by_hwnd(HWND hwnd) {
	std::vector<int32_t> res;
	if (!hwnd) return res;
	for (auto &kv : docs_) {
		if (kv.second && kv.second->hwnd == hwnd) {
			res.push_back(kv.first);
		}
	}
	return res;
}

void DocRegistry::remove_doc(int32_t doc_handle) {
	docs_.erase(doc_handle);
}

void DocRegistry::remove_docs_by_hwnd(HWND hwnd) {
	if (!hwnd) return;
	for (auto it = docs_.begin(); it != docs_.end();) {
		if (it->second && it->second->hwnd == hwnd) {
			it = docs_.erase(it);
		} else {
			++it;
		}
	}
}

void DocRegistry::prune_dead_hwnds() {
	for (auto it = docs_.begin(); it != docs_.end();) {
		if (it->second && it->second->hwnd && !IsWindow(it->second->hwnd)) {
			it = docs_.erase(it);
		} else {
			++it;
		}
	}
}

void DocRegistry::remove_all() {
	docs_.clear();
}

std::vector<int32_t> DocRegistry::all_handles() {
	std::vector<int32_t> out;
	out.reserve(docs_.size());
	for (const auto &kv : docs_) {
		out.push_back(kv.first);
	}
	return out;
}

void fill_wire_snap_from_node(const BrowseDoc &doc, const BrowseNode &node, linda_vbuf_wire_snap_t *out) {
	if (!out) return;
	std::memset(out, 0, sizeof(*out));
	std::snprintf(out->role, sizeof(out->role), "%s", nvda_role_name(node.role));
	if (doc.backend == "ia2") {
		std::snprintf(out->api, sizeof(out->api), "%s", "ia2");
	} else if (doc.backend == "uia") {
		std::snprintf(out->api, sizeof(out->api), "%s", "uia");
	} else {
		std::snprintf(out->api, sizeof(out->api), "%s", "win32");
	}
	out->states_mask = node.states_mask;
	out->hwnd = static_cast<uint32_t>(reinterpret_cast<uintptr_t>(node.hwnd ? node.hwnd : doc.hwnd));
	out->doc_handle = doc.doc_handle;
	out->node_id = node.id;
	if (node.has_location) {
		out->has_location = 1;
		out->left = node.left;
		out->top = node.top;
		out->width = node.width;
		out->height = node.height;
	}
	if (node.level > 0) {
		out->has_level = 1;
		out->level = node.level;
	}
	out->has_text = node.has_text ? 1 : 0;
	out->is_password = node.is_password ? 1 : 0;
	if (!node.name.empty()) {
		out->has_name = 1;
		wcsncpy(out->name, node.name.c_str(), 511);
		out->name[511] = L'\0';
	}
	if (!node.value.empty() && !node.is_password) {
		out->has_value = 1;
		wcsncpy(out->value, node.value.c_str(), 511);
		out->value[511] = L'\0';
	}
	if (!node.description.empty()) {
		out->has_description = 1;
		wcsncpy(out->description, node.description.c_str(), 255);
		out->description[255] = L'\0';
	}
	if (!node.shortcut.empty()) {
		out->has_shortcut = 1;
		wcsncpy(out->shortcut, node.shortcut.c_str(), 63);
		out->shortcut[63] = L'\0';
	}
	if (!node.action_name.empty()) {
		out->action_count = 1;
		std::snprintf(out->actions[0], sizeof(out->actions[0]), "%s", node.action_name.c_str());
	}
	if (!node.live_politeness.empty()) {
		std::snprintf(out->live_politeness, sizeof(out->live_politeness), "%s", node.live_politeness.c_str());
	}
}

}  // namespace linda_browse
