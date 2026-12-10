"""Cross-language C -> Python E2E verification for QcomUsbLink."""
from __future__ import annotations

import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "host"))

from qul_receiver import QulReceiver  # noqa: E402


class TestHostE2E(unittest.TestCase):
    def test_c_device_to_python_receiver(self) -> None:
        sim_bin = ROOT / "build" / "qul_sim_device"
        self.assertTrue(sim_bin.exists(), f"Missing {sim_bin}; build via Makefile first")

        raw_wire = subprocess.check_output([str(sim_bin)])
        self.assertGreater(len(raw_wire), 100)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stream_file = tmp / "wire.bin"
            # Prepend random noise to verify host resync on real C stream
            stream_file.write_bytes(b"\xff\x00QUL\xaa\xbb" + raw_wire)

            out_dir = tmp / "out"
            rx = QulReceiver(stream_file, out_dir)
            rx.start()
            rx.wait_until_eof(timeout=5.0)
            st = rx.stop()

            self.assertIsNone(st["error"])
            self.assertEqual(st["bad_crc"], 0)
            self.assertGreater(st["resyncs"], 0)
            self.assertTrue(st["fw_eof"])
            self.assertEqual(st["handoff"], (3, 1, 0x05AC, 0x12AB))

            fw_text = (out_dir / "firmware.log").read_text(encoding="utf-8")
            kern_text = (out_dir / "kernel.log").read_text(encoding="utf-8")
            ios_text = (out_dir / "ios.log").read_text(encoding="utf-8")

            self.assertIn("[FW +5ms] UEFI Guard ok WDT=30000/45000", fw_text)
            self.assertIn("[FW +33ms] DarwinBoot jumping to XNU", fw_text)

            self.assertEqual(kern_text.count("arm_init t=0.0001s"), 1)
            self.assertIn("QcomUsbLink online", kern_text)
            self.assertNotIn("UEFI Guard", kern_text)
            self.assertNotIn("SpringBoard", kern_text)

            self.assertIn("[SpringBoard:29][LOG] Home visible", ios_text)
            self.assertIn("[backboardd:64][ERR] Display active", ios_text)
            self.assertNotIn("ignored", ios_text)

            snap_path = out_dir / "snaps" / "frame_0007.png"
            self.assertTrue(snap_path.exists())
            png = snap_path.read_bytes()
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
            # Verify IHDR width=32, height=32 and IDAT decompresses to 32*(32*3+1)
            ihdr_len, ihdr_type = struct.unpack_from(">I4s", png, 8)
            self.assertEqual((ihdr_len, ihdr_type), (13, b"IHDR"))
            w, h, depth, ctype = struct.unpack_from(">IIBB", png, 16)
            self.assertEqual((w, h, depth, ctype), (32, 32, 8, 2))
            idat_off = 8 + 8 + 13 + 4
            idat_len, idat_type = struct.unpack_from(">I4s", png, idat_off)
            self.assertEqual(idat_type, b"IDAT")
            raw_scanlines = zlib.decompress(png[idat_off + 8 : idat_off + 8 + idat_len])
            self.assertEqual(len(raw_scanlines), 32 * (32 * 3 + 1))


if __name__ == "__main__":
    unittest.main()
