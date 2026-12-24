"""Minimal MSP v2 client for reading and erasing a Betaflight flight controller's blackbox flash over USB.

Commands from msp_protocol.h and msp.c (Betaflight 2026.6) include MSP_FC_VARIANT, MSP_FC_VERSION,
MSP_DATAFLASH_SUMMARY, MSP_DATAFLASH_READ (uncompressed 4096-byte blocks), and MSP_DATAFLASH_ERASE.
The flight controller stops responding for several seconds during an erase.
Downloads can be cancelled between USB reads.
"""
import errno
import struct
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

import serial
from serial.tools import list_ports

from .errors import FpvError

MSP_FC_VARIANT, MSP_FC_VERSION = 2, 3
MSP_DATAFLASH_SUMMARY, MSP_DATAFLASH_READ, MSP_DATAFLASH_ERASE = 70, 71, 72
CHUNK = 4096
STM32_VCP = (0x0483, 0x5740)  # USB serial port on STM32 boards


class MspError(FpvError):
    """Communication with the flight controller failed."""


class PortBusy(MspError):
    """The serial port could not be opened for exclusive use."""


class MspDisconnected(MspError):
    """The serial port is gone, so retrying is useless."""


@dataclass
class FlashSummary:
    ready: bool
    supported: bool
    total: int
    used: int


def _crc8_table() -> list[int]:
    table = []
    for byte in range(256):
        crc = byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0xD5) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
        table.append(crc)
    return table


_CRC8 = _crc8_table()


def _crc8_dvb_s2(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc = _CRC8[crc ^ byte]
    return crc


class Msp:
    def __init__(self, port: str, timeout: float = 2.0):
        try:
            self.serial = serial.Serial(port, 115200, timeout=timeout)
        except serial.SerialException as exc:
            # pySerial on Windows embeds repr(WinError) instead of passing its errno.
            denied = sys.platform == "win32" and ": PermissionError(13," in str(exc)
            error = PortBusy if denied or exc.errno in (errno.EBUSY, errno.EACCES, errno.EPERM) else MspError
            raise error(f"Cannot open {port}: {exc}. Is Betaflight Configurator still connected?") from exc
        self.port = port
        time.sleep(0.2)
        self.serial.reset_input_buffer()

    def close(self) -> None:
        self.serial.close()

    def __enter__(self) -> "Msp":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _read(self, n: int) -> bytes:
        try:
            data = self.serial.read(n)
        except OSError as exc:  # SerialException is an OSError.
            raise MspDisconnected(f"Lost the connection to the drone on {self.port}: {exc}") from exc
        if len(data) != n:
            raise MspError(f"No response from the drone on {self.port}.")
        return data

    def send(self, cmd: int, payload: bytes = b"") -> None:
        body = struct.pack("<BHH", 0, cmd, len(payload)) + payload
        try:
            self.serial.write(b"$X<" + body + bytes([_crc8_dvb_s2(body)]))
        except OSError as exc:
            raise MspDisconnected(f"Lost the connection to the drone on {self.port}: {exc}") from exc

    def receive(self, cmd: int) -> bytes:
        for _ in range(10_000):
            if self._read(1) == b"$" and self._read(1) == b"X":
                break
        else:
            raise MspError("MSP stream is out of sync.")
        direction = self._read(1)
        header = self._read(5)
        _, reply_cmd, size = struct.unpack("<BHH", header)
        data = self._read(size)
        if self._read(1)[0] != _crc8_dvb_s2(header + data):
            raise MspError("Corrupt MSP response (CRC mismatch).")
        if direction != b">":
            raise MspError(f"The drone rejected MSP command {reply_cmd}.")
        if reply_cmd != cmd:
            raise MspError(f"Unexpected MSP response (received {reply_cmd}, expected {cmd}).")
        return data

    def request(self, cmd: int, payload: bytes = b"") -> bytes:
        self.send(cmd, payload)
        return self.receive(cmd)

    def identify(self) -> str:
        variant = self.request(MSP_FC_VARIANT)[:4].decode("ascii", "replace")
        major, minor, patch = self.request(MSP_FC_VERSION)[:3]
        return f"{variant} {major}.{minor}.{patch}"

    def flash_summary(self) -> FlashSummary:
        data = self.request(MSP_DATAFLASH_SUMMARY)
        if len(data) < 13:
            raise MspError("Cannot read the blackbox flash summary.")
        flags, _, total, used = struct.unpack("<BIII", data[:13])
        return FlashSummary(ready=bool(flags & 1), supported=bool(flags & 2), total=total, used=used)

    def read_flash(self, address: int, size: int) -> bytes:
        data = self.request(MSP_DATAFLASH_READ, struct.pack("<IHB", address, size, 0))
        reply_address, length, compression = struct.unpack("<IHB", data[:7])
        if reply_address != address or compression != 0 or length != len(data) - 7 or length == 0:
            raise MspError(f"Invalid blackbox flash read at address {address}.")
        return data[7:]

    def download_flash(self, used: int, progress: Callable[[int, int], None] | None = None) -> bytes:
        out = bytearray()
        while len(out) < used:
            out += self.read_flash(len(out), min(CHUNK, used - len(out)))
            if progress is not None:
                progress(len(out), used)
        return bytes(out)

    def erase_flash(self, timeout: float = 300.0, tick: Callable[[float], None] | None = None) -> None:
        """Erase all blackbox flash and wait until it is ready and empty."""
        self.send(MSP_DATAFLASH_ERASE)
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            time.sleep(1.0)
            if tick is not None:
                tick(time.monotonic() - start)
            try:
                summary = self.flash_summary()
            except MspDisconnected:
                raise
            except MspError:
                # Drop a partial or late reply before the next attempt.
                self.serial.reset_input_buffer()
                continue
            if summary.ready and summary.used == 0:
                return
        raise MspError("The blackbox flash erase did not finish in time.")


def stm32_ports() -> list[str]:
    """Return device names for STM32 virtual COM ports."""
    return [port.device for port in list_ports.comports() if (port.vid, port.pid) == STM32_VCP]


def find_flight_controller(port: str | None = None) -> tuple[Msp, str]:
    """Open the first port that responds as a Betaflight flight controller. Return the client and controller identity."""
    if port:
        candidates = [port]
    else:
        preferred = stm32_ports()
        ports = list_ports.comports()
        candidates = preferred + [p.device for p in ports if p.device not in preferred and p.vid is not None]
    for device in candidates:
        try:
            msp = Msp(device, timeout=1.0)
        except MspError:
            if port:
                raise
            continue
        try:
            identity = msp.identify()
            if not identity.startswith("BTFL"):
                raise MspError(f"Expected a Betaflight drone on {device} (found {identity}).")
            msp.serial.timeout = 2.0
            return msp, identity
        except MspError:
            msp.close()
            if port:
                raise
    raise MspError("No drone detected over USB. Plug it in (USB power is enough) and close Betaflight Configurator.")
