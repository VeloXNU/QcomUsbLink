#!/usr/bin/env python3
"""QcomUsbLink CLI (`qul`) for 3-stage logs, screenshots, input, filtering, and DTB probing."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from qul_proto import (
    CTRL_HANDOFF_IOS,
    CTRL_SET_OSLOG_FILTER,
    CTRL_SNAP_REQ,
    make_ctrl_req,
    make_swipe,
    make_tap,
)
from qul_receiver import QulReceiver


def cmd_logs(args: argparse.Namespace) -> int:
    rx = QulReceiver(args.port, args.out, follow_usbmuxd=args.follow_usbmuxd)
    rx.start()
    try:
        if args.seconds > 0:
            time.sleep(args.seconds)
        else:
            while not rx.wait_until_eof(timeout=0.5):
                pass
    except KeyboardInterrupt:
        pass
    st = rx.stop()
    print(json.dumps(st, indent=2))
    return 1 if st.get("error") else 0


def cmd_send_ctrl(port: str, pkt: bytes, opcode: int, out: str) -> int:
    rx = QulReceiver(port, out)
    rx.start()
    time.sleep(0.05)
    ok = rx.send_raw(pkt)
    rsp = rx.wait_ctrl_reply(opcode, timeout=2.0) if ok else None
    rx.stop()
    print(json.dumps({"sent": ok, "reply": rsp}))
    return 0 if (ok and rsp is not None) else 1


def cmd_probe(args: argparse.Namespace) -> int:
    probe_script = Path(__file__).resolve().parents[1] / "tools" / "qul-probe.py"
    cmd = [sys.executable, str(probe_script), str(args.dtb), "--board", args.board]
    if args.out_header:
        cmd.extend(["--out-header", str(args.out_header)])
    if args.out_json:
        cmd.extend(["--out-json", str(args.out_json)])
    return subprocess.call(cmd)


def main() -> int:
    ap = argparse.ArgumentParser(prog="qul", description="QcomUsbLink host CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_logs = sub.add_parser("logs", help="Capture and split firmware/kernel/ios logs")
    p_logs.add_argument("--port", required=True, help="TTY device or stream path")
    p_logs.add_argument("--out", default="./qul-logs", help="Output directory")
    p_logs.add_argument("--seconds", type=float, default=0.0, help="Capture duration (0=until EOF/Ctrl-C)")
    p_logs.add_argument("--follow-usbmuxd", action="store_true", help="Continue ios.log via idevicesyslog after handoff")
    p_logs.set_defaults(func=cmd_logs)

    p_snap = sub.add_parser("snap", help="Request binary LZ4 screenshot")
    p_snap.add_argument("--port", required=True)
    p_snap.add_argument("--out", default="./qul-logs")
    p_snap.add_argument("--scale", type=int, default=1)
    p_snap.set_defaults(func=lambda a: cmd_send_ctrl(a.port, make_ctrl_req(CTRL_SNAP_REQ, a.scale), CTRL_SNAP_REQ, a.out))

    p_tap = sub.add_parser("tap", help="Inject touch tap")
    p_tap.add_argument("--port", required=True)
    p_tap.add_argument("--out", default="./qul-logs")
    p_tap.add_argument("x", type=int)
    p_tap.add_argument("y", type=int)
    p_tap.set_defaults(func=lambda a: cmd_send_ctrl(a.port, make_tap(a.x, a.y), 0x02, a.out))

    p_swipe = sub.add_parser("swipe", help="Inject touch swipe")
    p_swipe.add_argument("--port", required=True)
    p_swipe.add_argument("--out", default="./qul-logs")
    p_swipe.add_argument("x0", type=int)
    p_swipe.add_argument("y0", type=int)
    p_swipe.add_argument("x1", type=int)
    p_swipe.add_argument("y1", type=int)
    p_swipe.add_argument("--frames", type=int, default=24)
    p_swipe.set_defaults(func=lambda a: cmd_send_ctrl(a.port, make_swipe(a.x0, a.y0, a.x1, a.y1, a.frames), 0x02, a.out))

    p_filt = sub.add_parser("filter", help="Update iOS os_log filter")
    p_filt.add_argument("--port", required=True)
    p_filt.add_argument("--out", default="./qul-logs")
    p_filt.add_argument("--enable", type=int, default=1)
    p_filt.add_argument("--allow-all", type=int, default=0)
    p_filt.add_argument("--min-level", type=int, default=16)
    p_filt.set_defaults(func=lambda a: cmd_send_ctrl(
        a.port,
        make_ctrl_req(CTRL_SET_OSLOG_FILTER, (a.enable & 1) | ((a.allow_all & 1) << 1), a.min_level),
        CTRL_SET_OSLOG_FILTER,
        a.out,
    ))

    p_ho = sub.add_parser("handoff", help="Trigger handoff from early debug to iOS usbmuxd")
    p_ho.add_argument("--port", required=True)
    p_ho.add_argument("--out", default="./qul-logs")
    p_ho.set_defaults(func=lambda a: cmd_send_ctrl(a.port, make_ctrl_req(CTRL_HANDOFF_IOS), CTRL_HANDOFF_IOS, a.out))

    p_probe = sub.add_parser("probe", help="Generate board config from Android DTB")
    p_probe.add_argument("dtb", type=Path)
    p_probe.add_argument("--board", required=True)
    p_probe.add_argument("--out-header", type=Path)
    p_probe.add_argument("--out-json", type=Path)
    p_probe.set_defaults(func=cmd_probe)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
