#include "role_map.h"
#include "browse_uia_defs.h"

#include <cwctype>
#include <cstdio>

namespace linda_browse {

namespace {

std::wstring to_lower_ws(const std::wstring &in) {
	std::wstring out;
	out.reserve(in.size());
	for (wchar_t c : in) {
		out.push_back(static_cast<wchar_t>(std::towlower(c)));
	}
	return out;
}

struct StateNameEntry {
	uint64_t bit;
	const char *name;
};

constexpr StateNameEntry kStateNames[] = {
	{NVDA_STATE_UNAVAILABLE, "UNAVAILABLE"},
	{NVDA_STATE_FOCUSED, "FOCUSED"},
	{NVDA_STATE_SELECTED, "SELECTED"},
	{NVDA_STATE_BUSY, "BUSY"},
	{NVDA_STATE_PRESSED, "PRESSED"},
	{NVDA_STATE_CHECKED, "CHECKED"},
	{NVDA_STATE_HALFCHECKED, "HALFCHECKED"},
	{NVDA_STATE_READONLY, "READONLY"},
	{NVDA_STATE_EXPANDED, "EXPANDED"},
	{NVDA_STATE_COLLAPSED, "COLLAPSED"},
	{NVDA_STATE_INVISIBLE, "INVISIBLE"},
	{NVDA_STATE_VISITED, "VISITED"},
	{NVDA_STATE_LINKED, "LINKED"},
	{NVDA_STATE_HASPOPUP, "HASPOPUP"},
	{NVDA_STATE_PROTECTED, "PROTECTED"},
	{NVDA_STATE_REQUIRED, "REQUIRED"},
	{NVDA_STATE_INVALID_ENTRY, "INVALID_ENTRY"},
	{NVDA_STATE_AUTOCOMPLETE, "AUTOCOMPLETE"},
	{NVDA_STATE_MULTILINE, "MULTILINE"},
	{NVDA_STATE_OFFSCREEN, "OFFSCREEN"},
	{NVDA_STATE_SELECTABLE, "SELECTABLE"},
	{NVDA_STATE_FOCUSABLE, "FOCUSABLE"},
	{NVDA_STATE_CLICKABLE, "CLICKABLE"},
	{NVDA_STATE_EDITABLE, "EDITABLE"},
	{NVDA_STATE_CHECKABLE, "CHECKABLE"},
	{NVDA_STATE_SORTED, "SORTED"},
	{NVDA_STATE_SORTED_ASCENDING, "SORTED_ASCENDING"},
	{NVDA_STATE_SORTED_DESCENDING, "SORTED_DESCENDING"},
	{NVDA_STATE_HASLONGDESC, "HASLONGDESC"},
	{NVDA_STATE_ON, "ON"},
	{NVDA_STATE_MULTISELECTABLE, "MULTISELECTABLE"},
};

}  // namespace

const char *nvda_role_name(int32_t role) {
	switch (role) {
	case NVDA_ROLE_WINDOW: return "WINDOW";
	case NVDA_ROLE_PANE: return "PANE";
	case NVDA_ROLE_DIALOG: return "DIALOG";
	case NVDA_ROLE_CHECKBOX: return "CHECKBOX";
	case NVDA_ROLE_RADIOBUTTON: return "RADIOBUTTON";
	case NVDA_ROLE_STATICTEXT: return "STATICTEXT";
	case NVDA_ROLE_EDITABLETEXT: return "EDITABLETEXT";
	case NVDA_ROLE_BUTTON: return "BUTTON";
	case NVDA_ROLE_MENUBAR: return "MENUBAR";
	case NVDA_ROLE_MENUITEM: return "MENUITEM";
	case NVDA_ROLE_POPUPMENU: return "POPUPMENU";
	case NVDA_ROLE_COMBOBOX: return "COMBOBOX";
	case NVDA_ROLE_LIST: return "LIST";
	case NVDA_ROLE_LISTITEM: return "LISTITEM";
	case NVDA_ROLE_GRAPHIC: return "GRAPHIC";
	case NVDA_ROLE_TOOLTIP: return "TOOLTIP";
	case NVDA_ROLE_LINK: return "LINK";
	case NVDA_ROLE_TREEVIEW: return "TREEVIEW";
	case NVDA_ROLE_TREEVIEWITEM: return "TREEVIEWITEM";
	case NVDA_ROLE_TAB: return "TAB";
	case NVDA_ROLE_TABCONTROL: return "TABCONTROL";
	case NVDA_ROLE_SLIDER: return "SLIDER";
	case NVDA_ROLE_PROGRESSBAR: return "PROGRESSBAR";
	case NVDA_ROLE_SCROLLBAR: return "SCROLLBAR";
	case NVDA_ROLE_STATUSBAR: return "STATUSBAR";
	case NVDA_ROLE_TABLE: return "TABLE";
	case NVDA_ROLE_TABLECELL: return "TABLECELL";
	case NVDA_ROLE_TABLECOLUMN: return "TABLECOLUMN";
	case NVDA_ROLE_TABLEROW: return "TABLEROW";
	case NVDA_ROLE_TABLECOLUMNHEADER: return "TABLECOLUMNHEADER";
	case NVDA_ROLE_TABLEROWHEADER: return "TABLEROWHEADER";
	case NVDA_ROLE_FRAME: return "FRAME";
	case NVDA_ROLE_TOOLBAR: return "TOOLBAR";
	case NVDA_ROLE_DROPDOWNBUTTON: return "DROPDOWNBUTTON";
	case NVDA_ROLE_SEPARATOR: return "SEPARATOR";
	case NVDA_ROLE_FORM: return "FORM";
	case NVDA_ROLE_HEADING: return "HEADING";
	case NVDA_ROLE_PARAGRAPH: return "PARAGRAPH";
	case NVDA_ROLE_BLOCKQUOTE: return "BLOCKQUOTE";
	case NVDA_ROLE_DOCUMENT: return "DOCUMENT";
	case NVDA_ROLE_APPLICATION: return "APPLICATION";
	case NVDA_ROLE_GROUPING: return "GROUPING";
	case NVDA_ROLE_PROPERTYPAGE: return "PROPERTYPAGE";
	case NVDA_ROLE_CANVAS: return "CANVAS";
	case NVDA_ROLE_CAPTION: return "CAPTION";
	case NVDA_ROLE_EMBEDDEDOBJECT: return "EMBEDDEDOBJECT";
	case NVDA_ROLE_FOOTER: return "FOOTER";
	case NVDA_ROLE_HEADER: return "HEADER";
	case NVDA_ROLE_LABEL: return "LABEL";
	case NVDA_ROLE_NOTE: return "NOTE";
	case NVDA_ROLE_SECTION: return "SECTION";
	case NVDA_ROLE_TOGGLEBUTTON: return "TOGGLEBUTTON";
	case NVDA_ROLE_SPLITBUTTON: return "SPLITBUTTON";
	case NVDA_ROLE_MENUBUTTON: return "MENUBUTTON";
	case NVDA_ROLE_MATH: return "MATH";
	case NVDA_ROLE_SPINBUTTON: return "SPINBUTTON";
	case NVDA_ROLE_INTERNALFRAME: return "INTERNALFRAME";
	case NVDA_ROLE_ALERT: return "ALERT";
	case NVDA_ROLE_LANDMARK: return "LANDMARK";
	case NVDA_ROLE_ARTICLE: return "ARTICLE";
	case NVDA_ROLE_REGION: return "REGION";
	case NVDA_ROLE_FIGURE: return "FIGURE";
	case NVDA_ROLE_MARKED_CONTENT: return "MARKED_CONTENT";
	case NVDA_ROLE_COMMENT: return "COMMENT";
	case NVDA_ROLE_SUGGESTION: return "SUGGESTION";
	case NVDA_ROLE_DEFINITION: return "DEFINITION";
	case NVDA_ROLE_SWITCH: return "SWITCH";
	default: return "UNKNOWN";
	}
}

int32_t map_uia_control_type_to_nvda_role(long ct) {
	switch (ct) {
	case UIA_ButtonControlTypeId: return NVDA_ROLE_BUTTON;
	case UIA_CalendarControlTypeId: return NVDA_ROLE_CALENDAR;
	case UIA_CheckBoxControlTypeId: return NVDA_ROLE_CHECKBOX;
	case UIA_ComboBoxControlTypeId: return NVDA_ROLE_COMBOBOX;
	case UIA_EditControlTypeId: return NVDA_ROLE_EDITABLETEXT;
	case UIA_HyperlinkControlTypeId: return NVDA_ROLE_LINK;
	case UIA_ImageControlTypeId: return NVDA_ROLE_GRAPHIC;
	case UIA_ListItemControlTypeId: return NVDA_ROLE_LISTITEM;
	case UIA_ListControlTypeId: return NVDA_ROLE_LIST;
	case UIA_MenuControlTypeId: return NVDA_ROLE_POPUPMENU;
	case UIA_MenuBarControlTypeId: return NVDA_ROLE_MENUBAR;
	case UIA_MenuItemControlTypeId: return NVDA_ROLE_MENUITEM;
	case UIA_ProgressBarControlTypeId: return NVDA_ROLE_PROGRESSBAR;
	case UIA_RadioButtonControlTypeId: return NVDA_ROLE_RADIOBUTTON;
	case UIA_ScrollBarControlTypeId: return NVDA_ROLE_SCROLLBAR;
	case UIA_SliderControlTypeId: return NVDA_ROLE_SLIDER;
	case UIA_SpinnerControlTypeId: return NVDA_ROLE_SPINBUTTON;
	case UIA_StatusBarControlTypeId: return NVDA_ROLE_STATUSBAR;
	case UIA_TabControlTypeId: return NVDA_ROLE_TABCONTROL;
	case UIA_TabItemControlTypeId: return NVDA_ROLE_TAB;
	case UIA_TextControlTypeId: return NVDA_ROLE_STATICTEXT;
	case UIA_ToolBarControlTypeId: return NVDA_ROLE_TOOLBAR;
	case UIA_ToolTipControlTypeId: return NVDA_ROLE_TOOLTIP;
	case UIA_TreeControlTypeId: return NVDA_ROLE_TREEVIEW;
	case UIA_TreeItemControlTypeId: return NVDA_ROLE_TREEVIEWITEM;
	case UIA_CustomControlTypeId: return NVDA_ROLE_UNKNOWN;
	case UIA_GroupControlTypeId: return NVDA_ROLE_GROUPING;
	case UIA_ThumbControlTypeId: return NVDA_ROLE_THUMB;
	case UIA_DataGridControlTypeId: return NVDA_ROLE_TABLE;
	case UIA_DataItemControlTypeId: return NVDA_ROLE_TABLEROW;
	case UIA_DocumentControlTypeId: return NVDA_ROLE_DOCUMENT;
	case UIA_SplitButtonControlTypeId: return NVDA_ROLE_SPLITBUTTON;
	case UIA_WindowControlTypeId: return NVDA_ROLE_WINDOW;
	case UIA_PaneControlTypeId: return NVDA_ROLE_PANE;
	case UIA_HeaderControlTypeId: return NVDA_ROLE_HEADER;
	case UIA_HeaderItemControlTypeId: return NVDA_ROLE_TABLECOLUMNHEADER;
	case UIA_TableControlTypeId: return NVDA_ROLE_TABLE;
	case UIA_TitleBarControlTypeId: return NVDA_ROLE_TITLEBAR;
	case UIA_SeparatorControlTypeId: return NVDA_ROLE_SEPARATOR;
	default: return NVDA_ROLE_UNKNOWN;
	}
}

int32_t map_ia2_role_to_nvda_role(long role) {
	switch (role) {
	case ROLE_SYSTEM_TITLEBAR: return NVDA_ROLE_TITLEBAR;
	case ROLE_SYSTEM_MENUBAR: return NVDA_ROLE_MENUBAR;
	case ROLE_SYSTEM_SCROLLBAR: return NVDA_ROLE_SCROLLBAR;
	case ROLE_SYSTEM_ALERT: return NVDA_ROLE_ALERT;
	case ROLE_SYSTEM_WINDOW: return NVDA_ROLE_WINDOW;
	case ROLE_SYSTEM_CLIENT: return NVDA_ROLE_PANE;
	case ROLE_SYSTEM_MENUPOPUP: return NVDA_ROLE_POPUPMENU;
	case ROLE_SYSTEM_MENUITEM: return NVDA_ROLE_MENUITEM;
	case ROLE_SYSTEM_TOOLTIP: return NVDA_ROLE_TOOLTIP;
	case ROLE_SYSTEM_APPLICATION: return NVDA_ROLE_APPLICATION;
	case ROLE_SYSTEM_DOCUMENT: return NVDA_ROLE_DOCUMENT;
	case ROLE_SYSTEM_PANE: return NVDA_ROLE_PANE;
	case ROLE_SYSTEM_DIALOG: return NVDA_ROLE_DIALOG;
	case ROLE_SYSTEM_GROUPING: return NVDA_ROLE_GROUPING;
	case ROLE_SYSTEM_SEPARATOR: return NVDA_ROLE_SEPARATOR;
	case ROLE_SYSTEM_TOOLBAR: return NVDA_ROLE_TOOLBAR;
	case ROLE_SYSTEM_STATUSBAR: return NVDA_ROLE_STATUSBAR;
	case ROLE_SYSTEM_TABLE: return NVDA_ROLE_TABLE;
	case ROLE_SYSTEM_COLUMNHEADER: return NVDA_ROLE_TABLECOLUMNHEADER;
	case ROLE_SYSTEM_ROWHEADER: return NVDA_ROLE_TABLEROWHEADER;
	case ROLE_SYSTEM_COLUMN: return NVDA_ROLE_TABLECOLUMN;
	case ROLE_SYSTEM_ROW: return NVDA_ROLE_TABLEROW;
	case ROLE_SYSTEM_CELL: return NVDA_ROLE_TABLECELL;
	case ROLE_SYSTEM_LINK: return NVDA_ROLE_LINK;
	case ROLE_SYSTEM_LIST: return NVDA_ROLE_LIST;
	case ROLE_SYSTEM_LISTITEM: return NVDA_ROLE_LISTITEM;
	case ROLE_SYSTEM_OUTLINE: return NVDA_ROLE_TREEVIEW;
	case ROLE_SYSTEM_OUTLINEITEM: return NVDA_ROLE_TREEVIEWITEM;
	case ROLE_SYSTEM_PAGETAB: return NVDA_ROLE_TAB;
	case ROLE_SYSTEM_PROPERTYPAGE: return NVDA_ROLE_PROPERTYPAGE;
	case ROLE_SYSTEM_GRAPHIC: return NVDA_ROLE_GRAPHIC;
	case ROLE_SYSTEM_STATICTEXT: return NVDA_ROLE_STATICTEXT;
	case ROLE_SYSTEM_TEXT: return NVDA_ROLE_EDITABLETEXT;
	case ROLE_SYSTEM_PUSHBUTTON: return NVDA_ROLE_BUTTON;
	case ROLE_SYSTEM_CHECKBUTTON: return NVDA_ROLE_CHECKBOX;
	case ROLE_SYSTEM_RADIOBUTTON: return NVDA_ROLE_RADIOBUTTON;
	case ROLE_SYSTEM_COMBOBOX: return NVDA_ROLE_COMBOBOX;
	case ROLE_SYSTEM_PROGRESSBAR: return NVDA_ROLE_PROGRESSBAR;
	case ROLE_SYSTEM_SLIDER: return NVDA_ROLE_SLIDER;
	case ROLE_SYSTEM_SPINBUTTON: return NVDA_ROLE_SPINBUTTON;
	case ROLE_SYSTEM_EQUATION: return NVDA_ROLE_MATH;
	case ROLE_SYSTEM_BUTTONDROPDOWN: return NVDA_ROLE_DROPDOWNBUTTON;
	case ROLE_SYSTEM_BUTTONMENU: return NVDA_ROLE_MENUBUTTON;
	case ROLE_SYSTEM_PAGETABLIST: return NVDA_ROLE_TABCONTROL;
	case 62 /* ROLE_SYSTEM_SPLITBUTTON */: return NVDA_ROLE_SPLITBUTTON;
	case LINDA_IA2_ROLE_CANVAS: return NVDA_ROLE_CANVAS;
	case LINDA_IA2_ROLE_CAPTION: return NVDA_ROLE_CAPTION;
	case LINDA_IA2_ROLE_EMBEDDED_OBJECT: return NVDA_ROLE_EMBEDDEDOBJECT;
	case LINDA_IA2_ROLE_FOOTER: return NVDA_ROLE_FOOTER;
	case LINDA_IA2_ROLE_FORM: return NVDA_ROLE_FORM;
	case LINDA_IA2_ROLE_FRAME: return NVDA_ROLE_INTERNALFRAME;
	case LINDA_IA2_ROLE_HEADER: return NVDA_ROLE_HEADER;
	case LINDA_IA2_ROLE_HEADING: return NVDA_ROLE_HEADING;
	case LINDA_IA2_ROLE_LABEL: return NVDA_ROLE_LABEL;
	case LINDA_IA2_ROLE_NOTE: return NVDA_ROLE_NOTE;
	case LINDA_IA2_ROLE_PAGE: return NVDA_ROLE_PAGE;
	case LINDA_IA2_ROLE_PARAGRAPH: return NVDA_ROLE_PARAGRAPH;
	case LINDA_IA2_ROLE_SECTION: return NVDA_ROLE_SECTION;
	case LINDA_IA2_ROLE_TEXT_FRAME: return NVDA_ROLE_TEXTFRAME;
	case LINDA_IA2_ROLE_TOGGLE_BUTTON: return NVDA_ROLE_TOGGLEBUTTON;
	case LINDA_IA2_ROLE_LANDMARK: return NVDA_ROLE_LANDMARK;
	case 0x42A: return NVDA_ROLE_DELETED_CONTENT;
	case 0x42B: return NVDA_ROLE_INSERTED_CONTENT;
	case 0x42C: return NVDA_ROLE_MARKED_CONTENT;
	case 0x42D: return NVDA_ROLE_SUGGESTION;
	case 0x42E: return NVDA_ROLE_BLOCKQUOTE;
	case 0x42F: return NVDA_ROLE_COMMENT;
	default: return NVDA_ROLE_UNKNOWN;
	}
}

int32_t map_aria_role_to_nvda_role(const std::wstring &aria_role) {
	if (aria_role.empty()) return NVDA_ROLE_UNKNOWN;
	std::wstring r = to_lower_ws(aria_role);
	/* Take first whitespace-delimited token */
	size_t sp = r.find_first_of(L" \t\r\n");
	if (sp != std::wstring::npos) {
		r = r.substr(0, sp);
	}
	if (r == L"alert") return NVDA_ROLE_ALERT;
	if (r == L"alertdialog" || r == L"dialog") return NVDA_ROLE_DIALOG;
	if (r == L"article") return NVDA_ROLE_ARTICLE;
	if (r == L"application") return NVDA_ROLE_APPLICATION;
	if (r == L"blockquote") return NVDA_ROLE_BLOCKQUOTE;
	if (r == L"button") return NVDA_ROLE_BUTTON;
	if (r == L"checkbox") return NVDA_ROLE_CHECKBOX;
	if (r == L"switch") return NVDA_ROLE_SWITCH;
	if (r == L"columnheader") return NVDA_ROLE_TABLECOLUMNHEADER;
	if (r == L"combobox") return NVDA_ROLE_COMBOBOX;
	if (r == L"definition") return NVDA_ROLE_DEFINITION;
	if (r == L"directory" || r == L"list" || r == L"listbox") return NVDA_ROLE_LIST;
	if (r == L"document") return NVDA_ROLE_DOCUMENT;
	if (r == L"figure") return NVDA_ROLE_FIGURE;
	if (r == L"form") return NVDA_ROLE_LANDMARK;
	if (r == L"grid" || r == L"table") return NVDA_ROLE_TABLE;
	if (r == L"gridcell" || r == L"cell") return NVDA_ROLE_TABLECELL;
	if (r == L"group" || r == L"radiogroup" || r == L"rowgroup") return NVDA_ROLE_GROUPING;
	if (r == L"heading") return NVDA_ROLE_HEADING;
	if (r == L"img" || r == L"image") return NVDA_ROLE_GRAPHIC;
	if (r == L"link") return NVDA_ROLE_LINK;
	if (r == L"listitem" || r == L"option") return NVDA_ROLE_LISTITEM;
	if (r == L"mark") return NVDA_ROLE_MARKED_CONTENT;
	if (r == L"menu") return NVDA_ROLE_POPUPMENU;
	if (r == L"menubar") return NVDA_ROLE_MENUBAR;
	if (r == L"menuitem" || r == L"menuitemcheckbox" || r == L"menuitemradio") return NVDA_ROLE_MENUITEM;
	if (r == L"progressbar") return NVDA_ROLE_PROGRESSBAR;
	if (r == L"radio") return NVDA_ROLE_RADIOBUTTON;
	if (r == L"region") return NVDA_ROLE_REGION;
	if (r == L"row") return NVDA_ROLE_TABLEROW;
	if (r == L"rowheader") return NVDA_ROLE_TABLEROWHEADER;
	if (r == L"search" || r == L"banner" || r == L"complementary" ||
		r == L"contentinfo" || r == L"main" || r == L"navigation") {
		return NVDA_ROLE_LANDMARK;
	}
	if (r == L"separator") return NVDA_ROLE_SEPARATOR;
	if (r == L"scrollbar") return NVDA_ROLE_SCROLLBAR;
	if (r == L"slider") return NVDA_ROLE_SLIDER;
	if (r == L"spinbutton") return NVDA_ROLE_SPINBUTTON;
	if (r == L"status") return NVDA_ROLE_STATUSBAR;
	if (r == L"tab") return NVDA_ROLE_TAB;
	if (r == L"tablist") return NVDA_ROLE_TABCONTROL;
	if (r == L"tabpanel") return NVDA_ROLE_PROPERTYPAGE;
	if (r == L"textbox" || r == L"searchbox") return NVDA_ROLE_EDITABLETEXT;
	if (r == L"toolbar") return NVDA_ROLE_TOOLBAR;
	if (r == L"tooltip") return NVDA_ROLE_TOOLTIP;
	if (r == L"tree" || r == L"treegrid") return NVDA_ROLE_TREEVIEW;
	if (r == L"treeitem") return NVDA_ROLE_TREEVIEWITEM;
	if (r == L"math") return NVDA_ROLE_MATH;
	if (r == L"note") return NVDA_ROLE_NOTE;
	if (r == L"paragraph") return NVDA_ROLE_PARAGRAPH;
	if (r == L"comment") return NVDA_ROLE_COMMENT;
	if (r == L"suggestion") return NVDA_ROLE_SUGGESTION;
	if (r == L"deletion") return NVDA_ROLE_DELETED_CONTENT;
	if (r == L"insertion") return NVDA_ROLE_INSERTED_CONTENT;
	return NVDA_ROLE_UNKNOWN;
}

int32_t map_html_tag_to_nvda_role(const std::wstring &tag, const std::wstring &input_type) {
	std::wstring t = to_lower_ws(tag);
	std::wstring it = to_lower_ws(input_type);
	if (t == L"h1" || t == L"h2" || t == L"h3" || t == L"h4" || t == L"h5" || t == L"h6") {
		return NVDA_ROLE_HEADING;
	}
	if (t == L"a" || t == L"area") return NVDA_ROLE_LINK;
	if (t == L"button") return NVDA_ROLE_BUTTON;
	if (t == L"input") {
		if (it == L"button" || it == L"submit" || it == L"reset" || it == L"image") return NVDA_ROLE_BUTTON;
		if (it == L"checkbox") return NVDA_ROLE_CHECKBOX;
		if (it == L"radio") return NVDA_ROLE_RADIOBUTTON;
		if (it == L"range") return NVDA_ROLE_SLIDER;
		if (it == L"number") return NVDA_ROLE_SPINBUTTON;
		if (it == L"hidden") return NVDA_ROLE_UNKNOWN;
		return NVDA_ROLE_EDITABLETEXT;
	}
	if (t == L"textarea") return NVDA_ROLE_EDITABLETEXT;
	if (t == L"select") return NVDA_ROLE_COMBOBOX;
	if (t == L"ul" || t == L"ol" || t == L"dl") return NVDA_ROLE_LIST;
	if (t == L"li" || t == L"dt" || t == L"dd") return NVDA_ROLE_LISTITEM;
	if (t == L"table") return NVDA_ROLE_TABLE;
	if (t == L"tr") return NVDA_ROLE_TABLEROW;
	if (t == L"td") return NVDA_ROLE_TABLECELL;
	if (t == L"th") return NVDA_ROLE_TABLECOLUMNHEADER;
	if (t == L"img") return NVDA_ROLE_GRAPHIC;
	if (t == L"blockquote") return NVDA_ROLE_BLOCKQUOTE;
	if (t == L"hr") return NVDA_ROLE_SEPARATOR;
	if (t == L"p") return NVDA_ROLE_PARAGRAPH;
	if (t == L"nav" || t == L"main" || t == L"header" || t == L"footer" || t == L"aside") {
		return NVDA_ROLE_LANDMARK;
	}
	if (t == L"article") return NVDA_ROLE_ARTICLE;
	if (t == L"section") return NVDA_ROLE_SECTION;
	if (t == L"figure") return NVDA_ROLE_FIGURE;
	if (t == L"fieldset") return NVDA_ROLE_GROUPING;
	if (t == L"form") return NVDA_ROLE_FORM;
	if (t == L"iframe" || t == L"frame") return NVDA_ROLE_INTERNALFRAME;
	if (t == L"embed" || t == L"object" || t == L"applet") return NVDA_ROLE_EMBEDDEDOBJECT;
	if (t == L"video") return NVDA_ROLE_VIDEO;
	if (t == L"audio") return NVDA_ROLE_AUDIO;
	if (t == L"dialog") return NVDA_ROLE_DIALOG;
	if (t == L"progress") return NVDA_ROLE_PROGRESSBAR;
	if (t == L"math") return NVDA_ROLE_MATH;
	if (t == L"body") return NVDA_ROLE_DOCUMENT;
	return NVDA_ROLE_SECTION;
}

const char *map_uia_landmark_type_to_xml_role(long landmark_type) {
	switch (landmark_type) {
	case UIA_FormLandmarkTypeId: return "form";
	case UIA_MainLandmarkTypeId: return "main";
	case UIA_NavigationLandmarkTypeId: return "navigation";
	case UIA_SearchLandmarkTypeId: return "search";
	default: return nullptr;
	}
}

bool is_landmark_xml_role(const std::wstring &xml_role) {
	std::wstring r = to_lower_ws(xml_role);
	return r == L"banner" || r == L"complementary" || r == L"contentinfo" ||
		r == L"form" || r == L"main" || r == L"navigation" || r == L"search";
}

bool is_block_role(int32_t role) {
	switch (role) {
	case NVDA_ROLE_DOCUMENT:
	case NVDA_ROLE_DIALOG:
	case NVDA_ROLE_HEADING:
	case NVDA_ROLE_PARAGRAPH:
	case NVDA_ROLE_BLOCKQUOTE:
	case NVDA_ROLE_LIST:
	case NVDA_ROLE_LISTITEM:
	case NVDA_ROLE_TABLE:
	case NVDA_ROLE_TABLEROW:
	case NVDA_ROLE_TABLECELL:
	case NVDA_ROLE_TABLECOLUMNHEADER:
	case NVDA_ROLE_TABLEROWHEADER:
	case NVDA_ROLE_LANDMARK:
	case NVDA_ROLE_REGION:
	case NVDA_ROLE_ARTICLE:
	case NVDA_ROLE_SECTION:
	case NVDA_ROLE_FIGURE:
	case NVDA_ROLE_SEPARATOR:
	case NVDA_ROLE_FORM:
	case NVDA_ROLE_GROUPING:
	case NVDA_ROLE_TREEVIEW:
	case NVDA_ROLE_TREEVIEWITEM:
	case NVDA_ROLE_APPLICATION:
	case NVDA_ROLE_INTERNALFRAME:
	case NVDA_ROLE_HEADER:
	case NVDA_ROLE_FOOTER:
	case NVDA_ROLE_NOTE:
	case NVDA_ROLE_CAPTION:
		return true;
	default:
		return false;
	}
}

bool needs_empty_space_text(int32_t role, const std::wstring &name) {
	switch (role) {
	case NVDA_ROLE_BUTTON:
	case NVDA_ROLE_TOGGLEBUTTON:
	case NVDA_ROLE_MENUBUTTON:
	case NVDA_ROLE_SPLITBUTTON:
	case NVDA_ROLE_DROPDOWNBUTTON:
	case NVDA_ROLE_LINK:
	case NVDA_ROLE_EDITABLETEXT:
	case NVDA_ROLE_PASSWORDEDIT:
	case NVDA_ROLE_CHECKBOX:
	case NVDA_ROLE_SWITCH:
	case NVDA_ROLE_RADIOBUTTON:
	case NVDA_ROLE_COMBOBOX:
	case NVDA_ROLE_SLIDER:
	case NVDA_ROLE_SPINBUTTON:
	case NVDA_ROLE_TAB:
	case NVDA_ROLE_PROGRESSBAR:
	case NVDA_ROLE_SEPARATOR:
	case NVDA_ROLE_EMBEDDEDOBJECT:
	case NVDA_ROLE_APPLICATION:
		return true;
	case NVDA_ROLE_GRAPHIC:
		return !name.empty();
	case NVDA_ROLE_TABLECELL:
	case NVDA_ROLE_TABLECOLUMNHEADER:
	case NVDA_ROLE_TABLEROWHEADER:
		return true;
	default:
		return false;
	}
}

void append_role_and_states_attrs(
	int32_t role,
	uint64_t states_mask,
	std::vector<StreamAttr> &attrs
) {
	wchar_t rbuf[24];
	_snwprintf(rbuf, 24, L"%d", role);
	rbuf[23] = L'\0';
	attrs.push_back({L"role", rbuf});

	for (const auto &entry : kStateNames) {
		if (states_mask & entry.bit) {
			wchar_t sbuf[40];
			_snwprintf(sbuf, 40, L"state_%llu", static_cast<unsigned long long>(entry.bit));
			sbuf[39] = L'\0';
			attrs.push_back({sbuf, L"1"});
		}
	}
}

void append_wire_state_names(
	uint64_t states_mask,
	const char **out_names,
	size_t max_names,
	size_t *out_count
) {
	size_t cnt = 0;
	for (const auto &entry : kStateNames) {
		if ((states_mask & entry.bit) && cnt < max_names) {
			out_names[cnt++] = entry.name;
		}
	}
	if (out_count) *out_count = cnt;
}

}  // namespace linda_browse
