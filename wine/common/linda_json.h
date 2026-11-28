#ifndef LINDA_JSON_H
#define LINDA_JSON_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
	LINDA_JSON_NULL = 0,
	LINDA_JSON_BOOL,
	LINDA_JSON_NUMBER,
	LINDA_JSON_STRING,
	LINDA_JSON_ARRAY,
	LINDA_JSON_OBJECT
} linda_json_type_t;

typedef struct linda_json_value linda_json_value_t;

typedef struct {
	char *key;
	linda_json_value_t *value;
} linda_json_member_t;

struct linda_json_value {
	linda_json_type_t type;
	const char *raw_start;
	size_t raw_len;
	union {
		bool boolean;
		struct {
			double fval;
			int64_t ival;
			uint64_t uval;
			bool is_int;
			bool is_neg;
		} number;
		struct {
			char *ptr;
			size_t len;
		} string;
		struct {
			linda_json_value_t **items;
			size_t count;
		} array;
		struct {
			linda_json_member_t *members;
			size_t count;
		} object;
	} u;
};

/* Parses a UTF-8 JSON buffer of length len. On success returns root value; free with linda_json_free. */
linda_json_value_t *linda_json_parse(const char *json, size_t len);
void linda_json_free(linda_json_value_t *val);

const linda_json_value_t *linda_json_obj_get(const linda_json_value_t *obj, const char *key);
bool linda_json_as_str(const linda_json_value_t *val, const char **out_str, size_t *out_len);
bool linda_json_as_i64(const linda_json_value_t *val, int64_t *out_val);
bool linda_json_as_u64(const linda_json_value_t *val, uint64_t *out_val);
bool linda_json_as_bool(const linda_json_value_t *val, bool *out_val);

/* Returns a newly allocated raw JSON substring for val (or "null" if val is NULL). */
char *linda_json_dup_raw(const linda_json_value_t *val);

typedef struct {
	char *data;
	size_t len;
	size_t cap;
	bool error;
} linda_json_buf_t;

void linda_json_buf_init(linda_json_buf_t *buf);
void linda_json_buf_free(linda_json_buf_t *buf);
bool linda_json_buf_append_raw(linda_json_buf_t *buf, const char *s, size_t len);
bool linda_json_buf_append_cstr(linda_json_buf_t *buf, const char *s);
bool linda_json_buf_append_str(linda_json_buf_t *buf, const char *s);
bool linda_json_buf_append_i64(linda_json_buf_t *buf, int64_t v);
bool linda_json_buf_append_u64(linda_json_buf_t *buf, uint64_t v);
bool linda_json_buf_append_bool(linda_json_buf_t *buf, bool v);

#ifdef __cplusplus
}
#endif

#endif /* LINDA_JSON_H */
