#include "linda_json.h"

#include <ctype.h>
#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define LINDA_JSON_MAX_DEPTH 64

typedef struct {
	const char *p;
	const char *end;
	int depth;
} json_parser_t;

static void skip_ws(json_parser_t *ps) {
	while (ps->p < ps->end) {
		unsigned char c = (unsigned char)*ps->p;
		if (c == ' ' || c == '\t' || c == '\n' || c == '\r') {
			ps->p++;
		} else {
			break;
		}
	}
}

static linda_json_value_t *alloc_val(linda_json_type_t type) {
	linda_json_value_t *v = (linda_json_value_t *)calloc(1, sizeof(linda_json_value_t));
	if (v) {
		v->type = type;
	}
	return v;
}

static bool hex_val(char c, uint32_t *out) {
	if (c >= '0' && c <= '9') {
		*out = (uint32_t)(c - '0');
		return true;
	}
	if (c >= 'a' && c <= 'f') {
		*out = (uint32_t)(10 + (c - 'a'));
		return true;
	}
	if (c >= 'A' && c <= 'F') {
		*out = (uint32_t)(10 + (c - 'A'));
		return true;
	}
	return false;
}

static bool parse_hex4(json_parser_t *ps, uint32_t *out) {
	if (ps->end - ps->p < 4) {
		return false;
	}
	uint32_t v = 0;
	for (int i = 0; i < 4; ++i) {
		uint32_t d = 0;
		if (!hex_val(ps->p[i], &d)) {
			return false;
		}
		v = (v << 4) | d;
	}
	ps->p += 4;
	*out = v;
	return true;
}

static bool append_utf8_cp(char **buf, size_t *len, size_t *cap, uint32_t cp) {
	char tmp[4];
	size_t n = 0;
	if (cp <= 0x7Fu) {
		tmp[0] = (char)cp;
		n = 1;
	} else if (cp <= 0x7FFu) {
		tmp[0] = (char)(0xC0u | (cp >> 6));
		tmp[1] = (char)(0x80u | (cp & 0x3Fu));
		n = 2;
	} else if (cp <= 0xFFFFu) {
		if (cp >= 0xD800u && cp <= 0xDFFFu) {
			return false;
		}
		tmp[0] = (char)(0xE0u | (cp >> 12));
		tmp[1] = (char)(0x80u | ((cp >> 6) & 0x3Fu));
		tmp[2] = (char)(0x80u | (cp & 0x3Fu));
		n = 3;
	} else if (cp <= 0x10FFFFu) {
		tmp[0] = (char)(0xF0u | (cp >> 18));
		tmp[1] = (char)(0x80u | ((cp >> 12) & 0x3Fu));
		tmp[2] = (char)(0x80u | ((cp >> 6) & 0x3Fu));
		tmp[3] = (char)(0x80u | (cp & 0x3Fu));
		n = 4;
	} else {
		return false;
	}
	if (*len + n + 1 > *cap) {
		size_t new_cap = (*cap == 0) ? 32 : *cap * 2;
		while (new_cap < *len + n + 1) {
			if (new_cap > SIZE_MAX / 2) {
				return false;
			}
			new_cap *= 2;
		}
		char *nb = (char *)realloc(*buf, new_cap);
		if (!nb) {
			return false;
		}
		*buf = nb;
		*cap = new_cap;
	}
	memcpy(*buf + *len, tmp, n);
	*len += n;
	(*buf)[*len] = '\0';
	return true;
}

static bool append_raw_byte(char **buf, size_t *len, size_t *cap, char ch) {
	if (*len + 2 > *cap) {
		if (*cap > SIZE_MAX / 2) {
			return false;
		}
		size_t new_cap = (*cap == 0) ? 32 : *cap * 2;
		char *nb = (char *)realloc(*buf, new_cap);
		if (!nb) {
			return false;
		}
		*buf = nb;
		*cap = new_cap;
	}
	(*buf)[(*len)++] = ch;
	(*buf)[*len] = '\0';
	return true;
}

static bool parse_raw_string(json_parser_t *ps, char **out_str, size_t *out_len) {
	if (ps->p >= ps->end || *ps->p != '"') {
		return false;
	}
	ps->p++;
	size_t len = 0;
	size_t cap = 32;
	char *buf = (char *)malloc(cap);
	if (!buf) {
		return false;
	}
	buf[0] = '\0';

	while (ps->p < ps->end) {
		unsigned char c = (unsigned char)*ps->p++;
		if (c == '"') {
			*out_str = buf;
			*out_len = len;
			return true;
		}
		if (c < 0x20) {
			free(buf);
			return false;
		}
		if (c == '\\') {
			if (ps->p >= ps->end) {
				free(buf);
				return false;
			}
			char esc = *ps->p++;
			char mapped = 0;
			switch (esc) {
			case '"': mapped = '"'; break;
			case '\\': mapped = '\\'; break;
			case '/': mapped = '/'; break;
			case 'b': mapped = '\b'; break;
			case 'f': mapped = '\f'; break;
			case 'n': mapped = '\n'; break;
			case 'r': mapped = '\r'; break;
			case 't': mapped = '\t'; break;
			case 'u': {
				uint32_t u1 = 0;
				if (!parse_hex4(ps, &u1)) {
					free(buf);
					return false;
				}
				if (u1 >= 0xD800u && u1 <= 0xDBFFu) {
					if (ps->end - ps->p < 2 || ps->p[0] != '\\' || ps->p[1] != 'u') {
						free(buf);
						return false;
					}
					ps->p += 2;
					uint32_t u2 = 0;
					if (!parse_hex4(ps, &u2) || u2 < 0xDC00u || u2 > 0xDFFFu) {
						free(buf);
						return false;
					}
					uint32_t cp = 0x10000u + (((u1 - 0xD800u) << 10) | (u2 - 0xDC00u));
					if (!append_utf8_cp(&buf, &len, &cap, cp)) {
						free(buf);
						return false;
					}
				} else {
					if (!append_utf8_cp(&buf, &len, &cap, u1)) {
						free(buf);
						return false;
					}
				}
				continue;
			}
			default:
				free(buf);
				return false;
			}
			if (!append_raw_byte(&buf, &len, &cap, mapped)) {
				free(buf);
				return false;
			}
		} else {
			if (!append_raw_byte(&buf, &len, &cap, (char)c)) {
				free(buf);
				return false;
			}
		}
	}
	free(buf);
	return false;
}

static linda_json_value_t *parse_value(json_parser_t *ps);

static linda_json_value_t *parse_number(json_parser_t *ps) {
	const char *start = ps->p;
	bool is_neg = false;
	bool is_float = false;

	if (ps->p < ps->end && *ps->p == '-') {
		is_neg = true;
		ps->p++;
	}
	if (ps->p >= ps->end) {
		return NULL;
	}
	if (*ps->p == '0') {
		ps->p++;
		if (ps->p < ps->end && isdigit((unsigned char)*ps->p)) {
			return NULL;
		}
	} else if (*ps->p >= '1' && *ps->p <= '9') {
		while (ps->p < ps->end && isdigit((unsigned char)*ps->p)) {
			ps->p++;
		}
	} else {
		return NULL;
	}

	if (ps->p < ps->end && *ps->p == '.') {
		is_float = true;
		ps->p++;
		if (ps->p >= ps->end || !isdigit((unsigned char)*ps->p)) {
			return NULL;
		}
		while (ps->p < ps->end && isdigit((unsigned char)*ps->p)) {
			ps->p++;
		}
	}

	if (ps->p < ps->end && (*ps->p == 'e' || *ps->p == 'E')) {
		is_float = true;
		ps->p++;
		if (ps->p < ps->end && (*ps->p == '+' || *ps->p == '-')) {
			ps->p++;
		}
		if (ps->p >= ps->end || !isdigit((unsigned char)*ps->p)) {
			return NULL;
		}
		while (ps->p < ps->end && isdigit((unsigned char)*ps->p)) {
			ps->p++;
		}
	}

	size_t nlen = (size_t)(ps->p - start);
	char tmp[128];
	char *dyn = NULL;
	const char *cnum = tmp;
	if (nlen < sizeof(tmp)) {
		memcpy(tmp, start, nlen);
		tmp[nlen] = '\0';
	} else {
		dyn = (char *)malloc(nlen + 1);
		if (!dyn) {
			return NULL;
		}
		memcpy(dyn, start, nlen);
		dyn[nlen] = '\0';
		cnum = dyn;
	}

	linda_json_value_t *v = alloc_val(LINDA_JSON_NUMBER);
	if (!v) {
		free(dyn);
		return NULL;
	}
	v->raw_start = start;
	v->raw_len = nlen;
	v->u.number.is_neg = is_neg;

	errno = 0;
	v->u.number.fval = strtod(cnum, NULL);
	if (!is_float) {
		if (is_neg) {
			errno = 0;
			long long sv = strtoll(cnum, NULL, 10);
			if (errno == 0) {
				v->u.number.ival = (int64_t)sv;
				v->u.number.is_int = true;
			}
		} else {
			errno = 0;
			unsigned long long uv = strtoull(cnum, NULL, 10);
			if (errno == 0) {
				v->u.number.uval = (uint64_t)uv;
				if (uv <= (uint64_t)INT64_MAX) {
					v->u.number.ival = (int64_t)uv;
				}
				v->u.number.is_int = true;
			}
		}
	}
	free(dyn);
	return v;
}

static linda_json_value_t *parse_array(json_parser_t *ps) {
	if (ps->depth >= LINDA_JSON_MAX_DEPTH) {
		return NULL;
	}
	const char *start = ps->p;
	ps->p++;
	ps->depth++;

	linda_json_value_t *arr = alloc_val(LINDA_JSON_ARRAY);
	if (!arr) {
		ps->depth--;
		return NULL;
	}

	skip_ws(ps);
	if (ps->p < ps->end && *ps->p == ']') {
		ps->p++;
		arr->raw_start = start;
		arr->raw_len = (size_t)(ps->p - start);
		ps->depth--;
		return arr;
	}

	size_t cap = 0;
	while (1) {
		skip_ws(ps);
		linda_json_value_t *item = parse_value(ps);
		if (!item) {
			linda_json_free(arr);
			ps->depth--;
			return NULL;
		}
		if (arr->u.array.count == cap) {
			size_t new_cap = cap == 0 ? 4 : cap * 2;
			linda_json_value_t **ni = (linda_json_value_t **)realloc(
				arr->u.array.items, new_cap * sizeof(linda_json_value_t *));
			if (!ni) {
				linda_json_free(item);
				linda_json_free(arr);
				ps->depth--;
				return NULL;
			}
			arr->u.array.items = ni;
			cap = new_cap;
		}
		arr->u.array.items[arr->u.array.count++] = item;
		skip_ws(ps);
		if (ps->p >= ps->end) {
			linda_json_free(arr);
			ps->depth--;
			return NULL;
		}
		if (*ps->p == ',') {
			ps->p++;
			continue;
		}
		if (*ps->p == ']') {
			ps->p++;
			break;
		}
		linda_json_free(arr);
		ps->depth--;
		return NULL;
	}
	arr->raw_start = start;
	arr->raw_len = (size_t)(ps->p - start);
	ps->depth--;
	return arr;
}

static linda_json_value_t *parse_object(json_parser_t *ps) {
	if (ps->depth >= LINDA_JSON_MAX_DEPTH) {
		return NULL;
	}
	const char *start = ps->p;
	ps->p++;
	ps->depth++;

	linda_json_value_t *obj = alloc_val(LINDA_JSON_OBJECT);
	if (!obj) {
		ps->depth--;
		return NULL;
	}

	skip_ws(ps);
	if (ps->p < ps->end && *ps->p == '}') {
		ps->p++;
		obj->raw_start = start;
		obj->raw_len = (size_t)(ps->p - start);
		ps->depth--;
		return obj;
	}

	size_t cap = 0;
	while (1) {
		skip_ws(ps);
		char *key = NULL;
		size_t klen = 0;
		if (!parse_raw_string(ps, &key, &klen)) {
			linda_json_free(obj);
			ps->depth--;
			return NULL;
		}
		skip_ws(ps);
		if (ps->p >= ps->end || *ps->p != ':') {
			free(key);
			linda_json_free(obj);
			ps->depth--;
			return NULL;
		}
		ps->p++;
		skip_ws(ps);
		linda_json_value_t *val = parse_value(ps);
		if (!val) {
			free(key);
			linda_json_free(obj);
			ps->depth--;
			return NULL;
		}
		if (obj->u.object.count == cap) {
			size_t new_cap = cap == 0 ? 8 : cap * 2;
			linda_json_member_t *nm = (linda_json_member_t *)realloc(
				obj->u.object.members, new_cap * sizeof(linda_json_member_t));
			if (!nm) {
				free(key);
				linda_json_free(val);
				linda_json_free(obj);
				ps->depth--;
				return NULL;
			}
			obj->u.object.members = nm;
			cap = new_cap;
		}
		obj->u.object.members[obj->u.object.count].key = key;
		obj->u.object.members[obj->u.object.count].value = val;
		obj->u.object.count++;

		skip_ws(ps);
		if (ps->p >= ps->end) {
			linda_json_free(obj);
			ps->depth--;
			return NULL;
		}
		if (*ps->p == ',') {
			ps->p++;
			continue;
		}
		if (*ps->p == '}') {
			ps->p++;
			break;
		}
		linda_json_free(obj);
		ps->depth--;
		return NULL;
	}
	obj->raw_start = start;
	obj->raw_len = (size_t)(ps->p - start);
	ps->depth--;
	return obj;
}

static linda_json_value_t *parse_value(json_parser_t *ps) {
	skip_ws(ps);
	if (ps->p >= ps->end) {
		return NULL;
	}
	const char *start = ps->p;
	char c = *ps->p;
	if (c == '"') {
		char *s = NULL;
		size_t slen = 0;
		if (!parse_raw_string(ps, &s, &slen)) {
			return NULL;
		}
		linda_json_value_t *v = alloc_val(LINDA_JSON_STRING);
		if (!v) {
			free(s);
			return NULL;
		}
		v->raw_start = start;
		v->raw_len = (size_t)(ps->p - start);
		v->u.string.ptr = s;
		v->u.string.len = slen;
		return v;
	}
	if (c == '{') {
		return parse_object(ps);
	}
	if (c == '[') {
		return parse_array(ps);
	}
	if (c == 't' && ps->end - ps->p >= 4 && memcmp(ps->p, "true", 4) == 0) {
		ps->p += 4;
		linda_json_value_t *v = alloc_val(LINDA_JSON_BOOL);
		if (v) {
			v->raw_start = start;
			v->raw_len = 4;
			v->u.boolean = true;
		}
		return v;
	}
	if (c == 'f' && ps->end - ps->p >= 5 && memcmp(ps->p, "false", 5) == 0) {
		ps->p += 5;
		linda_json_value_t *v = alloc_val(LINDA_JSON_BOOL);
		if (v) {
			v->raw_start = start;
			v->raw_len = 5;
			v->u.boolean = false;
		}
		return v;
	}
	if (c == 'n' && ps->end - ps->p >= 4 && memcmp(ps->p, "null", 4) == 0) {
		ps->p += 4;
		linda_json_value_t *v = alloc_val(LINDA_JSON_NULL);
		if (v) {
			v->raw_start = start;
			v->raw_len = 4;
		}
		return v;
	}
	if (c == '-' || isdigit((unsigned char)c)) {
		return parse_number(ps);
	}
	return NULL;
}

linda_json_value_t *linda_json_parse(const char *json, size_t len) {
	if (!json) {
		return NULL;
	}
	json_parser_t ps = {json, json + len, 0};
	linda_json_value_t *root = parse_value(&ps);
	if (!root) {
		return NULL;
	}
	skip_ws(&ps);
	if (ps.p != ps.end) {
		linda_json_free(root);
		return NULL;
	}
	return root;
}

void linda_json_free(linda_json_value_t *val) {
	if (!val) {
		return;
	}
	switch (val->type) {
	case LINDA_JSON_STRING:
		free(val->u.string.ptr);
		break;
	case LINDA_JSON_ARRAY:
		for (size_t i = 0; i < val->u.array.count; ++i) {
			linda_json_free(val->u.array.items[i]);
		}
		free(val->u.array.items);
		break;
	case LINDA_JSON_OBJECT:
		for (size_t i = 0; i < val->u.object.count; ++i) {
			free(val->u.object.members[i].key);
			linda_json_free(val->u.object.members[i].value);
		}
		free(val->u.object.members);
		break;
	default:
		break;
	}
	free(val);
}

const linda_json_value_t *linda_json_obj_get(const linda_json_value_t *obj, const char *key) {
	if (!obj || obj->type != LINDA_JSON_OBJECT || !key) {
		return NULL;
	}
	for (size_t i = obj->u.object.count; i > 0; --i) {
		if (strcmp(obj->u.object.members[i - 1].key, key) == 0) {
			return obj->u.object.members[i - 1].value;
		}
	}
	return NULL;
}

bool linda_json_as_str(const linda_json_value_t *val, const char **out_str, size_t *out_len) {
	if (!val || val->type != LINDA_JSON_STRING) {
		return false;
	}
	if (out_str) {
		*out_str = val->u.string.ptr;
	}
	if (out_len) {
		*out_len = val->u.string.len;
	}
	return true;
}

bool linda_json_as_i64(const linda_json_value_t *val, int64_t *out_val) {
	if (!val || val->type != LINDA_JSON_NUMBER || !val->u.number.is_int) {
		return false;
	}
	if (!val->u.number.is_neg && val->u.number.uval > (uint64_t)INT64_MAX) {
		return false;
	}
	if (out_val) {
		*out_val = val->u.number.ival;
	}
	return true;
}

bool linda_json_as_u64(const linda_json_value_t *val, uint64_t *out_val) {
	if (!val || val->type != LINDA_JSON_NUMBER || !val->u.number.is_int || val->u.number.is_neg) {
		return false;
	}
	if (out_val) {
		*out_val = val->u.number.uval;
	}
	return true;
}

bool linda_json_as_bool(const linda_json_value_t *val, bool *out_val) {
	if (!val || val->type != LINDA_JSON_BOOL) {
		return false;
	}
	if (out_val) {
		*out_val = val->u.boolean;
	}
	return true;
}

char *linda_json_dup_raw(const linda_json_value_t *val) {
	if (!val || !val->raw_start || val->raw_len == 0) {
		char *n = (char *)malloc(5);
		if (n) {
			memcpy(n, "null", 5);
		}
		return n;
	}
	char *out = (char *)malloc(val->raw_len + 1);
	if (!out) {
		return NULL;
	}
	memcpy(out, val->raw_start, val->raw_len);
	out[val->raw_len] = '\0';
	return out;
}

void linda_json_buf_init(linda_json_buf_t *buf) {
	buf->data = NULL;
	buf->len = 0;
	buf->cap = 0;
	buf->error = false;
}

void linda_json_buf_free(linda_json_buf_t *buf) {
	free(buf->data);
	buf->data = NULL;
	buf->len = 0;
	buf->cap = 0;
}

static bool buf_reserve(linda_json_buf_t *buf, size_t extra) {
	if (buf->error) {
		return false;
	}
	if (extra > SIZE_MAX - buf->len - 1) {
		buf->error = true;
		return false;
	}
	size_t needed = buf->len + extra + 1;
	if (needed <= buf->cap) {
		return true;
	}
	size_t new_cap = buf->cap == 0 ? 128 : buf->cap;
	while (new_cap < needed) {
		if (new_cap > SIZE_MAX / 2) {
			new_cap = needed;
			break;
		}
		new_cap *= 2;
	}
	char *nd = (char *)realloc(buf->data, new_cap);
	if (!nd) {
		buf->error = true;
		return false;
	}
	buf->data = nd;
	buf->cap = new_cap;
	return true;
}

bool linda_json_buf_append_raw(linda_json_buf_t *buf, const char *s, size_t len) {
	if (len == 0) {
		return !buf->error;
	}
	if (!buf_reserve(buf, len)) {
		return false;
	}
	memcpy(buf->data + buf->len, s, len);
	buf->len += len;
	buf->data[buf->len] = '\0';
	return true;
}

bool linda_json_buf_append_cstr(linda_json_buf_t *buf, const char *s) {
	return linda_json_buf_append_raw(buf, s, strlen(s));
}

bool linda_json_buf_append_str(linda_json_buf_t *buf, const char *s) {
	if (!s) {
		return linda_json_buf_append_raw(buf, "null", 4);
	}
	if (!linda_json_buf_append_raw(buf, "\"", 1)) {
		return false;
	}
	for (const unsigned char *p = (const unsigned char *)s; *p; ++p) {
		unsigned char c = *p;
		switch (c) {
		case '"':
			if (!linda_json_buf_append_raw(buf, "\\\"", 2)) return false;
			break;
		case '\\':
			if (!linda_json_buf_append_raw(buf, "\\\\", 2)) return false;
			break;
		case '\b':
			if (!linda_json_buf_append_raw(buf, "\\b", 2)) return false;
			break;
		case '\f':
			if (!linda_json_buf_append_raw(buf, "\\f", 2)) return false;
			break;
		case '\n':
			if (!linda_json_buf_append_raw(buf, "\\n", 2)) return false;
			break;
		case '\r':
			if (!linda_json_buf_append_raw(buf, "\\r", 2)) return false;
			break;
		case '\t':
			if (!linda_json_buf_append_raw(buf, "\\t", 2)) return false;
			break;
		default:
			if (c < 0x20) {
				char esc[7];
				snprintf(esc, sizeof(esc), "\\u%04x", (unsigned int)c);
				if (!linda_json_buf_append_raw(buf, esc, 6)) return false;
			} else {
				char ch = (char)c;
				if (!linda_json_buf_append_raw(buf, &ch, 1)) return false;
			}
			break;
		}
	}
	return linda_json_buf_append_raw(buf, "\"", 1);
}

bool linda_json_buf_append_i64(linda_json_buf_t *buf, int64_t v) {
	char tmp[32];
	int n = snprintf(tmp, sizeof(tmp), "%lld", (long long)v);
	if (n <= 0) {
		buf->error = true;
		return false;
	}
	return linda_json_buf_append_raw(buf, tmp, (size_t)n);
}

bool linda_json_buf_append_u64(linda_json_buf_t *buf, uint64_t v) {
	char tmp[32];
	int n = snprintf(tmp, sizeof(tmp), "%llu", (unsigned long long)v);
	if (n <= 0) {
		buf->error = true;
		return false;
	}
	return linda_json_buf_append_raw(buf, tmp, (size_t)n);
}

bool linda_json_buf_append_bool(linda_json_buf_t *buf, bool v) {
	return v ? linda_json_buf_append_raw(buf, "true", 4)
		 : linda_json_buf_append_raw(buf, "false", 5);
}
