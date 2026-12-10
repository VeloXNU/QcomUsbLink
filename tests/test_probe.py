"""Tests tools/qul-probe.py against NT01 base-03.dtb and generated C header."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NT01_DTB = Path(os.environ["VELO_PROBE_DTB"]) if os.environ.get("VELO_PROBE_DTB") else None


class TestDtbProbe(unittest.TestCase):
    def test_probe_nt01_dtb_and_compile_header(self) -> None:
        if NT01_DTB is None or not NT01_DTB.exists():
            self.skipTest("Set VELO_PROBE_DTB to a Qualcomm Android .dtb to run board probe test")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            hdr = tmp / "nt01_test.h"
            jsn = tmp / "nt01_test.json"
            subprocess.check_call([
                sys.executable,
                str(ROOT / "tools" / "qul-probe.py"),
                str(NT01_DTB),
                "--board",
                "nt01_sm8650",
                "--out-header",
                str(hdr),
                "--out-json",
                str(jsn),
            ])
            cfg = json.loads(jsn.read_text(encoding="utf-8"))
            self.assertEqual(cfg["dwc3_base"], 0x0A600000)
            self.assertEqual(cfg["tcsr_base"], 0x01FC6000)
            self.assertEqual(cfg["gic_intid"], 165)
            self.assertEqual(cfg["smmu_sid"], 0x40)
            self.assertEqual(cfg["dma_coherent"], 1)
            self.assertEqual(cfg["hs_phy_type"], 2)
            self.assertEqual(cfg["hs_phy_base"], 0x088E3000)
            self.assertEqual(cfg["eud_enable_base"], 0x088E2000)
            self.assertEqual(cfg["eud_detect_base"], 0x0C278000)
            self.assertEqual(cfg["ss_phy_type"], 1)
            self.assertEqual(cfg["ss_phy_base"], 0x088E8000)
            self.assertGreater(len(cfg["qmp_init"]), 100)
            self.assertEqual(cfg["cmd_db_base"], 0x81C60000)
            self.assertEqual(cfg["rsc_base"], 0x17A20000)

            c_test = tmp / "check_hdr.c"
            c_test.write_text(
                '#include "nt01_test.h"\n'
                'int main(void) { return qul_board_nt01_sm8650.gic_intid == 165u ? 0 : 1; }\n',
                encoding="utf-8",
            )
            bin_out = tmp / "check_hdr"
            subprocess.check_call([
                "cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
                f"-I{ROOT / 'include'}", f"-I{tmp}",
                str(c_test), "-o", str(bin_out),
            ])
            subprocess.check_call([str(bin_out)])


if __name__ == "__main__":
    unittest.main()
