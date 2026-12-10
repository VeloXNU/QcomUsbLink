CC ?= cc
CFLAGS_COMMON = -std=c11 -Wall -Wextra -Werror -O2 -Iinclude -Ihal -Ikernel/core -Ikernel/early_mux -Ikernel/log_hooks -Ikernel/ios_handoff -Ifirmware -Iboards
CFLAGS_SAN = $(CFLAGS_COMMON) -g -fsanitize=address,undefined -fno-omit-frame-pointer

CORE_SRCS = \
	kernel/core/qul_crc32c.c \
	kernel/core/qul_lz4.c \
	kernel/core/qul_ring.c \
	kernel/core/qul_mux.c \
	hal/qul_hal.c \
	hal/qul_ucsi.c \
	kernel/early_mux/qul_dwc3.c \
	kernel/log_hooks/qul_xnu_hooks.c \
	kernel/ios_handoff/qul_handoff.c

BUILD_DIR = build

.PHONY: all clean test probe-nt01

all: $(BUILD_DIR)/libqcom_usblink.a

$(BUILD_DIR):
	mkdir -p $(BUILD_DIR)

$(BUILD_DIR)/libqcom_usblink.a: $(CORE_SRCS) | $(BUILD_DIR)
	for src in $(CORE_SRCS); do \
		obj="$(BUILD_DIR)/$$(basename $$src .c).o"; \
		$(CC) $(CFLAGS_COMMON) -c $$src -o $$obj || exit 1; \
	done
	ar rcs $@ $(BUILD_DIR)/*.o

probe-nt01:
	python3 tools/qul-probe.py $(VELO_DTB) \
		--board nt01_sm8650 \
		--out-header boards/nt01_sm8650.h \
		--out-json boards/nt01_sm8650.json

$(BUILD_DIR)/test_ring: tests/test_ring.c $(CORE_SRCS) | $(BUILD_DIR)
	$(CC) $(CFLAGS_SAN) -pthread $^ -o $@

$(BUILD_DIR)/test_proto_lz4: tests/test_proto_lz4.c $(CORE_SRCS) | $(BUILD_DIR)
	$(CC) $(CFLAGS_SAN) $^ -o $@

$(BUILD_DIR)/test_dwc3_hal: tests/test_dwc3_hal.c boards/nt01_sm8650.h $(CORE_SRCS) | $(BUILD_DIR)
	$(CC) $(CFLAGS_SAN) tests/test_dwc3_hal.c $(CORE_SRCS) -o $@

$(BUILD_DIR)/qul_sim_device: tests/qul_sim_device.c boards/nt01_sm8650.h $(CORE_SRCS) | $(BUILD_DIR)
	$(CC) $(CFLAGS_SAN) tests/qul_sim_device.c $(CORE_SRCS) -o $@

test: all $(BUILD_DIR)/test_ring $(BUILD_DIR)/test_proto_lz4 $(BUILD_DIR)/test_dwc3_hal $(BUILD_DIR)/qul_sim_device
	./$(BUILD_DIR)/test_ring
	./$(BUILD_DIR)/test_proto_lz4
	./$(BUILD_DIR)/test_dwc3_hal
	python3 -m unittest discover -s tests -v

clean:
	rm -rf $(BUILD_DIR)
