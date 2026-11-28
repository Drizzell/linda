BRIDGE_DIR := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
WINE_DIR := $(abspath $(BRIDGE_DIR)/..)
BUILD_DIR ?= $(abspath $(WINE_DIR)/../build/wine)

CC64 ?= x86_64-w64-mingw32-gcc
CXX64 ?= x86_64-w64-mingw32-g++
OBJDUMP64 ?= x86_64-w64-mingw32-objdump

CC32 ?= i686-w64-mingw32-gcc
CXX32 ?= i686-w64-mingw32-g++
OBJDUMP32 ?= i686-w64-mingw32-objdump

MCFGTHREAD_LIBDIR_64 ?= $(LINDA_MINGW64_MCFGTHREAD_LIB)
MCFGTHREAD_LIBDIR_32 ?= $(LINDA_MINGW32_MCFGTHREAD_LIB)
MCFGTHREAD_INCDIR_64 ?= $(LINDA_MINGW64_MCFGTHREAD_INC)
MCFGTHREAD_INCDIR_32 ?= $(LINDA_MINGW32_MCFGTHREAD_INC)

COMMON_DEFINES := -DWIN32_LEAN_AND_MEAN -DNOMINMAX -D_WIN32_WINNT=0x0601 -DUNICODE -D_UNICODE \
	-I$(WINE_DIR)/common -I$(WINE_DIR)/browse -I$(BRIDGE_DIR)

CFLAGS_COMMON := -std=c11 -O2 -g -Wall -Wextra -Werror -Wundef -Wstrict-prototypes \
	-Wmissing-prototypes -Wshadow -Wformat=2 $(COMMON_DEFINES)
CXXFLAGS_COMMON := -std=c++17 -O2 -g -Wall -Wextra -Werror -Wundef -Wshadow -Wformat=2 \
	-fno-exceptions -fno-rtti $(COMMON_DEFINES)

CFLAGS64 := $(CFLAGS_COMMON) -m64 $(CFLAGS64_EXTRA)
CXXFLAGS64 := $(CXXFLAGS_COMMON) -m64 $(if $(MCFGTHREAD_INCDIR_64),-isystem $(MCFGTHREAD_INCDIR_64)) $(CXXFLAGS64_EXTRA)
CFLAGS32 := $(CFLAGS_COMMON) -m32 $(CFLAGS32_EXTRA)
CXXFLAGS32 := $(CXXFLAGS_COMMON) -m32 $(if $(MCFGTHREAD_INCDIR_32),-isystem $(MCFGTHREAD_INCDIR_32)) $(CXXFLAGS32_EXTRA)

LDFLAGS_COMMON := -static -static-libgcc -static-libstdc++ -Wl,--nxcompat -Wl,--dynamicbase
LDFLAGS64 := $(LDFLAGS_COMMON) $(if $(MCFGTHREAD_LIBDIR_64),-L$(MCFGTHREAD_LIBDIR_64)) $(LDFLAGS64_EXTRA)
LDFLAGS32 := $(LDFLAGS_COMMON) $(if $(MCFGTHREAD_LIBDIR_32),-L$(MCFGTHREAD_LIBDIR_32)) $(LDFLAGS32_EXTRA)

EXE_LDFLAGS := -municode -mwindows
DLL_LDFLAGS := -shared

IPC_LIB64 := $(BUILD_DIR)/lib64/liblinda_ipc.a
IPC_LIB32 := $(BUILD_DIR)/lib32/liblinda_ipc.a
BROWSE_LIB64 := $(BUILD_DIR)/lib64/liblinda_browse64.a

BRIDGE64_C_SRCS := main.c events.c obj_cache.c win32_enrich.c msaa_ia2.c text.c
BRIDGE64_CXX_SRCS := uia.cpp text_uia.cpp
BRIDGE64_OBJS := $(patsubst %.c,$(BUILD_DIR)/obj64/bridge/%.o,$(BRIDGE64_C_SRCS)) \
	$(patsubst %.cpp,$(BUILD_DIR)/obj64/bridge/%.o,$(BRIDGE64_CXX_SRCS))

HELPER32_OBJS := $(BUILD_DIR)/obj32/bridge/helper32.o
HOOK64_OBJS := $(BUILD_DIR)/obj64/bridge/hook.o
HOOK32_OBJS := $(BUILD_DIR)/obj32/bridge/hook.o

BRIDGE64_EXE := $(BUILD_DIR)/bin/linda_wine_bridge64.exe
HELPER32_EXE := $(BUILD_DIR)/bin/linda_wine_helper32.exe
HOOK64_DLL := $(BUILD_DIR)/bin/linda_hook64.dll
HOOK32_DLL := $(BUILD_DIR)/bin/linda_hook32.dll

BRIDGE64_LIBS := $(BROWSE_LIB64) $(IPC_LIB64) -lws2_32 -luser32 -lgdi32 -lole32 -loleaut32 -loleacc -luuid -lcomctl32 -ladvapi32
HELPER32_LIBS := -luser32 -lkernel32
HOOK_LIBS := -luser32 -lole32 -loleaut32 -loleacc -luuid -lkernel32

DEPS := $(BRIDGE64_OBJS:.o=.d) $(HELPER32_OBJS:.o=.d) $(HOOK64_OBJS:.o=.d) $(HOOK32_OBJS:.o=.d)

.PHONY: all ipc_libs browse_libs clean

all: $(BRIDGE64_EXE) $(HELPER32_EXE) $(HOOK64_DLL) $(HOOK32_DLL)

ipc_libs:
	$(MAKE) -C $(WINE_DIR) BUILD_DIR=$(BUILD_DIR) libs

browse_libs: ipc_libs
	$(MAKE) -C $(WINE_DIR)/browse BUILD_DIR=$(BUILD_DIR) all

$(IPC_LIB64) $(IPC_LIB32): ipc_libs
	@:

$(BROWSE_LIB64): browse_libs
	@:

$(BUILD_DIR)/obj64/bridge/%.o: $(BRIDGE_DIR)/%.c
	@mkdir -p $(@D)
	$(CC64) $(CFLAGS64) -MMD -MP -c $< -o $@

$(BUILD_DIR)/obj64/bridge/%.o: $(BRIDGE_DIR)/%.cpp
	@mkdir -p $(@D)
	$(CXX64) $(CXXFLAGS64) -MMD -MP -c $< -o $@

$(BUILD_DIR)/obj32/bridge/%.o: $(BRIDGE_DIR)/%.c
	@mkdir -p $(@D)
	$(CC32) $(CFLAGS32) -MMD -MP -c $< -o $@

$(BUILD_DIR)/obj32/bridge/%.o: $(BRIDGE_DIR)/%.cpp
	@mkdir -p $(@D)
	$(CXX32) $(CXXFLAGS32) -MMD -MP -c $< -o $@

$(BRIDGE64_EXE): $(BRIDGE64_OBJS) $(BROWSE_LIB64) $(IPC_LIB64)
	@mkdir -p $(@D)
	$(CXX64) $(CXXFLAGS64) $(EXE_LDFLAGS) $(LDFLAGS64) -o $@ $(BRIDGE64_OBJS) $(BRIDGE64_LIBS)

$(HELPER32_EXE): $(HELPER32_OBJS)
	@mkdir -p $(@D)
	$(CC32) $(CFLAGS32) $(EXE_LDFLAGS) $(LDFLAGS32) -o $@ $(HELPER32_OBJS) $(HELPER32_LIBS)

$(HOOK64_DLL): $(HOOK64_OBJS) $(BRIDGE_DIR)/hook.def
	@mkdir -p $(@D)
	$(CXX64) $(CXXFLAGS64) $(DLL_LDFLAGS) $(LDFLAGS64) -o $@ $(HOOK64_OBJS) $(BRIDGE_DIR)/hook.def $(HOOK_LIBS)

$(HOOK32_DLL): $(HOOK32_OBJS) $(BRIDGE_DIR)/hook.def
	@mkdir -p $(@D)
	$(CXX32) $(CXXFLAGS32) $(DLL_LDFLAGS) $(LDFLAGS32) -o $@ $(HOOK32_OBJS) $(BRIDGE_DIR)/hook.def $(HOOK_LIBS) -Wl,--kill-at -Wl,--enable-stdcall-fixup

clean:
	rm -rf $(BUILD_DIR)/obj64/bridge $(BUILD_DIR)/obj32/bridge \
		$(BRIDGE64_EXE) $(HELPER32_EXE) $(HOOK64_DLL) $(HOOK32_DLL)

-include $(DEPS)
