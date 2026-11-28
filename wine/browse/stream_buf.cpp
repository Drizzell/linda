#include "stream_buf.h"

#include <cstdlib>
#include <cstring>

namespace linda_browse {

namespace {

inline uint64_t pack_doc_node(int32_t doc_handle, int32_t node_id) {
	return (static_cast<uint64_t>(static_cast<uint32_t>(doc_handle)) << 32) |
		static_cast<uint64_t>(static_cast<uint32_t>(node_id));
}

inline bool is_high_surrogate(uint16_t c) {
	return c >= 0xD800u && c <= 0xDBFFu;
}

inline bool is_low_surrogate(uint16_t c) {
	return c >= 0xDC00u && c <= 0xDFFFu;
}

}  // namespace

StreamBuffer::StreamBuffer() {
	buf_.reserve(4096);
}

void StreamBuffer::clear() {
	buf_.clear();
	emitted_ids_.clear();
	depth_ = 0;
	in_update_ = false;
	truncated_ = false;
}

void StreamBuffer::append_ascii(const char *s) {
	if (!s) return;
	for (size_t i = 0; s[i] != '\0'; ++i) {
		buf_.push_back(static_cast<uint16_t>(static_cast<unsigned char>(s[i])));
	}
}

void StreamBuffer::append_i32(int32_t v) {
	char tmp[24];
	int pos = 23;
	tmp[23] = '\0';
	bool neg = (v < 0);
	uint64_t uv = neg ? (static_cast<uint64_t>(-(static_cast<int64_t>(v) + 1)) + 1ULL) : static_cast<uint64_t>(v);
	do {
		tmp[--pos] = static_cast<char>('0' + (uv % 10ULL));
		uv /= 10ULL;
	} while (uv != 0 && pos > 0);
	if (neg && pos > 0) {
		tmp[--pos] = '-';
	}
	append_ascii(&tmp[pos]);
}

void StreamBuffer::append_u32(uint32_t v) {
	char tmp[16];
	int pos = 15;
	tmp[15] = '\0';
	do {
		tmp[--pos] = static_cast<char>('0' + (v % 10u));
		v /= 10u;
	} while (v != 0 && pos > 0);
	append_ascii(&tmp[pos]);
}

void StreamBuffer::append_str(const std::wstring &s) {
	std::wstring clean = sanitize_text(s);
	append_u32(static_cast<uint32_t>(clean.size()));
	buf_.push_back(static_cast<uint16_t>(':'));
	for (wchar_t wc : clean) {
		buf_.push_back(static_cast<uint16_t>(wc));
	}
}

std::wstring StreamBuffer::sanitize_attr_name(const std::wstring &s) {
	std::wstring out;
	out.reserve(s.size());
	for (size_t i = 0; i < s.size(); ++i) {
		uint16_t c = static_cast<uint16_t>(s[i]);
		if (c == 0) continue;
		if (c == L' ') {
			out.push_back(L'_');
			continue;
		}
		if (is_high_surrogate(c)) {
			if (i + 1 < s.size() && is_low_surrogate(static_cast<uint16_t>(s[i + 1]))) {
				out.push_back(static_cast<wchar_t>(c));
				out.push_back(s[++i]);
			} else {
				out.push_back(static_cast<wchar_t>(0xFFFD));
			}
			continue;
		}
		if (is_low_surrogate(c)) {
			out.push_back(static_cast<wchar_t>(0xFFFD));
			continue;
		}
		out.push_back(static_cast<wchar_t>(c));
	}
	return out;
}

std::wstring StreamBuffer::sanitize_text(const std::wstring &s) {
	std::wstring out;
	out.reserve(s.size());
	for (size_t i = 0; i < s.size(); ++i) {
		uint16_t c = static_cast<uint16_t>(s[i]);
		if (c == 0) continue;
		if (is_high_surrogate(c)) {
			if (i + 1 < s.size() && is_low_surrogate(static_cast<uint16_t>(s[i + 1]))) {
				out.push_back(static_cast<wchar_t>(c));
				out.push_back(s[++i]);
			} else {
				out.push_back(static_cast<wchar_t>(0xFFFD));
			}
			continue;
		}
		if (is_low_surrogate(c)) {
			out.push_back(static_cast<wchar_t>(0xFFFD));
			continue;
		}
		out.push_back(static_cast<wchar_t>(c));
	}
	return out;
}

bool StreamBuffer::begin_update(int32_t doc_handle, int32_t target_id) {
	if (doc_handle <= 0 || target_id <= 0 || depth_ != 0) {
		return false;
	}
	in_update_ = true;
	buf_.push_back(static_cast<uint16_t>('S'));
	append_i32(doc_handle);
	buf_.push_back(static_cast<uint16_t>(','));
	append_i32(target_id);
	buf_.push_back(static_cast<uint16_t>(';'));
	return true;
}

void StreamBuffer::end_update() {
	in_update_ = false;
}

void StreamBuffer::append_raw_units(const uint16_t *units, uint32_t count) {
	if (!units || count == 0) return;
	buf_.insert(buf_.end(), units, units + count);
}

void StreamBuffer::truncate(uint32_t unit_count) {
	if (unit_count < buf_.size()) {
		buf_.resize(unit_count);
	}
	if (unit_count == 0) {
		emitted_ids_.clear();
		depth_ = 0;
		in_update_ = false;
	}
}

bool StreamBuffer::open_control(
	int32_t doc_handle,
	int32_t node_id,
	uint32_t flags,
	const std::vector<StreamAttr> &attrs
) {
	if (doc_handle <= 0 || node_id <= 0 || depth_ >= kMaxWalkDepth) {
		return false;
	}
	uint64_t key = pack_doc_node(doc_handle, node_id);
	if (emitted_ids_.count(key) != 0) {
		return false;
	}
	emitted_ids_.insert(key);

	std::vector<std::pair<std::wstring, std::wstring>> valid;
	valid.reserve(attrs.size());
	for (const auto &a : attrs) {
		std::wstring nm = sanitize_attr_name(a.name);
		if (nm.empty()) continue;
		valid.emplace_back(nm, sanitize_text(a.value));
	}

	buf_.push_back(static_cast<uint16_t>('C'));
	append_i32(doc_handle);
	buf_.push_back(static_cast<uint16_t>(','));
	append_i32(node_id);
	buf_.push_back(static_cast<uint16_t>(','));
	append_u32(flags & 0x3u);
	buf_.push_back(static_cast<uint16_t>(','));
	append_u32(static_cast<uint32_t>(valid.size()));
	buf_.push_back(static_cast<uint16_t>(';'));
	for (const auto &kv : valid) {
		append_str(kv.first);
		append_str(kv.second);
	}
	depth_++;
	return true;
}

void StreamBuffer::add_text(const std::wstring &text, const std::wstring &language) {
	if (depth_ == 0) return;
	std::wstring clean = sanitize_text(text);
	if (clean.empty()) return;

	buf_.push_back(static_cast<uint16_t>('T'));
	append_u32(static_cast<uint32_t>(clean.size()));
	buf_.push_back(static_cast<uint16_t>(':'));
	for (wchar_t wc : clean) {
		buf_.push_back(static_cast<uint16_t>(wc));
	}
	std::wstring lang = sanitize_text(language);
	if (!lang.empty()) {
		append_ascii("1;8:language");
		append_str(lang);
	} else {
		append_ascii("0;");
	}
}

bool StreamBuffer::emit_reuse(int32_t doc_handle, int32_t child_id) {
	if (!in_update_ || depth_ <= 1 || doc_handle <= 0 || child_id <= 0) {
		return false;
	}
	uint64_t key = pack_doc_node(doc_handle, child_id);
	if (emitted_ids_.count(key) != 0) {
		return false;
	}
	emitted_ids_.insert(key);
	buf_.push_back(static_cast<uint16_t>('R'));
	append_i32(doc_handle);
	buf_.push_back(static_cast<uint16_t>(','));
	append_i32(child_id);
	buf_.push_back(static_cast<uint16_t>(';'));
	return true;
}

bool StreamBuffer::close_control() {
	if (depth_ == 0) return false;
	buf_.push_back(static_cast<uint16_t>('E'));
	depth_--;
	return true;
}

uint16_t *StreamBuffer::take_heap_copy(uint32_t *out_units) const {
	if (out_units) {
		*out_units = static_cast<uint32_t>(buf_.size());
	}
	if (buf_.empty()) {
		return nullptr;
	}
	size_t bytes = buf_.size() * sizeof(uint16_t);
	uint16_t *copy = static_cast<uint16_t *>(std::malloc(bytes));
	if (!copy) {
		if (out_units) *out_units = 0;
		return nullptr;
	}
	std::memcpy(copy, buf_.data(), bytes);
	return copy;
}

}  // namespace linda_browse
