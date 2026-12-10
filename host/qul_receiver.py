"""QcomUsbLink host receiver: demuxes QUL1 stream into firmware.log, kernel.log, ios.log & PNGs."""
from __future__ import annotations

import collections
import os
import select
import shutil
import struct
import subprocess
import termios
import threading
import time
import tty
from dataclasses import dataclass
from pathlib import Path

from qul_proto import (
    CH_CTRL_RSP,
    CH_FW_LOG,
    CH_HANDOFF,
    CH_IOS_LOG,
    CH_KERN_LOG,
    CH_SNAP_DATA,
    CH_SNAP_META,
    FLAG_EOF,
    SNAP_ENC_LZ4,
    QulStreamDecoder,
    WireFrame,
    crc32c,
    encode_png,
    lz4_decompress_block,
)


@dataclass
class SnapInFlight:
    frame_id: int
    width: int
    height: int
    raw_bytes: int
    encoded_bytes: int
    raw_crc32c: int
    pixel_fmt: int
    encoding: int
    buf: bytearray


class QulReceiver:
    """Demultiplexes a QUL1 byte stream (TTY, file, or pipe) into 3 clean log files + PNG snaps."""

    def __init__(
        self,
        source_path: str | Path,
        out_dir: str | Path,
        *,
        follow_usbmuxd: bool = False,
        udid: str | None = None,
    ) -> None:
        self.source_path = str(source_path)
        self.out_dir = Path(out_dir)
        self.follow_usbmuxd = follow_usbmuxd
        self.udid = udid

        self.fw_log_path = self.out_dir / "firmware.log"
        self.kern_log_path = self.out_dir / "kernel.log"
        self.ios_log_path = self.out_dir / "ios.log"
        self.snaps_dir = self.out_dir / "snaps"

        self._decoder = QulStreamDecoder()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

        self._fd: int | None = None
        self._write_lock = threading.Lock()
        self._ctrl_replies: collections.deque[tuple[int, int, int, int]] = collections.deque(maxlen=128)
        self._snap_inflight: SnapInFlight | None = None
        self._snap_paths: list[Path] = []
        self._handoff_notice: tuple[int, int, int, int] | None = None
        self._usbmux_proc: subprocess.Popen[bytes] | None = None

        self._bytes_rx = 0
        self._fw_bytes = 0
        self._kern_bytes = 0
        self._ios_bytes = 0
        self._fw_eof = False
        self._error: str | None = None

        self._fw_fp = None
        self._kern_fp = None
        self._ios_fp = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.snaps_dir.mkdir(parents=True, exist_ok=True)
        self._fw_fp = open(self.fw_log_path, "ab")
        self._kern_fp = open(self.kern_log_path, "ab")
        self._ios_fp = open(self.ios_log_path, "ab")

        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="qul-receiver", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> dict:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        if self._usbmux_proc is not None:
            try:
                self._usbmux_proc.terminate()
                self._usbmux_proc.wait(timeout=1.0)
            except Exception:
                pass
            self._usbmux_proc = None
        for fp in (self._fw_fp, self._kern_fp, self._ios_fp):
            if fp is not None:
                fp.flush()
                fp.close()
        self._fw_fp = self._kern_fp = self._ios_fp = None
        return self.stats()

    def wait_until_eof(self, timeout: float | None = None) -> bool:
        t = self._thread
        if t is None:
            return True
        t.join(timeout=timeout)
        return not t.is_alive()

    def send_raw(self, data: bytes) -> bool:
        with self._write_lock:
            fd = self._fd
            if fd is None:
                return False
            view = memoryview(data)
            sent = 0
            while sent < len(view):
                try:
                    n = os.write(fd, view[sent:])
                    if n <= 0:
                        return False
                    sent += n
                except OSError:
                    return False
            return True

    def wait_ctrl_reply(self, expected_opcode: int, timeout: float = 2.0) -> tuple[int, int, int, int] | None:
        deadline = time.monotonic() + timeout
        with self._lock:
            while True:
                for idx, item in enumerate(self._ctrl_replies):
                    if item[0] == expected_opcode:
                        del self._ctrl_replies[idx]
                        return item
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None
                self._cond.wait(timeout=rem)

    def _handle_frame(self, frame: WireFrame) -> None:
        ch = frame.channel
        if ch == CH_FW_LOG:
            if frame.payload and self._fw_fp is not None:
                self._fw_fp.write(frame.payload)
                self._fw_fp.flush()
                self._fw_bytes += len(frame.payload)
            if frame.flags & FLAG_EOF:
                self._fw_eof = True
        elif ch == CH_KERN_LOG:
            if frame.payload and self._kern_fp is not None:
                self._kern_fp.write(frame.payload)
                self._kern_fp.flush()
                self._kern_bytes += len(frame.payload)
        elif ch == CH_IOS_LOG:
            if frame.payload and self._ios_fp is not None:
                self._ios_fp.write(frame.payload)
                self._ios_fp.flush()
                self._ios_bytes += len(frame.payload)
        elif ch == CH_CTRL_RSP and len(frame.payload) >= 12:
            op, status, arg0, arg1 = struct.unpack_from("<HHII", frame.payload, 0)
            with self._lock:
                self._ctrl_replies.append((op, status, arg0, arg1))
                self._cond.notify_all()
        elif ch == CH_SNAP_META and len(frame.payload) >= 28:
            fid, w, h, raw_b, enc_b, raw_crc, pfmt, enc, _ = struct.unpack_from(
                "<IIIIIIBBH", frame.payload, 0
            )
            self._snap_inflight = SnapInFlight(
                frame_id=fid,
                width=w,
                height=h,
                raw_bytes=raw_b,
                encoded_bytes=enc_b,
                raw_crc32c=raw_crc,
                pixel_fmt=pfmt,
                encoding=enc,
                buf=bytearray(),
            )
        elif ch == CH_SNAP_DATA and self._snap_inflight is not None:
            snap = self._snap_inflight
            snap.buf.extend(frame.payload)
            if (frame.flags & FLAG_EOF) or len(snap.buf) >= snap.encoded_bytes:
                self._finalize_snap(snap)
                self._snap_inflight = None
        elif ch == CH_HANDOFF and len(frame.payload) >= 16:
            next_mode, reason, vid, pid = struct.unpack_from("<IIII", frame.payload, 0)
            with self._lock:
                self._handoff_notice = (next_mode, reason, vid, pid)
                self._cond.notify_all()
            if self.follow_usbmuxd:
                self._start_usbmux_relay()

    def _finalize_snap(self, snap: SnapInFlight) -> None:
        raw_payload = bytes(snap.buf[: snap.encoded_bytes])
        if snap.encoding == SNAP_ENC_LZ4:
            pixels = lz4_decompress_block(raw_payload, expected_len=snap.raw_bytes)
        else:
            pixels = raw_payload
        if crc32c(pixels) != snap.raw_crc32c:
            raise ValueError(f"Snapshot {snap.frame_id} raw CRC32C mismatch")
        png = encode_png(snap.width, snap.height, snap.pixel_fmt, pixels)
        out_path = self.snaps_dir / f"frame_{snap.frame_id:04d}.png"
        out_path.write_bytes(png)
        self._snap_paths.append(out_path)

    def _start_usbmux_relay(self) -> None:
        if self._usbmux_proc is not None:
            return
        tool = shutil.which("idevicesyslog")
        if not tool:
            return
        cmd = [tool]
        if self.udid:
            cmd.extend(["-u", self.udid])
        self._usbmux_proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )

        def _pump() -> None:
            assert self._usbmux_proc is not None and self._usbmux_proc.stdout is not None
            for line in iter(self._usbmux_proc.stdout.readline, b""):
                if self._stop.is_set() or self._ios_fp is None:
                    break
                self._ios_fp.write(line)
                self._ios_fp.flush()
                self._ios_bytes += len(line)

        threading.Thread(target=_pump, name="qul-usbmux-relay", daemon=True).start()

    def _open_source(self) -> int:
        fd = os.open(self.source_path, os.O_RDWR | os.O_NONBLOCK | os.O_NOCTTY)
        try:
            if os.isatty(fd):
                tty.setraw(fd, termios.TCSANOW)
                attrs = termios.tcgetattr(fd)
                attrs[2] |= termios.CLOCAL | termios.CREAD
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except termios.error:
            pass
        return fd

    def _run(self) -> None:
        is_regular = False
        try:
            self._fd = self._open_source()
        except OSError:
            # Fallback to read-only (e.g., regular file or FIFO)
            try:
                self._fd = os.open(self.source_path, os.O_RDONLY | os.O_NONBLOCK)
                st = os.fstat(self._fd)
                is_regular = os.path.isfile(self.source_path) or (st.st_mode & 0o170000) == 0o100000
            except OSError as exc:
                self._error = str(exc)
                return

        assert self._fd is not None
        try:
            while not self._stop.is_set():
                rlist, _, _ = select.select([self._fd], [], [], 0.1)
                if not rlist:
                    continue
                chunk = os.read(self._fd, 65536)
                if not chunk:
                    if is_regular or self._handoff_notice is not None:
                        break
                    time.sleep(0.02)
                    continue
                self._bytes_rx += len(chunk)
                self._decoder.feed(chunk, on_frame=self._handle_frame)
        except Exception as exc:
            self._error = str(exc)
        finally:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def stats(self) -> dict:
        return {
            "bytes_rx": self._bytes_rx,
            "frames_ok": self._decoder.frames_ok,
            "bad_crc": self._decoder.bad_crc,
            "resyncs": self._decoder.resyncs,
            "fw_bytes": self._fw_bytes,
            "fw_eof": self._fw_eof,
            "kern_bytes": self._kern_bytes,
            "ios_bytes": self._ios_bytes,
            "snaps": [str(p) for p in self._snap_paths],
            "handoff": self._handoff_notice,
            "error": self._error,
        }
