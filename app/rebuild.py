"""Crash-safe checkpointing for a replacement-disk rebuild.

Rebuilding a swapped disk walks the stripes in batches (at most 256 stripes
per batch) and must survive a power loss at any point.  Progress is tracked
in a tiny state file (``rebuild.state``) next to the disk images so that a
restart can resume instead of mistaking a half-written, zeros-padded image
for a complete disk.

The file holds two fixed-size slots, each protected by a magic tag and a
CRC32 — the same detect-don't-guess philosophy as the redo journal.  Every
checkpoint increments a sequence number and is written to slot
``seq % 2`` and fsynced.  A crash that tears the newest slot therefore
leaves the previous checkpoint intact, which is exactly the "redo at most
one batch" guarantee: confirmed batches are never rebuilt, the in-flight
batch always is.

The file exists only while a rebuild is incomplete.  ``begin`` is written
*before* the replacement image is created, so a zeros-filled image can
never be mistaken for a finished disk; ``discard`` removes it only after
the final batch is durable.
"""

from __future__ import annotations

import os
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from .config import DISK_NAMES

MAGIC = b"XORRBLD1"
SLOT_SIZE = 64
SLOTS = 2
FILE_SIZE = SLOT_SIZE * SLOTS

_BODY = struct.Struct("<8sQ8sII")  # magic, seq, target, stripes, confirmed
_CRC = struct.Struct("<I")
assert SLOT_SIZE >= _BODY.size + _CRC.size


@dataclass(frozen=True)
class RebuildState:
    """A durable rebuild checkpoint: ``confirmed`` leading stripes are done."""

    target: str
    stripes: int
    confirmed: int
    seq: int


def _pack_slot(state: RebuildState) -> bytes:
    body = _BODY.pack(
        MAGIC,
        state.seq,
        state.target.encode("ascii").ljust(8, b"\x00"),
        state.stripes,
        state.confirmed,
    )
    crc = zlib.crc32(body) & 0xFFFFFFFF
    return body + _CRC.pack(crc) + b"\x00" * (SLOT_SIZE - _BODY.size - _CRC.size)


def _parse_slot(raw: bytes) -> RebuildState | None:
    if len(raw) < _BODY.size + _CRC.size:
        return None
    try:
        magic, seq, target_raw, stripes, confirmed = _BODY.unpack_from(raw, 0)
        (crc,) = _CRC.unpack_from(raw, _BODY.size)
    except struct.error:
        return None
    if magic != MAGIC or seq < 1:
        return None
    if crc != (zlib.crc32(raw[: _BODY.size]) & 0xFFFFFFFF):
        return None
    try:
        target = target_raw.rstrip(b"\x00").decode("ascii")
    except UnicodeDecodeError:
        return None
    if target not in DISK_NAMES or stripes < 1 or not 0 <= confirmed <= stripes:
        return None
    return RebuildState(target=target, stripes=stripes, confirmed=confirmed, seq=seq)


class RebuildTracker:
    """Two-slot checkpoint file tracking one in-progress disk rebuild."""

    def __init__(self, path: Path, *, fsync: bool = True) -> None:
        self.path = Path(path)
        self.fsync = fsync
        self._current: RebuildState | None = None

    def exists(self) -> bool:
        return self.path.exists()

    def load(self) -> RebuildState | None:
        """Return the newest intact checkpoint, or None if there is none.

        A torn slot (interrupted checkpoint write) is ignored, so the
        previous confirmed batch survives.  Callers treat "file exists but
        no valid slot" as an ambiguous, refuse-to-guess situation unless
        exactly one disk image is missing to identify the target.
        """

        self._current = None
        try:
            fd = os.open(self.path, os.O_RDONLY)
        except FileNotFoundError:
            return None
        try:
            raw = os.pread(fd, FILE_SIZE, 0)
        finally:
            os.close(fd)
        best: RebuildState | None = None
        for slot in range(SLOTS):
            state = _parse_slot(raw[slot * SLOT_SIZE : (slot + 1) * SLOT_SIZE])
            if state is not None and (best is None or state.seq > best.seq):
                best = state
        self._current = best
        return best

    def _write(self, state: RebuildState) -> None:
        slot = state.seq % SLOTS
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            os.pwrite(fd, _pack_slot(state), slot * SLOT_SIZE)
            if self.fsync:
                os.fsync(fd)
        finally:
            os.close(fd)
        self._current = state

    def _sync_dir(self) -> None:
        if not self.fsync:
            return
        dir_fd = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def begin(self, target: str, stripes: int) -> RebuildState:
        """Start (or restart) a rebuild of ``target`` from stripe 0."""

        if self._current is None and self.exists():
            self.load()
        seq = (self._current.seq if self._current is not None else 0) + 1
        state = RebuildState(target=target, stripes=stripes, confirmed=0, seq=seq)
        self._write(state)
        self._sync_dir()  # the file may be new; make the name durable
        return state

    def advance(self, confirmed: int) -> RebuildState:
        """Checkpoint that the leading ``confirmed`` stripes are durable."""

        if self._current is None:
            raise RuntimeError("advance() called before begin()/load()")
        state = RebuildState(
            target=self._current.target,
            stripes=self._current.stripes,
            confirmed=confirmed,
            seq=self._current.seq + 1,
        )
        self._write(state)
        return state

    def discard(self) -> None:
        """Remove the checkpoint file once the rebuild is fully durable."""

        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        self._sync_dir()
        self._current = None
