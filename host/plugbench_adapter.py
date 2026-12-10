"""Drop-in capture adapter for plugbench exposing 3-stage logs + control."""
from __future__ import annotations

from pathlib import Path
from qul_receiver import QulReceiver


class PlugbenchQulCapture:
    """Wraps QulReceiver with start/stop/stats/write_control compatible with plugbench."""

    def __init__(self, tty_path: str | Path, artifact_dir: str | Path, *, follow_usbmuxd: bool = False) -> None:
        self._artifact_dir = Path(artifact_dir)
        self._rx = QulReceiver(tty_path, self._artifact_dir, follow_usbmuxd=follow_usbmuxd)

    @property
    def firmware_log_path(self) -> Path:
        return self._rx.fw_log_path

    @property
    def kernel_log_path(self) -> Path:
        return self._rx.kern_log_path

    @property
    def ios_log_path(self) -> Path:
        return self._rx.ios_log_path

    def start(self) -> None:
        self._rx.start()

    def stop(self, timeout: float = 2.0) -> dict:
        return self._rx.stop(timeout=timeout)

    def write_control(self, data: bytes) -> bool:
        return self._rx.send_raw(data)

    def stats(self) -> dict:
        return self._rx.stats()
