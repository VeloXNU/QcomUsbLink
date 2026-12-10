# QcomUsbLink (`qcom-usblink`)

Universal, dual-mode Qualcomm DWC3 USB3 module for iPadOS/iOS on Snapdragon devices (SM8150–SM8750+).

## Key Capabilities

1. **Three Clean Independent Logs (Zero Mixing, Zero Early Gap)**:
   - **`firmware.log` (`0x01`)**: UEFI / DarwinBoot writes directly to reserved DRAM (`firmware/QulFwLog.h`) with zero OEM USB DXE dependencies; replayed once automatically when XNU initializes USB.
   - **`kernel.log` (`0x02`)**: XNU logs from `t=0.000s` into a line-atomic ring buffer with adjacent deduplication (`kernel/log_hooks/qul_xnu_hooks.c`).
   - **`ios.log` (`0x03`)**: XNU `subr_oslog` tap with runtime-configurable process/level filtering in debug mode, seamlessly continued via native `usbmuxd` (`idevicesyslog`) after handoff.
2. **High-Speed Multi-TRB DMA & Binary Multiplexing (`QUL1`)**:
   - 64 KiB Multi-TRB TX ring + 16 KiB RX ring, IRQ-driven (`GIC INTID 165`) with polling/panic flush fallback, WB-ISH coherent SMMU context.
   - Replaces `zlib` + Base64 + bit-by-bit CRC32 with freestanding **LZ4 block compression**, **CRC32C** (ARMv8 hardware acceleration when available), and binary input/RPC framing.
3. **Dual-Mode Architecture (`usblink=debug|handoff|ios`)**:
   - Shared hardware HAL (`hal/`) driven by auto-generated board configs (`tools/qul-probe.py` from Android `.dtb`).
   - Clean drain-and-stop handoff (`qul_runtime_handoff_to_ios`) to iOS native `AppleUSBXDCI` (`usbmuxd` `05ac:12ab`) and `AppleUSBXHCI` (OTG Host).

## Quick Start

```bash
# 1. Generate board config from any Qualcomm Android DTB
make probe-nt01

# 2. Build library and run all C (ASan+UBSan) & Python E2E tests
make test

# 3. Host CLI usage
python3 host/qul.py logs --port /dev/ttyACM0 --out ./run-logs --follow-usbmuxd
python3 host/qul.py snap --port /dev/ttyACM0 --scale 1
python3 host/qul.py tap --port /dev/ttyACM0 900 1440
```
