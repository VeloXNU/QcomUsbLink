# QcomUsbLink Protocol & Memory Layout (`QUL1` / `QULR`)

## 1. Reserved DRAM Arena (`QulSharedArenaHeader`)

Placed inside reserved physical DRAM (e.g., `RAMCON`) so UEFI writes survive `ExitBootServices()` into XNU:

| Offset | Struct | Description |
|---|---|---|
| `+0x00` | `QulSharedArenaHeader` (64B) | `magic = 0x524c5551 ("QULR")`, `version = 1`, `boot_tag`, `arena_bytes`, `fw_exported`, stream offsets/sizes |
| `fw_offset` | `QulLogStreamHeader` (64B) + `fw_size` | `QUL_STREAM_FW` (UEFI / DarwinBoot) |
| `kern_offset` | `QulLogStreamHeader` (64B) + `kern_size` | `QUL_STREAM_KERN` (XNU `t=0.000s` -> panic) |
| `ios_offset` | `QulLogStreamHeader` (64B) + `ios_size` | `QUL_STREAM_IOS` (filtered `subr_oslog` tap) |

## 2. Wire Frame Format (`QUL1`, Little-Endian)

Every packet over CDC-ACM Bulk IN/OUT uses a fixed 16-byte header followed by `length` payload bytes (`0 <= length <= 65536`):

```text
 0                   1                   2                   3
 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1 2 3 4 5 6 7 8 9 0 1
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                    magic = 0x314C5551 ("QUL1")                |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|    channel    |     flags     |              seq              |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                            length                             |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                            crc32c                             |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
|                        payload (length B)                     |
+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+-+
```

### Channel Allocation

| Channel | Name | Direction | Purpose |
|---|---|---|---|
| `0x01` | `QUL_CH_FW_LOG` | Dev -> Host | UEFI firmware log stream (`FLAG_EOF` when replay completes) |
| `0x02` | `QUL_CH_KERN_LOG` | Dev -> Host | Deduplicated XNU kernel log stream |
| `0x03` | `QUL_CH_IOS_LOG` | Dev -> Host | Filtered iOS userland `os_log` stream |
| `0x10` | `QUL_CH_CTRL_REQ` | Host -> Dev | 12-byte RPC request (`opcode, status, arg0, arg1`) |
| `0x11` | `QUL_CH_CTRL_RSP` | Dev -> Host | 12-byte RPC reply |
| `0x20` | `QUL_CH_INPUT` | Host -> Dev | 16-byte binary touch/swipe/key/button packet |
| `0x30` | `QUL_CH_SNAP_META` | Dev -> Host | 28-byte screenshot metadata (`width, height, raw_bytes, encoded_bytes, raw_crc32c, pixel_fmt, encoding`) |
| `0x31` | `QUL_CH_SNAP_DATA` | Dev -> Host | Raw or LZ4-compressed binary framebuffer chunk (`FLAG_EOF` on last chunk) |
| `0x40` | `QUL_CH_HANDOFF` | Dev -> Host | 16-byte notice before switching DWC3 to iOS `AppleUSBXDCI` (`05ac:12ab`) |

## 3. Phase-2 Integration into `nt01-kit`

1. **UEFI (`Nt01MuGuard` / `DarwinBoot`)**: Include `firmware/QulFwLog.h`, call `qul_fw_log_init()` on a reserved slice of `RAMCON` before BDS, and mirror `DEBUG`/`Print` lines with `qul_fw_log_line()`.
2. **XNU (`nt01-xnu`)**: Call `qul_arena_attach()` in early `arm_init`, route `PE_kputc` / `oslog` into `qul_kern_log_write()` and `qul_ios_oslog_tap()`, and bind `qul_runtime_panic_flush()` into `panic_spin_forever`.
3. **Board Driver (`nt01-kit/src/kernel/drivers/QcomUsbLink`)**: Link `libqcom_usblink.a` + `boards/nt01_sm8650.h`, run `qul_runtime_init()` with `usblink=debug|handoff|ios`, and attach `QulAppleDwc3Glue.cpp` upon `on_ios_attach`.
4. **Host (`plugbench`)**: Replace `UsbLogCapture` with `host/plugbench_adapter.py:PlugbenchQulCapture` to emit `firmware.log`, `kernel.log`, `ios.log`, and `snaps/*.png` directly into artifact directories.
