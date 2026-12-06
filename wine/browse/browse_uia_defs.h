#ifndef LINDA_WINE_BROWSE_UIA_DEFS_H
#define LINDA_WINE_BROWSE_UIA_DEFS_H

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include <windows.h>
#include <oleacc.h>
#include <servprov.h>
#include <uiautomation.h>
#include <mshtml.h>

#include <stdint.h>

/* Win8/Win10 UIA constants that may not be present under _WIN32_WINNT=0x0601 */
#ifndef UIA_LandmarkTypePropertyId
#define UIA_LandmarkTypePropertyId 30157
#endif
#ifndef UIA_LocalizedLandmarkTypePropertyId
#define UIA_LocalizedLandmarkTypePropertyId 30158
#endif
#ifndef UIA_FullDescriptionPropertyId
#define UIA_FullDescriptionPropertyId 30159
#endif
#ifndef UIA_HeadingLevelPropertyId
#define UIA_HeadingLevelPropertyId 30173
#endif
#ifndef UIA_IsDialogPropertyId
#define UIA_IsDialogPropertyId 30174
#endif
#ifndef UIA_LiveSettingPropertyId
#define UIA_LiveSettingPropertyId 30135
#endif
#ifndef UIA_AriaRolePropertyId
#define UIA_AriaRolePropertyId 30101
#endif
#ifndef UIA_AriaPropertiesPropertyId
#define UIA_AriaPropertiesPropertyId 30102
#endif
#ifndef UIA_IsDataValidForFormPropertyId
#define UIA_IsDataValidForFormPropertyId 30103
#endif
#ifndef UIA_IsRequiredForFormPropertyId
#define UIA_IsRequiredForFormPropertyId 30025
#endif
#ifndef UIA_PositionInSetPropertyId
#define UIA_PositionInSetPropertyId 30152
#endif
#ifndef UIA_SizeOfSetPropertyId
#define UIA_SizeOfSetPropertyId 30153
#endif
#ifndef UIA_LevelPropertyId
#define UIA_LevelPropertyId 30154
#endif
#ifndef UIA_StylesStyleIdPropertyId
#define UIA_StylesStyleIdPropertyId 30120
#endif
#ifndef UIA_CulturePropertyId
#define UIA_CulturePropertyId 30015
#endif
#ifndef UIA_CultureAttributeId
#define UIA_CultureAttributeId 40004
#endif

#ifndef UIA_CustomLandmarkTypeId
#define UIA_CustomLandmarkTypeId 80000
#endif
#ifndef UIA_FormLandmarkTypeId
#define UIA_FormLandmarkTypeId 80001
#endif
#ifndef UIA_MainLandmarkTypeId
#define UIA_MainLandmarkTypeId 80002
#endif
#ifndef UIA_NavigationLandmarkTypeId
#define UIA_NavigationLandmarkTypeId 80003
#endif
#ifndef UIA_SearchLandmarkTypeId
#define UIA_SearchLandmarkTypeId 80004
#endif

#define LINDA_HeadingLevel_None 80050
#define LINDA_HeadingLevel_1 80051
#define LINDA_HeadingLevel_2 80052
#define LINDA_HeadingLevel_3 80053
#define LINDA_HeadingLevel_4 80054
#define LINDA_HeadingLevel_5 80055
#define LINDA_HeadingLevel_6 80056
#define LINDA_HeadingLevel_7 80057
#define LINDA_HeadingLevel_8 80058
#define LINDA_HeadingLevel_9 80059

#define LINDA_StyleId_Heading1 70001
#define LINDA_StyleId_Heading9 70009

#ifndef UIA_SemanticZoomControlTypeId
#define UIA_SemanticZoomControlTypeId 50039
#endif
#ifndef UIA_AppBarControlTypeId
#define UIA_AppBarControlTypeId 50040
#endif

/* IAccessible2 COM interfaces & GUIDs */
static const GUID LINDA_BROWSE_IID_IAccessible2 = {
	0xE89F726E, 0xC4F4, 0x4C19, {0xBB, 0x19, 0xB6, 0x47, 0xD7, 0xFA, 0x84, 0x78}
};
static const GUID LINDA_BROWSE_IID_IAccessibleText = {
	0x24FD2FFB, 0x3AAD, 0x4A08, {0x83, 0x35, 0xA3, 0xAD, 0x89, 0xC0, 0xFB, 0x4B}
};
static const GUID LINDA_BROWSE_IID_IAccessibleTable2 = {
	0x6167F295, 0x06F0, 0x4CDD, {0xA1, 0xFA, 0x02, 0xE2, 0x51, 0x53, 0xD8, 0x69}
};
static const GUID LINDA_BROWSE_IID_IAccessibleTableCell = {
	0x594116B1, 0xC99F, 0x4847, {0xAD, 0x06, 0x0A, 0x7A, 0x86, 0xEC, 0xE6, 0x45}
};
static const GUID LINDA_BROWSE_IID_IAccessibleAction = {
	0xB70D9F59, 0x3B5A, 0x4DBA, {0xAB, 0x9E, 0x22, 0x01, 0x2F, 0x60, 0x7D, 0xF5}
};
static const GUID LINDA_BROWSE_IID_IAccessibleHypertext = {
	0x6B4F8BBF, 0xF1F2, 0x418A, {0xB3, 0x5E, 0xA1, 0x95, 0xBC, 0x41, 0x03, 0xB9}
};

struct LindaBrowseIA2Locale {
	BSTR language;
	BSTR country;
	BSTR variant;
};

struct LindaBrowseIA2TextSegment {
	BSTR text;
	long start;
	long end;
};

struct LindaIA2 : public IAccessible {
	virtual HRESULT STDMETHODCALLTYPE get_nRelations(long *nRelations) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_relation(long relationIndex, IUnknown **relation) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_relations(long maxRelations, IUnknown **relations, long *nRelations) = 0;
	virtual HRESULT STDMETHODCALLTYPE role(long *role) = 0;
	virtual HRESULT STDMETHODCALLTYPE scrollTo(long scrollType) = 0;
	virtual HRESULT STDMETHODCALLTYPE scrollToPoint(long coordinateType, long x, long y) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_groupPosition(
		long *groupLevel, long *similarItemsInGroup, long *positionInGroup
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_states(long *states) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_extendedRole(BSTR *extendedRole) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_localizedExtendedRole(BSTR *localizedExtendedRole) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_nExtendedStates(long *nExtendedStates) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_extendedStates(
		long maxExtendedStates, BSTR **extendedStates, long *nExtendedStates
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_localizedExtendedStates(
		long maxLocalizedExtendedStates, BSTR **localizedExtendedStates, long *nLocalizedExtendedStates
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_uniqueID(long *uniqueID) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_windowHandle(HWND *windowHandle) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_indexInParent(long *indexInParent) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_locale(LindaBrowseIA2Locale *locale) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_attributes(BSTR *attributes) = 0;
};

struct LindaIA2Text : public IUnknown {
	virtual HRESULT STDMETHODCALLTYPE addSelection(long startOffset, long endOffset) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_attributes(
		long offset, long *startOffset, long *endOffset, BSTR *textAttributes
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_caretOffset(long *offset) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_characterExtents(
		long offset, long coordType, long *x, long *y, long *width, long *height
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_nSelections(long *nSelections) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_offsetAtPoint(long x, long y, long coordType, long *offset) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_selection(
		long selectionIndex, long *startOffset, long *endOffset
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_text(long startOffset, long endOffset, BSTR *text) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_textBeforeOffset(
		long offset, long boundaryType, long *startOffset, long *endOffset, BSTR *text
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_textAfterOffset(
		long offset, long boundaryType, long *startOffset, long *endOffset, BSTR *text
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_textAtOffset(
		long offset, long boundaryType, long *startOffset, long *endOffset, BSTR *text
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE removeSelection(long selectionIndex) = 0;
	virtual HRESULT STDMETHODCALLTYPE setCaretOffset(long offset) = 0;
	virtual HRESULT STDMETHODCALLTYPE setSelection(long selectionIndex, long startOffset, long endOffset) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_nCharacters(long *nCharacters) = 0;
	virtual HRESULT STDMETHODCALLTYPE scrollSubstringTo(long startIndex, long endIndex, long scrollType) = 0;
	virtual HRESULT STDMETHODCALLTYPE scrollSubstringToPoint(
		long startIndex, long endIndex, long coordinateType, long x, long y
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_newText(LindaBrowseIA2TextSegment *newText) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_oldText(LindaBrowseIA2TextSegment *oldText) = 0;
};

struct LindaIA2Hypertext : public LindaIA2Text {
	virtual HRESULT STDMETHODCALLTYPE get_nHyperlinks(long *hyperlinkCount) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_hyperlink(long index, IUnknown **hyperlink) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_hyperlinkIndex(long charIndex, long *hyperlinkIndex) = 0;
};

struct LindaIA2Table2 : public IUnknown {
	virtual HRESULT STDMETHODCALLTYPE get_cellAt(long row, long column, IUnknown **cell) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_caption(IUnknown **accessible) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_columnDescription(long column, BSTR *description) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_nColumns(long *columnCount) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_nRows(long *rowCount) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_nSelectedCells(long *cellCount) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_nSelectedColumns(long *columnCount) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_nSelectedRows(long *rowCount) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_rowDescription(long row, BSTR *description) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_selectedCells(IUnknown ***cells, long *nSelectedCells) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_selectedColumns(long **selectedColumns, long *nColumns) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_selectedRows(long **selectedRows, long *nRows) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_summary(IUnknown **accessible) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_isColumnSelected(long column, unsigned char *isSelected) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_isRowSelected(long row, unsigned char *isSelected) = 0;
	virtual HRESULT STDMETHODCALLTYPE selectRow(long row) = 0;
	virtual HRESULT STDMETHODCALLTYPE selectColumn(long column) = 0;
	virtual HRESULT STDMETHODCALLTYPE unselectRow(long row) = 0;
	virtual HRESULT STDMETHODCALLTYPE unselectColumn(long column) = 0;
};

struct LindaIA2TableCell : public IUnknown {
	virtual HRESULT STDMETHODCALLTYPE get_columnExtent(long *nColumnsSpanned) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_columnHeaderCells(
		IUnknown ***cellAccessibles, long *nColumnHeaderCells
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_columnIndex(long *columnIndex) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_rowExtent(long *nRowsSpanned) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_rowHeaderCells(
		IUnknown ***cellAccessibles, long *nRowHeaderCells
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_rowIndex(long *rowIndex) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_isSelected(unsigned char *isSelected) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_rowColumnExtents(
		long *row, long *column, long *rowExtents, long *columnExtents, unsigned char *isSelected
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_table(IUnknown **table) = 0;
};

struct LindaIA2Action : public IUnknown {
	virtual HRESULT STDMETHODCALLTYPE nActions(long *nActions) = 0;
	virtual HRESULT STDMETHODCALLTYPE doAction(long actionIndex) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_description(long actionIndex, BSTR *description) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_keyBinding(
		long actionIndex, long nMaxBinding, BSTR **keyBindings, long *nBindings
	) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_name(long actionIndex, BSTR *name) = 0;
	virtual HRESULT STDMETHODCALLTYPE get_localizedName(long actionIndex, BSTR *localizedName) = 0;
};

#define LINDA_IA2_SCROLL_TYPE_ANYWHERE 6

/* IA2 roles */
#define LINDA_IA2_ROLE_CANVAS 0x401
#define LINDA_IA2_ROLE_CAPTION 0x402
#define LINDA_IA2_ROLE_EMBEDDED_OBJECT 0x409
#define LINDA_IA2_ROLE_FOOTER 0x40D
#define LINDA_IA2_ROLE_FORM 0x40F
#define LINDA_IA2_ROLE_FRAME 0x410
#define LINDA_IA2_ROLE_HEADER 0x412
#define LINDA_IA2_ROLE_HEADING 0x413
#define LINDA_IA2_ROLE_LABEL 0x416
#define LINDA_IA2_ROLE_NOTE 0x418
#define LINDA_IA2_ROLE_PAGE 0x41A
#define LINDA_IA2_ROLE_PARAGRAPH 0x41B
#define LINDA_IA2_ROLE_SECTION 0x421
#define LINDA_IA2_ROLE_TEXT_FRAME 0x426
#define LINDA_IA2_ROLE_TOGGLE_BUTTON 0x427
#define LINDA_IA2_ROLE_LANDMARK 0x429
#define LINDA_IA2_ROLE_BLOCK_QUOTE 0x400 + 46 /* Gecko/IA2 block quote 0x42E? Wait: let's check! */

/* IA2 states */
#define LINDA_IA2_STATE_EDITABLE 0x00000040L
#define LINDA_IA2_STATE_MULTI_LINE 0x00000800L
#define LINDA_IA2_STATE_DEFUNCT 0x00000020L

#endif /* LINDA_WINE_BROWSE_UIA_DEFS_H */
