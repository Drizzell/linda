#ifndef LINDA_WINE_BROWSE_DOC_REGISTRY_H
#define LINDA_WINE_BROWSE_DOC_REGISTRY_H

#include "browse.h"
#include "stream_buf.h"

#include <windows.h>
#include <cstdint>
#include <memory>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace linda_browse {

enum class NodeBackend : uint8_t {
	None = 0,
	UiaProvider = 1,
	UiaElement = 2,
	Ia2 = 3,
	Mshtml = 4,
	Win32Text = 5
};

struct BrowseNode {
	int32_t id = 0;
	int32_t parent_id = 0;
	NodeBackend backend = NodeBackend::None;
	HWND hwnd = nullptr;
	void *com_ptr = nullptr; /* IRawElementProviderSimple* / IUIAutomationElement* / IAccessible* / IHTMLElement* */
	void *ia2_ptr = nullptr;
	void *ia2_text_ptr = nullptr;
	void *ia2_table2_ptr = nullptr;
	void *ia2_table_cell_ptr = nullptr;
	void *ia2_action_ptr = nullptr;
	int32_t child_id = 0;
	int32_t line_index = -1;
	int32_t role = 0;
	uint64_t states_mask = 0;
	int32_t level = 0;
	int32_t table_id = 0;
	int32_t table_row_idx = 0;
	int32_t table_col_idx = 0;
	int32_t left = 0;
	int32_t top = 0;
	int32_t width = 0;
	int32_t height = 0;
	bool has_location = false;
	bool has_text = false;
	bool is_password = false;
	std::wstring name;
	std::wstring value;
	std::wstring description;
	std::wstring shortcut;
	std::string live_politeness;
	std::string action_name;
	std::string stable_key;
	std::vector<int32_t> children;

	void add_child(int32_t cid);
};

struct BrowseDoc {
	int32_t doc_handle = 0;
	HWND hwnd = nullptr;
	std::string backend; /* "mshtml", "ia2", "uia", "richedit" */
	int32_t next_node_id = 1;
	bool is_remote = false;
	bool destroyed = false;
	ULONGLONG last_mutation_tick = 0;
	std::unordered_map<int32_t, std::unique_ptr<BrowseNode>> nodes;
	std::unordered_map<std::string, int32_t> key_to_id;
	std::unordered_set<int32_t> dirty_nodes;
	void *doc_com_ptr = nullptr; /* Optional IHTMLDocument2* or root COM handle */

	~BrowseDoc();
	void clear_nodes();
	int32_t alloc_node_id(const std::string &stable_key);
	int32_t reserve_node_id(const std::string &stable_key);
	BrowseNode *add_node(std::unique_ptr<BrowseNode> node);
	BrowseNode *find_node(int32_t id) const;
	int32_t find_id_by_key(const std::string &key) const;
	void remove_subtree_nodes(int32_t root_id);
	void mark_dirty(int32_t node_id);
};

class DocRegistry {
public:
	static DocRegistry &instance();

	int32_t allocate_handle(int32_t requested);
	BrowseDoc *create_doc(int32_t doc_handle, HWND hwnd, const std::string &backend, bool is_remote = false);
	BrowseDoc *find_doc(int32_t doc_handle);
	BrowseDoc *find_doc_by_hwnd(HWND hwnd);
	std::vector<int32_t> find_docs_by_hwnd(HWND hwnd);
	void remove_doc(int32_t doc_handle);
	void remove_docs_by_hwnd(HWND hwnd);
	void prune_dead_hwnds();
	void remove_all();
	std::vector<int32_t> all_handles();

private:
	DocRegistry() = default;
	int32_t next_handle_ = 1;
	std::unordered_map<int32_t, std::unique_ptr<BrowseDoc>> docs_;
};

void release_node_com(BrowseNode &node);
void fill_wire_snap_from_node(const BrowseDoc &doc, const BrowseNode &node, linda_vbuf_wire_snap_t *out);

}  // namespace linda_browse

#endif /* LINDA_WINE_BROWSE_DOC_REGISTRY_H */
