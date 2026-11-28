#ifndef LINDA_WINE_BROWSE_ROLE_MAP_H
#define LINDA_WINE_BROWSE_ROLE_MAP_H

#include "stream_buf.h"

#include <cstdint>
#include <string>
#include <vector>

namespace linda_browse {

/* NVDA controlTypes.Role integer constants (from source/controlTypes/role.py) */
enum NvdaRole : int32_t {
	NVDA_ROLE_UNKNOWN = 0,
	NVDA_ROLE_WINDOW = 1,
	NVDA_ROLE_TITLEBAR = 2,
	NVDA_ROLE_PANE = 3,
	NVDA_ROLE_DIALOG = 4,
	NVDA_ROLE_CHECKBOX = 5,
	NVDA_ROLE_RADIOBUTTON = 6,
	NVDA_ROLE_STATICTEXT = 7,
	NVDA_ROLE_EDITABLETEXT = 8,
	NVDA_ROLE_BUTTON = 9,
	NVDA_ROLE_MENUBAR = 10,
	NVDA_ROLE_MENUITEM = 11,
	NVDA_ROLE_POPUPMENU = 12,
	NVDA_ROLE_COMBOBOX = 13,
	NVDA_ROLE_LIST = 14,
	NVDA_ROLE_LISTITEM = 15,
	NVDA_ROLE_GRAPHIC = 16,
	NVDA_ROLE_TOOLTIP = 18,
	NVDA_ROLE_LINK = 19,
	NVDA_ROLE_TREEVIEW = 20,
	NVDA_ROLE_TREEVIEWITEM = 21,
	NVDA_ROLE_TAB = 22,
	NVDA_ROLE_TABCONTROL = 23,
	NVDA_ROLE_SLIDER = 24,
	NVDA_ROLE_PROGRESSBAR = 25,
	NVDA_ROLE_SCROLLBAR = 26,
	NVDA_ROLE_STATUSBAR = 27,
	NVDA_ROLE_TABLE = 28,
	NVDA_ROLE_TABLECELL = 29,
	NVDA_ROLE_TABLECOLUMN = 30,
	NVDA_ROLE_TABLEROW = 31,
	NVDA_ROLE_TABLECOLUMNHEADER = 32,
	NVDA_ROLE_TABLEROWHEADER = 33,
	NVDA_ROLE_FRAME = 34,
	NVDA_ROLE_TOOLBAR = 35,
	NVDA_ROLE_DROPDOWNBUTTON = 36,
	NVDA_ROLE_SEPARATOR = 38,
	NVDA_ROLE_FORM = 39,
	NVDA_ROLE_HEADING = 40,
	NVDA_ROLE_PARAGRAPH = 47,
	NVDA_ROLE_BLOCKQUOTE = 48,
	NVDA_ROLE_DOCUMENT = 52,
	NVDA_ROLE_ANIMATION = 53,
	NVDA_ROLE_APPLICATION = 54,
	NVDA_ROLE_GROUPING = 56,
	NVDA_ROLE_PROPERTYPAGE = 57,
	NVDA_ROLE_CANVAS = 58,
	NVDA_ROLE_CAPTION = 59,
	NVDA_ROLE_CHECKMENUITEM = 60,
	NVDA_ROLE_DATEEDITOR = 61,
	NVDA_ROLE_EMBEDDEDOBJECT = 64,
	NVDA_ROLE_FOOTER = 66,
	NVDA_ROLE_FOOTNOTE = 67,
	NVDA_ROLE_HEADER = 70,
	NVDA_ROLE_IMAGEMAP = 71,
	NVDA_ROLE_LABEL = 73,
	NVDA_ROLE_NOTE = 74,
	NVDA_ROLE_PAGE = 75,
	NVDA_ROLE_RADIOMENUITEM = 76,
	NVDA_ROLE_SECTION = 86,
	NVDA_ROLE_SHAPE = 87,
	NVDA_ROLE_SPLITPANE = 88,
	NVDA_ROLE_TEXTFRAME = 91,
	NVDA_ROLE_TOGGLEBUTTON = 92,
	NVDA_ROLE_SPLITBUTTON = 101,
	NVDA_ROLE_MENUBUTTON = 102,
	NVDA_ROLE_MATH = 104,
	NVDA_ROLE_SPINBUTTON = 108,
	NVDA_ROLE_INTERNALFRAME = 115,
	NVDA_ROLE_PANEL = 122,
	NVDA_ROLE_PASSWORDEDIT = 123,
	NVDA_ROLE_ALERT = 138,
	NVDA_ROLE_DATAGRID = 139,
	NVDA_ROLE_DATAITEM = 140,
	NVDA_ROLE_HEADERITEM = 141,
	NVDA_ROLE_THUMB = 142,
	NVDA_ROLE_CALENDAR = 143,
	NVDA_ROLE_VIDEO = 144,
	NVDA_ROLE_AUDIO = 145,
	NVDA_ROLE_DELETED_CONTENT = 147,
	NVDA_ROLE_INSERTED_CONTENT = 148,
	NVDA_ROLE_LANDMARK = 149,
	NVDA_ROLE_ARTICLE = 150,
	NVDA_ROLE_REGION = 151,
	NVDA_ROLE_FIGURE = 152,
	NVDA_ROLE_MARKED_CONTENT = 153,
	NVDA_ROLE_COMMENT = 155,
	NVDA_ROLE_SUGGESTION = 156,
	NVDA_ROLE_DEFINITION = 157,
	NVDA_ROLE_SWITCH = 158
};

/* NVDA controlTypes.State bitmask values (from source/controlTypes/state.py) */
constexpr uint64_t NVDA_STATE_UNAVAILABLE = (1ULL << 0);
constexpr uint64_t NVDA_STATE_FOCUSED = (1ULL << 1);
constexpr uint64_t NVDA_STATE_SELECTED = (1ULL << 2);
constexpr uint64_t NVDA_STATE_BUSY = (1ULL << 3);
constexpr uint64_t NVDA_STATE_PRESSED = (1ULL << 4);
constexpr uint64_t NVDA_STATE_CHECKED = (1ULL << 5);
constexpr uint64_t NVDA_STATE_HALFCHECKED = (1ULL << 6);
constexpr uint64_t NVDA_STATE_READONLY = (1ULL << 7);
constexpr uint64_t NVDA_STATE_EXPANDED = (1ULL << 8);
constexpr uint64_t NVDA_STATE_COLLAPSED = (1ULL << 9);
constexpr uint64_t NVDA_STATE_INVISIBLE = (1ULL << 10);
constexpr uint64_t NVDA_STATE_VISITED = (1ULL << 11);
constexpr uint64_t NVDA_STATE_LINKED = (1ULL << 12);
constexpr uint64_t NVDA_STATE_HASPOPUP = (1ULL << 13);
constexpr uint64_t NVDA_STATE_PROTECTED = (1ULL << 14);
constexpr uint64_t NVDA_STATE_REQUIRED = (1ULL << 15);
constexpr uint64_t NVDA_STATE_INVALID_ENTRY = (1ULL << 17);
constexpr uint64_t NVDA_STATE_AUTOCOMPLETE = (1ULL << 19);
constexpr uint64_t NVDA_STATE_MULTILINE = (1ULL << 20);
constexpr uint64_t NVDA_STATE_OFFSCREEN = (1ULL << 22);
constexpr uint64_t NVDA_STATE_SELECTABLE = (1ULL << 23);
constexpr uint64_t NVDA_STATE_FOCUSABLE = (1ULL << 24);
constexpr uint64_t NVDA_STATE_CLICKABLE = (1ULL << 25);
constexpr uint64_t NVDA_STATE_EDITABLE = (1ULL << 26);
constexpr uint64_t NVDA_STATE_CHECKABLE = (1ULL << 27);
constexpr uint64_t NVDA_STATE_SORTED = (1ULL << 31);
constexpr uint64_t NVDA_STATE_SORTED_ASCENDING = (1ULL << 32);
constexpr uint64_t NVDA_STATE_SORTED_DESCENDING = (1ULL << 33);
constexpr uint64_t NVDA_STATE_HASLONGDESC = (1ULL << 34);
constexpr uint64_t NVDA_STATE_ON = (1ULL << 46);
constexpr uint64_t NVDA_STATE_MULTISELECTABLE = (1ULL << 52);

const char *nvda_role_name(int32_t role);
int32_t map_uia_control_type_to_nvda_role(long ct);
int32_t map_ia2_role_to_nvda_role(long role);
int32_t map_aria_role_to_nvda_role(const std::wstring &aria_role);
int32_t map_html_tag_to_nvda_role(const std::wstring &tag, const std::wstring &input_type);
const char *map_uia_landmark_type_to_xml_role(long landmark_type);
bool is_landmark_xml_role(const std::wstring &xml_role);

bool is_block_role(int32_t role);
bool needs_empty_space_text(int32_t role, const std::wstring &name);

void append_role_and_states_attrs(
	int32_t role,
	uint64_t states_mask,
	std::vector<StreamAttr> &attrs
);

void append_wire_state_names(
	uint64_t states_mask,
	const char **out_names,
	size_t max_names,
	size_t *out_count
);

}  // namespace linda_browse

#endif /* LINDA_WINE_BROWSE_ROLE_MAP_H */
