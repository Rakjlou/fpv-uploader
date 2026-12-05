"""Client MSP v2 minimal pour lire et effacer la flash blackbox d'un contrôleur Betaflight par USB.

Commandes (msp_protocol.h / msp.c, Betaflight 2026.6) : MSP_FC_VARIANT, MSP_FC_VERSION,
MSP_DATAFLASH_SUMMARY, MSP_DATAFLASH_READ (blocs de 4096 octets, sans compression), MSP_DATAFLASH_ERASE.
Pendant l'effacement, le contrôleur ne répond plus du tout pendant plusieurs secondes.
"""
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass

import serial
from serial.tools import list_ports

from .errors import FpvError

MSP_FC_VARIANT, MSP_FC_VERSION = 2, 3
MSP_DATAFLASH_SUMMARY, MSP_DATAFLASH_READ, MSP_DATAFLASH_ERASE = 70, 71, 72
CHUNK = 4096
STM32_VCP = (0x0483, 0x5740)  # port série USB des cartes STM32


class MspError(FpvError):
    """Communication impossible avec le contrôleur de vol."""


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
            raise MspError(f"Impossible d'ouvrir {port} : {exc}. Betaflight Configurator est-il encore connecté ?") from exc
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
        data = self.serial.read(n)
        if len(data) != n:
            raise MspError(f"Pas de réponse du contrôleur de vol sur {self.port}.")
        return data

    def send(self, cmd: int, payload: bytes = b"") -> None:
        body = struct.pack("<BHH", 0, cmd, len(payload)) + payload
        self.serial.write(b"$X<" + body + bytes([_crc8_dvb_s2(body)]))

    def receive(self, cmd: int) -> bytes:
        for _ in range(10_000):
            if self._read(1) == b"$" and self._read(1) == b"X":
                break
        else:
            raise MspError("Flux MSP désynchronisé.")
        direction = self._read(1)
        header = self._read(5)
        _, reply_cmd, size = struct.unpack("<BHH", header)
        data = self._read(size)
        if self._read(1)[0] != _crc8_dvb_s2(header + data):
            raise MspError("Réponse MSP corrompue (CRC).")
        if direction != b">":
            raise MspError(f"Le contrôleur a refusé la commande MSP {reply_cmd}.")
        if reply_cmd != cmd:
            raise MspError(f"Réponse MSP inattendue ({reply_cmd} au lieu de {cmd}).")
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
            raise MspError("Résumé de la flash blackbox illisible.")
        flags, _, total, used = struct.unpack("<BIII", data[:13])
        return FlashSummary(ready=bool(flags & 1), supported=bool(flags & 2), total=total, used=used)

    def read_flash(self, address: int, size: int) -> bytes:
        data = self.request(MSP_DATAFLASH_READ, struct.pack("<IHB", address, size, 0))
        reply_address, length, compression = struct.unpack("<IHB", data[:7])
        if reply_address != address or compression != 0 or length != len(data) - 7 or length == 0:
            raise MspError(f"Lecture de la flash incohérente à l'adresse {address}.")
        return data[7:]

    def download_flash(self, used: int, progress: Callable[[int, int], None] | None = None) -> bytes:
        out = bytearray()
        while len(out) < used:
            out += self.read_flash(len(out), min(CHUNK, used - len(out)))
            if progress is not None:
                progress(len(out), used)
        return bytes(out)

    def erase_flash(self, timeout: float = 300.0, tick: Callable[[float], None] | None = None) -> None:
        """Efface toute la flash puis attend qu'elle soit prête et vide. Le contrôleur ne répond pas pendant l'effacement."""
        self.send(MSP_DATAFLASH_ERASE)
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            time.sleep(1.0)
            if tick is not None:
                tick(time.monotonic() - start)
            try:
                self.serial.reset_input_buffer()
                summary = self.flash_summary()
            except MspError:
                continue
            if summary.ready and summary.used == 0:
                return
        raise MspError("L'effacement de la flash blackbox n'a pas abouti dans le temps imparti.")


def find_flight_controller(port: str | None = None) -> tuple[Msp, str]:
    """Ouvre le premier port qui répond comme un contrôleur Betaflight. Renvoie le client et son identité."""
    if port:
        candidates = [port]
    else:
        ports = list(list_ports.comports())
        preferred = [p.device for p in ports if (p.vid, p.pid) == STM32_VCP]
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
                raise MspError(f"{device} n'est pas un contrôleur Betaflight ({identity}).")
            msp.serial.timeout = 2.0
            return msp, identity
        except MspError:
            msp.close()
            if port:
                raise
    raise MspError("Aucun drone détecté en USB. Branchez-le (sans batterie suffit) et fermez Betaflight Configurator.")
