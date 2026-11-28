#ifndef LINDA_WINE_BROWSE_STREAM_BUF_H
#define LINDA_WINE_BROWSE_STREAM_BUF_H

#include <cstdint>
#include <string>
#include <unordered_set>
#include <utility>
#include <vector>

namespace linda_browse {

constexpr size_t kMaxWalkDepth = 1000;

struct StreamAttr {
	std::wstring name;
	std::wstring value;
};

class StreamBuffer {
public:
	StreamBuffer();

	void clear();
	const uint16_t *data() const { return buf_.empty() ? nullptr : buf_.data(); }
	uint32_t unit_count() const { return static_cast<uint32_t>(buf_.size()); }
	uint32_t byte_len() const { return static_cast<uint32_t>(buf_.size() * sizeof(uint16_t)); }

	bool begin_update(int32_t doc_handle, int32_t target_id);
	bool open_control(
		int32_t doc_handle,
		int32_t node_id,
		uint32_t flags,
		const std::vector<StreamAttr> &attrs
	);
	void add_text(const std::wstring &text, const std::wstring &language = std::wstring());
	bool emit_reuse(int32_t doc_handle, int32_t child_id);
	bool close_control();
	void end_update();
	void append_raw_units(const uint16_t *units, uint32_t count);
	void truncate(uint32_t unit_count);

	uint32_t depth() const { return depth_; }
	bool truncated() const { return truncated_; }
	void set_truncated() { truncated_ = true; }

	/* Transfer ownership of raw UTF-16LE buffer allocated with malloc() */
	uint16_t *take_heap_copy(uint32_t *out_units) const;

	static std::wstring sanitize_attr_name(const std::wstring &s);
	static std::wstring sanitize_text(const std::wstring &s);

private:
	void append_ascii(const char *s);
	void append_i32(int32_t v);
	void append_u32(uint32_t v);
	void append_str(const std::wstring &s);

	std::vector<uint16_t> buf_;
	std::unordered_set<uint64_t> emitted_ids_;
	uint32_t depth_ = 0;
	bool in_update_ = false;
	bool truncated_ = false;
};

}  // namespace linda_browse

#endif /* LINDA_WINE_BROWSE_STREAM_BUF_H */
