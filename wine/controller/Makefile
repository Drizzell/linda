SRC_DIR := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
BUILD_DIR ?= $(abspath $(SRC_DIR)/../../build/wine)

CC64 ?= x86_64-w64-mingw32-gcc
AR64 ?= x86_64-w64-mingw32-ar
DLLTOOL64 ?= x86_64-w64-mingw32-dlltool
OBJDUMP64 ?= x86_64-w64-mingw32-objdump

CC32 ?= i686-w64-mingw32-gcc
AR32 ?= i686-w64-mingw32-ar
DLLTOOL32 ?= i686-w64-mingw32-dlltool
OBJDUMP32 ?= i686-w64-mingw32-objdump

WIDL ?= widl

MCFGTHREAD_LIBDIR_64 ?= $(LINDA_MINGW64_MCFGTHREAD_LIB)
MCFGTHREAD_LIBDIR_32 ?= $(LINDA_MINGW32_MCFGTHREAD_LIB)

CFLAGS_BASE := -std=c11 -O2 -g -Wall -Wextra -Werror \
	-DWIN32_LEAN_AND_MEAN -DNOMINMAX -D_WIN32_WINNT=0x0601 \
	-DUNICODE -D_UNICODE

CFLAGS_STRICT := $(CFLAGS_BASE) -Wundef -Wstrict-prototypes -Wmissing-prototypes -Wshadow -Wformat=2 \
	-I$(SRC_DIR) -I$(SRC_DIR)/../common

CFLAGS_WIDL := $(CFLAGS_BASE) -Wno-missing-field-initializers

CFLAGS64 := $(CFLAGS_STRICT) -m64 $(CFLAGS64_EXTRA)
CFLAGS32 := $(CFLAGS_STRICT) -m32 $(CFLAGS32_EXTRA)

LDFLAGS_COMMON := -static -static-libgcc -Wl,--nxcompat -Wl,--dynamicbase
LDFLAGS64 := $(LDFLAGS_COMMON) $(if $(MCFGTHREAD_LIBDIR_64),-L$(MCFGTHREAD_LIBDIR_64)) $(LDFLAGS64_EXTRA)
LDFLAGS32 := $(LDFLAGS_COMMON) $(if $(MCFGTHREAD_LIBDIR_32),-L$(MCFGTHREAD_LIBDIR_32)) $(LDFLAGS32_EXTRA)

IPC_LIB64 := $(BUILD_DIR)/lib64/liblinda_ipc.a
IPC_LIB32 := $(BUILD_DIR)/lib32/liblinda_ipc.a
IPC_STAMP := $(BUILD_DIR)/.linda_ipc.stamp
COMMON_DEPS := $(wildcard $(SRC_DIR)/../common/*.c $(SRC_DIR)/../common/*.h)

GEN64_DIR := $(BUILD_DIR)/gen64/controller
GEN32_DIR := $(BUILD_DIR)/gen32/controller
WIDL_H64 := $(GEN64_DIR)/nvdaController_rpc.h
WIDL_S64 := $(GEN64_DIR)/nvdaController_rpc_s.c
WIDL_H32 := $(GEN32_DIR)/nvdaController_rpc.h
WIDL_S32 := $(GEN32_DIR)/nvdaController_rpc_s.c

OBJ64_DIR := $(BUILD_DIR)/obj64/controller
OBJ32_DIR := $(BUILD_DIR)/obj32/controller

DLL64 := $(BUILD_DIR)/bin/nvdaControllerClient64.dll
DLL32 := $(BUILD_DIR)/bin/nvdaControllerClient32.dll
DLL64_ARCH := $(BUILD_DIR)/bin64/nvdaControllerClient.dll
DLL32_ARCH := $(BUILD_DIR)/bin32/nvdaControllerClient.dll

IMPLIB64 := $(BUILD_DIR)/lib64/libnvdaControllerClient64.a
IMPLIB32 := $(BUILD_DIR)/lib32/libnvdaControllerClient32.a

SRV_LIB64 := $(BUILD_DIR)/lib64/liblinda_controller_srv64.a
SRV_LIB32 := $(BUILD_DIR)/lib32/liblinda_controller_srv32.a

HOST_EXE64 := $(BUILD_DIR)/bin/linda_ncalrpc_host64.exe
HOST_EXE32 := $(BUILD_DIR)/bin/linda_ncalrpc_host32.exe

DLL_LDLIBS := -lws2_32 -luser32 -ladvapi32 -lkernel32
HOST_LDLIBS := -lrpcrt4 -lws2_32 -luser32 -ladvapi32 -lkernel32

DEPS := $(OBJ64_DIR)/controller_ipc.d $(OBJ64_DIR)/controller_dll.d \
	$(OBJ64_DIR)/controller_ncalrpc_srv.d $(OBJ64_DIR)/ncalrpc_host.d \
	$(OBJ32_DIR)/controller_ipc.d $(OBJ32_DIR)/controller_dll.d \
	$(OBJ32_DIR)/controller_ncalrpc_srv.d $(OBJ32_DIR)/ncalrpc_host.d

.PHONY: all dlls hosts libs clean

all: dlls libs hosts

dlls: $(DLL64) $(DLL32) $(DLL64_ARCH) $(DLL32_ARCH) $(IMPLIB64) $(IMPLIB32)

libs: $(SRV_LIB64) $(SRV_LIB32)

hosts: $(HOST_EXE64) $(HOST_EXE32)

$(IPC_STAMP): $(COMMON_DEPS)
	@mkdir -p $(BUILD_DIR)
	$(MAKE) -C $(SRC_DIR)/.. BUILD_DIR=$(BUILD_DIR) libs
	@touch $@

$(IPC_LIB64): $(IPC_STAMP) ;
$(IPC_LIB32): $(IPC_STAMP) ;

$(GEN64_DIR)/.widl64.stamp: $(SRC_DIR)/nvdaController.idl
	@mkdir -p $(GEN64_DIR)
	cd $(GEN64_DIR) && $(WIDL) --win64 -Oif --prefix-server=srv_ -h -H $(WIDL_H64) -s -S $(WIDL_S64) $<
	@touch $@

$(WIDL_H64) $(WIDL_S64): $(GEN64_DIR)/.widl64.stamp ;

$(GEN32_DIR)/.widl32.stamp: $(SRC_DIR)/nvdaController.idl
	@mkdir -p $(GEN32_DIR)
	cd $(GEN32_DIR) && $(WIDL) --win32 -Oif --prefix-server=srv_ -h -H $(WIDL_H32) -s -S $(WIDL_S32) $<
	@touch $@

$(WIDL_H32) $(WIDL_S32): $(GEN32_DIR)/.widl32.stamp ;

$(OBJ64_DIR)/controller_ipc.o: $(SRC_DIR)/controller_ipc.c
	@mkdir -p $(@D)
	$(CC64) $(CFLAGS64) -MMD -MP -c $< -o $@

$(OBJ64_DIR)/controller_dll.o: $(SRC_DIR)/controller_dll.c
	@mkdir -p $(@D)
	$(CC64) $(CFLAGS64) -MMD -MP -c $< -o $@

$(OBJ64_DIR)/controller_ncalrpc_srv.o: $(SRC_DIR)/controller_ncalrpc_srv.c $(WIDL_H64)
	@mkdir -p $(@D)
	$(CC64) $(CFLAGS64) -I$(GEN64_DIR) -MMD -MP -c $< -o $@

$(OBJ64_DIR)/nvdaController_rpc_s.o: $(WIDL_S64) $(WIDL_H64)
	@mkdir -p $(@D)
	$(CC64) $(CFLAGS_WIDL) -m64 -I$(GEN64_DIR) -c $< -o $@

$(OBJ64_DIR)/ncalrpc_host.o: $(SRC_DIR)/ncalrpc_host.c
	@mkdir -p $(@D)
	$(CC64) $(CFLAGS64) -MMD -MP -c $< -o $@

$(OBJ32_DIR)/controller_ipc.o: $(SRC_DIR)/controller_ipc.c
	@mkdir -p $(@D)
	$(CC32) $(CFLAGS32) -MMD -MP -c $< -o $@

$(OBJ32_DIR)/controller_dll.o: $(SRC_DIR)/controller_dll.c
	@mkdir -p $(@D)
	$(CC32) $(CFLAGS32) -MMD -MP -c $< -o $@

$(OBJ32_DIR)/controller_ncalrpc_srv.o: $(SRC_DIR)/controller_ncalrpc_srv.c $(WIDL_H32)
	@mkdir -p $(@D)
	$(CC32) $(CFLAGS32) -I$(GEN32_DIR) -MMD -MP -c $< -o $@

$(OBJ32_DIR)/nvdaController_rpc_s.o: $(WIDL_S32) $(WIDL_H32)
	@mkdir -p $(@D)
	$(CC32) $(CFLAGS_WIDL) -m32 -I$(GEN32_DIR) -c $< -o $@

$(OBJ32_DIR)/ncalrpc_host.o: $(SRC_DIR)/ncalrpc_host.c
	@mkdir -p $(@D)
	$(CC32) $(CFLAGS32) -MMD -MP -c $< -o $@

$(DLL64): $(OBJ64_DIR)/controller_dll.o $(OBJ64_DIR)/controller_ipc.o $(IPC_LIB64) $(SRC_DIR)/nvdaController.def
	@mkdir -p $(@D)
	$(CC64) $(CFLAGS64) -shared $(LDFLAGS64) -o $@ \
		$(OBJ64_DIR)/controller_dll.o $(OBJ64_DIR)/controller_ipc.o \
		$(SRC_DIR)/nvdaController.def $(IPC_LIB64) $(DLL_LDLIBS)

$(DLL32): $(OBJ32_DIR)/controller_dll.o $(OBJ32_DIR)/controller_ipc.o $(IPC_LIB32) $(SRC_DIR)/nvdaController.def
	@mkdir -p $(@D)
	$(CC32) $(CFLAGS32) -shared $(LDFLAGS32) -Wl,--kill-at -Wl,--enable-stdcall-fixup -o $@ \
		$(OBJ32_DIR)/controller_dll.o $(OBJ32_DIR)/controller_ipc.o \
		$(SRC_DIR)/nvdaController.def $(IPC_LIB32) $(DLL_LDLIBS)

$(DLL64_ARCH): $(DLL64)
	@mkdir -p $(@D)
	cp -f $< $@

$(DLL32_ARCH): $(DLL32)
	@mkdir -p $(@D)
	cp -f $< $@

$(IMPLIB64): $(SRC_DIR)/nvdaController.def
	@mkdir -p $(@D) $(OBJ64_DIR)
	cd $(OBJ64_DIR) && $(DLLTOOL64) -d $< -D nvdaControllerClient64.dll -l $@

$(IMPLIB32): $(SRC_DIR)/nvdaController_implib32.def
	@mkdir -p $(@D) $(OBJ32_DIR)
	cd $(OBJ32_DIR) && $(DLLTOOL32) -k -d $< -D nvdaControllerClient32.dll -l $@

$(SRV_LIB64): $(OBJ64_DIR)/controller_ncalrpc_srv.o $(OBJ64_DIR)/nvdaController_rpc_s.o $(OBJ64_DIR)/controller_ipc.o
	@mkdir -p $(@D)
	$(AR64) rcs $@ $^

$(SRV_LIB32): $(OBJ32_DIR)/controller_ncalrpc_srv.o $(OBJ32_DIR)/nvdaController_rpc_s.o $(OBJ32_DIR)/controller_ipc.o
	@mkdir -p $(@D)
	$(AR32) rcs $@ $^

$(HOST_EXE64): $(OBJ64_DIR)/ncalrpc_host.o $(SRV_LIB64) $(IPC_LIB64)
	@mkdir -p $(@D)
	$(CC64) $(CFLAGS64) -municode $(LDFLAGS64) -o $@ $< $(SRV_LIB64) $(IPC_LIB64) $(HOST_LDLIBS)

$(HOST_EXE32): $(OBJ32_DIR)/ncalrpc_host.o $(SRV_LIB32) $(IPC_LIB32)
	@mkdir -p $(@D)
	$(CC32) $(CFLAGS32) -municode $(LDFLAGS32) -o $@ $< $(SRV_LIB32) $(IPC_LIB32) $(HOST_LDLIBS)

clean:
	rm -rf $(BUILD_DIR)

-include $(DEPS)
