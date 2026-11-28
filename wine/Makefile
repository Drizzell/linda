SRC_DIR := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
BUILD_DIR ?= $(abspath $(SRC_DIR)/../build/wine)
PREFIX ?=

CC64 ?= x86_64-w64-mingw32-gcc
AR64 ?= x86_64-w64-mingw32-ar
OBJDUMP64 ?= x86_64-w64-mingw32-objdump

CC32 ?= i686-w64-mingw32-gcc
AR32 ?= i686-w64-mingw32-ar
OBJDUMP32 ?= i686-w64-mingw32-objdump

MCFGTHREAD_LIBDIR_64 ?= $(LINDA_MINGW64_MCFGTHREAD_LIB)
MCFGTHREAD_LIBDIR_32 ?= $(LINDA_MINGW32_MCFGTHREAD_LIB)

CFLAGS_COMMON := -std=c11 -O2 -g -Wall -Wextra -Werror -Wundef -Wstrict-prototypes \
	-Wmissing-prototypes -Wshadow -Wformat=2 \
	-DWIN32_LEAN_AND_MEAN -DNOMINMAX -D_WIN32_WINNT=0x0601 \
	-DUNICODE -D_UNICODE -I$(SRC_DIR)/common

CFLAGS64 := $(CFLAGS_COMMON) -m64 $(CFLAGS64_EXTRA)
CFLAGS32 := $(CFLAGS_COMMON) -m32 $(CFLAGS32_EXTRA)

LDFLAGS_COMMON := -static -static-libgcc -Wl,--nxcompat -Wl,--dynamicbase
LDFLAGS64 := $(LDFLAGS_COMMON) $(if $(MCFGTHREAD_LIBDIR_64),-L$(MCFGTHREAD_LIBDIR_64)) $(LDFLAGS64_EXTRA)
LDFLAGS32 := $(LDFLAGS_COMMON) $(if $(MCFGTHREAD_LIBDIR_32),-L$(MCFGTHREAD_LIBDIR_32)) $(LDFLAGS32_EXTRA)

EXE_LDFLAGS := -municode
LDLIBS := -lws2_32

COMMON_SRCS := linda_ipc.c linda_shm.c linda_json.c linda_utf.c
COMMON_OBJS64 := $(patsubst %.c,$(BUILD_DIR)/obj64/common/%.o,$(COMMON_SRCS))
COMMON_OBJS32 := $(patsubst %.c,$(BUILD_DIR)/obj32/common/%.o,$(COMMON_SRCS))

TEST_OBJ64 := $(BUILD_DIR)/obj64/common/ipc_test_client.o
TEST_OBJ32 := $(BUILD_DIR)/obj32/common/ipc_test_client.o

LIB64 := $(BUILD_DIR)/lib64/liblinda_ipc.a
LIB32 := $(BUILD_DIR)/lib32/liblinda_ipc.a
TEST_EXE64 := $(BUILD_DIR)/bin/linda_ipc_test64.exe
TEST_EXE32 := $(BUILD_DIR)/bin/linda_ipc_test32.exe

DEPS := $(COMMON_OBJS64:.o=.d) $(COMMON_OBJS32:.o=.d) $(TEST_OBJ64:.o=.d) $(TEST_OBJ32:.o=.d)

ifeq ($(filter -j%,$(MAKEFLAGS)),)
NPROC := $(shell nproc 2>/dev/null || echo 4)
SUBMAKE_J := -j$(NPROC)
endif

.PHONY: all libs test-bins tests controller browse bridge install clean

all: libs test-bins controller browse bridge

RUNTIME_BIN_FILES := \
	nvdaControllerClient64.dll \
	nvdaControllerClient32.dll \
	linda_ncalrpc_host64.exe \
	linda_ncalrpc_host32.exe \
	linda_wine_bridge64.exe \
	linda_wine_helper32.exe \
	linda_hook64.dll \
	linda_hook32.dll \
	linda_browse64.dll \
	linda_browse32.dll

install: all
	@test -n "$(PREFIX)" || { echo "error: PREFIX must be set for install" >&2; exit 1; }
	install -d "$(DESTDIR)$(PREFIX)/bin" "$(DESTDIR)$(PREFIX)/bin64" "$(DESTDIR)$(PREFIX)/bin32"
	@for f in $(RUNTIME_BIN_FILES); do \
		install -m 0755 "$(BUILD_DIR)/bin/$$f" "$(DESTDIR)$(PREFIX)/bin/$$f" || exit 1; \
	done
	install -m 0755 "$(BUILD_DIR)/bin64/nvdaControllerClient.dll" "$(DESTDIR)$(PREFIX)/bin64/nvdaControllerClient.dll"
	install -m 0755 "$(BUILD_DIR)/bin32/nvdaControllerClient.dll" "$(DESTDIR)$(PREFIX)/bin32/nvdaControllerClient.dll"

libs: $(LIB64) $(LIB32)

test-bins: $(TEST_EXE64) $(TEST_EXE32)

tests: test-bins

controller: libs
	$(MAKE) $(SUBMAKE_J) -C $(SRC_DIR)/controller BUILD_DIR=$(BUILD_DIR) all

browse: libs
	$(MAKE) $(SUBMAKE_J) -C $(SRC_DIR)/browse BUILD_DIR=$(BUILD_DIR) all

bridge: libs browse
	$(MAKE) $(SUBMAKE_J) -C $(SRC_DIR)/bridge BUILD_DIR=$(BUILD_DIR) all

$(BUILD_DIR)/obj64/common/%.o: $(SRC_DIR)/common/%.c
	@mkdir -p $(@D)
	$(CC64) $(CFLAGS64) -MMD -MP -c $< -o $@

$(BUILD_DIR)/obj32/common/%.o: $(SRC_DIR)/common/%.c
	@mkdir -p $(@D)
	$(CC32) $(CFLAGS32) -MMD -MP -c $< -o $@

$(LIB64): $(COMMON_OBJS64)
	@mkdir -p $(@D)
	$(AR64) rcs $@ $^

$(LIB32): $(COMMON_OBJS32)
	@mkdir -p $(@D)
	$(AR32) rcs $@ $^

$(TEST_EXE64): $(TEST_OBJ64) $(LIB64)
	@mkdir -p $(@D)
	$(CC64) $(CFLAGS64) $(EXE_LDFLAGS) $(LDFLAGS64) -o $@ $(TEST_OBJ64) $(LIB64) $(LDLIBS)

$(TEST_EXE32): $(TEST_OBJ32) $(LIB32)
	@mkdir -p $(@D)
	$(CC32) $(CFLAGS32) $(EXE_LDFLAGS) $(LDFLAGS32) -o $@ $(TEST_OBJ32) $(LIB32) $(LDLIBS)

clean:
	rm -rf $(BUILD_DIR)

-include $(DEPS)
