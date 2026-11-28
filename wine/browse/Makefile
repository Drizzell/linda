BROWSE_DIR := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
WINE_DIR := $(abspath $(BROWSE_DIR)/..)
BUILD_DIR ?= $(abspath $(WINE_DIR)/../build/wine)

CXX64 ?= x86_64-w64-mingw32-g++
AR64 ?= x86_64-w64-mingw32-ar
CXX32 ?= i686-w64-mingw32-g++
AR32 ?= i686-w64-mingw32-ar

MCFGTHREAD_LIBDIR_64 ?= $(LINDA_MINGW64_MCFGTHREAD_LIB)
MCFGTHREAD_LIBDIR_32 ?= $(LINDA_MINGW32_MCFGTHREAD_LIB)
MCFGTHREAD_INCDIR_64 ?= $(LINDA_MINGW64_MCFGTHREAD_INC)
MCFGTHREAD_INCDIR_32 ?= $(LINDA_MINGW32_MCFGTHREAD_INC)

CXXFLAGS_COMMON := -std=c++17 -O2 -g -Wall -Wextra -Werror -Wundef -Wshadow -Wformat=2 \
	-fno-exceptions -fno-rtti -DWIN32_LEAN_AND_MEAN -DNOMINMAX -D_WIN32_WINNT=0x0601 \
	-DUNICODE -D_UNICODE -I$(WINE_DIR)/common -I$(BROWSE_DIR)

CXXFLAGS64 := $(CXXFLAGS_COMMON) -m64 $(if $(MCFGTHREAD_INCDIR_64),-isystem $(MCFGTHREAD_INCDIR_64)) $(CXXFLAGS64_EXTRA)
CXXFLAGS32 := $(CXXFLAGS_COMMON) -m32 $(if $(MCFGTHREAD_INCDIR_32),-isystem $(MCFGTHREAD_INCDIR_32)) $(CXXFLAGS32_EXTRA)

LDFLAGS_COMMON := -static -static-libgcc -static-libstdc++ -Wl,--nxcompat -Wl,--dynamicbase
LDFLAGS64 := $(LDFLAGS_COMMON) $(if $(MCFGTHREAD_LIBDIR_64),-L$(MCFGTHREAD_LIBDIR_64)) $(LDFLAGS64_EXTRA)
LDFLAGS32 := $(LDFLAGS_COMMON) $(if $(MCFGTHREAD_LIBDIR_32),-L$(MCFGTHREAD_LIBDIR_32)) $(LDFLAGS32_EXTRA)

DLL_LDFLAGS := -shared
BROWSE_LIBS := -luser32 -lole32 -loleaut32 -loleacc -luuid -lkernel32

CORE_SRCS := stream_buf.cpp doc_registry.cpp role_map.cpp walk_uia.cpp walk_ia2.cpp \
	walk_mshtml.cpp walk_win32_text.cpp actions.cpp mutations.cpp
BRIDGE_API_SRC := bridge_api.cpp
DLL_MAIN_SRC := dll_main.cpp

CORE_OBJS64 := $(patsubst %.cpp,$(BUILD_DIR)/obj64/browse/%.o,$(CORE_SRCS))
CORE_OBJS32 := $(patsubst %.cpp,$(BUILD_DIR)/obj32/browse/%.o,$(CORE_SRCS))
BRIDGE_OBJ64 := $(BUILD_DIR)/obj64/browse/bridge_api.o
BRIDGE_OBJ32 := $(BUILD_DIR)/obj32/browse/bridge_api.o
DLL_OBJ64 := $(BUILD_DIR)/obj64/browse/dll_main.o
DLL_OBJ32 := $(BUILD_DIR)/obj32/browse/dll_main.o

LIB64 := $(BUILD_DIR)/lib64/liblinda_browse64.a
LIB32 := $(BUILD_DIR)/lib32/liblinda_browse32.a
DLL64 := $(BUILD_DIR)/bin/linda_browse64.dll
DLL32 := $(BUILD_DIR)/bin/linda_browse32.dll

DEPS := $(CORE_OBJS64:.o=.d) $(CORE_OBJS32:.o=.d) $(BRIDGE_OBJ64:.o=.d) $(BRIDGE_OBJ32:.o=.d) \
	$(DLL_OBJ64:.o=.d) $(DLL_OBJ32:.o=.d)

.PHONY: all clean

all: $(LIB64) $(LIB32) $(DLL64) $(DLL32)

$(BUILD_DIR)/obj64/browse/%.o: $(BROWSE_DIR)/%.cpp
	@mkdir -p $(@D)
	$(CXX64) $(CXXFLAGS64) -MMD -MP -c $< -o $@

$(BUILD_DIR)/obj32/browse/%.o: $(BROWSE_DIR)/%.cpp
	@mkdir -p $(@D)
	$(CXX32) $(CXXFLAGS32) -MMD -MP -c $< -o $@

$(LIB64): $(CORE_OBJS64) $(BRIDGE_OBJ64)
	@mkdir -p $(@D)
	$(AR64) rcs $@ $^

$(LIB32): $(CORE_OBJS32) $(BRIDGE_OBJ32)
	@mkdir -p $(@D)
	$(AR32) rcs $@ $^

$(DLL64): $(CORE_OBJS64) $(DLL_OBJ64) $(BROWSE_DIR)/browse64.def
	@mkdir -p $(@D)
	$(CXX64) $(CXXFLAGS64) $(DLL_LDFLAGS) $(LDFLAGS64) -o $@ $(CORE_OBJS64) $(DLL_OBJ64) \
		$(BROWSE_DIR)/browse64.def $(BROWSE_LIBS)

$(DLL32): $(CORE_OBJS32) $(DLL_OBJ32) $(BROWSE_DIR)/browse32.def
	@mkdir -p $(@D)
	$(CXX32) $(CXXFLAGS32) $(DLL_LDFLAGS) $(LDFLAGS32) -o $@ $(CORE_OBJS32) $(DLL_OBJ32) \
		$(BROWSE_DIR)/browse32.def $(BROWSE_LIBS) -Wl,--kill-at -Wl,--enable-stdcall-fixup

clean:
	rm -rf $(BUILD_DIR)/obj64/browse $(BUILD_DIR)/obj32/browse \
		$(LIB64) $(LIB32) $(DLL64) $(DLL32)

-include $(DEPS)
