#ifndef LINDA_WINE_UIA_DEFS_H
#define LINDA_WINE_UIA_DEFS_H

#include "bridge.h"

#include <uiautomation.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Fallback constants for _WIN32_WINNT=0x0601 MinGW headers */
#define LINDA_UIA_PositionInSetPropertyId 30152
#define LINDA_UIA_SizeOfSetPropertyId 30153
#define LINDA_UIA_LevelPropertyId 30154
#define LINDA_UIA_IsDialogPropertyId 30174

#define LINDA_UIA_ScrollPatternId 10004
#define LINDA_UIA_GridPatternId 10006
#define LINDA_UIA_GridItemPatternId 10007
#define LINDA_UIA_TablePatternId 10012
#define LINDA_UIA_TableItemPatternId 10013

bool uia_fill_snapshot_from_provider(
	HWND hwnd,
	IRawElementProviderSimple *raw,
	bridge_snapshot_t *snap,
	bridge_cached_obj_t **out_cached
);
bool uia_fill_snapshot_from_element(
	HWND hwnd,
	IUIAutomationElement *elem,
	bridge_snapshot_t *snap,
	bridge_cached_obj_t **out_cached
);

#ifdef __cplusplus
}
#endif

#endif /* LINDA_WINE_UIA_DEFS_H */
