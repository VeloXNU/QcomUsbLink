#!/usr/bin/env python3
"""Universal Qualcomm Android DTB -> QcomUsbLink board configuration probe.

Pure Python 3 stdlib FDT parser (no external dtc/libfdt dependency).
Extracts DWC3, TCSR, GCC, SMMU, RPMh, SPMI, HS PHY (eUSB2 / QUSB2),
and SS PHY (QMP USB3/DP combo) parameters from any Qualcomm DTB.
"""
from __future__ import annotations

import argparse
import json
import re
import struct
import sys
from pathlib import Path
from typing import Any

FDT_MAGIC = 0xD00DFEED
FDT_BEGIN_NODE = 1
FDT_END_NODE = 2
FDT_PROP = 3
FDT_NOP = 4
FDT_END = 9


class FdtNode:
    def __init__(self, name: str, parent: FdtNode | None = None) -> None:
        self.name = name
        self.parent = parent
        self.props: dict[str, bytes] = {}
        self.children: list[FdtNode] = []

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()

    def enabled(self) -> bool:
        raw = self.props.get("status")
        if raw is None:
            return True
        s = raw.split(b"\x00", 1)[0].decode("ascii", errors="replace")
        return s in ("okay", "ok", "")

    def prop_strings(self, key: str) -> list[str]:
        raw = self.props.get(key)
        if not raw:
            return []
        parts = raw.split(b"\x00")
        while parts and parts[-1] == b"":
            parts.pop()
        return [p.decode("ascii", errors="replace") for p in parts]

    def prop_u32s(self, key: str) -> list[int]:
        raw = self.props.get(key)
        if not raw or len(raw) % 4 != 0:
            return []
        return list(struct.unpack(f">{len(raw) // 4}I", raw))

    def prop_u32(self, key: str, default: int | None = None) -> int | None:
        vals = self.prop_u32s(key)
        return vals[0] if vals else default

    def prop_phandle(self) -> int | None:
        return self.prop_u32("phandle") or self.prop_u32("linux,phandle")

    def addr_cells(self) -> int:
        return self.prop_u32("#address-cells", 2) or 2

    def size_cells(self) -> int:
        return self.prop_u32("#size-cells", 1) or 1


def _read_cstr(blob: bytes, off: int) -> str:
    end = blob.find(b"\x00", off)
    if end < 0:
        end = len(blob)
    return blob[off:end].decode("ascii", errors="replace")


def parse_fdt(data: bytes) -> FdtNode:
    if len(data) < 40:
        raise ValueError("DTB too short")
    magic, totalsize, off_struct, off_strings, _mem_rsv, version = struct.unpack_from(
        ">6I", data, 0
    )
    if magic != FDT_MAGIC:
        raise ValueError(f"Bad FDT magic 0x{magic:08x}")
    if version < 16 or totalsize > len(data):
        raise ValueError(f"Unsupported FDT version={version} totalsize={totalsize}")

    pos = off_struct
    root: FdtNode | None = None
    stack: list[FdtNode] = []

    while pos + 4 <= len(data):
        (token,) = struct.unpack_from(">I", data, pos)
        pos += 4
        if token == FDT_NOP:
            continue
        if token == FDT_END:
            break
        if token == FDT_BEGIN_NODE:
            name_end = data.find(b"\x00", pos)
            if name_end < 0:
                raise ValueError("Unterminated FDT node name")
            name = data[pos:name_end].decode("ascii", errors="replace")
            pos = (name_end + 1 + 3) & ~3
            parent = stack[-1] if stack else None
            node = FdtNode(name, parent)
            if parent is None:
                root = node
            else:
                parent.children.append(node)
            stack.append(node)
        elif token == FDT_END_NODE:
            if not stack:
                raise ValueError("Unbalanced FDT_END_NODE")
            stack.pop()
        elif token == FDT_PROP:
            prop_len, nameoff = struct.unpack_from(">2I", data, pos)
            pos += 8
            val = data[pos : pos + prop_len]
            pos = (pos + prop_len + 3) & ~3
            if stack:
                pname = _read_cstr(data, off_strings + nameoff)
                stack[-1].props[pname] = val
        else:
            raise ValueError(f"Unknown FDT token 0x{token:x} at {pos - 4}")

    if root is None:
        raise ValueError("Empty FDT")
    return root


def _cells_to_int(cells: list[int]) -> int:
    val = 0
    for c in cells:
        val = (val << 32) | (c & 0xFFFFFFFF)
    return val


def translate_addr(node: FdtNode | None, addr: int) -> int:
    cur = node
    while cur is not None and cur.parent is not None:
        ranges_raw = cur.props.get("ranges")
        if ranges_raw is not None and len(ranges_raw) > 0:
            c_ac = cur.addr_cells()
            p_ac = cur.parent.addr_cells()
            c_sc = cur.size_cells()
            stride = c_ac + p_ac + c_sc
            cells = cur.prop_u32s("ranges")
            for i in range(0, len(cells) - stride + 1, stride):
                c_base = _cells_to_int(cells[i : i + c_ac])
                p_base = _cells_to_int(cells[i + c_ac : i + c_ac + p_ac])
                size = _cells_to_int(cells[i + c_ac + p_ac : i + stride])
                if c_base <= addr < c_base + size:
                    addr = p_base + (addr - c_base)
                    break
        cur = cur.parent
    return addr


def get_reg_list(node: FdtNode) -> list[tuple[int, int]]:
    parent = node.parent
    ac = parent.addr_cells() if parent else 2
    sc = parent.size_cells() if parent else 1
    cells = node.prop_u32s("reg")
    stride = ac + sc
    out: list[tuple[int, int]] = []
    for i in range(0, len(cells) - stride + 1, stride):
        base = _cells_to_int(cells[i : i + ac])
        size = _cells_to_int(cells[i + ac : i + stride])
        out.append((translate_addr(parent, base), size))
    return out


def get_named_regs(node: FdtNode) -> dict[str, tuple[int, int]]:
    regs = get_reg_list(node)
    names = node.prop_strings("reg-names")
    out: dict[str, tuple[int, int]] = {}
    for idx, span in enumerate(regs):
        key = names[idx] if idx < len(names) else f"reg{idx}"
        out[key] = span
    return out


def find_enabled(root: FdtNode, compatible: str) -> list[FdtNode]:
    return [
        n
        for n in root.walk()
        if n.enabled() and compatible in n.prop_strings("compatible")
    ]


def find_compatible_substr(root: FdtNode, substr: str) -> list[FdtNode]:
    return [
        n
        for n in root.walk()
        if n.enabled() and any(substr in c for c in n.prop_strings("compatible"))
    ]


# Mainline Linux drivers/phy/phy-snps-eusb2.c defaults (SM8550/SM8650).
DEFAULT_EUSB2_INIT = [
    (0x94, 0x02, 0x02),
    (0x50, 0x02, 0x02),
    (0x54, 0x09, 0x09),
    (0x130, 0x04, 0x04),
    (0x98, 0x40, 0x00),
    (0xB8, 0x01, 0x01),
    (0x54, 0x70, 0x40),
    (0x5C, 0xFF, 0xC8),
    (0x60, 0x0F, 0x00),
    (0x60, 0xF0, 0x00),
    (0x58, 0xFE, 0x00),
    (0x68, 0xFC, 0x20),
    (0x68, 0x03, 0x01),
    (0x6C, 0x1F, 0x10),
    (0x70, 0x07, 0x00),
    (0x6C, 0xC0, 0x40),
    (0x64, 0x10, 0x10),
    (0x7C, 0x07, 0x00),
    (0x7C, 0x60, 0x40),
    (0x7C, 0x18, 0x08),
    (0x78, 0x38, 0x18),
    (0x78, 0xC0, 0x00),
    (0x64, 0x0C, 0x0C),
    (0x3C, 0x01, 0x01),
    (0x54, 0x02, 0x02),
    (0x54, 0x04, 0x00),
    (0x50, 0x02, 0x00),
    (0x64, 0x08, 0x00),
    (0x94, 0x02, 0x00),
]

DEFAULT_RAILS = [
    ("ldoe1", 880),
    ("ldoe3", 1200),
    ("ldob15", 1800),
    ("ldob5", 3104),
    ("ldof3", 912),
]


def probe_dtb(dtb_bytes: bytes, board_name: str) -> dict[str, Any]:
    root = parse_fdt(dtb_bytes)
    phandle_map: dict[int, FdtNode] = {}
    for n in root.walk():
        ph = n.prop_phandle()
        if ph is not None:
            phandle_map[ph] = n

    # SoC detection
    soc_compat = root.prop_strings("compatible")
    soc_name = "qualcomm"
    for c in soc_compat:
        if c.startswith("qcom,"):
            soc_name = c.split(",", 1)[1].split("-", 1)[0]
            break

    # DWC3 wrapper + core
    qcom_wrappers = find_enabled(root, "qcom,dwc-usb3-msm")
    if not qcom_wrappers:
        raise ValueError("Missing enabled qcom,dwc-usb3-msm node")
    wrapper = qcom_wrappers[0]
    w_regs = get_named_regs(wrapper)
    core_base = w_regs.get("core_base", get_reg_list(wrapper)[0])[0]
    tcsr_base = w_regs.get("tcsr_dyn_en_dis", (0, 0))[0]

    dwc_nodes = [
        c for c in wrapper.children if c.enabled() and "snps,dwc3" in c.prop_strings("compatible")
    ]
    if not dwc_nodes:
        dwc_nodes = find_enabled(root, "snps,dwc3")
    if not dwc_nodes:
        raise ValueError("Missing enabled snps,dwc3 node")
    dwc = dwc_nodes[0]
    dwc_base, dwc_size = get_reg_list(dwc)[0]

    # Interrupts: GIC SPI -> +32
    irq_cells = dwc.prop_u32s("interrupts")
    gic_intid = 0
    if len(irq_cells) >= 3 and irq_cells[0] == 0:
        gic_intid = irq_cells[1] + 32
    elif len(irq_cells) >= 2:
        gic_intid = irq_cells[1] + 32

    # SMMU stream + SMMU base
    iommu_cells = dwc.prop_u32s("iommus")
    smmu_sid = iommu_cells[1] if len(iommu_cells) >= 2 else 0x40
    smmu_base = 0x15000000
    if iommu_cells and iommu_cells[0] in phandle_map:
        smmu_node = phandle_map[iommu_cells[0]]
        smmu_regs = get_reg_list(smmu_node)
        if smmu_regs:
            smmu_base = smmu_regs[0][0]
    else:
        smmu_cands = find_enabled(root, "qcom,qsmmu-v500") or find_enabled(root, "arm,smmu-v2")
        if smmu_cands:
            smmu_base = get_reg_list(smmu_cands[0])[0][0]

    dma_coherent = 1 if "dma-coherent" in dwc.props else 0

    # HS PHY (eUSB2 or QUSB2)
    hs_phy_type = 0
    hs_phy_base = 0
    eud_enable_base = 0
    eud_detect_base = 0
    eusb2_nodes = find_enabled(root, "qcom,usb-snps-eusb2-phy")
    if eusb2_nodes:
        hs_phy_type = 2  # QUL_HS_PHY_EUSB2
        hs_regs = get_named_regs(eusb2_nodes[0])
        hs_list = get_reg_list(eusb2_nodes[0])
        hs_phy_base = hs_regs.get("eusb2_phy_base", hs_list[0])[0]
        eud_enable_base = hs_regs.get("eud_enable_reg", hs_list[1] if len(hs_list) > 1 else (0, 0))[0]
        eud_detect_base = hs_regs.get("eud_detect_reg", hs_list[2] if len(hs_list) > 2 else (0, 0))[0]
    else:
        qusb_nodes = find_compatible_substr(root, "qusb2-phy")
        if qusb_nodes:
            hs_phy_type = 1  # QUL_HS_PHY_QUSB2
            hs_phy_base = get_reg_list(qusb_nodes[0])[0][0]

    # SS PHY (QMP USB3/DP combo or QMP USB3)
    ss_phy_type = 0
    ss_phy_base = 0
    qmp_reg_offsets = [0] * 13
    qmp_init: list[tuple[int, int]] = []
    qmp_nodes = find_enabled(root, "qcom,usb-ssphy-qmp-dp-combo")
    if qmp_nodes:
        ss_phy_type = 1  # QUL_SS_PHY_QMP_COMBO
    else:
        qmp_nodes = find_compatible_substr(root, "qmp-usb3")
        if qmp_nodes:
            ss_phy_type = 2  # QUL_SS_PHY_QMP_USB3
    if qmp_nodes:
        qmp = qmp_nodes[0]
        ss_phy_base = get_reg_list(qmp)[0][0]
        offsets = qmp.prop_u32s("qcom,qmp-phy-reg-offset")
        for idx in range(min(13, len(offsets))):
            qmp_reg_offsets[idx] = offsets[idx]
        seq = qmp.prop_u32s("qcom,qmp-phy-init-seq")
        for i in range(0, len(seq) - 1, 2):
            qmp_init.append((seq[i] & 0xFFFF, seq[i + 1] & 0xFF))

    # cmd-db
    cmd_db_base, cmd_db_size = 0, 0
    cmd_db_nodes = find_enabled(root, "qcom,cmd-db")
    if cmd_db_nodes:
        cmd_db_base, cmd_db_size = get_reg_list(cmd_db_nodes[0])[0]

    # apps_rsc drv-2
    rsc_base = 0
    for rsc in find_enabled(root, "qcom,rpmh-rsc"):
        lbl = rsc.prop_strings("label")
        if lbl and lbl[0] == "apps_rsc":
            rregs = get_named_regs(rsc)
            rlist = get_reg_list(rsc)
            rsc_base = rregs.get("drv-2", rlist[2] if len(rlist) > 2 else rlist[0])[0]
            break

    # SPMI
    spmi_core = spmi_cnfg = spmi_obs = spmi_chn = 0
    spmi_nodes = find_enabled(root, "qcom,spmi-pmic-arb")
    if spmi_nodes:
        sregs = get_named_regs(spmi_nodes[0])
        spmi_core = sregs.get("core", (0, 0))[0]
        spmi_cnfg = sregs.get("cnfg", (0, 0))[0]
        spmi_obs = sregs.get("obsrvr", (0, 0))[0]
        spmi_chn = sregs.get("chnls", (0, 0))[0]

    # GCC
    gcc_base = 0x100000
    for n in find_compatible_substr(root, "-gcc"):
        regs = get_reg_list(n)
        if regs and regs[0][0] == 0x100000:
            gcc_base = regs[0][0]
            break
    else:
        gcc_cands = find_compatible_substr(root, "-gcc")
        if gcc_cands:
            gcc_base = get_reg_list(gcc_cands[0])[0][0]

    return {
        "soc_name": soc_name,
        "board_name": board_name,
        "dwc3_base": dwc_base if dwc_base else core_base,
        "dwc3_size": dwc_size if dwc_size else 0xE000,
        "apple_window_offset": 0xC000,
        "qscratch_offset": 0xF8800,
        "tcsr_base": tcsr_base,
        "gcc_base": gcc_base,
        "smmu_base": smmu_base,
        "rsc_base": rsc_base,
        "cmd_db_base": cmd_db_base,
        "cmd_db_size": cmd_db_size,
        "spmi_core_base": spmi_core,
        "spmi_cnfg_base": spmi_cnfg,
        "spmi_obs_base": spmi_obs,
        "spmi_chn_base": spmi_chn,
        "gic_intid": gic_intid,
        "smmu_sid": smmu_sid,
        "dma_coherent": dma_coherent,
        "hs_phy_type": hs_phy_type,
        "hs_phy_base": hs_phy_base,
        "eud_enable_base": eud_enable_base,
        "eud_detect_base": eud_detect_base,
        "repeater_spmi_sid": 7,
        "repeater_spmi_periph": 0xFD,
        "eusb2_init": DEFAULT_EUSB2_INIT if hs_phy_type == 2 else [],
        "ss_phy_type": ss_phy_type,
        "ss_phy_base": ss_phy_base,
        "qmp_reg_offsets": qmp_reg_offsets,
        "qmp_init": qmp_init,
        "gcc_usb_bcr": 0x39000,
        "gcc_phy_bcr": 0x12000,
        "gcc_gdsc_usb": 0x39004,
        "gcc_gdsc_phy": 0x50018,
        "rails": DEFAULT_RAILS,
    }


def render_c_header(cfg: dict[str, Any], guard_prefix: str) -> str:
    ident = re.sub(r"[^a-zA-Z0-9_]", "_", cfg["board_name"]).lower()
    guard = f"QUL_BOARD_{ident.upper()}_H"

    eusb2_lines = ",\n".join(
        f"    {{0x{off:04x}u, 0x{mask:02x}u, 0x{val:02x}u}}"
        for off, mask, val in cfg["eusb2_init"]
    )
    qmp_lines = ",\n".join(
        f"    {{0x{off:04x}u, 0x{val:02x}u, 0u}}"
        for off, val in cfg["qmp_init"]
    )
    rail_lines = ",\n".join(
        f'    {{"{name}", {mv}u}}' for name, mv in cfg["rails"]
    )
    qmp_offs = ", ".join(f"0x{x:x}u" for x in cfg["qmp_reg_offsets"])

    return f"""/* SPDX-License-Identifier: MIT */
/* Auto-generated by tools/qul-probe.py -- do not edit by hand. */
#ifndef {guard}
#define {guard}

#include "qul/config.h"

static const struct qul_masked_write16 qul_{ident}_eusb2_init[] = {{
{eusb2_lines}
}};

static const struct qul_reg_write16 qul_{ident}_qmp_init[] = {{
{qmp_lines}
}};

static const struct qul_rpmh_rail qul_{ident}_rails[] = {{
{rail_lines}
}};

static const struct qul_board_config qul_board_{ident} = {{
    .soc_name = "{cfg["soc_name"]}",
    .board_name = "{cfg["board_name"]}",
    .dwc3_base = UINT64_C(0x{cfg["dwc3_base"]:08x}),
    .dwc3_size = UINT64_C(0x{cfg["dwc3_size"]:x}),
    .apple_window_offset = UINT64_C(0x{cfg["apple_window_offset"]:x}),
    .qscratch_offset = UINT64_C(0x{cfg["qscratch_offset"]:x}),
    .tcsr_base = UINT64_C(0x{cfg["tcsr_base"]:08x}),
    .gcc_base = UINT64_C(0x{cfg["gcc_base"]:08x}),
    .smmu_base = UINT64_C(0x{cfg["smmu_base"]:08x}),
    .rsc_base = UINT64_C(0x{cfg["rsc_base"]:08x}),
    .cmd_db_base = UINT64_C(0x{cfg["cmd_db_base"]:08x}),
    .cmd_db_size = UINT64_C(0x{cfg["cmd_db_size"]:x}),
    .spmi_core_base = UINT64_C(0x{cfg["spmi_core_base"]:08x}),
    .spmi_cnfg_base = UINT64_C(0x{cfg["spmi_cnfg_base"]:08x}),
    .spmi_obs_base = UINT64_C(0x{cfg["spmi_obs_base"]:08x}),
    .spmi_chn_base = UINT64_C(0x{cfg["spmi_chn_base"]:08x}),
    .gic_intid = {cfg["gic_intid"]}u,
    .smmu_sid = 0x{cfg["smmu_sid"]:x}u,
    .dma_coherent = {cfg["dma_coherent"]}u,
    .hs_phy_type = {cfg["hs_phy_type"]}u,
    .ss_phy_type = {cfg["ss_phy_type"]}u,
    .reserved0 = 0u,
    .hs_phy_base = UINT64_C(0x{cfg["hs_phy_base"]:08x}),
    .eud_enable_base = UINT64_C(0x{cfg["eud_enable_base"]:08x}),
    .eud_detect_base = UINT64_C(0x{cfg["eud_detect_base"]:08x}),
    .repeater_spmi_sid = {cfg["repeater_spmi_sid"]}u,
    .repeater_spmi_periph = 0x{cfg["repeater_spmi_periph"]:02x}u,
    .reserved1 = 0u,
    .eusb2_init = qul_{ident}_eusb2_init,
    .eusb2_init_count = sizeof(qul_{ident}_eusb2_init) / sizeof(qul_{ident}_eusb2_init[0]),
    .ss_phy_base = UINT64_C(0x{cfg["ss_phy_base"]:08x}),
    .qmp_reg_offsets = {{{qmp_offs}}},
    .qmp_init = qul_{ident}_qmp_init,
    .qmp_init_count = sizeof(qul_{ident}_qmp_init) / sizeof(qul_{ident}_qmp_init[0]),
    .gcc_usb_bcr = 0x{cfg["gcc_usb_bcr"]:x}u,
    .gcc_phy_bcr = 0x{cfg["gcc_phy_bcr"]:x}u,
    .gcc_gdsc_usb = 0x{cfg["gcc_gdsc_usb"]:x}u,
    .gcc_gdsc_phy = 0x{cfg["gcc_gdsc_phy"]:x}u,
    .rails = qul_{ident}_rails,
    .rail_count = sizeof(qul_{ident}_rails) / sizeof(qul_{ident}_rails[0])
}};

#endif /* {guard} */
"""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("dtb", type=Path, help="Input Qualcomm Android .dtb file")
    ap.add_argument("--board", required=True, help="Board identifier (e.g. nt01_sm8650)")
    ap.add_argument("--out-header", type=Path, help="Output C header path")
    ap.add_argument("--out-json", type=Path, help="Output JSON summary path")
    args = ap.parse_args()

    cfg = probe_dtb(args.dtb.read_bytes(), args.board)
    if args.out_header:
        args.out_header.parent.mkdir(parents=True, exist_ok=True)
        args.out_header.write_text(render_c_header(cfg, args.board), encoding="utf-8")
    if args.out_json:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        json_cfg = dict(cfg)
        json_cfg["eusb2_init"] = [
            {"offset": hex(o), "mask": hex(m), "value": hex(v)} for o, m, v in cfg["eusb2_init"]
        ]
        json_cfg["qmp_init"] = [
            {"offset": hex(o), "value": hex(v)} for o, v in cfg["qmp_init"]
        ]
        json_cfg["rails"] = [{"name": n, "mv": mv} for n, mv in cfg["rails"]]
        args.out_json.write_text(json.dumps(json_cfg, indent=2) + "\n", encoding="utf-8")
    if not args.out_header and not args.out_json:
        print(json.dumps(cfg, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
