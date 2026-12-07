#!/usr/bin/env python3
"""
eltax_hdd_exporter -- recover video recordings from an LSI TFS2 recorder hard disc.

Discs written by LSI Domino/DMN-family recorder boards (sold under several brand names
as hard-disc recorders and HDD+DVD recorders, roughly 2004-2008) hold their recordings in
a private format: a small directory region that lists the recordings, and a large "pool"
of fixed-size blocks that holds the MPEG-2 program stream itself.  The directory gives the
name, date and size of every recording but *not* where its data is: the recorder's own
mapping is not stored on the disc.  This tool works the locations out from the stream
itself and writes the recordings back out as MPEG-2 program-stream files.

Deleted recordings are recovered as well as ones the recorder still lists, and so are
recordings whose directory entry has been overwritten, because the pool is never erased.

Typical use
-----------
    # 1. one look at the whole disc; this is the only step that reads it end to end
    eltax_hdd_exporter.py -s disc.json /dev/sdb

    # 2. what is on it, and how much of each recording can be trusted
    eltax_hdd_exporter.py -i disc.json -l

    # 3. take the recordings the menu still showed (add --scope all for everything on the disc)
    eltax_hdd_exporter.py -i disc.json --all -o out /dev/sdb

  The listing works without the disc once the pre-scan has been done, so the scan can be
  run with elevated rights and the rest as a normal user.

Reading is always read-only: the source is opened without write access and never modified.

Exit codes: 0 success, 1 failure, 2 a missing or inconsistent argument (for example
exporting without a pre-scan index), 3 the source does not look like this format.
"""

from __future__ import annotations

import argparse
import csv
import errno
import gzip
import hashlib
import json
import os
import re
import shutil
import stat as statmod
import struct
import sys
import time

try:
    import numpy as np
except ImportError:  # pragma: no cover - the only third-party dependency
    sys.exit("This tool needs numpy:  python3 -m pip install numpy")

VERSION = '1.0.0'
INDEX_VERSION = 1

# ---------------------------------------------------------------------------------------
# Format constants.  Every one of these is a property of the disc format and can be
# overridden on the command line; the Disc_layout.md document explains what each means
# and how the tool checks it against the disc it is given.
# ---------------------------------------------------------------------------------------
HEADER_LABEL = b'LSI_VR_HDB0'      # the label at the front of the master header
SECTOR = 512                       # the disc's block of addressing; the header sits on one
# The header's sector depends on how many sectors the disc has, and the recorders of this
# family write it in the same place for a given size.  These are the positions seen; the
# first of them that carries the label wins, which costs two reads on a known disc.
HEADER_SECTORS = (0xfd02c, 0x6dc232, 0x9486b78)
HEADER_SCAN_LIMIT = 1 << 30        # where to look for the label if no known position fits
HEADER_TAIL_SCAN = 2 << 30         # ... and, failing that, how near the end of the disc
TABLE_RELATIVE = 0x4000            # recording table, offset from the master header
TOC_RELATIVE = 0x14000             # title directory, offset from the master header
LIVE_LIST_RELATIVE = 0x800         # the slots the recorder currently counts as present
ROW_SIZE = 64                      # one recording-table row
TOC_SLOT_SIZE = 0x1800             # one title-directory slot: 6,144 bytes, twelve sectors
MAX_SLOTS = 255                    # the title directory's fixed length
MAX_ROWS = 4096                    # the recording table's practical length

MAX_PLAUSIBLE_PACKS = 1 << 31      # nothing recorded here is anywhere near this long
MAX_PACKS_PER_SECOND = 1000        # the densest recording rate is a small fraction of it
PLAUSIBLE_DURATION_SLACK = 0.05    # how far a row's own duration may sit from its length

PACK = 2048                        # one MPEG-2 program-stream pack
BLOCK = 16 << 20                   # the recorder's allocation unit: a pool block
PACKS_PER_BLOCK = BLOCK // PACK    # packs in one, since 2,048 divides 16 MiB exactly

CLOCK_TICKS = 90_000               # the pack clock unit: 1/90,000 s
CLOCK_MOD = 1 << 33                # the clock counts modulo 2**33
STEP_LO, STEP_HI = 146, 6480       # a step of one pack of the same stream, in clock ticks
SWITCH_MIN = 1_000_000             # a step this large changes to a different stream
AUDIO_FRAME = 768                  # audio elementary-stream frame size, in bytes
AUDIO_SYNC = b'\xff\xfc\xc4\x00'   # the recorder's audio frame header
ORIGIN_PTS = {19624: 'SP', 17128: 'FC'}    # the stream's first time stamp, per rate class
MIN_CLASS_GAP = 1.10               # how far apart two recording rates must be to separate
MAX_AMBIGUOUS = 400                # candidates a "partial" answer is intersected over
CORRIDOR_TICKS = 450               # half of the duration field's 0.01 s quantum, 900 ticks
# How far one recording's candidate search may go before its answer stops being final.
# This is a budget, not a judgement: under it a search either lists every placement that fits
# or says it ran out.  A recording lying in an unbranched stretch of the pool is settled in a
# few thousand places; one that several others were recorded across takes millions.  On a disc
# of this format the deepest search that still finished took 4.6 million places, so the
# default sits above that with room, and --cap moves it.
SEARCH_VISITS = 8_000_000
PLACEHOLDER_PTS = 19_624           # the first time stamp of a recording that starts a session

# Recording-table row fields (byte offset within the row, big-endian u32 unless noted)
ROW_START_10S, ROW_DUR_10S = 0x00, 0x04
ROW_START_QUANTUM, ROW_DUR_QUANTUM = 0x08, 0x0C
ROW_START_PACKS, ROW_PACKS = 0x10, 0x14
ROW_SESSION_ORIGIN = 0x18
ROW_FIRST_PTS, ROW_LAST_PTS = 0x24, 0x2C
ROW_MUX0, ROW_MUX1 = 0x30, 0x34
MUX_CLASS = {(0x00040000, 0x50000100): 'SP', (0x00050000, 0x50100100): 'FC'}

# Title-directory slot fields
SLOT_ID, SLOT_TITLE, SLOT_TITLE_LEN = 0x0C, 0x10, 0x20
SLOT_RECORDED, SLOT_FIRST_PTS, SLOT_LAST_PTS = 0xA0, 0x10C, 0x114
SLOT_INPUT, SLOT_INPUT_LEN = 0x50, 16        # the input a recording came in on: SCART, F-COMP

PACK_HEADER = 14                       # this recorder's pack header: 86 bits, then padding
PAYLOAD = PACK - PACK_HEADER           # what is left in a pack for a packet and its header
PES_FIXED = 9                          # the fixed part of a packet header, before its length
NOSYNC = 0xFFFF                        # no frame boundary located in this pack
PACK_START_CODE = b'\x00\x00\x01\xba'
PS_START_CODE = b'\x00\x00\x01'


# ---------------------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------------------
def human_bytes(n: float) -> str:
    """A byte count the way a person reads one."""
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'):
        if abs(n) < 1024.0 or unit == 'PiB':
            return f"{n:.0f} {unit}" if unit == 'B' else f"{n / 1.0 if n >= 100 else n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} PiB"


def human_time(seconds: float | None) -> str:
    """Hours:minutes:seconds, or a dash when the source did not declare a duration."""
    if not seconds or seconds != seconds:
        return '-'
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def clock_delta(a: int, b: int) -> int:
    """(a - b) as the clock meant it: folded into the 33-bit wrap, signed."""
    d = (int(a) - int(b)) % CLOCK_MOD
    return d - CLOCK_MOD if d > CLOCK_MOD // 2 else d


def sha256_file(path: str, digest: 'hashlib._Hash | None' = None) -> str:
    h = digest or hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 22), b''):
            h.update(chunk)
    return h.hexdigest()


def atomic_write(path: str, data: bytes) -> None:
    """Write a whole file, or nothing at all.

    A run that takes ten minutes and is interrupted should leave no half-written file behind
    that looks usable: the bytes go to a temporary name and are moved into place only once
    they are complete, which on any ordinary filesystem is a single irreversible step.
    """
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = path + '.part'
    with open(tmp, 'wb') as fh:
        fh.write(data)
    os.replace(tmp, path)


def atomic_write_text(path: str, text: str) -> None:
    atomic_write(path, text.encode())


class UserError(Exception):
    """A problem the user can act on; reported without a traceback, exit code 2 or 3."""

    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------------------
# the source: an image file, a partition, or a whole disc, opened strictly read-only
# ---------------------------------------------------------------------------------------
class Source:
    """Read-only window onto an image file or block device."""

    def __init__(self, path: str):
        self.path = path
        try:
            self.fd = os.open(path, os.O_RDONLY)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM):
                hint = ("  a raw disc or partition usually needs read permission: run with "
                        "sudo, or as a user in the group that owns the device node")
            elif exc.errno == errno.ENOENT:
                hint = "  check the path; the disc is the last argument, an image file or a device"
            else:
                hint = "  this is the disc argument: an image file, a partition or a whole device"
            raise UserError(f"cannot open {path}: {exc.strerror}\n{hint}", code=1)
        if not os.path.exists(path):       # a FIFO or /dev/stdin-like special case
            raise UserError(f"{path} is not a disc image or device", code=1)
        self.size = self._size()
        if self.size < BLOCK:
            os.close(self.fd)
            raise UserError(f"{path} is only {self.size} bytes, far too small to hold this "
                            f"format's data pool", code=3)
        self.reads = 0
        self.bytes_read = 0

    def _size(self) -> int:
        st = os.fstat(self.fd)
        if statmod.S_ISBLK(st.st_mode) or statmod.S_ISCHR(st.st_mode):
            try:
                import fcntl
                buf = fcntl.ioctl(self.fd, 0x80081272, 8)      # BLKGETSIZE64, Linux
                return struct.unpack('<Q', buf)[0]
            except (OSError, ImportError):
                pass
        try:
            return os.lseek(self.fd, 0, os.SEEK_END)
        except OSError:
            return st.st_size

    def read(self, offset: int, length: int) -> bytes:
        """Exactly `length` bytes at `offset`; short reads raise unless the disc ends."""
        out = bytearray()
        while length - len(out) > 0:
            try:
                chunk = os.pread(self.fd, min(length - len(out), 1 << 22), offset + len(out))
            except OSError as exc:
                raise UserError(f"read error at {offset + len(out):,} of {self.path}: "
                                f"{exc.strerror}", code=1)
            if not chunk:
                break                                        # reached the end of the source
            out += chunk
        self.reads += 1
        self.bytes_read += len(out)
        return bytes(out)

    def read_array(self, offset: int, count: int):
        """`count` bytes at `offset` as an array of byte values, or None if the source ends.

        The pool survey reads the disc in blocks of many megabytes, so this fills the
        buffer the disc's bytes go straight into rather than making a second copy of them.
        """
        buf = np.empty(count, np.uint8)
        view = memoryview(buf)
        got = 0
        while got < count:
            want = min(count - got, 1 << 24)
            try:
                n = os.preadv(self.fd, [view[got:got + want]], offset + got)
            except OSError as exc:
                raise UserError(f"read error at {offset + got:,} of {self.path}: "
                                f"{exc.strerror}", code=1)
            except AttributeError:                   # no preadv on this platform
                chunk = os.pread(self.fd, want, offset + got)
                n = len(chunk)
                view[got:got + n] = chunk
            if not n:
                break
            got += n
        self.reads += 1
        self.bytes_read += got
        return buf if got == count else None

    def fingerprint(self) -> dict:
        """A cheap identity: size plus hashes of a few windows, so an index can be tied to
        the disc it was built from.  Reading a few megabytes costs nothing on any source."""
        h = hashlib.sha256()
        h.update(str(self.size).encode())
        for name, off in self._FINGERPRINT_WINDOWS:
            h.update(name.encode())
            h.update(self.read(off, 1 << 18))
        return {'path': os.path.abspath(self.path), 'size': self.size, 'sha256_samples':
                h.hexdigest()}

    @property
    def _FINGERPRINT_WINDOWS(self):
        mid = self.size // 2
        q = self.size // 4
        return [('q1', q), ('mid', mid), ('q3', q * 3), ('late', self.size - (1 << 20) * 4)]

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


# ---------------------------------------------------------------------------------------
# progress: a bar on a terminal, plain milestone lines anywhere else
# ---------------------------------------------------------------------------------------
class Progress:
    """Status while a long step runs: a bar on a terminal, milestone lines anywhere else.

    A tool that spends minutes reading a disc has to say so, otherwise it looks hung.  On a
    terminal this draws a bar with the rate and the time left; piped to a file or run
    quietly it prints a plain line every twenty seconds instead, which stays useful in a log.
    """

    def __init__(self, label: str, total: float, mode: str = 'auto', quiet: bool = False,
                  unit: str = ''):
        self.label, self.total = label, max(float(total), 1.0)
        self.quiet = quiet
        self.unit = unit
        self.t0 = time.time()
        self.done_n = 0.0
        self.stream = sys.stderr
        self.show = (not quiet) and (mode == 'always' or (mode == 'auto' and self.stream.isatty()))
        self.next_log = time.time() + 20.0
        self.bar = ''

    def advance(self, n: float = 1) -> None:
        self.done_n += n
        frac = min(self.done_n / self.total, 1.0)
        if self.show:
            width = 26
            filled = int(width * frac)
            bar = (f"\r  {self.label[:22]:<22} [{'=' * filled}{' ' * (width - filled)}] "
                   f"{100 * frac:5.1f}%  {self._rate()}  {self._left()}")
            self._write(bar)
        elif not self.quiet and time.time() >= self.next_log:
            self._line(f"  {self.label}: {self._amount(self.done_n)} of "
                       f"{self._amount(self.total)} ({100 * frac:.0f} %), "
                       f"{self._rate()}")
            self.next_log = time.time() + 20.0

    unit_bytes = 0            # subclassed for byte-counted passes

    def _amount(self, n: float) -> str:
        return human_bytes(n) if self.unit_bytes else f"{int(n):,}"

    def _rate(self) -> str:
        secs = max(time.time() - self.t0, 1e-6)
        per = self.done_n / secs
        if self.unit_bytes:
            return f"{human_bytes(per * self.unit_bytes)}/s"
        return f"{per:.0f} {self.unit or 'items'}/s"

    def _left(self) -> str:
        secs = max(time.time() - self.t0, 1e-6)
        rate = self.done_n / secs
        if rate <= 0 or self.done_n >= self.total:
            return ''
        left = (self.total - self.done_n) / rate
        return human_time(left) if left >= 90 else f"{left:.0f} s left"

    def _write(self, text: str) -> None:
        self.stream.write(text)
        self.stream.flush()
        self.bar = text

    def _line(self, text: str) -> None:
        self.stream.write(text + "\n")
        self.stream.flush()

    def note(self, text: str) -> None:
        """A line that has to be readable while the bar is where the cursor is."""
        if self.show:
            self._write(' ' * max(len(self.bar), 40) + "\r" + text + "\n")
        elif not self.quiet:
            self._line(text)

    def done(self, text: str = '') -> None:
        if self.show:
            self._write(' ' * max(len(self.bar), 40) + "\r")
        if text and not self.quiet:
            self._line(f"{text}  ({time.time() - self.t0:.0f} s)")


class ByteProgress(Progress):
    """A progress bar counted in bytes rather than items."""

    unit_bytes = 1

# ---------------------------------------------------------------------------------------
# finding the three directory structures
# ---------------------------------------------------------------------------------------
def find_master_header(src: Source, override: int | None = None) -> tuple[int, list[int]]:
    """Offset of the master header, recognised by its label, and every other place it appears.

    The header sits at a fixed sector whose number depends on the disc's capacity, so the
    known positions are tried first and one of them usually hits with three reads.  If none
    of them does -- an unrecorded capacity, or a header this tool has never seen -- the
    first part of the disc is searched at sector alignment, which is where a recorder of
    this family puts its bookkeeping.

    More than one hit is normal: a recorder keeps its directory in duplicate so that one
    damaged copy does not lose the list of recordings.  Every hit is returned, and the
    caller chooses between them by which one has the most usable recording rows.
    """
    if override is not None:
        if HEADER_LABEL not in src.read(override, len(HEADER_LABEL)):
            raise UserError(f"--header-offset {override} does not hold the header label "
                            f"{HEADER_LABEL.decode()}", code=3)
        return override, [override]
    candidates = [sector * SECTOR for sector in HEADER_SECTORS if sector * SECTOR < src.size]
    hits = []
    for off in candidates:
        if src.read(off, len(HEADER_LABEL)) == HEADER_LABEL:
            hits.append(off)
    if hits:
        return hits[0], hits
    limit = min(src.size, HEADER_SCAN_LIMIT)
    hits = _scan_for(src, HEADER_LABEL, 0, limit, sector=SECTOR)
    if not hits:
        tail = min(src.size, HEADER_TAIL_SCAN)
        hits = _scan_for(src, HEADER_LABEL, src.size - tail, src.size, sector=SECTOR)
    if not hits:
        raise UserError(
            f"no recorder header found in {src.path}.\n"
            f"  Searched the first {human_bytes(limit)} and the last {human_bytes(tail)}\n"
            f"  of it for the header label {HEADER_LABEL.decode()}.  The disc may not be\n"
            f"  in this format; if it is and its header is elsewhere, name the offset:\n"
            f"  --header-offset BYTE  (a value ending in 0x00 is a sector boundary)", code=3)
    return hits[0], hits


def _scan_for(src: Source, needle: bytes, start: int, end: int, sector: int = 1,
              window: int = 8 << 20) -> list[int]:
    """Every offset of `needle` in [start, end) that sits on a sector boundary."""
    hits, pos = [], start - start % sector
    while pos < end:
        n = min(window, end - pos + len(needle) - 1)
        buf = src.read(pos, n)
        if not buf:
            break
        i = buf.find(needle)
        while i >= 0:
            if (pos + i) % sector == 0:
                hits.append(pos + i)
            i = buf.find(needle, i + 1)
        pos += max(len(buf) - len(needle) + 1, 1)
    return hits


def read_master_header(src: Source, offset: int) -> dict:
    """The master header: how many slots the disc has, and which of them hold a title now.

    Two fields matter to this tool.  The slot count says how big the title directory can
    be, and the live list -- a sorted array of directory slot numbers -- is the recorder's
    own statement of which titles it currently shows.  Slots are never cleared when a
    recording is deleted, only taken off this list, which is why the deleted ones are
    still readable and why the list, not the slot, decides what counts as present.
    """
    buf = src.read(offset, LIVE_LIST_RELATIVE + 2 * MAX_SLOTS)
    capacity = _be16(buf, 0x40)
    live_count = _be16(buf, 0x44) or _be16(buf, 0x48)
    live = []
    if 0 < live_count <= MAX_SLOTS:
        vals = [_be16(buf, LIVE_LIST_RELATIVE + 2 * k) for k in range(live_count)]
        if (all(v < MAX_SLOTS for v in vals) and vals == sorted(vals)
                and len(set(vals)) == len(vals)):
            live = vals
    return {'offset': offset, 'capacity': capacity or MAX_SLOTS,
            'live_count': live_count, 'live_slots': live}


def _be16(buf: bytes, at: int) -> int:
    return struct.unpack('>H', buf[at:at + 2])[0]


def _be32(buf: bytes, at: int) -> int:
    return struct.unpack('>I', buf[at:at + 4])[0]


def read_recording_table(src: Source, offset: int, limit: int = MAX_ROWS) -> list[dict]:
    """The recording table: one fixed-size row per recording, zero-filled after the last one.

    The rows are read in one piece and kept only while they are internally consistent -- a
    length, a session clock origin of the kind the format uses, and a stated duration that
    agrees with the stated length.  The first row that fails is taken for the end of the
    table, which is how a disc whose table ends mid-block is handled without guessing.
    """
    blob = src.read(offset, min(limit, (src.size - offset) // ROW_SIZE) * ROW_SIZE)
    rows: list[dict] = []
    for i in range(len(blob) // ROW_SIZE):
        buf = blob[i * ROW_SIZE:(i + 1) * ROW_SIZE]
        if not any(buf):
            break
        row = {'table_index': i, 'offset': offset + i * ROW_SIZE,
               'start_10s': _be32(buf, 0x00), 'duration_10s': _be32(buf, 0x04),
               'start_quantum': _be32(buf, 0x08), 'duration_quantum': _be32(buf, 0x0C),
               'start_packs': _be32(buf, 0x10), 'packs': _be32(buf, 0x14),
               'session_origin_pts': _be32(buf, 0x18), 'first_pts': _be32(buf, 0x24),
               'last_pts': _be32(buf, 0x2C), 'mux0': _be32(buf, 0x30), 'mux1': _be32(buf, 0x34)}
        if not _row_is_sane(row):
            break
        rows.append(row)
    if not rows:
        raise UserError(f"no recording rows at {offset:#x}: the recording table was not "
                        f"found where the header points", code=3)
    return rows


def _row_is_sane(row: dict) -> bool:
    """Does this row describe a recording, or is it the tail of the table?"""
    if not 0 < row['packs'] < MAX_PLAUSIBLE_PACKS:
        return False
    if row['session_origin_pts'] not in ORIGIN_PTS and row['session_origin_pts'] != 0:
        return False
    span = row['last_pts'] - row['first_pts']
    if span <= 0:
        return False
    seconds = span / CLOCK_TICKS
    if row['packs'] / seconds > MAX_PACKS_PER_SECOND:
        return False
    if row['duration_10s'] and abs(row['duration_10s'] * 10 - seconds) > max(
            60.0, PLAUSIBLE_DURATION_SLACK * seconds):
        return False
    return True


def read_title_directory(src: Source, offset: int, slots: int = MAX_SLOTS) -> list[dict | None]:
    """The title directory: a fixed number of same-sized slots, each one recording.

    Slots are reused rather than cleared, so a disc holds old titles, factory placeholders
    and current ones side by side, and nothing in a slot itself says which is which.  Only
    the master header's live list decides that, which is done in build_recordings.
    """
    blob = src.read(offset, min(slots, (src.size - offset) // TOC_SLOT_SIZE) * TOC_SLOT_SIZE)
    out: list[dict | None] = []
    for i in range(len(blob) // TOC_SLOT_SIZE):
        buf = blob[i * TOC_SLOT_SIZE:(i + 1) * TOC_SLOT_SIZE]
        if not any(buf):
            out.append(None)
            continue
        title = buf[SLOT_TITLE:SLOT_TITLE + SLOT_TITLE_LEN].split(b'\0')[0]
        title = title.decode('ascii', 'replace').strip() or None
        out.append({'slot': i, 'title': title, 'recorded': _recorded_stamp(buf),
                    'input': _input_name(buf),
                    'first_pts': _be32(buf, SLOT_FIRST_PTS),
                    'last_pts': _be32(buf, SLOT_LAST_PTS)})
    return out


def _recorded_stamp(buf: bytes) -> str | None:
    """When the recording was made, as the disc's own clock said at the time.

    The year is a two-byte number and the rest are plain bytes, not digits: the recorder
    stores the values themselves, so 0x16 in the minute position means twenty-two.
    A date that cannot exist is left out rather than shown as nonsense.
    """
    year = _be16(buf, SLOT_RECORDED)
    month, day, hour, minute = buf[SLOT_RECORDED + 2:SLOT_RECORDED + 6]
    if not (1980 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31
            and hour <= 23 and minute <= 59):
        return None
    return f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}"


def _input_name(buf: bytes) -> str | None:
    """What the recording came in on, as the recorder called it: SCART, F-COMP.

    The name sits in the same entry as the title, immediately after it, and is padded with
    spaces rather than terminated.  Anything that is not plain printable text -- an entry the
    recorder half overwrote, or a slot that was never a recording -- is left out rather than
    shown as nonsense.
    """
    raw = buf[SLOT_INPUT:SLOT_INPUT + SLOT_INPUT_LEN].split(b'\0')[0].strip()
    if not raw or any(c < 0x20 or c > 0x7E for c in raw):
        return None
    return raw.decode('ascii')


def rate_class(row: dict) -> str:
    """Which of the two recording rates a recording was made at.

    The table carries a pair of multiplexer parameters that state it outright; the
    packs-per-second density is a second, independent reading of the same fact (the two
    classes hold roughly 211 and 152 packs per second), and it is used when a disc has a
    marker value this tool has not seen.
    """
    cls = MUX_CLASS.get((row['mux0'], row['mux1']))
    if cls:
        return cls
    span = row['last_pts'] - row['first_pts']
    if span <= 0:
        return 'SP'
    return 'FC' if row['packs'] / (span / CLOCK_TICKS) < 180 else 'SP'


def build_recordings(table: list[dict], slots: list[dict | None],
                     live_slots: list[int]) -> list[dict]:
    """Put the two directory structures together into one list of recordings.

    The recording table is the authority on size; the title directory is the authority on
    name and date.  They are joined on the pair of time stamps a recording starts and ends
    with, which the two structures both record.  Where two slots share a pair -- the
    recorder left a stale copy behind -- the one the master header calls live wins.
    """
    by_pair: dict[tuple[int, int], list[dict]] = {}
    for slot in slots:
        if slot:
            by_pair.setdefault((slot['first_pts'], slot['last_pts']), []).append(slot)
    out = []
    for row in table:
        pair = (row['first_pts'], row['last_pts'])
        matches = sorted(by_pair.get(pair, []),
                         key=lambda s: (s['slot'] not in live_slots, s['slot']))
        slot = matches[0] if matches else None
        if slot is None:
            state, title, recorded, input_name = 'no entry', None, None, None
        else:
            state = 'live' if slot['slot'] in live_slots else 'deleted'
            title, recorded = slot['title'], slot['recorded']
            input_name = slot['input']
        out.append({'index': len(out) + 1, 'table_offset': row['offset'],
                    'slot': slot['slot'] if slot else None,
                    'ambiguous_slot': len([m for m in matches
                                           if m['title'] != (matches[0]['title'])]) > 0,
                    'title': title, 'state': state, 'recorded': recorded,
                    'input': input_name,
                    'packs': row['packs'], 'start_packs': row['start_packs'],
                    'seconds': (row['last_pts'] - row['first_pts']) / CLOCK_TICKS,
                    'window': window_of(row), 'class': rate_class(row),
                    'first_pts': row['first_pts'], 'last_pts': row['last_pts']})
    return out


def window_of(row: dict) -> int:
    """How long the disc says the recording is, in clock ticks, or 0 if it does not say.

    The two time stamps a recording is given are its first and last pack's, so their
    difference is its length -- and on this format it is a trustworthy length: every entry's
    stated duration agrees with its stated pack count at the density of its recording rate,
    to better than one part in a thousand.  The exception is an entry that begins at its
    session's own origin time stamp: its first time stamp says where the *session* began,
    not where the recording began, and the difference is then a span the search cannot use.
    Such an entry is searched by its length alone, which is the weaker rule the ladder
    already carries.
    """
    span = row['last_pts'] - row['first_pts']
    if span <= 0:
        return 0
    if row['start_packs'] == 0 and row['first_pts'] in ORIGIN_PTS:
        return 0
    return span


# ---------------------------------------------------------------------------------------
# the recording table's geometry, as a listing
# ---------------------------------------------------------------------------------------
LIST_COLUMNS = ('index', 'state', 'recorded', 'input', 'duration', 'size', 'title')


def listing_rows(recordings: list[dict], analysis: dict[int, dict] | None = None
                 ) -> list[list[str]]:
    """Formatted rows for -l, plus the header line, sized to their content."""
    head = ['IDX', 'STATE', 'RECORDED', 'INPUT', 'DURATION', 'SIZE', 'TITLE']
    if analysis is not None:
        head += ['RECOVERED', 'VERDICT', 'CANDIDATES']
    rows = []
    for rec in recordings:
        row = [str(rec['index']), rec['state'], rec['recorded'] or '-',
               rec.get('input') or '-',
               human_time(rec['seconds']), human_bytes(rec['packs'] * PACK),
               rec['title'] or '<no title>']
        if analysis is not None:
            a = analysis.get(rec['index'], {})
            got = a.get('exported_packs', 0)
            share = 100.0 * got / rec['packs'] if rec['packs'] else 0.0
            row += [f"{share:5.1f} %  {human_bytes(got * PACK)}" if got else '     nothing',
                    a.get('verdict', '-'), str(a.get('candidates', '-'))]
        rows.append(row)
    return [head] + rows


def _block_run(blocks: list[int], limit: int = 14) -> str:
    """Pool blocks as a readable run: 4576,5317-5325,4288 rather than forty numbers.

    Consecutive blocks are folded into a range because that is what they are -- a stretch of
    the pool written in order -- and because a recording that was recorded straight through is
    one or two ranges, while one that was recorded across is a list worth reading as such.
    """
    runs: list[list[int]] = []
    for cur in blocks:
        if runs and cur == runs[-1][1] + 1:
            runs[-1][1] = cur
        else:
            runs.append([cur, cur])
    text = ','.join(str(a) if a == b else f"{a}-{b}" for a, b in runs)
    if len(runs) > limit:
        head = ','.join(str(a) if a == b else f"{a}-{b}" for a, b in runs[:limit])
        text = f"{head},... (+{len(runs) - limit} more)"
    return text or '-'


def render_placements(recordings: list[dict], analysis: dict[int, dict],
                      samples: int = 2) -> str:
    """Where the disc left a choice, and what the choices were.

    Left out of the main table on purpose: it is wide, and it only says anything about the
    rows that have more than one candidate.  For those it gives the placement that was written
    and a couple of the alternatives, as runs of pool blocks, so a person can see how far
    apart the answers actually are -- and note that they are alternatives, not additions:
    exactly one of them is where the recording is.
    """
    out = []
    for rec in recordings:
        a = analysis.get(rec['index'], {})
        if a.get('candidates', 0) < 2:
            continue
        got = a.get('exported_packs', 0)
        share = 100.0 * got / rec['packs'] if rec['packs'] else 0.0
        out.append(f"  {rec['index']:>3}  {(rec['title'] or '<no title>')[:26]:<26}  "
                   f"{a['candidates']:>5} candidates, {share:5.1f} % of the recording held by "
                   f"all of them")
        base = [piece[0] for piece in a.get('pieces', [])]
        written = _block_run(base) if base else 'nothing: the candidates share no pack'
        out.append(f"        written:   {written}")
        for alt in (a.get('sample_alternatives') or [])[:samples]:
            # The alternatives usually agree with the written answer for a long way and then
            # part company, so only the parting is shown: the useful question is where the
            # disc stops being certain, not how the part it is certain of begins.
            k = 0
            while k < len(base) and k < len(alt) and base[k] == alt[k]:
                k += 1
            out.append('        instead:   '
                       + ('the same blocks, cut at other points within them' if k >= len(alt)
                          else ('... ' if k else '') + _block_run(alt[k:])))
        shared = a.get('shared_with') or []
        if shared:
            more = f", ... (+{len(shared) - 12} more)" if len(shared) > 12 else ''
            out.append(f"        parts of these bytes are also claimed by recording"
                       f"{'s' if len(shared) > 1 else ''} "
                       f"{', '.join(str(x) for x in shared[:12])}{more}")
    if not out:
        return ''
    banner = """
  WHERE THE DISC LEFT MORE THAN ONE PLACEMENT.  The line saying "written" is where the
  recording was put; the lines saying "instead" are placements that fit the disc just as
  well and were not chosen.  They are alternatives, not additions: exactly one of them is
  where the recording lies, and the disc does not say which.
"""
    return banner + chr(10).join(out)


def render_table(rows: list[list[str]]) -> str:
    widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]))]
    lines = []
    for i, row in enumerate(rows):
        lines.append('  '.join(cell.ljust(widths[c]) for c, cell in enumerate(row)).rstrip())
        if i == 0:
            lines.append('  '.join('-' * widths[c] for c in range(len(widths))))
    return '\n'.join(lines)


# ---------------------------------------------------------------------------------------
# discovery entry point shared by -s and -l
# ---------------------------------------------------------------------------------------
def discover(src: Source, args) -> dict:
    """Find and read the directory structures: a few megabytes of reads, a second or so.

    The recording table and the title directory are at fixed distances from the header, so
    finding the header finds everything, and none of this touches the data pool.  When the
    header turns up in more than one place, the copy that yields the most usable recording
    rows is the one used, and the others are recorded so that a report can say the disc
    keeps duplicates and where they are.
    """
    header_off, header_hits = find_master_header(src, args.header_offset)
    best = None
    for off in header_hits if args.header_offset is None else [header_off]:
        header = read_master_header(src, off)
        table_off = (args.table_offset if args.table_offset is not None
                     else off + TABLE_RELATIVE)
        toc_off = args.toc_offset if args.toc_offset is not None else off + TOC_RELATIVE
        try:
            table = read_recording_table(src, table_off)
            slots = read_title_directory(src, toc_off)
        except UserError:
            continue
        recordings = build_recordings(table, slots, header['live_slots'])
        if best is None or len(recordings) > len(best[1]):
            best = (off, recordings, header, table_off, toc_off)
    if best is None:
        raise UserError(f"{src.path} carries the header label but no usable recording table "
                        f"behind it.\n  If the table is elsewhere on this disc, name it: "
                        f"--table-offset BYTE", code=3)
    header_off, recordings, header, table_off, toc_off = best
    pool = None
    if not args.no_pool:
        pool = find_pool(src, args)
    return {'header': {'offset': header_off, 'also_at': [h for h in header_hits
                                                         if h != header_off],
                       'capacity': header['capacity'], 'live_count': header['live_count'],
                       'live_slots': header['live_slots']},
            'table_offset': table_off, 'toc_offset': toc_off,
            'recordings': recordings, 'pool': pool}
# ---------------------------------------------------------------------------------------
# finding the data pool
#
# The pool is the disc's recording area: MPEG-2 program stream written as a flat run of
# 2,048-byte packs, one after another, gigabytes at a time.  Two properties make it findable
# without being told where it is.
#
#   Every pack begins with the same four bytes, and packs follow one another without gaps or
#   padding.  So over the pool, one quarter of the disc, a start code turns out every 2,048
#   bytes without exception -- and everywhere else on the disc, nothing does.
#
#   The recorder writes the pool in blocks of a fixed size, and gives each block to one
#   recording session.  A block's last pack is finished by the next block's first bytes, so
#   the pack that straddles a block boundary is held in two pieces: the recorder's own
#   addressing cuts it.  Read as a flat run, which is how it lies on the disc, no pack is
#   split at all -- which is why this tool reads it that way, and why a reader that works
#   block by block quietly loses a pack at every boundary.
#
# So the pool is located by finding where the regular pack grid begins and ends.  The grid's
# position within a block, and the block size, come from the recorder; the grid itself is
# visible on any disc, and its first pack is what the tool calls the pool's start.
# ---------------------------------------------------------------------------------------
def find_pool(src: Source, args) -> dict:
    """Where the pack pool is: its first pack, how many there are, how they group in blocks."""
    block = args.block_size or BLOCK
    packs = block // PACK
    if args.pool_offset is not None:
        start = args.pool_offset
        if not grid_holds(src, start):
            raise UserError(f"--pool-offset {start:,} does not begin a pack grid: the packs "
                            f"there do not follow one another", code=3)
        first = start
        last = _edge(src, start % PACK, start, src.size, forward=True)
    else:
        anchor = _pack_grid_anchor(src)
        if anchor is None:
            raise UserError(
                f"no pack pool found in {src.path}: nowhere on it do MPEG packs follow one\n"
                f"  another in a dense run.  A disc that is partly imaged, or whose packs are\n"
                f"  laid out differently, can be pointed at by hand: --pool-offset BYTE", code=3)
        first = _edge(src, anchor % PACK, 0, anchor, forward=False)
        last = _edge(src, anchor % PACK, anchor, src.size, forward=True)
    total = (last - first) // PACK
    blocks, tail_packs = divmod(total, packs)
    if blocks < 1:
        raise UserError(f"the pack pool in {src.path} is shorter than one block "
                        f"({human_bytes(block)}): the disc is too damaged to work from", code=3)
    return {'offset': first, 'block': block, 'packs_per_block': packs, 'blocks': blocks,
            'packs': total, 'bytes': total * PACK, 'tail_packs': tail_packs,
            'windows': blocks + (1 if tail_packs else 0), 'start': first, 'end': last}


def _pack_header_positions(buf) -> np.ndarray:
    """Offsets in `buf` where a pack start code begins.

    Four byte comparisons across the whole buffer, which is what makes a window's pack grid
    visible all at once instead of one pack at a time.
    """
    if not isinstance(buf, np.ndarray):
        buf = np.frombuffer(buf, np.uint8)
    found = buf[:-3] == PACK_START_CODE[0]
    for k in range(1, 4):
        found &= buf[k:k + len(found)] == PACK_START_CODE[k]
    return np.flatnonzero(found).astype(np.int64)


def grid_holds(src: Source, pos: int, check: int = 8) -> bool:
    """Do MPEG packs follow one another, at stride 2,048, from `pos` for `check` packs?

    A few consecutive packs is enough to tell: bytes that are not part of a recording pool
    do not begin eight packs in a row by chance, and a pool does it everywhere.
    """
    buf = src.read(pos, check * PACK + 4)
    if len(buf) < check * PACK + 4:
        return False
    return all(buf[k * PACK:k * PACK + 4] == PACK_START_CODE for k in range(check))


def _pack_grid_anchor(src: Source) -> int | None:
    """A position inside the pool, from a spread of samples across the disc."""
    for frac in (0.62, 0.5, 0.75, 0.9, 0.4, 0.3, 0.2, 0.97, 0.1, 0.05, 0.995):
        pos = int(src.size * frac)
        buf = src.read_array(pos, 1 << 18)
        if buf is None or len(buf) < (1 << 18):
            continue
        hits = _pack_header_positions(buf)
        if len(hits) < 20:
            continue
        rem, counts = np.unique(hits % PACK, return_counts=True)
        best = int(np.argmax(counts))
        if counts[best] < len(hits) * 0.9:
            continue                       # several remainders: not a dense run of packs
        cand = pos + int(hits[hits % PACK == int(rem[best])][0])
        if grid_holds(src, cand):
            return cand
    return None


def _edge(src: Source, phase: int, lo: int, hi: int, forward: bool) -> int:
    """How far the pack grid runs to one side of a known good position: a bisection.

    The grid's positions are counted in whole packs from the first pack of the pool, so the
    search is over those whole numbers rather than over raw byte offsets, which is what keeps
    it honest: a bisection on bytes can land between two grid positions and stop making
    progress.  Forty steps settle it for a disc of any size, each one an eight-pack read.

    Only the grid's remainder modulo the pack size is settled this way, because that is what
    the stride fixes.  How the packs group into the recorder's blocks is a separate question,
    answered by the block size.
    """
    first_slot = (lo - phase + PACK - 1) // PACK      # first whole grid slot at or after lo
    last_slot = (hi - phase) // PACK                    # last whole grid slot at or before hi
    if forward:
        a, b = first_slot, last_slot                    # two packs begin at a, not by b
        while b - a > 1:
            mid = (a + b) // 2
            if grid_holds(src, phase + mid * PACK, check=2):
                a = mid
            else:
                b = mid
        # The test needs a pair, so a pool ending exactly on a pack is reported one pack
        # short.  One more pack, asked on its own, settles it: the bytes past a pool are not
        # pack-shaped at this stride, so a lone start code there is chance, and chance is one
        # in sixteen million.
        end = a + 1
        if end < last_slot and grid_holds(src, phase + end * PACK, check=1):
            end += 1
        return phase + end * PACK                       # one past the last pack that was there
    a, b = first_slot, last_slot                        # eight packs begin at b, not at a
    if grid_holds(src, phase + a * PACK):
        return phase + a * PACK
    while b - a > 1:
        mid = (a + b) // 2
        if grid_holds(src, phase + mid * PACK):
            b = mid
        else:
            a = mid
    return phase + b * PACK


class Survey:
    """Everything the pool says about itself, gathered in one read."""

    def __init__(self, pool: dict, recordings: list[dict], cfg: dict):
        self.pool = pool
        self.recordings = recordings
        self.windows = pool.get('windows', pool['blocks'])
        self.blocks: list[dict] = []
        self.nodes: list[dict] = []
        self.step_hist = np.zeros(1 << 20, np.int64)
        self.band = tuple(cfg['step_band']) if cfg['step_band'] else (STEP_LO, STEP_HI)
        self.band_derived = cfg['step_band'] is None
        self.band_outside = 0                 # steps this disc has outside the assumed band
        self.audio_frame = cfg['audio_frame']
        self.classes: dict[str, dict] = {}
        self.origin_tol = max(1, pool['block'] // (PACK * 8192 * 64))
        # clock lookups the recordings' declared time windows need, per recording
        self.need = [i for i, r in enumerate(recordings) if _has_span(r)]
        self.clock_at_start = np.zeros((len(self.need), self.windows), np.int64)
        self.clock_at_end = np.zeros((len(self.need), self.windows), np.int64)
        self.read_warnings = 0
        self.switch_positions: list[int] = []     # where in a block the writer changed

    # -- the per-block read ----------------------------------------------------------
    def scan_block(self, src: Source, rank: int) -> None:
        """Read one block's worth of the pool and take everything out of it that is needed."""
        cfg = self.pool
        base = cfg['offset'] + rank * cfg['block']
        packs = cfg['packs_per_block']
        if rank == cfg['blocks']:
            packs = cfg['tail_packs']            # the pool's last window is often shorter
        buf = src.read_array(base, packs * PACK)
        if buf is None:
            self.read_warnings += 1
            self.blocks.append({'rank': rank, 'unreadable': True, 'switches': [],
                                'head_clock': 0, 'tail_clock': 0, 'mean_step': 0.0,
                                'audio_bytes': 0, 'session_start': False})
            return
        clocks = _block_clocks(buf, packs)
        audio, sync = _block_audio(buf, packs, self.audio_frame)

        delta = np.diff(clocks)
        contig = (delta >= self.band[0]) & (delta <= self.band[1])
        outside = ((delta > 0) & (delta < self.band[0])) | ((delta > self.band[1])
                                                            & (delta < SWITCH_MIN))
        self.band_outside += int(outside.sum())
        small = (delta > 0) & (delta < SWITCH_MIN)
        if small.any():
            vals = delta[small]
            self.step_hist += np.bincount(np.clip(vals, 0, (1 << 20) - 1).astype(np.int64),
                                          minlength=1 << 20)[:1 << 20]
        self._nodes_of_block(rank, clocks, audio, sync, ~contig)

        rate = float(delta[small].mean()) if small.any() else 0.0
        self.blocks.append({
            'rank': rank, 'head_clock': int(clocks[0]), 'tail_clock': int(clocks[-1]),
            'mean_step': rate, 'audio_bytes': int(audio.sum()),
            'switches': [int(i) for i in np.flatnonzero(np.abs(delta) >= SWITCH_MIN)],
            'session_start': bool(clocks[0] <= self.origin_tol),
        })
        self.switch_positions += [int(i) for i in np.flatnonzero(np.abs(delta) >= SWITCH_MIN)]
        for k, i in enumerate(self.need):
            rec = self.recordings[i]
            self.clock_at_start[k, rank] = int(clocks[rec['p_start']])
            self.clock_at_end[k, rank] = int(clocks[rec['p_end']])

    def _nodes_of_block(self, rank: int, clocks, audio, sync, cuts_mask) -> None:
        """Split one window into the stretches that are provably one stream running on."""
        block_packs = len(clocks)
        lo = 0
        for cut in [int(i) for i in np.flatnonzero(cuts_mask)]:
            hi = cut
            self._add_node(rank, lo, hi, clocks, audio, sync, block_packs)
            lo = hi + 1
        self._add_node(rank, lo, block_packs - 1, clocks, audio, sync, block_packs)

    def _add_node(self, rank, lo, hi, clocks, audio, sync, block_packs) -> None:
        if hi < lo:
            return
        end = hi + 1
        self.nodes.append({'rank': rank, 'first': lo, 'last': hi,
                           'head_clock': int(clocks[lo]), 'tail_clock': int(clocks[hi]),
                           'packs': hi - lo + 1, 'block_packs': block_packs,
                           'audio_bytes': int(audio[lo:end].sum()),
                           'audio_phase': _audio_phase(lo, end, audio, sync)})

    # -- what the pass produced ------------------------------------------------------
    def finish(self) -> None:
        """Derive the observed step band, the two recording-rate classes and the starts."""
        nz = np.flatnonzero(self.step_hist)
        if len(nz):
            total = int(self.step_hist.sum())
            keep = self.step_hist[nz] >= max(2, total // 10_000_000)
            if keep.any():
                kept = nz[np.flatnonzero(keep)]
                self.derived_band = (int(kept[0]), int(kept[-1]))
        else:
            self.derived_band = self.band
        self.classes = self._derive_classes()
        self.origin_ranks = [b['rank'] for b in self.blocks if b.get('session_start')]

    def _derive_classes(self) -> dict[str, dict]:
        """The recording rates this disc was written at, found from the disc itself.

        A block's clock advances by roughly one second of programme time per block of
        programme, so the advance says how many packs of the stream hold a second: a
        denser stream is a lower bit-rate recording.  Recorder boards of this family write
        two densities, and which one a block belongs to separates the blocks cleanly -- the
        two groups are far enough apart that a single threshold between them misclassifies
        nothing.  Rather than assume where that threshold sits, it is read off this disc as
        the widest relative gap in the sorted list of per-block advances.
        """
        steps = np.array(sorted(b['mean_step'] for b in self.blocks if b.get('mean_step')))
        if len(steps) < 20:
            return {}
        gaps = steps[1:] / steps[:-1]
        # both sides of the split must hold a real number of blocks, not one odd one out
        ok = (gaps >= MIN_CLASS_GAP) & (np.arange(len(gaps)) >= 10) \
             & (np.arange(len(gaps)) < len(gaps) - 10)
        if not ok.any():
            return {}
        spots = np.flatnonzero(ok)
        cut = int(spots[np.argmax(gaps[spots])])
        groups = [steps[:cut + 1], steps[cut + 1:]]
        out = {}
        for name, group in zip(('SP', 'FC'), groups):
            stride = float(np.median(group)) * self.pool['packs_per_block']
            out[name] = {
                'ticks_per_pack': round(float(np.median(group)), 3),
                'ticks_per_block': round(stride, 1),
                'seconds_per_block': round(stride / CLOCK_TICKS, 3),
                'range': [round(float(group[0]), 3), round(float(group[-1]), 3)],
                'blocks': int(len(group))}
        return out

def _has_span(rec: dict) -> bool:
    """Does this recording state a duration the search can use as a window?"""
    return rec['window'] > 0


def _block_clocks(buf: np.ndarray, packs: int) -> np.ndarray:
    """The clock of every pack of one block of the pool, in pack order.

    The clock is the stream's own time: 1/90,000 of a second a tick, held in the eight
    bytes after each pack's start code as three groups totalling 33 bits, most significant
    bit first.  It is what makes the recordings findable, because it runs steadily forwards
    within one stream and jumps when the writer changes, so following it from pack to pack
    walks along one recording's bytes without knowing where they are.
    """
    pos = PACK * np.arange(packs, dtype=np.int64)
    w = np.zeros(packs, np.uint64)
    for i in range(8):
        w |= buf[pos + 4 + i].astype(np.uint64) << np.uint64(56 - 8 * i)
    base = (((w >> np.uint64(59)) & np.uint64(7)) << np.uint64(30)
            | ((w >> np.uint64(43)) & np.uint64(0x7FFF)) << np.uint64(15)
            | (w >> np.uint64(27)) & np.uint64(0x7FFF))
    return base.astype(np.int64)


def _block_audio(buf: np.ndarray, packs: int, frame: int):
    """Per pack: how many bytes of sound it delivers, and where its first frame begins.

    The sound on these discs is MPEG-1 Layer II, written as a plain run of frames of one
    fixed size.  Each audio pack's header declares how many bytes of sound it carries, and
    that declaration -- not the space left in the pack -- is the truth, so summing the
    declarations says where in the frame grid any stretch of the pool begins.  Two stretches
    can belong to one stream only if the distance from one's first frame boundary to the
    other's is a whole number of frames, which is a second, independent test on every join
    the stream clock allows.

    A frame boundary is only believed when the same header appears one frame's distance
    away; otherwise a chance match in picture data would be taken for one.  Where nothing
    confirms a boundary -- a frame that starts too near a window's edge to be checked -- the
    pack is left unmeasured rather than guessed.
    """
    payload_start = PACK * np.arange(packs, dtype=np.int64) + PACK_HEADER
    b0, b1, b2 = buf[payload_start], buf[payload_start + 1], buf[payload_start + 2]
    stream_id = np.where((b0 == 0) & (b1 == 0) & (b2 == 1), buf[payload_start + 3], 0xFF)
    header_len = buf[payload_start + 8].astype(np.int32)
    pes_len = ((buf[payload_start + 4].astype(np.int32) << 8)
               | buf[payload_start + 5].astype(np.int32))
    avail = PAYLOAD - PES_FIXED - header_len
    n = np.clip(np.minimum(pes_len - 3 - header_len, avail), 0, None).astype(np.int32)
    is_audio = (stream_id == 0xC0) & (n > 0)
    audio = np.where(is_audio, n, 0).astype(np.int32)
    sync = np.full(packs, NOSYNC, np.int32)
    cand = _frame_sync_candidates(buf, AUDIO_SYNC)
    first_audio = payload_start + PES_FIXED + header_len
    for p in np.flatnonzero(is_audio):
        lo, hi = int(first_audio[p]), int(first_audio[p]) + int(audio[p])
        j = int(np.searchsorted(cand, lo, 'left'))
        while j < len(cand) and int(cand[j]) < hi:
            at = int(cand[j])
            if _is_frame(buf, at, frame):
                sync[p] = at - lo
                break
            j += 1
    return audio, sync


def _frame_sync_candidates(buf: np.ndarray, pattern: bytes) -> np.ndarray:
    eq = buf[:-len(pattern)] == pattern[0]
    for k in range(1, len(pattern)):
        eq &= buf[k:len(buf) - len(pattern) + k] == pattern[k]
    return np.flatnonzero(eq).astype(np.int64)


def _is_frame(buf: np.ndarray, at: int, frame: int) -> bool:
    """A real frame start: the same header one frame earlier or later confirms it."""
    nxt, prv = at + frame, at - frame
    if nxt + 1 < len(buf) and buf[nxt] == AUDIO_SYNC[0] and buf[nxt + 1] == AUDIO_SYNC[1]:
        return True
    if prv >= 0 and buf[prv] == AUDIO_SYNC[0] and buf[prv + 1] == AUDIO_SYNC[1]:
        return True
    return False


def _audio_phase(lo: int, end: int, audio: np.ndarray, sync: np.ndarray) -> int | None:
    """Bytes of audio from the start of a range up to its first located frame boundary.

    This is what a range hands to the join test: not the whole of its audio, but how far it
    is into the frame grid at its start.  Two ranges join only if the distance between their
    first boundaries is a whole number of frames.
    """
    idx = np.flatnonzero(sync[lo:min(end, len(sync))] != NOSYNC)
    if not len(idx):
        return None
    p = lo + int(idx[0])
    return int(audio[lo:p].sum()) + int(sync[p])


def audio_continues(u: dict, v: dict, frame: int) -> tuple[bool, int]:
    """Do two ranges continue one audio stream?

    Audio bytes arrive in a continuous stream: nothing pads it and nothing reorders it.
    So the distance from one range's first frame boundary to the next range's first frame
    boundary must be a whole number of frames, which is the test below.  It says nothing
    about the clock and nothing about where the data lies on the disc -- it is a property
    of the audio stream alone, which is why it catches joins the clock cannot rule out.
    """
    if u.get('audio_phase') is None or v.get('audio_phase') is None:
        return True, 0
    d = (u['audio_phase'] - u['audio_bytes'] - v['audio_phase']) % frame
    return d == 0, d


# ---------------------------------------------------------------------------------------
# the graph: which pieces of the pool can follow one another
#
# A block boundary tells us nothing about which recording a piece belongs to, so the tool
# works with the largest stretches that *are* provably one stream's consecutive bytes:
# runs of packs whose clock advances by one pack's interval.  Two of those stretches join
# when the clock continues across a block boundary by one pack's interval, and the join
# must also leave the audio frame grid intact.  Both tests are read off the data; neither
# consults the directory.
# ---------------------------------------------------------------------------------------
def build_seams(nodes: list[dict], band: tuple[int, int], frame: int,
                use_audio: bool = True) -> list[list[int]]:
    """For every stretch, the stretches that may follow it."""
    lo, hi = band
    heads = sorted((n['head_clock'], i) for i, n in enumerate(nodes) if n['first'] == 0)
    if not heads:
        return [[] for _ in nodes]
    head_clock = np.array([h[0] for h in heads], np.int64)
    head_index = np.array([h[1] for h in heads], np.int64)
    out = []
    for i, n in enumerate(nodes):
        if n['last'] != n.get('block_packs', PACKS_PER_BLOCK) - 1:
            out.append([])                      # it stops inside a block, so it hands over
            continue
        a = int(np.searchsorted(head_clock, n['tail_clock'] + lo, 'left'))
        b = int(np.searchsorted(head_clock, n['tail_clock'] + hi, 'right'))
        cand = [int(j) for j in head_index[a:b]]
        if use_audio:
            cand = [j for j in cand if audio_continues(n, nodes[j], frame)[0]][::1]
        out.append(cand)
    return out


def physical_end_anchors(nodes: list[dict], recordings: list[dict], classes: dict[str, dict],
                         pool: dict) -> tuple[dict[int, list[tuple[int, int]]], list[dict]]:
    """Where the disc itself shows a recording ending.

    A block is written from its start, and only the part of it a session actually filled
    holds that session's bytes.  So when a session stops part way through a block, the
    clock shows it: the stretch ends inside the block and a different stream's material
    occupies the rest of it.  That is not a guess about the recording -- it is the moment
    the recorder stopped writing, still on the disc.

    The clock of a stream counts from its own session's first pack, so it also says which
    block of the session this was.  Block number times the packs in a block, plus the pack
    where the stretch stops, is where the session ended in absolute packs.  When a
    recording declares exactly that end, this is the strongest evidence the format offers,
    and it pins the recording's last piece.

    Only the slower recording rate is used this way.  At the faster rate the clock's own
    spacing is too uneven over a session's length for the block number it implies to be
    reliable, so those endings stay in the index as information and are not used to pin.
    """
    stride = {name: info['ticks_per_block'] for name, info in classes.items()}
    packs = pool['packs_per_block']
    declared: dict[str, list[tuple[int, int]]] = {}
    for rec in recordings:
        declared.setdefault(rec['class'], []).append(
            (rec['start_packs'] + rec['packs'], rec['index']))
    anchors: dict[int, list[tuple[int, int]]] = {}
    seen = []
    for node in nodes:
        if node['last'] >= node.get('block_packs', PACKS_PER_BLOCK) - 1:
            continue                       # it runs to the block end: that proves nothing
        per_pack = (node['tail_clock'] - node['head_clock']) / max(node['packs'] - 1, 1)
        cls = min(stride, key=lambda c: abs(per_pack - stride[c] / packs)) if stride else None
        if cls is None or abs(per_pack - stride[cls] / packs) > 40:
            continue
        position = node['head_clock'] / stride[cls] - node['first'] / packs
        stop = round(position) * packs + node['last'] + 1
        for declared_end, index in declared.get(cls, []):
            if declared_end == stop:
                anchors.setdefault(index, []).append((node['rank'], node['last']))
        seen.append({'block': node['rank'], 'last_pack': node['last'], 'class': cls,
                     'implied_end_packs': int(stop), 'usable': cls == 'SP',
                     'matched': [i for e, i in declared.get(cls, []) if e == stop]})
    return anchors, seen


# ---------------------------------------------------------------------------------------
# resolving one recording: finding which pieces it is
#
# The directory says how many packs a recording holds, where in its own session it starts,
# and (usually) how long it is.  Those are strong constraints but not coordinates, so the
# tool enumerates every path through the graph that satisfies them.  Constraints are
# applied strongest first, and an answer is trusted only when the enumeration finished: a
# single path from a search that was cut short is not an answer.
#
#   start    a recording that begins at pack 0 with the time stamp every recording of its
#            rate class begins with started at its session's very first pack, and the pool
#            still holds those packs -- so only those packs may start the walk
#   window   the declared duration is the clock's own span, so a path that has already run
#            past it can never finish
#   break    a recording whose declared last pack is the last pack of its stretch stops at
#            a clock break; that is not true of starts, where recordings begin mid-block
#   size     the exact pack count, which every rule always applies
# ---------------------------------------------------------------------------------------
RULE_LABELS = {
    'start+window+break': 'session start, declared duration, ends at a clock break',
    'start+window': 'session start, declared duration',
    'start+break': 'session start, ends at a clock break',
    'start': 'session start',
    'window+break': 'declared duration, ends at a clock break',
    'window': 'declared duration',
    'break': 'ends at a clock break',
    'size only': 'exact pack count only',
}


def rule_ladder(rec: dict, pinned_start: bool) -> list[tuple[str, bool, bool]]:
    """The constraints to try for one recording, strongest first.

    Every rung is a combination of the three things the disc states about a recording:
    where its session began, how long it is, and that it ends at a clock break.  The pack
    count is in every rung -- it is the one thing the disc states exactly.  A rung counts
    only if it enumerates completely, so the ladder is what stops a search that ran out of
    steam from being mistaken for an answer.
    """
    window = rec['window'] > 0
    rules = ([('window+break', True, True), ('window', True, False),
              ('break', False, True), ('size only', False, False)] if window
             else [('break', False, True), ('size only', False, False)])
    if pinned_start:
        rules = [('start+break', False, True), ('start', False, False)] + rules
    return rules


def walk_paths(nodes, succ, packs, p_start, p_end, cap, clock=None, window=None, tol=0,
               end_break=False, start_allow=None) -> tuple[list[list[int]], int, bool]:
    """Every path of exactly `packs` packs whose first pack is `p_start` and last is `p_end`.

    Both endpoints are positions *within a block*, so they say nothing about which block:
    the walk may begin at any stretch that contains that position and end at any stretch
    that contains the other.  Returns the paths, how many partial paths were examined, and
    whether the search had to stop early.
    """
    starts = [i for i, n in enumerate(nodes) if n['first'] <= p_start <= n['last']]
    if start_allow is not None:
        starts = [i for i in starts if i in start_allow]
    if clock is not None and window is not None:
        ends = np.unique(clock['end'])
        ends = ends[ends > 0]
        keep = []
        for i in starts:
            target = clock['start'][nodes[i]['rank']] + window
            a = int(np.searchsorted(ends, target - tol, 'left'))
            b = int(np.searchsorted(ends, target + tol, 'right'))
            if b > a:
                keep.append(i)
        starts = keep
    found, visits, seen, stack = [], 0, set(), []
    for i in starts:
        n = nodes[i]
        h0 = None if clock is None else int(clock['start'][n['rank']])
        if n['first'] <= p_end <= n['last'] and p_end - p_start + 1 == packs:
            found.append([i])
            continue
        got = n['last'] - p_start + 1
        if got < packs and (i, got) not in seen:
            seen.add((i, got))
            stack.append((i, got, [i], h0))
    while stack:
        cur, got, path, h0 = stack.pop()
        visits += 1
        if visits > cap:
            return found, visits, True
        for j in succ[cur]:
            if j in path:
                continue
            nj = nodes[j]
            if (nj['first'] <= p_end <= nj['last'] and got + p_end - nj['first'] + 1 == packs
                    and (not end_break or nj['last'] == p_end)):
                ok = True
                if window is not None and h0 is not None:
                    ok = abs(clock_delta(int(clock['end'][nj['rank']]), h0) - window) <= tol
                if ok:
                    found.append(path + [j])
            if window is not None and h0 is not None:
                if clock_delta(int(nodes[j]['tail_clock']), h0) > window + tol:
                    continue
            ngot = got + nj['packs']
            if ngot < packs:
                key = (j, ngot) if h0 is None else (j, ngot, h0)
                if key not in seen:
                    seen.add(key)
                    stack.append((j, ngot, path + [j], h0))
    return found, visits, False


def node_image_ranges(pool: dict, rank: int, lo: int, hi: int) -> list[tuple[int, int]]:
    """The bytes that hold packs [lo, hi) of one block, in the order they play.

    One range, because the pool lies flat: the recorder's own addressing cuts a pack at
    every block boundary, and reading the pool as the run of packs it physically is undoes
    that for free.  A reader that works block by block has to splice that pack back together
    and quietly loses it if it does not -- and a lost pack is invisible to a checksum of the
    block, which is why the check that catches it is a decoder, not a hash.
    """
    first = pool['offset'] + rank * pool['block'] + lo * PACK
    return [(first, (hi - lo) * PACK)] if hi > lo else []


def clip_path(nodes, path, p_start: int, p_end: int) -> list[tuple[int, int, int]]:
    """The (block, first pack, one past last pack) pieces a recording occupies."""
    out = []
    for k, i in enumerate(path):
        n = nodes[i]
        lo = p_start if k == 0 else n['first']
        hi = p_end + 1 if k == len(path) - 1 else n['last'] + 1
        if hi > lo:
            out.append((n['rank'], lo, hi))
    return out


def intersect_paths(clipped: list[list[tuple[int, int, int]]]) -> list[tuple[int, int, int]]:
    """The pieces every candidate contains.

    One of the candidates *is* the recording, so anything present in all of them belongs to
    the recording whichever turns out to be right.  A block appears at most once per
    candidate, so intersecting block by block and narrowing the pack range is exact.  The
    order the surviving pieces are written in comes from the first candidate and is not
    itself proved -- the report says so.
    """
    common = None
    for rng in clipped:
        cur = {r: (lo, hi) for r, lo, hi in rng}
        if common is None:
            common = cur
            continue
        for r in list(common):
            if r not in cur:
                del common[r]
                continue
            lo, hi = max(common[r][0], cur[r][0]), min(common[r][1], cur[r][1])
            common[r] = (lo, hi) if hi > lo else None
            if common[r] is None:
                del common[r]
    order = [r for r, _lo, _hi in clipped[0]] if clipped else []
    out = [(r, common[r][0], common[r][1]) for r in order if r in common]
    out += [(r, v[0], v[1]) for r, v in sorted(common.items()) if r not in order]
    return out


def resolve_recordings(nodes, succ, recordings, survey, anchors, cfg,
                       prog: Progress | None = None) -> dict[int, dict]:
    """Work out, for every recording, which pieces of the pool it is and how sure we are.

    This is the one step of a pre-scan whose time cannot be predicted from the size of the
    disc: a recording lying in an unbranched stretch of the pool is settled in a thousandth
    of a second, and one that several others were recorded across takes seconds, because the
    only honest answer is to look at every placement that fits and report what all of them
    hold.  Where a search takes more than a few seconds, `prog` says which recording it is,
    so that a wait has a reason attached to it.
    """
    origin_nodes = set()
    origin_ranks = set(survey.origin_ranks)
    for i, n in enumerate(nodes):
        if n['first'] == 0 and n['rank'] in origin_ranks:
            origin_nodes.add(i)
    out: dict[int, dict] = {}
    for k, rec in enumerate(recordings):
        started = time.time()
        packs = rec['packs']
        p_start = rec['start_packs'] % PACKS_PER_BLOCK
        p_end = (rec['start_packs'] + packs - 1) % PACKS_PER_BLOCK
        window = rec['window']
        clock = None
        if window > 0 and k in survey.need:
            row = survey.need.index(k)
            clock = {'start': survey.clock_at_start[row], 'end': survey.clock_at_end[row]}
        pinned_start = (rec['start_packs'] == 0 and rec['first_pts'] in ORIGIN_PTS
                        and bool(origin_nodes))
        allow = origin_nodes if pinned_start else None
        rec_anchors = anchors.get(rec['index'], [])
        tried, best_anchored, best_any = [], None, None
        for name, use_window, end_break in rule_ladder(rec, pinned_start):
            paths, visits, cut = walk_paths(
                nodes, succ, packs, p_start, p_end, cfg['cap'], clock,
                window if (use_window and window > 0) else None, cfg['tol'], end_break,
                start_allow=(allow if name.startswith('start') else None))
            pinned = None
            if rec_anchors:
                pinned = [q for q in paths
                          if (nodes[q[-1]]['rank'], nodes[q[-1]]['last']) in rec_anchors]
            tried.append({'rule': name, 'paths': len(paths), 'complete': not cut,
                          'visits': visits, 'anchored': None if pinned is None else len(pinned)})
            if paths and best_any is None:
                best_any = (name, paths, cut, False)
            if pinned and (best_anchored is None or len(pinned) < len(best_anchored[1])):
                best_anchored = (name + ' + physical end', pinned, cut, True)
            chosen = pinned if rec_anchors else paths
            if chosen and not cut and (len(chosen) == 1 or not rec_anchors):
                break
        if prog is not None:
            if time.time() - started > 3.0:
                prog.note(f"  {(rec['title'] or '<no title>')[:28]:<28} "
                          f"{packs:>9,} packs: {sum(t['visits'] for t in tried):>10,} places "
                          f"examined")
            prog.advance()
        best = best_anchored or best_any
        if best is None:
            out[rec['index']] = {'verdict': 'conflicting', 'rule': '', 'candidates': 0,
                                 'exported_packs': 0, 'ranges': [], 'tried': tried,
                                 'anchors': len(rec_anchors),
                                 'warnings': ['the disc\'s own numbers disagree: no set of '
                                              'contiguous pieces of the pool has this '
                                              'recording\'s length, endpoints and time span']}
            continue
        rule, paths, cut, pinned = best
        verdict = ('complete' if len(paths) == 1 and not cut else
                   'partial' if len(paths) > 1 and not cut else
                   'unresolved' if cut else 'conflicting')
        if verdict == 'complete':
            pieces = clip_path(nodes, paths[0], p_start, p_end)
        elif verdict == 'partial':
            pieces = intersect_paths([clip_path(nodes, p, p_start, p_end)
                                      for p in paths[:cfg['max_ambiguous']]])
        else:
            pieces = []
        got = sum(hi - lo for _r, lo, hi in pieces)
        if verdict == 'complete' and got != packs:
            verdict, pieces, got = 'conflicting', [], 0
        warnings = []
        if verdict == 'partial':
            warnings.append(f"the bytes every one of {min(len(paths), cfg['max_ambiguous'])} "
                            f"candidate paths holds; {packs - got:,} packs are not claimed "
                            f"and piece order is taken from one candidate, not proven")
        if verdict == 'unresolved':
            warnings.append('the search reached its limit, so the list of candidates is not '
                            'final and even a common core would not be sound: nothing written')
        out[rec['index']] = {'verdict': verdict, 'rule': rule, 'candidates': len(paths),
                             'exported_packs': got, 'pieces': pieces,
                             'ranges': [list(x) for r, lo, hi in pieces
                                        for x in node_image_ranges(survey.pool, r, lo, hi)],
                             'tried': tried, 'anchors': len(rec_anchors),
                             'pinned': bool(pinned), 'sample_alternatives':
                             [[nodes[i]['rank'] for i in p] for p in paths[1:4]],
                             'warnings': warnings}
    _add_shared_claims(recordings, out)
    return out


def _add_shared_claims(recordings: list[dict], analysis: dict[int, dict]) -> None:
    """Note where two recordings end up claiming the same packs.

    This is not a bug in the tool: on a disc where several recordings were made of the same
    broadcast, or where one recording\'s candidates all pass through one stretch of pool,
    two entries legitimately point at the same bytes.  It belongs in the report because it
    tells you that at most one of those claims can be a separate recording.
    """
    by_block: dict[int, list[tuple[int, int, int]]] = {}
    for rec in recordings:
        for r, lo, hi in analysis[rec['index']].get('pieces', []):
            by_block.setdefault(r, []).append((rec['index'], lo, hi))
    shared: dict[int, set[int]] = {rec['index']: set() for rec in recordings}
    for pieces in by_block.values():
        for a in range(len(pieces)):
            for b in range(a + 1, len(pieces)):
                if pieces[a][1] < pieces[b][2] and pieces[b][1] < pieces[a][2]:
                    shared[pieces[a][0]].add(pieces[b][0])
                    shared[pieces[b][0]].add(pieces[a][0])
    for rec in recordings:
        analysis[rec['index']]['shared_with'] = sorted(shared[rec['index']])
# ---------------------------------------------------------------------------------------
# the pre-scan index: what the disc says, written down once
# ---------------------------------------------------------------------------------------
def build_index(src: Source, discovered: dict, survey: 'Survey', analysis: dict[int, dict],
                anchors: dict[int, list], cfg: dict, anchor_notes: list | None = None) -> dict:
    """Assemble everything a later run needs, so nothing has to be re-derived."""
    recs = []
    for rec in discovered['recordings']:
        a = analysis.get(rec['index'], {})
        recs.append({
            'index': rec['index'], 'table_offset': rec['table_offset'], 'slot': rec['slot'],
            'title': rec['title'], 'state': rec['state'], 'recorded': rec['recorded'],
            'input': rec.get('input'),
            'packs': rec['packs'], 'start_packs': rec['start_packs'],
            'p_start': rec['p_start'], 'p_end': rec['p_end'], 'seconds': rec['seconds'],
            'class': rec['class'], 'first_pts': rec['first_pts'], 'last_pts': rec['last_pts'],
            'resolution': {
                'verdict': a.get('verdict', 'unresolved'), 'rule': a.get('rule', ''),
                'candidates': a.get('candidates', 0),
                'exported_packs': a.get('exported_packs', 0),
                'pieces': [list(x) for x in a.get('pieces', [])],
                'ranges': a.get('ranges', []),
                'shared_with': a.get('shared_with', []),
                'sample_alternatives': a.get('sample_alternatives', []),
                'anchors': a.get('anchors', 0), 'tried': a.get('tried', []),
                'warnings': a.get('warnings', [])},
        })
    pool = survey.pool
    return {
        'version': INDEX_VERSION,
        'generator': f'eltax_hdd_exporter {VERSION}',
        'created_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'source': src.fingerprint(),
        'geometry': {
            'header_offset': discovered['header']['offset'],
            'header_label': HEADER_LABEL.decode(),
            'directory_capacity': discovered['header']['capacity'],
            'table_offset': discovered['table_offset'],
            'toc_offset': discovered['toc_offset'],
            'live_slots': discovered['header']['live_slots'],
            'pool': {k: pool[k] for k in ('offset', 'block', 'packs_per_block', 'blocks',
                                          'packs', 'bytes', 'start', 'end', 'tail_packs')},
            'pack': PACK,
            'clock': {'ticks_per_second': CLOCK_TICKS, 'bits': 33,
                      'session_origin_clock': 0, 'origin_time_stamps': ORIGIN_PTS},
        },
        'analysis': {
            'cap': cfg['cap'], 'tolerance_ticks': cfg['tol'],
            'step_band': list(survey.band), 'derived_step_band': list(survey.derived_band),
            'steps_outside_band': survey.band_outside,
            'audio_frame_bytes': survey.audio_frame,
            'rules_tried': list(RULE_LABELS),
            'rule_meaning': RULE_LABELS,
            'classes': survey.classes,
        },
        'blocks': survey.blocks,
        'nodes': survey.nodes,
        'seams': [[int(j) for j in outs] for outs in survey.seams],
        'session_origin_blocks': survey.origin_ranks,
        'end_anchors': [{'recording': i, 'block': r, 'last_pack': p}
                        for i, pairs in sorted(anchors.items()) for r, p in pairs],
        'end_anchor_observations': anchor_notes or [],
        'recordings': recs,
        'caveats': caveats(discovered['recordings'], analysis) + scan_notes(survey),
        'scan_notes': scan_notes(survey),
    }


def caveats(recs: list[dict], analysis: dict[int, dict]) -> list[str]:
    """What the disc could not decide about a given set of recordings, in prose.

    `recs` is any list of recordings -- every one on the disc, or the handful in one export --
    and `analysis` maps each one's index to its verdict.  Keeping this a function of rows rather
    than of the whole scan is what lets an export say only what is true of what it wrote.
    """
    out = []
    counts = {}
    for rec in recs:
        verdict = analysis.get(rec['index'], {}).get('verdict', 'unresolved')
        counts[verdict] = counts.get(verdict, 0) + 1
    if counts.get('partial'):
        out.append(
            f"{counts['partial']} recordings are only partly located.  For such a recording "
            f"the candidate placements of its data agree on some pieces and disagree on "
            f"others; what is written is the pieces every candidate agrees on.  Those bytes "
            f"are the recording's whichever candidate turns out to be right, but the "
            f"recording is not complete, and the order of the pieces is taken from one "
            f"candidate and is not proved.")
    empty = [r for r in recs
             if analysis.get(r['index'], {}).get('verdict') == 'partial'
             and not analysis.get(r['index'], {}).get('exported_packs', 0)
             and not r.get('bytes')]
    if empty:
        out.append(
            f"{len(empty)} of those have candidates but no single pack that all of them "
            f"hold, so nothing could be claimed for them yet and no file was written.  "
            f"Listing with --detail shows what their candidates were, and re-running the "
            f"pre-scan with a larger --cap or with --no-audio-grid changes what their "
            f"candidates are.")
    if counts.get('conflicting'):
        out.append(
            f"{counts['conflicting']} recordings have entries that contradict the pool: no "
            f"set of pieces matches the length, endpoints and time span the directory "
            f"declares.  Nothing is written for them.")
    if counts.get('unresolved'):
        out.append(
            f"{counts['unresolved']} recordings could not be settled within the search "
            f"limit; raise --cap to try harder.  Nothing is written for them.")
    shared = {r['index'] for r in recs if analysis.get(r['index'], {}).get('shared_with')}
    if shared:
        out.append(
            f"{len(shared)} recordings claim bytes that another recording also claims.  On "
            f"a disc where several copies of the same programme were made, or where one "
            f"recording's candidates all cross one stretch of pool, that is expected; at "
            f"most one of any such pair can be a separate recording, and the disc does not "
            f"say which.")
    if any(r['state'] == 'no entry' for r in recs):
        out.append(
            f"{sum(1 for r in recs if r['state'] == 'no entry')} recordings have no title "
            f"directory entry left, so they are listed by their size and time stamps only.  "
            f"Their data is recovered like any other; only their name is gone.")
    return out


def scan_notes(survey: 'Survey') -> list[str]:
    """What the pre-scan noticed about the disc as a whole, whatever it says about any
    one recording: a step band that did not fit, blocks that could not be read."""
    out = []
    if survey.band_outside:
        out.append(
            f"{survey.band_outside} clock steps fall outside the pack-step band "
            f"{survey.band[0]}..{survey.band[1]} ticks this run assumed; the band this disc "
            f"actually shows is {survey.derived_band[0]}..{survey.derived_band[1]}.  If the "
            f"two differ, re-run the pre-scan with --step-band set to the observed range.")
    if survey.read_warnings:
        out.append(f"{survey.read_warnings} pool blocks could not be read and were skipped.")
    return out


def write_index(path: str, index: dict, compress: bool = False) -> None:
    """Write the analysis index, plain or compressed, and say how big it came out."""
    text = json.dumps(index, indent=1)
    packed = compress or path.endswith('.gz')
    target = path if path.endswith('.gz') else path + '.gz' if packed else path
    if packed:
        atomic_write(target, gzip.compress(text.encode(), 6))
    else:
        atomic_write_text(target, text)
    print(f"  index: {target} ({human_bytes(os.path.getsize(target))}, from "
          f"{human_bytes(len(text))} of text)")


def read_index(path: str) -> dict:
    """An analysis index written by --pre-scan, from a file, a pipe, or either compressed.

    Compression is detected from the bytes rather than the name, so a compressed index works
    whether it ends in `.gz`, comes down a pipe, or has been renamed.

    Anything wrong with it is said plainly, because the usual causes are ordinary: the file
    is not there, it is not an index at all, or it was written by another version of this
    tool, whose numbers would mean something else.
    """
    try:
        if path == '-':
            blob = sys.stdin.buffer.read()
        else:
            with open(path, 'rb') as fh:
                blob = fh.read()
    except OSError as exc:
        raise UserError(f"cannot read the index {path}: {exc.strerror}", code=2) from exc
    if blob[:2] == b'\x1f\x8b':
        try:
            blob = gzip.decompress(blob)
        except (OSError, EOFError) as exc:
            raise UserError(f"{path} is not a complete compressed file: it ends part-way "
                            f"through.  Was the pre-scan interrupted while writing it?",
                            code=2) from exc
    text = blob.decode('utf-8', 'replace')
    try:
        index = json.loads(text)
    except ValueError as exc:
        raise UserError(f"{path} is not an index this tool can read: {exc}.  Either it is not "
                        f"an index written by --pre-scan at all, or it stops part-way through "
                        f"-- a pre-scan writes its index only once, when it is finished, so a "
                        f"cut-off file means the scan was interrupted",
                        code=2) from exc
    if not isinstance(index, dict) or 'recordings' not in index:
        raise UserError(f"{path} holds no list of recordings, so it is not an index written "
                        f"by --pre-scan", code=2)
    if index.get('version') != INDEX_VERSION:
        raise UserError(f"{path} is index version {index.get('version')}; this tool writes "
                        f"version {INDEX_VERSION}.  Re-run the pre-scan with this version.",
                        code=2)
    return index


def check_index_source(index: dict, src: Source, writing: bool) -> None:
    """Refuse to take bytes from a different disc than the analysis was made for."""
    want = index.get('source', {})
    mine = src.fingerprint()
    if (want.get('sha256_samples') == mine['sha256_samples']
            and want.get('size') == mine['size']):
        return
    if want.get('size') != mine['size']:
        detail = (f"the index was made from a source of {want.get('size'):,} bytes, "
                  f"{src.path} has {mine['size']:,}")
    else:
        detail = (f"the contents of {src.path} differ where the index sampled them, so this "
                  f"is not the source the index was made from (same size: "
                  f"{mine['size']:,} bytes)")
    if writing:
        raise UserError(f"refusing to export: {detail}.\n"
                        f"  Re-run the pre-scan against this source: "
                        f"eltax_hdd_exporter.py -s NEW.json {src.path}", code=2)
    print(f"  warning: {detail}\n"
          f"           the listing below is what the index says, not what this source holds")


# ---------------------------------------------------------------------------------------
# writing recordings
# ---------------------------------------------------------------------------------------
def stamp_prefix(rec: dict) -> str:
    """The start of a file's name: when the recording was made, sortable and safe as a name.

    The disc's own date and time, written most significant first so that a directory sorted
    by name is a directory sorted by recording time: `2011-06-24_2015`.  A recording whose
    title directory entry is gone, or whose stored date cannot be a date, gets `undated`,
    which sorts after every real date instead of among them.
    """
    stamp = rec.get('recorded')
    if not stamp:
        return 'undated'
    return stamp.replace(' ', '_').replace(':', '')


def safe_title(title: str | None) -> str:
    text = title or 'untitled'
    text = ''.join(ch if ch.isalnum() or ch in ' .-_+' else '_' for ch in text)
    text = re.sub(r'[\s_.]{2,}', '_', text).strip(' .-_')
    return text[:48] or 'untitled'


def copy_ranges(src: Source, ranges: list[list[int]], sink, digest=None) -> int:
    """Copy several ranges into `sink` in order, hashing as they go, and return the total.

    A recording's data is read in pieces because the pieces of it are not next to one
    another on the disc.  This never holds more than a few megabytes at a time, which
    matters: a feature film on these discs is several gigabytes, and a tool that gathered
    that in memory before writing it would fail on the largest recordings on the smallest
    machines, which is usually the combination in question.
    """
    total = 0
    for off, length in ranges:
        left = length
        while left:
            want = min(left, 1 << 22)
            chunk = src.read(off + (length - left), want)
            if len(chunk) != want:
                raise UserError(f"source ended early at {off + length - left:,}: wanted "
                                f"{want:,} bytes, got {len(chunk):,}.  Is the image "
                                f"truncated, or the device unreadable there?", code=1)
            sink.write(chunk)
            if digest is not None:
                digest.update(chunk)
            total += len(chunk)
            left -= want
    return total


def check_pack_grid(path: str) -> tuple[int, int]:
    """Count 2,048-byte slots in a written file and how many begin with a pack start code."""
    packs = sync = 0
    with open(path, 'rb') as fh:
        carry = b''
        while True:
            block = carry + fh.read(1 << 24)
            if not block:
                break
            n = len(block) - len(block) % PACK
            carry = block[n:]
            for i in range(0, n, PACK):
                packs += 1
                if block[i:i + 4] == PACK_START_CODE:
                    sync += 1
    return packs, sync


def select_recordings(index: dict, args) -> list[dict]:
    """Which recordings a command acts on: the ones named, or the ones in scope."""
    recs = index['recordings']
    if args.export:
        wanted = []
        for token in args.export:
            for part in str(token).split(','):
                part = part.strip()
                if not part:
                    continue
                found = None
                if part.lower().startswith('0x'):
                    found = [r for r in recs if r['table_offset'] == int(part, 16)]
                else:
                    try:
                        found = [r for r in recs if r['index'] == int(part)]
                    except ValueError:
                        found = [r for r in recs
                                 if (r['title'] or '').lower() == part.lower()]
                if not found:
                    raise UserError(f"no recording {part} in the index; list them with -l "
                                    f"(the numbers there are what -x takes)", code=2)
                wanted.extend(found)
        return wanted
    scope = args.scope
    if scope == 'live':
        return [r for r in recs if r['state'] == 'live']
    if scope == 'listed':
        return [r for r in recs if r['state'] in ('live', 'deleted')]
    return recs


def export_recordings(src: Source, index: dict, args, selected: list[dict]) -> dict:
    out_dir = args.output
    os.makedirs(out_dir, exist_ok=True)
    todo = [r for r in selected if r['resolution']['exported_packs'] > 0]
    skipped = [r for r in selected if r['resolution']['exported_packs'] == 0]
    need = sum(r['resolution']['exported_packs'] for r in todo) * PACK
    free = shutil.disk_usage(out_dir).free
    if need > free:
        raise UserError(f"the {len(todo)} recordings selected need "
                        f"{human_bytes(need)} and {out_dir} has only {human_bytes(free)} "
                        f"free.\n  Choose fewer (--scope live, or -x with fewer indexes), "
                        f"or point -o somewhere with room.", code=2)

    prog = ByteProgress('exporting', need, args.progress, args.quiet)
    by_hash: dict[str, str] = {}
    entries, problems = [], []
    for rec in todo:
        res = rec['resolution']
        name = (f"{stamp_prefix(rec)}_{rec['index']:02d}_{safe_title(rec['title'])}_"
                f"{res['exported_packs']}packs_{res['verdict']}.mpg")
        final = os.path.join(out_dir, name)
        tmp = final + '.part'
        hasher = hashlib.sha256()
        with open(tmp, 'wb') as fh:
            copy_ranges(src, res['ranges'], fh, hasher)
        digest = hasher.hexdigest()
        duplicate_of = by_hash.get(digest)
        if duplicate_of:
            os.remove(tmp)
            if args.same_content == 'skip':
                action = 'not written again: identical to ' + os.path.basename(duplicate_of)
            elif args.same_content == 'link':
                try:
                    os.link(duplicate_of, final)
                    action = 'shares its bytes with ' + os.path.basename(duplicate_of)
                except OSError:
                    with open(tmp, 'wb') as fh:
                        copy_ranges(src, res['ranges'], fh)
                    shutil.move(tmp, final)
                    action = ('a separate copy: identical to %s, and this filesystem does '
                              'not allow links' % os.path.basename(duplicate_of))
            else:
                with open(tmp, 'wb') as fh:
                    copy_ranges(src, res['ranges'], fh)
                shutil.move(tmp, final)
                action = 'a separate copy: identical to ' + os.path.basename(duplicate_of)
        else:
            by_hash[digest] = final
            shutil.move(tmp, final)
            action = ''
        size = os.path.getsize(final) if os.path.exists(final) else 0
        packs, sync = check_pack_grid(final) if size else (0, 0)
        if packs * PACK != size or sync != packs:
            problems.append(f"{name}: {sync:,} of {packs:,} slots begin a pack")
        entry = {'file': name, 'written': bool(size), 'index': rec['index'],
                 'title': rec['title'],
                 'state': rec['state'], 'recorded': rec['recorded'],
                 'input': rec.get('input'),
                 'class': rec['class'], 'verdict': res['verdict'], 'rule': res['rule'],
                 'candidates': res['candidates'],
                 'declared_packs': rec['packs'], 'declared_seconds': round(rec['seconds'], 3),
                 'exported_packs': res['exported_packs'], 'bytes': size,
                 'coverage_percent': round(100.0 * res['exported_packs'] / max(rec['packs'], 1), 2),
                 'sha256': digest, 'pack_grid_ok': packs * PACK == size and sync == packs,
                 'shared_with': res['shared_with'], 'ranges': res['ranges'],
                 'duplicate_of': os.path.basename(duplicate_of) if duplicate_of else None,
                 'warnings': res['warnings']}
        if args.stream_map:
            entry['playable_file'] = write_stream_map(final, name)
        if args.decode_check:
            entry['decode'] = decode_check(final, rec['seconds'], args.ffmpeg)
        entries.append(entry)
        if not args.quiet:
            prog.advance(size)
            prog.note(f"  {rec['index']:>3}  {name[:52]:<52} "
                      f"{entry['coverage_percent']:5.1f} %  {res['verdict']}"
                      + (f"   [{action}]" if action else ''))
    prog.done()

    summary = {'source': src.path, 'output': os.path.abspath(out_dir),
               'index_analysis': index.get('created_utc'), 'files': entries,
               'nothing_to_write': [
                   {'index': r['index'], 'title': r['title'], 'state': r['state'],
                    'recorded': r['recorded'], 'input': r.get('input'),
                    'declared_packs': r['packs'], 'bytes': 0,
                    'verdict': r['resolution']['verdict'],
                    'candidates': r['resolution']['candidates'],
                    'warnings': r['resolution']['warnings']} for r in skipped],
               'problems': problems}
    write_outputs(summary, index, args)
    return summary


def write_outputs(summary: dict, index: dict, args) -> None:
    out_dir = args.output
    atomic_write_text(os.path.join(out_dir, 'manifest.json'), json.dumps(summary, indent=1))
    with open(os.path.join(out_dir, 'provenance.tsv'), 'w', newline='', encoding='utf-8') as fh:
        w = csv.writer(fh, delimiter='\t')
        w.writerow(['index', 'title', 'state', 'recorded', 'input', 'verdict', 'rule',
                    'declared_packs', 'exported_packs', 'coverage_percent', 'declared_seconds',
                    'file', 'sha256', 'also_written_as', 'shares_bytes_with'])
        for e in summary['files']:
            w.writerow([e['index'], e['title'], e['state'], e['recorded'] or '',
                        e.get('input') or '', e['verdict'],
                        e['rule'], e['declared_packs'], e['exported_packs'],
                        e['coverage_percent'], e['declared_seconds'],
                        e['file'] if e.get('written', True) else '',
                        e['sha256'],
                        e['duplicate_of'] or '', ','.join(map(str, e['shared_with']))])
        for s in summary['nothing_to_write']:
            w.writerow([s['index'], s['title'], s.get('state', ''), s.get('recorded') or '',
                        s.get('input') or '',
                        s['verdict'], '', s.get('declared_packs', 0), 0, 0, '', '', '',
                        '', ''])
    atomic_write_text(os.path.join(out_dir, 'report.txt'), render_report(summary, index))


def render_report(summary: dict, index: dict) -> str:
    geo = index['geometry']
    pool = geo['pool']
    files = summary['files']
    lines = [f"eltax_hdd_exporter {VERSION}  {time.strftime('%Y-%m-%d %H:%M')}",
             f"source   {summary['source']}",
             f"output   {summary['output']}",
             f"pre-scan {summary['index_analysis']} made by {index['generator']}",
             '',
             f"pool: {pool['blocks']:,} blocks of {human_bytes(pool['block'])} at "
             f"{pool['offset']:,}, holding {human_bytes(pool['bytes'])}",
             f"      a flat run of {PACK}-byte packs, {pool['packs_per_block']:,} to a block, "
             f"and the recorder filled it {pool['blocks']:,} blocks at a time"]
    for name, info in (index['analysis'].get('classes') or {}).items():
        lines.append(f"      rate class {name}: {info['ticks_per_pack']} clock ticks per pack, "
                     f"{info['seconds_per_block']} s per block, {info['blocks']:,} blocks")
    lines += ['', f"    {'IDX':>3}  {'STATE':<8}  {'RECORDED':<16}  {'TITLE':<22}  "
                  f"{'DECLARED':>10}  {'RECOVERED':>10}  {'%':>5}  VERDICT      RULE",
               '    ' + '-' * 108]
    for e in files:
        recovered = e['bytes'] or e['exported_packs'] * PACK
        lines.append(f"    {e['index']:>3}  {e['state']:<8}  {e['recorded'] or '-':<16}  "
                     f"{(e['title'] or '-')[:22]:<22}  "
                     f"{human_bytes(e['declared_packs'] * PACK):>10}  "
                     f"{human_bytes(recovered):>10}  {e['coverage_percent']:5.1f}  "
                     f"{e['verdict']:<11}  {e['rule'] or '-'}")
    for s in summary['nothing_to_write']:
        lines.append(f"    {s['index']:>3}  {s.get('state', '-'):<8}  "
                     f"{(s['title'] or '-')[:24]:<24}  "
                     f"{human_bytes(s.get('declared_packs', 0) * PACK):>10}  "
                     f"{'nothing':>10}      -  {s['verdict']}")
    got = sum(e['bytes'] for e in files if e.get('written', True))
    uniq = sum(e['bytes'] for e in files
               if e.get('written', True) and not e['duplicate_of'])
    not_written = [e for e in files if not e.get('written', True)]
    declared_all = sum(e['declared_packs'] for e in files) * PACK + sum(
        s.get('declared_packs', 0) * PACK for s in summary['nothing_to_write'])
    lines += ['', f"    {len(files) - len(not_written)} files written: {human_bytes(got)} "
                  f"({human_bytes(uniq)} of distinct content), which is "
                  f"{100.0 * got / max(declared_all, 1):.1f} % of the "
                  f"{human_bytes(declared_all)} the directory declares for the "
                  f"{len(files) + len(summary['nothing_to_write'])} recordings this run "
                  f"worked on"]
    if got != uniq:
        lines.append(f"    {human_bytes(got - uniq)} of that is a second copy of bytes already "
                     f"written under another recording; see provenance.tsv")
    if not_written:
        lines.append(f"    {len(not_written)} "
                     f"{'recording' if len(not_written) == 1 else 'recordings'} recovered bytes "
                     f"identical to {'another' if len(not_written) == 1 else 'others'} and "
                     f"{'was' if len(not_written) == 1 else 'were'} left as a note in this "
                     f"report rather than written again:")
        lines += [f"      {e['index']:>3}  {(e['title'] or '-')[:30]:<30}  the same bytes as "
                  f"{e['duplicate_of']}" for e in not_written]
    if summary['nothing_to_write']:
        lines.append(f"    {len(summary['nothing_to_write'])} recordings in the selection "
                     f"could not be written at all: their candidates, or the disc's own "
                     f"numbers, left no pack the tool could claim.  They are the rows "
                     f"reading `nothing` below")
    if summary['problems']:
        lines += ['', '    PROBLEMS'] + [f"      {p}" for p in summary['problems']]
    rows = files + summary['nothing_to_write']
    notes = caveats(rows, {r['index']: r for r in rows}) + index.get('scan_notes', [])
    if notes:
        lines += ['', '    WHAT THE DISC COULD NOT DECIDE']
        lines += [f"      {c}" for c in notes]
    lines += ['', '    Verdicts:',
              '      complete    one placement of the data fits everything the disc says']
    if any(e['verdict'] == 'partial' for e in files):
        lines.append('      partial     the bytes every candidate placement agrees on: correct '
                     'as far as\n                    it goes, but not the whole recording')
    lines += ['      conflicting the directory\'s own numbers contradict the pool',
              '      unresolved  the search limit was reached; raise --cap and re-scan',
              '',
              f"    Check the result against the source at any time:\n"
              f"      eltax_hdd_exporter.py -i INDEX --verify -o {summary['output']} SOURCE"]
    return '\n'.join(lines) + '\n'


# ---------------------------------------------------------------------------------------
# optional extras: a header for stubborn players, and counting the frames back
# ---------------------------------------------------------------------------------------
def _crc32_mpeg2(data: bytes) -> int:
    """The CRC-32 MPEG-2 systems uses: polynomial 0x04C11DB7, no reflection."""
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            high = crc & 0x80000000
            crc = (crc << 1) & 0xFFFFFFFF
            if high:
                crc ^= 0x04C11DB7
    return crc


def program_stream_map(streams: tuple[tuple[int, int], ...] =
                       ((0x02, 0xE0), (0x03, 0xC0))) -> bytes:
    """A program stream map: which elementary streams a program stream file contains.

    The recorder wrote none, so players have to guess by scanning.  A short map at the
    front of a copy of the file saves them the trouble without touching the recovered
    bytes.  `streams` is (stream type, stream id) pairs: MPEG-2 video is type 0x02 on id
    0xE0, MPEG-1 Layer II audio is type 0x03 on id 0xC0.
    """
    body = bytearray()
    body += b'\xe1\xff'                                   # current/next, version, reserved
    body += struct.pack('>H', 0)                          # program stream info length
    body += struct.pack('>H', 8 * len(streams))           # elementary stream map length
    for stype, sid in streams:
        body += bytes([stype, sid]) + struct.pack('>H', 0)
    body += struct.pack('>I', _crc32_mpeg2(bytes(b'\xbc') + bytes(body)))
    return b'\x00\x00\x01\xbc' + struct.pack('>H', len(body)) + bytes(body)


def pack_header_stub() -> bytes:
    """A minimal pack header to open a file that is otherwise only a map."""
    return (b'\x00\x00\x01\xba'
            + bytes([0x44, 0x44, 0x00, 0x00, 0x00, 0x00, 0x0B, 0xD8, 0x07, 0xFE]))


def write_stream_map(path: str, name: str) -> str:
    """Write a copy of a recording that opens in players which insist on a program map."""
    out = path[:-4] + '.playable.mpg' if path.endswith('.mpg') else path + '.playable.mpg'
    tmp = out + '.part'
    prefix = pack_header_stub() + program_stream_map()
    with open(tmp, 'wb') as dst, open(path, 'rb') as src:
        dst.write(prefix)
        for chunk in iter(lambda: src.read(1 << 22), b''):
            dst.write(chunk)
    os.replace(tmp, out)
    return os.path.basename(out)


def find_ffmpeg(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit if os.path.exists(explicit) else None
    found = shutil.which('ffmpeg')
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def decode_check(path: str, declared_seconds: float, ffmpeg: str | None = None) -> dict:
    """Count the pictures, and compare the seconds that with: a check from the payload side.

    It reads nothing from the directory, so a file whose length agrees with the declared
    duration is independent evidence that the pieces were put together right.
    """
    exe = find_ffmpeg(ffmpeg)
    if not exe:
        return {'available': False,
                'note': 'no ffmpeg found; install it or pass --ffmpeg PATH to count frames'}
    import subprocess
    proc = subprocess.Popen([exe, '-hide_banner', '-loglevel', 'info', '-i', path,
                             '-map', 'v:0', '-an', '-f', 'null', '-'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    frames, errors = 0, 0
    markers = ('corrupt decoded frame', 'damaged', 'conceal', 'Error while decoding',
               'invalid MCBPC', 'illegal')
    for line in proc.stderr:
        match = re.search(r'frame=\s*(\d+)', line)
        if match:
            frames = max(frames, int(match.group(1)))
        if any(m in line for m in markers):
            errors += 1
    proc.wait()
    # 25 pictures a second is what these recorder boards encode; the frame count divided by
    # it is the file's own duration, with no reference to anything the directory claims.
    seconds = frames / 25.0
    return {'available': True, 'frames': frames, 'seconds': round(seconds, 2),
            'declared_seconds': round(declared_seconds, 2),
            'ratio': round(seconds / declared_seconds, 4) if declared_seconds else None,
            'decode_errors': errors,
            'errors_per_1000_frames': round(1000.0 * errors / frames, 2) if frames else None}


# ---------------------------------------------------------------------------------------
# --verify: re-read what the index claims, from the source, and compare
# ---------------------------------------------------------------------------------------
def verify(src: Source, index: dict, args) -> int:
    """Prove the written files against the disc, without trusting this run.

    The manifest says which byte ranges each file was made of and what its hash is.  Both are
    tested here: the disc is re-read at those ranges and hashed, and the file on disk is hashed,
    so a file that has since been altered, and a manifest that ever named the wrong ranges, both
    show up.  With no manifest there is nothing to check against, so the index's own ranges are
    re-read and hashed for every recording that has them.
    """
    check_index_source(index, src, writing=True)
    manifest_path = os.path.join(args.output, 'manifest.json')
    if os.path.exists(manifest_path):
        with open(manifest_path, encoding='utf-8') as fh:
            all_entries = json.load(fh)['files']
        # A recording whose recovered bytes were identical to another's may have been left as a
        # note rather than a second file; there is nothing here to hash, and the file holding
        # those bytes is checked in its own right.
        entries = [e for e in all_entries if e.get('written', True)]
    else:
        entries = []
        print(f"  no manifest in {args.output}: checking the index's ranges against the disc, "
              f"with no files to compare")
    todo = [(e['file'], e['ranges'], e['sha256']) for e in entries] or [
        (None, r['resolution']['ranges'], None) for r in index['recordings']
        if r['resolution']['exported_packs']]
    prog = ByteProgress('re-reading', sum(length for _f, rr, _h in todo
                                          for _o, length in rr), args.progress, args.quiet)
    bad, bytes_checked = [], 0
    for name, ranges, wanted in todo:
        hasher = hashlib.sha256()
        with open(os.devnull, 'wb') as sink:
            n = copy_ranges(src, ranges, sink, hasher)
        bytes_checked += n
        prog.advance(n)
        digest = hasher.hexdigest()
        if wanted and wanted != digest:
            bad.append(f"{name}: the disc's bytes at the ranges the manifest names hash "
                       f"differently from what the manifest recorded")
        if name:
            path = os.path.join(args.output, name)
            if not os.path.exists(path):
                bad.append(f"{name}: missing from {args.output}")
            elif sha256_file(path) != digest:
                bad.append(f"{name}: its bytes are not the source's bytes any more")
    prog.done()
    print(f"  {human_bytes(bytes_checked)} re-read from {src.path} and hashed")
    if todo and todo[0][0]:
        print(f"  {len(todo) - len(bad)}/{len(todo)} files match the source and the manifest")
    for b in bad:
        print(f"  PROBLEM {b}")
    return 0 if not bad else 1


# ---------------------------------------------------------------------------------------
# the pre-scan itself
# ---------------------------------------------------------------------------------------
def pre_scan(src: Source, args) -> dict:
    print(f"reading {src.path} ({human_bytes(src.size)})")
    discovered = discover(src, args)
    pool = discovered['pool']
    if pool is None:
        raise UserError("a pre-scan needs the data pool: drop --no-pool", code=2)
    states = {}
    for rec in discovered['recordings']:
        states[rec['state']] = states.get(rec['state'], 0) + 1
    print(f"  directory: {len(discovered['recordings'])} recordings "
          f"({', '.join(f'{n} {k}' for k, n in sorted(states.items()))})")
    print(f"  pool: {pool['packs']:,} packs of {PACK} bytes in {pool['blocks']:,} blocks of "
          f"{human_bytes(pool['block'])} at {pool['offset']:,} ({human_bytes(pool['bytes'])})")

    cfg = _config(args)
    for rec in discovered['recordings']:
        rec['p_start'] = rec['start_packs'] % PACKS_PER_BLOCK
        rec['p_end'] = (rec['start_packs'] + rec['packs'] - 1) % PACKS_PER_BLOCK
    survey = Survey(pool, discovered['recordings'], cfg)
    prog = Progress('surveying the pool', survey.windows, args.progress, args.quiet,
                    unit='blocks')
    if args.jobs > 1:
        _survey_parallel(src, survey, pool, args, prog)
    else:
        for rank in range(survey.windows):
            survey.scan_block(src, rank)
            prog.advance()
    prog.done(f"  read {survey.windows:,} pool blocks, {pool['packs']:,} packs")
    survey.finish()
    print(f"  clock band this disc shows: {survey.derived_band[0]}..{survey.derived_band[1]} "
          f"ticks per pack (using {survey.band[0]}..{survey.band[1]})")
    for name, info in survey.classes.items():
        print(f"  rate class {name}: {info['seconds_per_block']} s per block, "
              f"{info['blocks']:,} blocks")
    print(f"  {len(survey.nodes)} clock-continuous pieces in {len(survey.blocks)} blocks")

    survey.seams = build_seams(survey.nodes, survey.band, survey.audio_frame, False)
    joins = sum(len(x) for x in survey.seams)
    if args.no_audio_grid:
        print(f"  {joins:,} joins the clock allows; the audio frame grid is switched off, so "
              f"nothing else was tested and there will be more candidates to choose from")
    else:
        survey.seams = [[j for j in outs
                         if audio_continues(survey.nodes[i], survey.nodes[j],
                                            survey.audio_frame)[0]]
                        for i, outs in enumerate(survey.seams)]
        kept = sum(len(x) for x in survey.seams)
        print(f"  {joins:,} joins the clock allows, {kept:,} of them also continuing the "
              f"audio frame grid ({100.0 * kept / joins if joins else 0:.0f} %).  That test "
              f"is what rules out most false joins")
        if joins and not kept:
            print(f"  note: a frame grid of {survey.audio_frame} bytes rejected every join, "
                  f"which is not what a correct frame size does.  Try --audio-frame with the "
                  f"size this disc's sound is written in, or --no-audio-grid to do without "
                  f"that test.")
    anchors, anchor_notes = physical_end_anchors(survey.nodes, discovered['recordings'],
                                                 survey.classes, pool)
    if anchors:
        print(f"  {len(anchors)} recordings have a physical end anchor: the disc shows the "
              f"stream stopping inside a block, at the exact pack the directory declares")
    prog = Progress('matching recordings to the pool', len(discovered['recordings']),
                    args.progress, args.quiet, unit='recordings')
    analysis = resolve_recordings(survey.nodes, survey.seams, discovered['recordings'],
                                  survey, anchors, cfg, prog)
    prog.done()
    index = build_index(src, discovered, survey, analysis, anchors, cfg, anchor_notes)
    counts = {}
    for rec in discovered['recordings']:
        verdict = analysis.get(rec['index'], {}).get('verdict', 'unresolved')
        counts[verdict] = counts.get(verdict, 0) + 1
    got = sum(a['exported_packs'] for a in analysis.values()) * PACK
    declared = sum(r['packs'] for r in discovered['recordings']) * PACK
    print(f"  {', '.join(f'{n} {k}' for k, n in sorted(counts.items()))}")
    print(f"  recoverable: {human_bytes(got)} of the {human_bytes(declared)} the directory "
          f"declares ({100.0 * got / max(declared, 1):.1f} %)")
    return index


def _survey_parallel(src: Source, survey: Survey, pool: dict, args, prog: Progress) -> None:
    """Read pool blocks on several threads: the pass is one long read, and reads queue."""
    from concurrent.futures import ThreadPoolExecutor
    def one(rank):
        survey.scan_block(src, rank)
        prog.advance()
    with ThreadPoolExecutor(max_workers=args.jobs) as pool_threads:
        for _ in pool_threads.map(one, range(survey.windows)):
            pass


def _config(args) -> dict:
    """The pre-scan's tuning.  Anything that costs time belongs here, so that the index
    records exactly how its answers were arrived at and a later run cannot quietly change
    the meaning of a verdict."""
    return {'cap': args.cap, 'tol': args.tol, 'max_ambiguous': MAX_AMBIGUOUS,
            'step_band': args.step_band, 'audio_frame': args.audio_frame,
            'use_audio_grid': not args.no_audio_grid}
# ---------------------------------------------------------------------------------------
# command line
# ---------------------------------------------------------------------------------------
EPILOGUE = """\
how it works, briefly:  the disc's directory names its recordings and says how long each
one is, but not where its data lies in the pool.  This tool recovers the locations by
following the stream's own clock, and the audio stream's frame grid, from piece to piece
until the declared length is reached.  Where the disc leaves more than one answer, the
tool says so rather than picking one: see the verdicts in the listing.

examples:
  eltax_hdd_exporter.py -s disc.json DISC                   one long read of the disc
  eltax_hdd_exporter.py -i disc.json -l                     what is on it, and how sure
  eltax_hdd_exporter.py -i disc.json -l --detail            ... and the alternatives, where
                                                            the disc left a choice
  eltax_hdd_exporter.py -i disc.json --all -o out DISC      everything recoverable
  eltax_hdd_exporter.py -i disc.json -x 3,7,12 -o out DISC  three of them
  eltax_hdd_exporter.py -i disc.json --verify -o out DISC   prove the files against the disc
"""


def positive_int(text: str) -> int:
    try:
        value = int(text, 0)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number")
    if value <= 0:
        raise argparse.ArgumentTypeError(f"{text!r} must be positive")
    return value


def tick_band(text: str) -> tuple[int, int]:
    try:
        lo, hi = text.split(':')
        lo, hi = int(lo, 0), int(hi, 0)
    except ValueError:
        raise argparse.ArgumentTypeError("expected LOW:HIGH, for example 146:6480")
    if not 0 < lo < hi:
        raise argparse.ArgumentTypeError(f"{text!r}: LOW must be positive and below HIGH")
    return lo, hi


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog='eltax_hdd_exporter.py',
        description=__doc__.split('\n')[1],
        epilog=EPILOGUE,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('source', nargs='?', metavar='IMAGE_OR_DEVICE',
                    help="the disc: an image file, a partition or a whole device; "
                         "always opened read-only")

    what = ap.add_argument_group('what to do')
    what.add_argument('-s', '--pre-scan', metavar='FILE',
                      help="read the source once and write an analysis index to FILE; "
                           "this is the only step that reads the whole disc")
    what.add_argument('-i', '--index', metavar='FILE',
                      help="use an analysis index written by --pre-scan ('-' for stdin)")
    what.add_argument('-l', '--list', action='store_true',
                      help="list the recordings with a number, their dates and the input "
                           "they came in on; with --index this also shows what can be "
                           "recovered of each, and needs no source")
    what.add_argument('-x', '--export', metavar='IDX[,IDX...]', action='append',
                      help="export the recordings with these numbers (or, given as 0x..., "
                           "at these recording-table offsets)")
    what.add_argument('--all', action='store_true',
                      help="export every recording on the disc (same as --scope all)")
    what.add_argument('--verify', action='store_true',
                      help="re-read the byte ranges the output's manifest names, hash "
                           "them, and compare with both the files on disk and the hashes "
                           "recorded there; with no manifest, re-reads the index's ranges")

    where = ap.add_argument_group('where to put things')
    where.add_argument('-o', '--output', metavar='DIR', default='eltax_export',
                       help="output directory (default: ./eltax_export)")
    where.add_argument('--same-content', choices=('link', 'copy', 'skip'), default='link',
                       help="what to do when two recordings' recovered bytes are identical: "
                            "share one file (default), write both, or list the second only")
    where.add_argument('--duplicates', action='store_true',
                       help="same as --same-content copy")
    where.add_argument('--stream-map', action='store_true',
                       help="also write FILE.playable.mpg beside each recording: its exact "
                            "bytes with a short table at the front naming the picture and "
                            "sound streams, which some players need and this recorder never "
                            "wrote")
    where.add_argument('--decode-check', action='store_true',
                       help="after writing, have ffmpeg decode each file and report how much "
                            "picture it finds and how many damaged frames it met; the only "
                            "check that reads the recovered bytes as video rather than as "
                            "bytes (needs ffmpeg: --ffmpeg PATH if it is not in PATH)")
    where.add_argument('--ffmpeg', metavar='PATH', default=None,
                       help="the ffmpeg executable for --decode-check")

    which = ap.add_argument_group('which recordings')
    which.add_argument('--scope', choices=('live', 'listed', 'all'), default='live',
                       help="live: the recordings the recorder's menu still showed "
                            "(default); listed: those plus ones it has forgotten; "
                            "all: everything, including entries it overwrote")
    which.add_argument('--live-only', action='store_true',
                       help="same as --scope live")
    which.add_argument('--scan-now', action='store_true',
                       help="if no index is given for a command that needs one, run the "
                            "pre-scan then and write it into the output directory")

    how = ap.add_argument_group('how to present it')
    how.add_argument('--detail', action='store_true',
                     help="with --list, add what the other candidate placements were for "
                          "each recording the disc could not settle, as runs of pool blocks")
    how.add_argument('--json', action='store_true',
                     help="machine-readable output instead of the tables: geometry, "
                          "analysis settings and every recording with its pieces and byte "
                          "ranges")
    how.add_argument('-q', '--quiet', action='store_true',
                     help="no progress, no commentary")
    how.add_argument('--progress', choices=('auto', 'always', 'never'), default='auto',
                     help="progress display (default: auto, meaning only on a terminal)")
    how.add_argument('--version', action='version', version=f'eltax_hdd_exporter {VERSION}')

    tuning = ap.add_argument_group('pre-scan tuning (only --pre-scan reads the disc, so '
                                   'these belong to it)')
    tuning.add_argument('--cap', type=positive_int, default=SEARCH_VISITS,
                        help="stop searching a recording's candidates after this many "
                             f"places examined (default: {SEARCH_VISITS:,})")
    tuning.add_argument('--tol', type=positive_int, default=CORRIDOR_TICKS, metavar='TICKS',
                        help="how far the stream clock may disagree with the declared "
                             "duration (default: 450 ticks = 1/200 s, which is the half of "
                             "the 1/100 s the disc records durations to, not a tuned value)")
    tuning.add_argument('--step-band', type=tick_band, default=None, metavar='LO:HI',
                        help="clock steps that still mean 'the next pack of the same "
                             "stream'; measured from the disc when omitted")
    tuning.add_argument('--audio-frame', type=positive_int, default=AUDIO_FRAME, metavar='N',
                        help="audio frame size in bytes, used as a second check on joins "
                             "(default: 768, MPEG-1 Layer II)")
    tuning.add_argument('--no-audio-grid', action='store_true',
                        help="join pieces on the stream clock alone, dropping the sound frame "
                             "grid test; that leaves more than twice as many candidate "
                             "placements, so it costs more time and answers less")
    tuning.add_argument('--gzip-index', action='store_true',
                        help="write the index compressed (it is large and very compressible; "
                             "--index reads either form)")
    tuning.add_argument('--jobs', type=positive_int, default=4,
                        help="read pool blocks on this many threads (default: 4); the pass "
                             "is usually limited by the disc's own read speed")

    override = ap.add_argument_group('geometry, only for a disc this tool does not read')
    override.add_argument('--header-offset', type=positive_int, default=None, metavar='BYTE')
    override.add_argument('--table-offset', type=positive_int, default=None, metavar='BYTE')
    override.add_argument('--toc-offset', type=positive_int, default=None, metavar='BYTE')
    override.add_argument('--pool-offset', type=positive_int, default=None, metavar='BYTE')
    override.add_argument('--block-size', type=positive_int, default=None, metavar='BYTE')
    override.add_argument('--no-pool', action='store_true',
                          help="read the directory only, and do not look for the pool "
                               "(--list works without the pool)")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.duplicates:
        args.same_content = 'copy'
    if args.live_only:
        args.scope = 'live'
    if args.all:
        args.scope = 'all'
    needs_bytes = bool(args.export) or args.all or args.verify or bool(args.pre_scan)
    if not any((args.list, args.pre_scan, args.export, args.all, args.verify)):
        parser().error('nothing to do: choose --list, --pre-scan, --export, --all or --verify')
    if not args.source and needs_bytes:
        parser().error('this needs the disc: give the image or device as the last argument')

    if args.scan_now and not args.index and (args.export or args.all or args.verify):
        # One command instead of two, for someone who just wants the recordings off: read the
        # disc now, keep the index in the output directory, and carry on from there.  The
        # pre-scan writes whatever file it is told to, so that file is named here rather than
        # by the person running it.
        args.index = args.pre_scan = os.path.join(args.output, 'index.json')
        os.makedirs(args.output, exist_ok=True)   # the index is written into it
        if run_pre_scan(args, advice=False):
            return 1
        return from_index(args)
    if args.pre_scan:
        return run_pre_scan(args)
    if args.list and not args.index:
        if not args.source:
            parser().error('--list without an index needs the disc to read it from')
        return list_from_source(args)
    if args.index:
        return from_index(args)
    parser().error('this needs the analysis index: pass one written by --pre-scan with '
                   '--index FILE, or say --scan-now to read the disc now and make one')
    return 2


def run_pre_scan(args, advice: bool = True) -> int:
    src = Source(args.source)
    try:
        index = pre_scan(src, args)
        write_index(args.pre_scan, index, args.gzip_index)
        recs = index['recordings']
        if advice:
            print("\n  now list or export it, no disc read needed for the listing:")
            print(f"    eltax_hdd_exporter.py -i {args.pre_scan} -l")
            print(f"    eltax_hdd_exporter.py -i {args.pre_scan} --all -o OUTPUT_DIR "
                  f"{src.path}")
        if args.json:
            print(json.dumps({'recordings': len(recs),
                              'verdicts': _counts(recs)}, indent=1))
    finally:
        src.close()
    return 0


def list_from_source(args) -> int:
    """The directory listing, read straight off the disc: instant, no pool touched."""
    src = Source(args.source)
    try:
        discovered = discover(src, args)
        recs = discovered['recordings']
        if args.json:
            print(json.dumps({'source': src.path, 'pool': discovered['pool'],
                              'recordings': recs}, indent=1))
            return 0
        print(f"{src.path}: {len(recs)} recordings "
              f"({sum(1 for r in recs if r['state'] == 'live')} listed by the recorder, "
              f"{sum(1 for r in recs if r['state'] == 'deleted')} it has forgotten, "
              f"{sum(1 for r in recs if r['state'] == 'no entry')} whose entry it overwrote)")
        print(render_table(listing_rows(recs)))
        print(f"\n  {human_bytes(sum(r['packs'] for r in recs) * PACK)} of recording data in "
              f"{human_time(sum(r['seconds'] for r in recs))} of programme")
        print("  To see how much of each can be recovered, and to export it, read the disc "
              "once:\n    eltax_hdd_exporter.py -s INDEX.json "
              f"{src.path}\n  then\n    eltax_hdd_exporter.py -i INDEX.json --all")
    finally:
        src.close()
    return 0


def from_index(args) -> int:
    """Everything that works from the analysis index: listing, exporting, verifying."""
    index = read_index(args.index)
    doing = args.export or args.all or args.verify
    if args.list and not doing:
        if args.source:
            src = Source(args.source)
            try:
                check_index_source(index, src, writing=False)
            finally:
                src.close()
        recs = index['recordings']
        analysis = {r['index']: r['resolution'] for r in recs}
        if args.json:
            print(json.dumps({'source': index['source'], 'created': index['created_utc'],
                              'geometry': index['geometry'], 'analysis': index['analysis'],
                              'verdicts': _counts(recs), 'recordings': recs,
                              'caveats': index['caveats']}, indent=1))
            return 0
        print(f"index from {index['source'].get('path', '?')} "
              f"({human_bytes(index['source'].get('size', 0))}), made {index['created_utc']}")
        print(render_table(listing_rows(recs, analysis)))
        if args.detail:
            print(render_placements(recs, analysis))
        total = sum(r['packs'] for r in recs) * PACK
        got = sum(r['resolution']['exported_packs'] for r in recs) * PACK
        print(f"\n  {len(recs)} recordings: {human_bytes(total)} declared, "
              f"{human_bytes(got)} located ({100.0 * got / max(total, 1):.1f} %) in "
              f"{_counts(recs)}")
        for line in index.get('caveats', []):
            print(f"  · {line}")
        return 0

    if not args.source:
        raise UserError(f"{'exporting' if not args.verify else 'verifying'} takes byte ranges "
                        f"from the disc, so it needs the source:\n"
                        f"    eltax_hdd_exporter.py -i {args.index or 'INDEX.json'} "
                        f"{'--all' if args.all else '-x INDEX'} "
                        f"{'-o OUTPUT_DIR ' if not args.verify else ''}IMAGE_OR_DEVICE", code=2)
    if not doing:
        raise UserError("nothing to do with the index: add --list, --export, --all or --verify")

    selected = select_recordings(index, args)
    src = Source(args.source)
    try:
        check_index_source(index, src, writing=True)
        if args.verify:
            return verify(src, index, args)
        if not selected:
            print(f"  nothing in scope '{args.scope}' to export")
            return 0
        summary = export_recordings(src, index, args, selected)
        if args.json:
            print(json.dumps(summary, indent=1))
        else:
            written = [e for e in summary['files'] if e.get('written', True)]
            extra = len(summary['files']) - len(written)
            print(f"\n  {len(written)} {'file' if len(written) == 1 else 'files'} "
                  f"in {os.path.abspath(args.output)}"
                  + (f", and {extra} recording{'s' if extra != 1 else ''} whose bytes were "
                     f"identical to another's noted in report.txt instead of written again"
                     if extra else ""))
            print("  report.txt explains each verdict; provenance.tsv records where bytes "
                  "are shared")
        return 1 if summary['problems'] else 0
    finally:
        src.close()


def _counts(recs: list[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for rec in recs:
        verdict = rec.get('resolution', {}).get('verdict', 'unresolved')
        out[verdict] = out.get(verdict, 0) + 1
    return out


if __name__ == '__main__':
    try:
        sys.exit(main())
    except UserError as exc:
        print(f"\n  {exc}", file=sys.stderr)
        sys.exit(exc.code)
    except KeyboardInterrupt:
        print("\n  stopped: nothing already written is left half-written", file=sys.stderr)
        sys.exit(130)
