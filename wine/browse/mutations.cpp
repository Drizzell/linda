#include "walkers.h"

#include <algorithm>
#include <unordered_set>
#include <vector>

namespace linda_browse {

namespace {

bool has_strict_ancestor_in_set(
	const BrowseDoc &doc,
	int32_t node_id,
	const std::unordered_set<int32_t> &targets
) {
	BrowseNode *cur = doc.find_node(node_id);
	if (!cur) return false;
	int32_t anc = cur->parent_id;
	for (int hop = 0; hop < 1024 && anc > 0; ++hop) {
		if (targets.count(anc) != 0) {
			return true;
		}
		BrowseNode *an = doc.find_node(anc);
		if (!an) break;
		anc = an->parent_id;
	}
	return false;
}

void collect_subtree_ids(const BrowseDoc &doc, int32_t root_id, std::unordered_set<int32_t> &out) {
	std::vector<int32_t> stack;
	stack.push_back(root_id);
	while (!stack.empty()) {
		int32_t id = stack.back();
		stack.pop_back();
		if (out.count(id) != 0) continue;
		out.insert(id);
		BrowseNode *n = doc.find_node(id);
		if (!n) continue;
		for (int32_t cid : n->children) {
			stack.push_back(cid);
		}
	}
}

}  // namespace

bool mutations_build_update(BrowseDoc &doc, StreamBuffer &out_stream) {
	if (doc.dirty_nodes.empty()) {
		return false;
	}
	std::unordered_set<int32_t> raw_targets;
	for (int32_t id : doc.dirty_nodes) {
		if (doc.find_node(id)) {
			raw_targets.insert(id);
		} else {
			raw_targets.insert(1);
		}
	}
	doc.dirty_nodes.clear();
	if (raw_targets.empty()) {
		return false;
	}

	/* Canonicalize so no S target is a descendant of another S target (vbufLinux.cpp:349-356) */
	std::vector<int32_t> targets;
	if (raw_targets.count(1) != 0) {
		targets.push_back(1);
	} else {
		for (int32_t id : raw_targets) {
			if (!has_strict_ancestor_in_set(doc, id, raw_targets)) {
				targets.push_back(id);
			}
		}
	}
	std::sort(targets.begin(), targets.end());

	out_stream.clear();
	bool any_ok = false;

	for (int32_t tid : targets) {
		BrowseNode *tnode = doc.find_node(tid);
		if (!tnode) continue;

		/* Snapshot old IDs under tid before re-walk so orphaned nodes can be pruned afterwards */
		std::unordered_set<int32_t> old_ids;
		collect_subtree_ids(doc, tid, old_ids);

		StreamBuffer sub;
		bool ok = false;
		if (doc.backend == "mshtml") {
			ok = walk_mshtml_render(doc.hwnd, doc, sub, tid, true);
		} else if (doc.backend == "ia2") {
			ok = walk_ia2_render(doc.hwnd, OBJID_CLIENT, 0, doc, sub, tid, true);
		} else if (doc.backend == "uia") {
			bool prefer_prov = (tnode->backend == NodeBackend::UiaProvider);
			ok = walk_uia_render(doc.hwnd, prefer_prov, doc, sub, tid, true);
		} else if (doc.backend == "richedit") {
			ok = walk_win32_text_render(doc.hwnd, doc, sub, tid, true);
		}

		if (ok && sub.unit_count() > 0) {
			/* Prune old nodes that are no longer reachable under tid */
			std::unordered_set<int32_t> new_ids;
			collect_subtree_ids(doc, tid, new_ids);
			for (int32_t oid : old_ids) {
				if (oid != tid && new_ids.count(oid) == 0) {
					auto it = doc.nodes.find(oid);
					if (it != doc.nodes.end() && it->second) {
						if (!it->second->stable_key.empty()) {
							auto kit = doc.key_to_id.find(it->second->stable_key);
							if (kit != doc.key_to_id.end() && kit->second == oid) {
								doc.key_to_id.erase(kit);
							}
						}
						release_node_com(*it->second);
						doc.nodes.erase(it);
					}
				}
			}

			if (targets.size() == 1 && !any_ok) {
				out_stream = std::move(sub);
				any_ok = true;
				break;
			}
			out_stream.append_raw_units(sub.data(), sub.unit_count());
			if (sub.truncated()) out_stream.set_truncated();
			any_ok = true;
		}
	}

	return any_ok && out_stream.unit_count() > 0;
}

}  // namespace linda_browse
