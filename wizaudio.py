#!/usr/bin/env python3
"""wizaudio - rip the sound effects, music and voice-over out of a Wizard101
install without modifying it. Standard library only; see README.md.

How the game stores things (worked out from a live install, build
r816570.Wizard_1_620_0_Live, December 2026):

KIWAD archive (Data/GameData/*.wad), little endian:
    "KIWAD"  u32 version  u32 file_count  [u8 flags if version >= 2]
    file_count x { u32 offset, u32 size, u32 zsize, u8 is_zip, u32 crc,
                   u32 name_len, name[name_len] (NUL terminated) }
    data at `offset`: zsize bytes of zlib data if is_zip, else size bytes.
    crc = CRC-32 (reflected, poly EDB88320), init 0, no final xor, over the
          bytes as stored (over the zlib stream when the entry is zipped).
  This header + table is the "file table" below. The patch server publishes
  it separately as <archive>.wad.hdr.gz for most archives.

Streaming install: the launcher keeps every archive's file table current but
does not download all the data. An entry the game has not fetched yet is a
run of zero bytes of the right length (a "placeholder"); whole archives for
zones never visited are absent. Next to a partly filled archive sits
<archive>.wad.utd: 16-byte records { u32 0, u32 offset, u32 stored_len,
u32 crc } naming the entries that are present (not needed here: the checksum
tells us the same thing).

PatchInfo/LatestFileList.bin: the launcher's list of every file in the
current build. KingsIsle "DML" tables: repeated
    u32 record_count
    template: 02 01, u16 length, then { u16 name_len, name, u8 type, u8 flag }
              per field; the pseudo field "_TargetTable" is followed by
              u16 len + table name
    records:  02 02, u16 length, values in field order
              (type 9 = u16 len + string, type 3 = u32)
  Each archive has a record with SrcFileName, Size, HeaderSize,
  CompressedHeaderSize, CRC, HeaderCRC (HeaderCRC is the checksum above
  taken over the file table).

Patch server: plain HTTP. <UrlPrefix>/Data/GameData/<archive>.wad accepts
byte ranges, so one entry can be fetched without the rest. UrlPrefix contains
the build id and is logged by the launcher (PatchClient/Bank?/
WizardLauncher.Log*.txt, "UrlPrefix=..."); the build id is also in
Bin/revision.dat.

Listening page: every run also writes Listen.html into the output folder, a
self-contained offline page for browsing and playing the result. Its layout
and script live in listen_page.html next to this file; only the list of
sounds is filled in here (see page_data and render_page).

Safety: nothing under the install is ever opened for writing. On Windows
every source file is opened with GENERIC_READ and FILE_SHARE_READ|WRITE|
DELETE, so the launcher or the game can keep writing, replacing or deleting
files while we read, and no file mappings are created on game files.
"""
import argparse
import csv
import gzip
import http.client
import io
import json
import os
import random
import re
import socket
import sqlite3
import struct
import sys
import threading
import time
import zlib
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from urllib.parse import quote, urlsplit

__version__ = "0.3.0"

CATEGORIES = ("music", "sfx", "dialogue")
STATE_DIR = ".wizaudio"
MANIFEST_NAME = "_manifest.csv"
# the offline listening page: its layout and script live in listen_page.html
# next to this file, and only the list of sounds is filled in here
PAGE_NAME = "Listen.html"
PAGE_TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "listen_page.html")
PAGE_PLACEHOLDER = "__DATA__"


class WizError(Exception):
    """A problem the person running the tool can act on (no traceback)."""


class WadError(Exception):
    pass


class FetchError(Exception):
    pass


class TableMismatch(Exception):
    """The server's file table is not the one the launcher's list describes."""


# --------------------------------------------------------------------------
# reading game files without getting in the game's way

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _GENERIC_READ = 0x80000000
    _FILE_SHARE_ALL = 0x1 | 0x2 | 0x4  # read | write | delete
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _INVALID_HANDLE = ctypes.c_void_p(-1).value
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                 wintypes.DWORD, ctypes.c_void_p,
                                 wintypes.DWORD, wintypes.DWORD,
                                 wintypes.HANDLE]
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]

    def open_shared(path, buffering=1 << 20):
        """Open strictly read-only without blocking any other process."""
        h = _k32.CreateFileW(path, _GENERIC_READ, _FILE_SHARE_ALL, None,
                             _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None)
        if h is None or h == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY)
        except Exception:
            _k32.CloseHandle(h)
            raise
        return os.fdopen(fd, "rb", buffering=buffering)
else:
    def open_shared(path, buffering=1 << 20):
        return open(path, "rb", buffering=buffering)


_ENTRY = struct.Struct("<IIIBII")  # offset size zsize is_zip crc name_len


def read_journal(f):
    """Parse a file table. Returns (version, flags, entries); each entry is
    (name, offset, size, zsize, is_zip, crc)."""
    head = f.read(13)
    if len(head) < 13 or head[:5] != b"KIWAD":
        raise WadError("not a KIWAD archive (starts with %r)" % (head[:5],))
    version, count = struct.unpack_from("<II", head, 5)
    flags = None
    if version >= 2:
        b = f.read(1)
        if len(b) != 1:
            raise WadError("truncated header")
        flags = b[0]
    if count > 5000000:
        raise WadError("implausible file count %d" % count)
    entries = []
    for i in range(count):
        rec = f.read(21)
        if len(rec) != 21:
            raise WadError("file table cut short at entry %d of %d" % (i, count))
        offset, size, zsize, is_zip, crc, name_len = _ENTRY.unpack(rec)
        if name_len == 0 or name_len > 4096:
            raise WadError("bad name length %d at entry %d" % (name_len, i))
        raw = f.read(name_len)
        if len(raw) != name_len:
            raise WadError("file table cut short at entry %d of %d" % (i, count))
        name = raw.split(b"\0", 1)[0].decode("utf-8", "replace")
        entries.append((name, offset, size, zsize, is_zip, crc))
    return version, flags, entries


def ki_crc(data):
    return (zlib.crc32(data, 0xFFFFFFFF) ^ 0xFFFFFFFF) & 0xFFFFFFFF


def fmt_size(n):
    if n >= 2**30:
        return "%.2f GB" % (n / 2**30)
    if n >= 2**20:
        return "%.1f MB" % (n / 2**20)
    if n >= 2**10:
        return "%.0f KB" % (n / 2**10)
    return "%d bytes" % n


def is_all_zero(raw):
    if raw[:64].count(0) != len(raw[:64]):
        return False
    return raw.count(0) == len(raw)


def decode_entry(raw, stored, size, is_zip, crc):
    """Check the stored bytes of one entry and unpack them. Returns
    (status, data, adler32 of the unpacked data or None)."""
    if len(raw) != stored:
        return "short_read", None, None
    if stored and is_all_zero(raw):
        return "absent", None, None
    if ki_crc(raw) != crc:
        return "crc_mismatch", None, None
    if not is_zip:
        if len(raw) != size:
            return "size_mismatch", None, None
        return "ok", raw, None
    try:
        data = zlib.decompress(raw)
    except zlib.error:
        return "zlib_error", None, None
    if len(data) != size:
        return "size_mismatch", None, None
    # a zlib stream ends with the big-endian Adler-32 of the unpacked data
    return "ok", data, int.from_bytes(raw[-4:], "big")


# --------------------------------------------------------------------------
# telling audio apart

AUDIO_EXTS = {".mp3", ".mp2", ".ogg", ".oga", ".opus", ".wav", ".wma",
              ".flac", ".aif", ".aiff", ".m4a", ".aac", ".mid", ".midi",
              ".fsb", ".bnk", ".xwb", ".wem"}
# plentiful types that are never audio; only looked inside with --deep
NEVER_AUDIO = {".xml", ".dds", ".nif", ".kf", ".kfm"}
EXT_FOR_FMT = {"wav": ".wav", "ogg": ".ogg", "mp3": ".mp3", "flac": ".flac",
               "aiff": ".aiff", "midi": ".mid", "fsb": ".fsb", "wma": ".wma",
               "m4a": ".m4a"}

_MPEG_BR = {
    (1, 1): (0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
    (1, 2): (0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
    (1, 3): (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    (2, 1): (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
    (2, 2): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
    (2, 3): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}
_MPEG_SR = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000),
            0: (11025, 12000, 8000)}


def mpeg_frame_len(h, i=0):
    """Length of the MPEG audio frame whose header starts at h[i] (0 if none)."""
    if i + 4 > len(h) or h[i] != 0xFF or (h[i + 1] & 0xE0) != 0xE0:
        return 0
    ver = (h[i + 1] >> 3) & 3
    layer_bits = (h[i + 1] >> 1) & 3
    if ver == 1 or layer_bits == 0:
        return 0
    layer = 4 - layer_bits
    bri = h[i + 2] >> 4
    sri = (h[i + 2] >> 2) & 3
    pad = (h[i + 2] >> 1) & 1
    if bri in (0, 15) or sri == 3:
        return 0
    br = _MPEG_BR[(1 if ver == 3 else 2, layer)][bri] * 1000
    sr = _MPEG_SR[ver][sri]
    if layer == 1:
        return (12 * br // sr + pad) * 4
    if layer == 2 or ver == 3:
        return 144 * br // sr + pad
    return 72 * br // sr + pad


def sniff(head, strict=False):
    """Name the audio container that starts with `head` (None if not audio).
    strict=True is for files whose name does not say "audio": a bare MPEG
    stream then needs two consecutive valid frames, because two sync bytes
    also match, for example, a UTF-16 byte order mark."""
    if len(head) >= 12 and head[:4] in (b"RIFF", b"RIFX"):
        return "wav" if head[8:12] == b"WAVE" else None
    if head[:4] == b"OggS":
        return "ogg"
    if (len(head) >= 10 and head[:3] == b"ID3" and head[3] < 0xFF
            and head[4] < 0xFF and max(head[6:10]) < 0x80):
        return "mp3"
    if head[:4] == b"fLaC":
        return "flac"
    if len(head) >= 12 and head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    if head[:4] == b"MThd":
        return "midi"
    if head[:4] in (b"FSB3", b"FSB4", b"FSB5"):
        return "fsb"
    if head[:16] == bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c"):
        return "wma"
    if len(head) >= 12 and head[4:8] == b"ftyp" and head[8:11] == b"M4A":
        return "m4a"
    n = mpeg_frame_len(head)
    if n and (not strict or mpeg_frame_len(head, n)):
        return "mp3"
    return None


def ext_of(name):
    return os.path.splitext(name.replace("\\", "/").rsplit("/", 1)[-1])[1].lower()


def category(wad, name):
    """Rough grouping from archive and folder names only: voice-over lives in
    Sound_Dialogue* archives or Dialogue* folders, music in the Music archive
    or anything with "music" in its path, and everything else (effects,
    ambience, and some older music tracks) is "sfx"."""
    w, n = wad.lower(), name.lower().replace("\\", "/")
    if w.startswith("sound_dialogue") or n.startswith("dialogue") or "/dialogue" in n:
        return "dialogue"
    if w.startswith("music-") or w.startswith("sound_musicpreview") or "music" in n:
        return "music"
    return "sfx"


# --------------------------------------------------------------------------
# playing time, read from the audio data itself (for the listening page)

def _wav_ms(d):
    u32 = ">I" if d[:4] == b"RIFX" else "<I"
    pos, rate, n = 12, 0, len(d)
    while pos + 8 <= n:
        (size,) = struct.unpack_from(u32, d, pos + 4)
        if d[pos:pos + 4] == b"fmt ":
            (rate,) = struct.unpack_from(u32, d, pos + 16)  # bytes per second
        elif d[pos:pos + 4] == b"data":
            size = min(size, n - pos - 8)
            return int(round(size * 1000.0 / rate)) if rate else None
        pos += 8 + size + (size & 1)
    return None


def _ogg_ms(d):
    body = 27 + d[26]  # the first page's payload starts after its segment table
    if d[body:body + 7] == b"\x01vorbis":
        (rate,) = struct.unpack_from("<I", d, body + 12)
        skip = 0
    elif d[body:body + 8] == b"OpusHead":
        rate = 48000
        (skip,) = struct.unpack_from("<H", d, body + 10)
    else:
        return None
    if not rate:
        return None
    # the last page that finishes a packet says how many samples there are
    pos = d.rfind(b"OggS")
    while pos != -1:
        if pos + 14 <= len(d) and d[pos + 4] == 0:
            (granule,) = struct.unpack_from("<q", d, pos + 6)
            if granule >= 0:
                return int(round(max(granule - skip, 0) * 1000.0 / rate))
        pos = d.rfind(b"OggS", 0, pos) if pos else -1
    return None


def _mp3_ms(d):
    n, pos = len(d), 0
    if d[:3] == b"ID3" and n >= 10:
        pos = 10 + ((d[6] & 0x7F) << 21 | (d[7] & 0x7F) << 14
                    | (d[8] & 0x7F) << 7 | (d[9] & 0x7F))
        if d[5] & 0x10:
            pos += 10
    end = n - 128 if n >= 128 and d[n - 128:n - 125] == b"TAG" else n
    # the first real frame: a valid header that is followed by another one
    # (or, for a one-frame file, that starts where the audio should and ends
    # where it ends)
    first, limit = pos, min(end - 4, pos + 65536)
    while pos <= limit:
        flen = mpeg_frame_len(d, pos)
        if flen and (mpeg_frame_len(d, pos + flen)
                     or (pos == first and pos + flen >= end)):
            break
        pos += 1
    else:
        return None
    b1, b2, b3 = d[pos + 1], d[pos + 2], d[pos + 3]
    ver, layer = (b1 >> 3) & 3, 4 - ((b1 >> 1) & 3)
    rate = _MPEG_SR[ver][(b2 >> 2) & 3]
    per_frame = 384 if layer == 1 else (1152 if layer == 2 or ver == 3 else 576)
    mono = (b3 >> 6) == 3
    side = (17 if mono else 32) if ver == 3 else (9 if mono else 17)
    x = pos + 4 + (0 if b1 & 1 else 2) + side
    frames = 0
    if d[x:x + 4] in (b"Xing", b"Info"):
        (flags,) = struct.unpack_from(">I", d, x + 4)
        if flags & 1:
            (frames,) = struct.unpack_from(">I", d, x + 8)
    elif d[pos + 36:pos + 40] == b"VBRI":
        (frames,) = struct.unpack_from(">I", d, pos + 50)
    if frames:
        return int(round(frames * per_frame * 1000.0 / rate))
    # no frame count in the file: assume the first frame's bit rate throughout
    bitrate = _MPEG_BR[(1 if ver == 3 else 2, layer)][b2 >> 4] * 1000
    return int(round((end - pos) * 8000.0 / bitrate)) if bitrate else None


def duration_ms(data):
    """Playing time of one audio file in milliseconds, or None if it cannot be
    told. Exact for WAV and Ogg; for MP3 it is exact when the file carries a
    frame count and otherwise estimated from the bit rate."""
    try:
        if data[:4] in (b"RIFF", b"RIFX") and data[8:12] == b"WAVE":
            return _wav_ms(data)
        if data[:4] == b"OggS":
            return _ogg_ms(data)
        return _mp3_ms(data)
    except (struct.error, IndexError, KeyError, ZeroDivisionError):
        return None


# --------------------------------------------------------------------------
# output paths (stored with forward slashes, relative to the output folder)

_INVALID = re.compile(r'[<>:"|?*\x00-\x1f]')
_RESERVED = ({"CON", "PRN", "AUX", "NUL"}
             | {"COM%d" % i for i in range(1, 10)}
             | {"LPT%d" % i for i in range(1, 10)})


def safe_component(c):
    c = _INVALID.sub("_", c).rstrip(" .")
    if not c:
        c = "_"
    if c.split(".")[0].upper() in _RESERVED:
        c = "_" + c
    return c


def safe_parts(name):
    parts = [p for p in re.split(r"[\\/]+", name) if p not in ("", ".", "..")]
    return [safe_component(p) for p in parts]


def unique_rel(used, parts, idx):
    rel = "/".join(parts) if len(parts) > 1 else "%s/_unnamed_%d" % (parts[0], idx)
    key = rel.lower()
    if key in used and used[key] != idx:
        base, ext = os.path.splitext(rel)
        rel = "%s~%d%s" % (base, idx, ext)
        key = rel.lower()
    used[key] = idx
    return rel


def norm_rel(rel):
    return rel.replace("\\", "/")


def long_path(p):
    p = os.path.abspath(p)
    if os.name != "nt" or p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def out_path(out_root, rel):
    return long_path(os.path.join(out_root, *norm_rel(rel).split("/")))


def write_out(out_root, rel, data):
    path = out_path(out_root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as o:
        o.write(data)
    os.replace(tmp, path)


def out_size(out_root, rel):
    try:
        return os.path.getsize(out_path(out_root, rel))
    except OSError:
        return -1


# --------------------------------------------------------------------------
# state: one sqlite file inside the output folder remembers what was done,
# which is what makes a re-run after a game patch incremental

AUDIO_COLS = ("wad", "idx", "name", "ext", "offset", "stored", "size",
              "is_zip", "crc", "status", "fmt", "out_rel", "source", "by_ext",
              "updated", "adler", "duration_ms")
AUDIO_INSERT = ("INSERT OR REPLACE INTO audio(%s) VALUES(%s)"
                % (", ".join(AUDIO_COLS), ",".join("?" * len(AUDIO_COLS))))
PREV_SQL = ("SELECT name, crc, size, status, fmt, out_rel, source, adler, "
            "duration_ms FROM audio WHERE wad=?")


def open_state(out_root, create=True):
    d = os.path.join(out_root, STATE_DIR)
    path = os.path.join(d, "state.sqlite")
    if not create and not os.path.isfile(path):
        raise WizError("no earlier run found in %s - run `rip` or `extract` "
                       "first" % out_root)
    os.makedirs(d, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS audio(
            wad TEXT, idx INTEGER, name TEXT, ext TEXT, offset INTEGER,
            stored INTEGER, size INTEGER, is_zip INTEGER, crc INTEGER,
            status TEXT, fmt TEXT, out_rel TEXT, source TEXT, by_ext INTEGER,
            updated REAL, adler INTEGER, duration_ms INTEGER,
            PRIMARY KEY(wad, idx));
        CREATE TABLE IF NOT EXISTS wadscan(
            wad TEXT PRIMARY KEY, fsize INTEGER, mtime_ns INTEGER,
            nfiles INTEGER, naudio INTEGER, nsniffed INTEGER,
            sniff_absent INTEGER, scanned REAL, error TEXT,
            jend INTEGER, jcrc INTEGER);
        CREATE TABLE IF NOT EXISTS remote_only(
            wad TEXT PRIMARY KEY, size INTEGER, hdr_crc INTEGER,
            nfiles INTEGER, fetched REAL);
        CREATE TABLE IF NOT EXISTS remote(
            wad TEXT PRIMARY KEY, size INTEGER, hdr_size INTEGER,
            chdr_size INTEGER, hdr_crc INTEGER);
        CREATE TABLE IF NOT EXISTS ondisk(wad TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
    """)
    for table, col in (("audio", "adler"), ("audio", "duration_ms"),
                       ("wadscan", "jend"), ("wadscan", "jcrc")):
        if col not in [r[1] for r in db.execute("PRAGMA table_info(%s)" % table)]:
            db.execute("ALTER TABLE %s ADD COLUMN %s INTEGER" % (table, col))
    db.commit()
    return db


def set_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, value))


def get_meta(db, key, default=None):
    r = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def _row(wad, idx, entry, status, fmt, rel, source, by_ext, adler, dur=None):
    name, off, size, zsize, is_zip, crc = entry
    return (wad, idx, name, ext_of(name), off, zsize if is_zip else size,
            size, int(bool(is_zip)), crc, status, fmt, rel, source,
            int(bool(by_ext)), time.time(), adler, dur)


def _carry(prev, entry, out_root):
    """The earlier result for this exact file (same name, checksum and size),
    if its output is still there; 'not_audio' verdicts are kept as well."""
    p = prev.get((entry[0], entry[5], entry[2]))
    if p is None:
        return None
    if p[3] == "not_audio":
        return p
    if p[3] == "ok" and p[5] and out_size(out_root, p[5]) == entry[2]:
        return p
    return None


# --------------------------------------------------------------------------
# finding the install and what it says about the current build

def is_install(path):
    return os.path.isfile(os.path.join(path, "Data", "GameData", "Root.wad"))


def _registry_install_dirs():
    try:
        import winreg
    except ImportError:
        return []
    found = []
    sub = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
    for hive, view in ((winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
                       (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
                       (winreg.HKEY_CURRENT_USER, 0)):
        try:
            root = winreg.OpenKey(hive, sub, 0, winreg.KEY_READ | view)
        except OSError:
            continue
        with root:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(root, name) as k:
                        disp = winreg.QueryValueEx(k, "DisplayName")[0]
                        if str(disp).strip().lower() == "wizard101":
                            loc = winreg.QueryValueEx(k, "InstallLocation")[0]
                            if loc:
                                found.append(str(loc))
                except OSError:
                    continue
    return found


def _fixed_drives():
    drives = []
    try:
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            root = "%s:\\" % chr(65 + i)
            if mask >> i & 1 and ctypes.windll.kernel32.GetDriveTypeW(root) == 3:
                drives.append(root)
    except Exception:
        drives = ["C:\\"]
    return drives


def find_install(explicit=None):
    if explicit:
        if not is_install(explicit):
            raise WizError("%s does not look like a Wizard101 install (no "
                           "Data\\GameData\\Root.wad)" % explicit)
        return os.path.abspath(explicit)
    cands = []
    if os.environ.get("WIZARD101_DIR"):
        cands.append(os.environ["WIZARD101_DIR"])
    if os.name == "nt":
        cands += _registry_install_dirs()
        for d in _fixed_drives():
            cands += [d + r"ProgramData\KingsIsle Entertainment\Wizard101",
                      d + r"Program Files (x86)\KingsIsle Entertainment\Wizard101",
                      d + r"Program Files\KingsIsle Entertainment\Wizard101",
                      d + r"Program Files (x86)\Steam\steamapps\common\Wizard101",
                      d + r"SteamLibrary\steamapps\common\Wizard101"]
    for c in cands:
        if is_install(c):
            return os.path.abspath(c)
    raise WizError("could not find a Wizard101 install; pass --install "
                   "<folder that contains Bin and Data>")


def read_build(install):
    try:
        with open_shared(os.path.join(install, "Bin", "revision.dat")) as f:
            return f.read(200).decode("ascii", "replace").strip() or None
    except OSError:
        return None


_URL_PREFIX = re.compile(rb"UrlPrefix=(https?://[^\s(),]+?/LatestBuild)")
_URL_ANY = re.compile(rb"(https?://[^\s(),]+?/LatestBuild)/")


def discover_base_url(install):
    """The patch server address for the installed build, taken from the
    launcher's own log. Returns (url ending in '/', where it came from)."""
    logs = []
    for bank in ("BankA", "BankB"):
        d = os.path.join(install, "PatchClient", bank)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            if n.startswith("WizardLauncher.Log") and n.endswith(".txt"):
                p = os.path.join(d, n)
                try:
                    logs.append((os.path.getmtime(p), p))
                except OSError:
                    pass
    logs.sort(reverse=True)
    url = src = None
    for _, p in logs[:12]:
        try:
            with open_shared(p) as f:
                data = f.read()
        except OSError:
            continue
        m = _URL_PREFIX.findall(data) or _URL_ANY.findall(data)
        if m:
            url, src = m[-1].decode("ascii", "replace") + "/", p
            break
    if url is None:
        return None, None
    build = read_build(install)
    if build and ("/V_%s/" % build) not in url:
        # the log is older than the installed build: keep its host, use the
        # build the install says it is
        u = urlsplit(url)
        url = "%s://%s/WizPatcher/V_%s/LatestBuild/" % (u.scheme, u.netloc, build)
        src += " (host only; build from Bin/revision.dat)"
    return url, src


def parse_dml_tables(data):
    """Parse a KingsIsle binary DML table file (LatestFileList.bin).
    Returns {table_name: [row dict, ...]}."""
    pos, n = 0, len(data)
    tables = {}
    try:
        while pos < n:
            (count,) = struct.unpack_from("<I", data, pos)
            pos += 4
            if data[pos:pos + 2] != b"\x02\x01":
                raise ValueError("expected a template record at %d" % pos)
            (ln,) = struct.unpack_from("<H", data, pos + 2)
            end, p = pos + ln, pos + 4
            fields, tname = [], None
            while p < end:
                (nl,) = struct.unpack_from("<H", data, p)
                p += 2
                fname = data[p:p + nl].decode("latin-1")
                p += nl
                ftype = data[p]
                p += 2  # type byte + flag byte
                if fname == "_TargetTable":
                    (vl,) = struct.unpack_from("<H", data, p)
                    p += 2
                    tname = data[p:p + vl].decode("latin-1")
                    p += vl
                else:
                    fields.append((fname, ftype))
            pos = end
            rows = tables.setdefault(tname, [])
            for _ in range(count):
                if data[pos:pos + 2] != b"\x02\x02":
                    raise ValueError("expected a data record at %d" % pos)
                (ln,) = struct.unpack_from("<H", data, pos + 2)
                p, row = pos + 4, {}
                for fname, ftype in fields:
                    if ftype == 9:
                        (vl,) = struct.unpack_from("<H", data, p)
                        p += 2
                        row[fname] = data[p:p + vl].decode("latin-1")
                        p += vl
                    elif ftype == 3:
                        (row[fname],) = struct.unpack_from("<I", data, p)
                        p += 4
                    else:
                        raise ValueError("unknown field type %d (%s)"
                                         % (ftype, fname))
                if p != pos + ln:
                    raise ValueError("record length mismatch at %d" % pos)
                pos += ln
                rows.append(row)
    except (struct.error, IndexError) as ex:
        raise ValueError("file list cut short or in an unknown layout: %s" % ex)
    return tables


def load_filelist(install, db):
    """Read the launcher's list of every archive in the current build into
    the state database. Returns {archive: (size, hdr_size, chdr_size,
    hdr_crc)}; empty if the install has no list."""
    path = os.path.join(install, "PatchInfo", "LatestFileList.bin")
    try:
        with open_shared(path) as f:
            data = f.read()
    except OSError:
        return {}
    try:
        tables = parse_dml_tables(data)
    except ValueError as ex:
        raise WizError("cannot read %s: %s. The game may have changed the "
                       "file list format." % (path, ex))
    remote = {}
    prefix = "Data/GameData/"
    for rows in tables.values():
        for r in rows:
            src = r.get("SrcFileName", "")
            if src.startswith(prefix) and src.lower().endswith(".wad"):
                remote[src[len(prefix):]] = (
                    r.get("Size", 0), r.get("HeaderSize", 0),
                    r.get("CompressedHeaderSize", 0), r.get("HeaderCRC", 0))
    with db:
        db.execute("DELETE FROM remote")
        db.executemany("INSERT INTO remote VALUES(?,?,?,?,?)",
                       [(k,) + v for k, v in remote.items()])
        set_meta(db, "build", read_build(install) or "")
    return remote


def stored_filelist(db):
    return {r[0]: r[1:] for r in db.execute(
        "SELECT wad, size, hdr_size, chdr_size, hdr_crc FROM remote")}


# --------------------------------------------------------------------------
# stage 1: extract what is on disk

def _extract_wad(gamedata, wad, out_root, db, deep, stats):
    path = os.path.join(gamedata, wad)
    stem = safe_component(wad[:-4])
    prev = {(r[0], r[1], r[2]): r for r in db.execute(PREV_SQL, (wad,))}
    rows = []
    st = os.stat(path)
    with open_shared(path) as f:
        _version, _flags, entries = read_journal(f)
        jend = f.tell()
        f.seek(0)
        jcrc = ki_crc(f.read(jend))
        fsize = os.fstat(f.fileno()).st_size
        used, planned, cands = {}, {}, []
        for idx, e in enumerate(entries):
            ext = ext_of(e[0])
            if ext in AUDIO_EXTS:
                planned[idx] = unique_rel(used, [stem] + safe_parts(e[0]), idx)
                cands.append((e[1], idx, True))
            elif deep or ext not in NEVER_AUDIO:
                cands.append((e[1], idx, False))
        cands.sort()
        for off, idx, by_ext in cands:
            e = entries[idx]
            name, off, size, zsize, is_zip, crc = e
            stored = zsize if is_zip else size
            p = _carry(prev, e, out_root)
            if p is not None:
                rel = norm_rel(p[5]) if p[5] else None
                if rel:
                    used.setdefault(rel.lower(), idx)
                rows.append(_row(wad, idx, e, p[3], p[4], rel, p[6], by_ext,
                                 p[7], p[8]))
                if p[3] == "ok":
                    stats["kept"] += 1
                continue
            fmt = None
            if not by_ext:
                # a name that does not say "audio": look at the first bytes
                if stored == 0 or off + stored > fsize:
                    continue
                f.seek(off)
                head = f.read(min(stored, 4096))
                if is_all_zero(head):
                    if ext_of(name) == "":
                        # not downloaded and no extension: only the bytes can
                        # say what it is, so leave it for `download` to check
                        rows.append(_row(wad, idx, e, "absent", None, None,
                                         None, False, None))
                    continue
                if is_zip:
                    try:
                        head = zlib.decompressobj().decompress(head, 4096)
                    except zlib.error:
                        continue
                fmt = sniff(head, strict=True)
                if fmt is None:
                    continue
                planned[idx] = unique_rel(
                    used, [stem] + safe_parts(name + EXT_FOR_FMT.get(fmt, "")),
                    idx)
            rel = planned[idx]
            data = adler = source = None
            if off + stored > fsize:
                status = "out_of_bounds"
            else:
                f.seek(off)
                status, data, adler = decode_entry(f.read(stored), stored,
                                                   size, is_zip, crc)
            dur = None
            if status == "ok":
                fmt = sniff(data[:64]) or ("empty" if not data else "unknown")
                write_out(out_root, rel, data)
                stats["written"] += 1
                stats["written_bytes"] += len(data)
                source = "install"
                dur = duration_ms(data) or 0
            rows.append(_row(wad, idx, e, status, fmt, rel, source, by_ext,
                             adler, dur))
    with db:
        db.execute("DELETE FROM audio WHERE wad=?", (wad,))
        db.executemany(AUDIO_INSERT, rows)
        db.execute("INSERT OR REPLACE INTO wadscan(wad, fsize, mtime_ns, "
                   "nfiles, naudio, scanned, error, jend, jcrc) "
                   "VALUES(?,?,?,?,?,?,NULL,?,?)",
                   (wad, st.st_size, st.st_mtime_ns, len(entries), len(rows),
                    time.time(), jend, jcrc))
        db.execute("DELETE FROM remote_only WHERE wad=?", (wad,))
    for r in rows:
        stats["status"][r[9]] = stats["status"].get(r[9], 0) + 1


def stage_extract(install, out_root, db, remote, deep=False, only=None,
                  log=print):
    """Read every archive on disk and write out each audio entry whose bytes
    are present and match the archive's checksum."""
    gamedata = os.path.join(install, "Data", "GameData")
    on_disk = sorted(n for n in os.listdir(gamedata) if n.lower().endswith(".wad"))
    names = [n for n in on_disk if only.search(n)] if only else on_disk
    stats = {"archives": len(names), "archive_errors": 0, "written": 0,
             "written_bytes": 0, "kept": 0, "status": {}}
    os.makedirs(out_root, exist_ok=True)
    with db:
        db.execute("DELETE FROM ondisk")
        db.executemany("INSERT INTO ondisk VALUES(?)", [(n,) for n in on_disk])
    t0 = last = time.time()
    log("reading %d archives in %s" % (len(names), gamedata))
    for wi, wad in enumerate(names, 1):
        try:
            _extract_wad(gamedata, wad, out_root, db, deep, stats)
        except (WadError, OSError, zlib.error) as ex:
            stats["archive_errors"] += 1
            log("  could not read %s: %s" % (wad, ex))
            with db:
                db.execute("INSERT OR REPLACE INTO wadscan(wad, scanned, error) "
                           "VALUES(?,?,?)", (wad, time.time(), str(ex)))
        if time.time() - last > 5 or wi == len(names):
            last = time.time()
            log("  [%4.0fs] %d/%d archives, %d files written (%s), "
                "%d unchanged" % (time.time() - t0, wi, len(names),
                                  stats["written"],
                                  fmt_size(stats["written_bytes"]),
                                  stats["kept"]))
    if not only:
        _reconcile(db, set(on_disk), remote)
    return stats


def _reconcile(db, on_disk, remote):
    """Forget archives that no longer exist (on disk or in the game)."""
    with db:
        for (wad,) in db.execute("SELECT wad FROM wadscan").fetchall():
            if wad not in on_disk:
                db.execute("DELETE FROM wadscan WHERE wad=?", (wad,))
        if remote:
            for (wad,) in db.execute("SELECT DISTINCT wad FROM audio").fetchall():
                if wad not in on_disk and wad not in remote:
                    db.execute("DELETE FROM audio WHERE wad=?", (wad,))
                    db.execute("DELETE FROM remote_only WHERE wad=?", (wad,))


# --------------------------------------------------------------------------
# stage 2 (opt-in): fetch what the install does not have from the patch server

MAX_GAP = 32 << 10    # merge neighbouring entries when the hole is this small
MAX_SPAN = 8 << 20    # ... but keep one request at or below this size
PUBLIC_RESOLVERS = ("8.8.8.8", "1.1.1.1", "9.9.9.9")


class Fetcher:
    """Keep-alive HTTP GETs (optionally byte ranges), one connection a thread.
    `connect` ("ip" or "ip:port") talks to one particular server node while
    still asking for the real host."""

    def __init__(self, base_url, connect=None, timeout=60, attempts=5,
                 backoff=0.5):
        u = urlsplit(base_url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise WizError("not a usable server address: %r" % (base_url,))
        self.https = u.scheme == "https"
        self.host = u.hostname
        self.port = u.port or (443 if self.https else 80)
        default = self.port == (443 if self.https else 80)
        self.host_header = self.host if default else "%s:%d" % (self.host, self.port)
        self.base_path = u.path if u.path.endswith("/") else u.path + "/"
        self.timeout, self.attempts, self.backoff = timeout, attempts, backoff
        self.local = threading.local()
        self._all, self._lock = [], threading.Lock()
        self.node = connect
        self.connect_host, self.connect_port = self.host, self.port
        if connect:
            if self.https:
                raise WizError("a specific server node can only be used with "
                               "http addresses")
            h, _, p = connect.partition(":")
            self.connect_host = h
            self.connect_port = int(p) if p else self.port

    def _drop(self):
        c = getattr(self.local, "conn", None)
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
            self.local.conn = None

    def close(self):
        """Close every connection this fetcher opened, on any thread."""
        with self._lock:
            conns, self._all = self._all, []
        for c in conns:
            try:
                c.close()
            except Exception:
                pass

    def get(self, rel, rng=None):
        """GET base + rel; rng=(first, last) asks for that byte range only."""
        path = self.base_path + quote(rel, safe="/")
        hdrs = {"Host": self.host_header, "User-Agent": "wizaudio/" + __version__,
                "Accept-Encoding": "identity"}
        last, buf = None, b""
        for attempt in range(self.attempts):
            try:
                if rng:
                    if len(buf) == rng[1] - rng[0] + 1:
                        return buf
                    # resume after whatever an interrupted attempt delivered
                    hdrs["Range"] = "bytes=%d-%d" % (rng[0] + len(buf), rng[1])
                else:
                    buf = b""
                c = getattr(self.local, "conn", None)
                if c is None:
                    cls = (http.client.HTTPSConnection if self.https
                           else http.client.HTTPConnection)
                    c = self.local.conn = cls(self.connect_host,
                                              self.connect_port,
                                              timeout=self.timeout)
                    with self._lock:
                        self._all.append(c)
                c.request("GET", path, headers=hdrs)
                r = c.getresponse()
                if rng and r.status == 200:
                    self._drop()  # range ignored: never pull a whole archive
                    raise FetchError("server ignored the byte range")
                if r.status not in (200, 206):
                    r.read()
                    if r.status in (400, 403, 404, 410, 416):
                        raise FetchError("HTTP %d" % r.status)
                    raise IOError("HTTP %d" % r.status)
                try:
                    buf += r.read()
                except http.client.IncompleteRead as ex:
                    if rng:
                        buf += ex.partial
                    raise
                if rng and len(buf) != rng[1] - rng[0] + 1:
                    raise IOError("short body (%d bytes)" % len(buf))
                return buf
            except FetchError:
                raise
            except Exception as ex:
                last = ex
                self._drop()
                if attempt + 1 < self.attempts:
                    time.sleep(self.backoff * (2 ** attempt))
        raise FetchError("no answer after %d tries: %r" % (self.attempts, last))


def dns_lookup(host, resolver, timeout=3.0):
    """Ask one specific DNS resolver for the IPv4 addresses of `host`."""
    tid = random.getrandbits(16)
    q = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    q += b"".join(bytes([len(p)]) + p.encode("ascii")
                  for p in host.rstrip(".").split(".")) + b"\0"
    q += struct.pack(">HH", 1, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(q, (resolver, 53))
        data, _ = s.recvfrom(4096)
    if len(data) < 12 or data[:2] != q[:2]:
        return []

    def skip_name(pos):
        while True:
            ln = data[pos]
            if ln == 0:
                return pos + 1
            if ln & 0xC0 == 0xC0:
                return pos + 2
            pos += 1 + ln

    qd, an = struct.unpack(">HH", data[4:8])
    pos = 12
    for _ in range(qd):
        pos = skip_name(pos) + 4
    ips = []
    for _ in range(an):
        pos = skip_name(pos)
        rtype, _rclass, _ttl, rdlen = struct.unpack(">HHIH", data[pos:pos + 10])
        pos += 10
        if rtype == 1 and rdlen == 4:
            ips.append(".".join(str(b) for b in data[pos:pos + 4]))
        pos += rdlen
    return ips


def other_server_nodes(host, limit=3):
    """Addresses that public DNS resolvers give for `host` and this
    computer's own resolver does not: other nodes of the same CDN host."""
    try:
        mine = {ai[4][0] for ai in socket.getaddrinfo(
            host, 80, socket.AF_INET, socket.SOCK_STREAM)}
    except OSError:
        mine = set()
    seen, out = set(mine), []
    for resolver in PUBLIC_RESOLVERS:
        try:
            ips = dns_lookup(host, resolver)
        except (OSError, struct.error, IndexError):
            continue
        fresh = [ip for ip in ips if ip not in seen]
        seen.update(ips)
        if fresh:
            out.append(fresh[0])  # one address per distinct cluster is enough
    return out[:limit]


def bounded(pool, fn, tasks, max_inflight):
    """Run fn(task) on the pool, yielding (task, future) as they finish while
    never holding more than max_inflight results in memory."""
    it, pending = iter(tasks), {}
    while True:
        while len(pending) < max_inflight:
            try:
                t = next(it)
            except StopIteration:
                break
            pending[pool.submit(fn, t)] = t
        if not pending:
            return
        done, _ = wait(pending, return_when=FIRST_COMPLETED)
        for fut in done:
            yield pending.pop(fut), fut


def coalesce(rows, max_gap=MAX_GAP, max_span=MAX_SPAN):
    """rows sorted by offset (r[3]=offset, r[4]=stored) -> [start, end, rows]"""
    out = []
    for r in rows:
        off, end = r[3], r[3] + r[4]
        if (out and off >= out[-1][0] and off - out[-1][1] <= max_gap
                and end - out[-1][0] <= max_span):
            out[-1][1] = max(out[-1][1], end)
            out[-1][2].append(r)
        else:
            out.append([off, end, [r]])
    return out


def fetch_table(fetcher, name, rec):
    """Download one archive's file table and check it against the launcher's
    list. rec = (size, hdr_size, chdr_size, hdr_crc)."""
    raw = None
    try:
        raw = gzip.decompress(fetcher.get("Data/GameData/" + name + ".hdr.gz"))
    except (FetchError, OSError, EOFError, zlib.error):
        raw = None  # many archives have no separate table: read it in place
    if raw is None or len(raw) != rec[1] or ki_crc(raw) != rec[3]:
        raw = fetcher.get("Data/GameData/" + name, (0, rec[1] - 1))
    if len(raw) != rec[1] or ki_crc(raw) != rec[3]:
        raise TableMismatch(name)
    return raw


def _plan_remote_rows(name, entries, prev, out_root):
    """Rows for an archive that is not on disk, keeping earlier results for
    entries that have not changed."""
    stem, used, rows, fresh = safe_component(name[:-4]), {}, [], []
    for i, e in enumerate(entries):
        ext = ext_of(e[0])
        stored = e[3] if e[4] else e[2]
        is_audio = ext in AUDIO_EXTS
        if not is_audio and not (ext == "" and stored):
            continue
        p = _carry(prev, e, out_root)
        if p is not None:
            rel = norm_rel(p[5]) if p[5] else None
            if rel:
                used[rel.lower()] = i
            rows.append(_row(name, i, e, p[3], p[4], rel, p[6], is_audio,
                             p[7], p[8]))
        else:
            fresh.append((i, e, is_audio))
    for i, e, is_audio in fresh:
        rel = unique_rel(used, [stem] + safe_parts(e[0]), i) if is_audio else None
        rows.append(_row(name, i, e, "absent", None, rel, None, is_audio, None))
    return rows


def stage_download(out_root, db, remote, base_url, cats, workers=4,
                   connect=None, alt_nodes=True, dry_run=False, only=None,
                   log=print, node_finder=other_server_nodes, backoff=0.5):
    """Fetch audio that is not on disk from the patch server, by byte range,
    checking every file against the archive's checksum before writing it."""
    cats = set(cats)
    stats = {"requested_categories": sorted(cats), "tables_fetched": 0,
             "tables_failed": 0, "requests": 0, "requests_failed": 0,
             "downloaded_bytes": 0, "written": 0, "written_bytes": 0,
             "not_audio": 0, "bad_files": 0, "nodes_used": [],
             "stale_local_archives": 0, "planned_files": 0,
             "planned_bytes": 0, "dry_run": bool(dry_run)}
    if not remote:
        raise WizError("the install has no PatchInfo\\LatestFileList.bin - run "
                       "the official launcher until it offers Play, then retry")
    if not base_url:
        raise WizError("could not find the patch server address in the "
                       "launcher logs - run the official launcher once, or "
                       "pass --base-url")
    local = {r[0]: r[1:] for r in db.execute(
        "SELECT wad, fsize, jend, jcrc FROM wadscan WHERE error IS NULL")}
    if not local:
        raise WizError("run `extract` (or `rip`) first: nothing is known "
                       "about the archives on disk yet")
    current = sorted((n for n in local if n in remote
                      and local[n][0] == remote[n][0]
                      and local[n][2] == remote[n][3] and remote[n][1] > 0),
                     key=lambda n: remote[n][1])
    if not current:
        raise WizError("no archive on disk matches the launcher's file list - "
                       "the install is mid-patch or was not patched by the "
                       "launcher; run the launcher until it offers Play, "
                       "then run `rip` again")

    fetchers = []

    def make(node):
        fetchers.append(Fetcher(base_url, connect=node, backoff=backoff))
        return fetchers[-1]

    def preflight(fetcher):
        """Does this server (node) hold the build the install is on?"""
        last = None
        for name in current[:3]:
            try:
                fetch_table(fetcher, name, remote[name])
                return None
            except TableMismatch:
                return "mismatch"
            except FetchError as ex:
                last = "no usable answer (%s)" % ex
        return last

    pool = ThreadPoolExecutor(max(1, workers))

    def fetch_tables(fetcher):
        have = dict(db.execute("SELECT wad, hdr_crc FROM remote_only"))
        todo = sorted(n for n in remote if n not in local
                      and have.get(n) != remote[n][3]
                      and remote[n][1] > 0
                      and (not only or only.search(n)))
        failed = 0
        for name, fut in bounded(pool, lambda n: fetch_table(fetcher, n, remote[n]),
                                 todo, workers * 2):
            try:
                raw = fut.result()
                entries = read_journal(io.BytesIO(raw))[2]
            except (FetchError, TableMismatch, WadError) as ex:
                failed += 1
                log("  file table of %s not available: %s" % (name, ex))
                continue
            prev = {(r[0], r[1], r[2]): r for r in db.execute(PREV_SQL, (name,))}
            rows = _plan_remote_rows(name, entries, prev, out_root)
            with db:
                db.execute("DELETE FROM audio WHERE wad=?", (name,))
                db.executemany(AUDIO_INSERT, rows)
                db.execute("INSERT OR REPLACE INTO remote_only VALUES(?,?,?,?,?)",
                           (name, remote[name][0], remote[name][3],
                            len(entries), time.time()))
            stats["tables_fetched"] += 1
        return failed

    def build_tasks():
        known = dict(db.execute("SELECT wad, hdr_crc FROM remote_only"))
        work, skipped, stale = {}, {}, set()
        for r in db.execute(
                "SELECT wad, idx, name, offset, stored, size, is_zip, crc, "
                "out_rel, by_ext FROM audio WHERE status NOT IN "
                "('ok','not_audio') ORDER BY wad, offset, idx"):
            wad = r[0]
            if only and not only.search(wad):
                continue
            cat = category(wad, r[2])
            if cat not in cats:
                s = skipped.setdefault(cat, [0, 0])
                s[0] += 1
                s[1] += r[4]
                continue
            rec = remote.get(wad)
            if rec is None or r[4] == 0 or r[3] + r[4] > rec[0]:
                continue
            if wad in local:
                if local[wad][2] != rec[3] or local[wad][0] != rec[0]:
                    stale.add(wad)
                    continue
            elif known.get(wad) != rec[3]:
                continue  # its file table could not be fetched this time
            work.setdefault(wad, []).append(r)
        tasks = [(wad, start, end, rows) for wad in sorted(work)
                 for start, end, rows in coalesce(work[wad])]
        return tasks, skipped, stale

    def fetch_ranges(fetcher, tasks):
        failed, last, t1 = 0, time.time(), time.time()
        total = sum(t[2] - t[1] for t in tasks)
        got = 0
        for ti, (task, fut) in enumerate(bounded(
                pool, lambda t: fetcher.get("Data/GameData/" + t[0],
                                            (t[1], t[2] - 1)),
                tasks, workers * 2), 1):
            wad, start, _end, rows = task
            stats["requests"] += 1
            try:
                blob = fut.result()
            except FetchError as ex:
                failed += 1
                log("  %s bytes %d-%d: %s" % (wad, start, task[2] - 1, ex))
                continue
            got += len(blob)
            stats["downloaded_bytes"] += len(blob)
            for (wad, i, name, off, stored, size, is_zip, crc, rel,
                 by_ext) in rows:
                rel = norm_rel(rel) if rel else rel
                raw = blob[off - start: off - start + stored]
                status, data, adler = decode_entry(raw, stored, size, is_zip, crc)
                fmt = source = None
                if status == "ok":
                    if by_ext:
                        fmt = sniff(data[:64]) or ("empty" if not data else "unknown")
                    else:
                        fmt = sniff(data[:4096], strict=True)
                        if fmt is None:
                            status = "not_audio"
                            stats["not_audio"] += 1
                        else:
                            used = {norm_rel(x[0]).lower(): -1 for x in db.execute(
                                "SELECT out_rel FROM audio WHERE wad=? AND "
                                "out_rel IS NOT NULL", (wad,))}
                            rel = unique_rel(
                                used, [safe_component(wad[:-4])] + safe_parts(
                                    name + EXT_FOR_FMT.get(fmt, "")), i)
                elif status != "absent":
                    stats["bad_files"] += 1
                dur = None
                if status == "ok":
                    write_out(out_root, rel, data)
                    source = "cdn"
                    stats["written"] += 1
                    stats["written_bytes"] += len(data)
                    dur = duration_ms(data) or 0
                db.execute("UPDATE audio SET status=?, fmt=?, out_rel=?, "
                           "source=?, adler=?, updated=?, duration_ms=? "
                           "WHERE wad=? AND idx=?",
                           (status, fmt, rel, source, adler, time.time(), dur,
                            wad, i))
            if time.time() - last > 5 or ti == len(tasks):
                db.commit()
                last = time.time()
                el = max(time.time() - t1, 0.001)
                log("  [%4.0fs] %d/%d requests, %s of %s, %.1f MB/s, "
                    "%d failed" % (el, ti, len(tasks), fmt_size(got),
                                   fmt_size(total), got / 2**20 / el, failed))
        db.commit()
        return failed

    def one_pass(fetcher, label):
        tfail = fetch_tables(fetcher)
        tasks, skipped, stale = build_tasks()
        stats["stale_local_archives"] = len(stale)
        n_files = sum(len(t[3]) for t in tasks)
        n_bytes = sum(t[2] - t[1] for t in tasks)
        log("%s: %d files to fetch in %d requests (%s)%s"
            % (label, n_files, len(tasks), fmt_size(n_bytes),
               "".join("; leaving %d %s files (%s)" % (v[0], k, fmt_size(v[1]))
                       for k, v in sorted(skipped.items()))))
        if dry_run:
            stats["planned_files"], stats["planned_bytes"] = n_files, n_bytes
            return tfail, 0
        return tfail, fetch_ranges(fetcher, tasks)

    try:
        log("patch server: %s" % base_url)
        nodes = [connect]
        why = preflight(make(connect))
        if why and not connect and alt_nodes and not urlsplit(base_url).scheme == "https":
            log("the server node this computer is routed to gave %s; asking "
                "public DNS for other nodes of the same host" % why)
            nodes = []
            for node in node_finder(urlsplit(base_url).hostname):
                w2 = preflight(make(node))
                if w2 is None:
                    nodes, why = [node], None
                    break
                if w2 == "mismatch":
                    why = w2
        if why == "mismatch":
            raise WizError(
                "the patch server's files do not match this install's file "
                "list. The install is not on the build the server address "
                "points to: run the official launcher until it offers Play, "
                "close it, and run `rip` again (address used: %s)" % base_url)
        if why:
            raise WizError("the patch server did not give a usable answer: %s "
                           "(address used: %s). Check the connection, or pass "
                           "--base-url / --connect-ip." % (why, base_url))
        stats["nodes_used"].append(nodes[0] or "default")
        tfail, rfail = one_pass(make(nodes[0]), "download")
        if (tfail or rfail) and alt_nodes and not connect:
            # A CDN node can refuse particular files or byte ranges while its
            # siblings serve them. Try a few siblings for whatever is left.
            for node in node_finder(urlsplit(base_url).hostname):
                if node in nodes or preflight(make(node)) is not None:
                    continue
                nodes.append(node)
                stats["nodes_used"].append(node)
                log("%d requests were refused; retrying those through another "
                    "node of the same host (%s)" % (tfail + rfail, node))
                tfail, rfail = one_pass(make(node), "retry")
                if not (tfail or rfail):
                    break
        stats["tables_failed"], stats["requests_failed"] = tfail, rfail
        with db:
            set_meta(db, "base_url", base_url)
    finally:
        db.commit()
        pool.shutdown(wait=True)
        for f in fetchers:
            f.close()
    if stats["stale_local_archives"]:
        log("note: %d archives on disk changed since they were last read; run "
            "`extract` again before downloading from them"
            % stats["stale_local_archives"])
    return stats


# --------------------------------------------------------------------------
# stage 3: verify the output; stage 4: manifest; summary

def stage_verify(out_root, db, prune=False, log=print):
    """Re-read every extracted file and compare it with the archive's own
    checksum. Files in the output that nothing accounts for are reported
    (and removed with prune=True)."""
    stats = {"verified": 0, "verified_bytes": 0, "failed": 0,
             "failed_examples": [], "untracked": 0, "untracked_examples": [],
             "pruned": 0}
    tracked = set()
    rows = db.execute("SELECT wad, idx, name, size, is_zip, crc, out_rel, adler, "
                      "duration_ms FROM audio WHERE status='ok' "
                      "ORDER BY out_rel").fetchall()
    for wad, idx, name, size, is_zip, crc, rel, adler, dur in rows:
        rel = norm_rel(rel)
        tracked.add(rel.lower())
        why = None
        try:
            with open(out_path(out_root, rel), "rb") as o:
                data = o.read()
        except OSError:
            why = "file is missing"
        else:
            if len(data) != size:
                why = "size is %d, expected %d" % (len(data), size)
            elif not is_zip and ki_crc(data) != crc:
                why = "checksum mismatch"
            elif is_zip and (adler is None or zlib.adler32(data) != adler):
                why = "checksum mismatch"
        if why:
            stats["failed"] += 1
            if len(stats["failed_examples"]) < 20:
                stats["failed_examples"].append("%s (%s)" % (rel, why))
            # not 'ok' any more, so the next extract/download restores it
            db.execute("UPDATE audio SET status='damaged' WHERE wad=? AND idx=?",
                       (wad, idx))
        else:
            stats["verified"] += 1
            stats["verified_bytes"] += size
            if dur is None:
                # extracted by a version that did not record playing times
                db.execute("UPDATE audio SET duration_ms=? WHERE wad=? AND idx=?",
                           (duration_ms(data) or 0, wad, idx))
    db.commit()
    root = long_path(out_root)
    for d, dirs, files in os.walk(root):
        if d == root:
            dirs[:] = [x for x in dirs if x != STATE_DIR]
            continue  # files at the top level (the manifest) are ours
        for fn in files:
            rel = os.path.join(d, fn)[len(root) + 1:].replace(os.sep, "/")
            if rel.lower() in tracked:
                continue
            stats["untracked"] += 1
            if len(stats["untracked_examples"]) < 20:
                stats["untracked_examples"].append(rel)
            if prune:
                os.remove(os.path.join(d, fn))
                stats["pruned"] += 1
    if prune and stats["pruned"]:
        for d, _dirs, _files in os.walk(root, topdown=False):
            if d != root and os.path.basename(d) != STATE_DIR and not os.listdir(d):
                os.rmdir(d)
    log("verified %d files (%s): %d failed, %d untracked%s"
        % (stats["verified"], fmt_size(stats["verified_bytes"]), stats["failed"],
           stats["untracked"],
           " (%d removed)" % stats["pruned"] if prune else ""))
    for x in stats["failed_examples"]:
        log("  FAILED %s" % x)
    for x in stats["untracked_examples"][:10]:
        log("  untracked %s" % x)
    return stats


def stage_manifest(out_root, db, log=print):
    """Write <out>/_manifest.csv: one row per audio entry in the game."""
    label = {"ok": "extracted", "absent": "not_downloaded"}
    path = os.path.join(out_root, MANIFEST_NAME)
    n = 0
    with open(path, "w", newline="", encoding="utf-8-sig") as o:
        w = csv.writer(o)
        w.writerow(["archive", "path_in_archive", "category", "format",
                    "bytes", "status", "source", "extracted_to",
                    "duration_ms"])
        for wad, name, fmt, size, status, source, rel, by_ext, dur in db.execute(
                "SELECT wad, name, fmt, size, status, source, out_rel, by_ext, "
                "duration_ms FROM audio WHERE status <> 'not_audio' "
                "ORDER BY wad, name"):
            st = label.get(status, status)
            if not by_ext and status != "ok":
                st = "unexamined"  # no extension and not downloaded yet
            w.writerow([wad, name, category(wad, name), fmt or "", size, st,
                        source or "", norm_rel(rel) if status == "ok" else "",
                        dur if status == "ok" and dur else ""])
            n += 1
    log("manifest: %s (%d rows)" % (path, n))
    return {"rows": n, "path": path}


def page_data(db):
    """The list the listening page works from: every extracted file, grouped
    by folder so that each folder path is stored once."""
    folders, index, items = [], {}, []
    for wad, name, rel, size, dur in db.execute(
            "SELECT wad, name, out_rel, size, duration_ms FROM audio "
            "WHERE status='ok' AND out_rel IS NOT NULL"):
        rel = norm_rel(rel)
        folder, _, fname = rel.rpartition("/")
        items.append((folder.lower(), fname.lower(), folder, fname, dur or 0,
                      size, CATEGORIES.index(category(wad, name))))
    items.sort()
    rows = []
    for _fl, _nl, folder, fname, dur, size, cat in items:
        fi = index.get(folder)
        if fi is None:
            fi = index[folder] = len(folders)
            folders.append(folder)
        rows.append([fi, fname, dur, size, cat])
    return {"build": get_meta(db, "build") or "", "categories": list(CATEGORIES),
            "folders": folders, "items": rows}


def render_page(data, template_path=None):
    """The finished page as bytes: the template with the list filled in."""
    with open(template_path or PAGE_TEMPLATE, "r", encoding="utf-8",
              newline="") as f:
        template = f.read()
    if template.count(PAGE_PLACEHOLDER) != 1:
        raise WizError("listen_page.html must contain %s exactly once"
                       % PAGE_PLACEHOLDER)
    # "<" is escaped so that no file name can end the block that holds the data
    blob = json.dumps(data, separators=(",", ":")).replace("<", "\\u003c")
    return (template.replace(PAGE_PLACEHOLDER, blob)
            .replace("\r\n", "\n").encode("utf-8"))


def stage_page(out_root, db, log=print, template_path=None):
    """Write (or refresh) Listen.html, the offline listening page, in the
    output folder. The file is left alone when nothing in it would change."""
    template_path = template_path or PAGE_TEMPLATE
    path = os.path.join(out_root, PAGE_NAME)
    if not os.path.isfile(template_path):
        log("listening page skipped: %s is not next to wizaudio.py"
            % os.path.basename(template_path))
        return {"written": False, "reason": "template missing", "path": path}
    data = page_data(db)
    page = render_page(data, template_path)
    old = None
    if os.path.isfile(long_path(path)):
        with open(long_path(path), "rb") as f:
            old = f.read()
    changed = old != page
    if changed:
        tmp = long_path(path + ".part")
        with open(tmp, "wb") as o:
            o.write(page)
        os.replace(tmp, long_path(path))
    log("listening page: %s (%d sounds%s)"
        % (path, len(data["items"]), "" if changed else ", unchanged"))
    return {"written": True, "changed": changed, "path": path,
            "sounds": len(data["items"]), "bytes": len(page)}


def build_summary(db):
    remote = stored_filelist(db)
    cats = {c: {"extracted": 0, "extracted_bytes": 0, "missing": 0,
                "missing_bytes": 0, "unexamined": 0} for c in CATEGORIES}
    for wad, name, status, size, stored, by_ext in db.execute(
            "SELECT wad, name, status, size, stored, by_ext FROM audio "
            "WHERE status <> 'not_audio'"):
        c = cats[category(wad, name)]
        if status == "ok":
            c["extracted"] += 1
            c["extracted_bytes"] += size
        elif by_ext:
            c["missing"] += 1
            c["missing_bytes"] += stored
        else:
            c["unexamined"] += 1
    read_ok = {r[0] for r in db.execute(
        "SELECT wad FROM wadscan WHERE error IS NULL")}
    on_disk = {r[0] for r in db.execute("SELECT wad FROM ondisk")} or read_ok
    not_read = [n for n in on_disk if n not in read_ok]
    known = dict(db.execute("SELECT wad, hdr_crc FROM remote_only"))
    not_on_disk = [n for n in remote if n not in on_disk]
    unknown = [n for n in not_on_disk if known.get(n) != remote[n][3]]
    summary = {
        "tool_version": __version__,
        "build": get_meta(db, "build") or None,
        "base_url": get_meta(db, "base_url"),
        "archives": {
            "on_disk": len(on_disk),
            "on_disk_not_read": len(not_read),
            "in_current_build": len(remote),
            "not_on_disk": len(not_on_disk),
            "not_on_disk_bytes": sum(remote[n][0] for n in not_on_disk),
            "contents_unknown": len(unknown),
        },
        "audio": cats,
        # a category is complete only if nothing in it is missing AND every
        # archive of the build has been looked at
        "complete": {c: (v["missing"] == 0 and v["unexamined"] == 0
                         and not unknown and not not_read and bool(remote))
                     for c, v in cats.items()},
    }
    return summary


def print_summary(summary, log=print):
    a = summary["archives"]
    log("")
    log("build %s" % (summary["build"] or "unknown"))
    log("archives: %d on disk; %d of the build's %d are not on disk (%s)"
        % (a["on_disk"], a["not_on_disk"], a["in_current_build"],
           fmt_size(a["not_on_disk_bytes"])))
    log("%-10s %10s %10s   %10s %10s" % ("", "extracted", "", "missing", ""))
    for c in CATEGORIES:
        v = summary["audio"][c]
        log("%-10s %10d %7.2f GB   %10d %7.2f GB%s"
            % (c, v["extracted"], v["extracted_bytes"] / 2**30, v["missing"],
               v["missing_bytes"] / 2**30,
               "  (+%d unexamined)" % v["unexamined"] if v["unexamined"] else ""))
    log("complete: " + ", ".join("%s %s" % (c, "yes" if summary["complete"][c]
                                              else "NO") for c in CATEGORIES))
    if a["on_disk_not_read"]:
        log("  %d archives on disk were not read (limited by --only, or "
            "unreadable), so their audio is not counted." % a["on_disk_not_read"])
    if a["contents_unknown"]:
        log("  %d archives are not on disk and have not been looked at on the "
            "server, so what audio they hold is unknown." % a["contents_unknown"])
    lacking = [c for c in CATEGORIES if summary["audio"][c]["missing"]
               or summary["audio"][c]["unexamined"]]
    if a["contents_unknown"] or lacking:
        want = ("`--download` and the categories you want (music, sfx, "
                "dialogue, or all)" if a["contents_unknown"]
                else "`--download %s`" % " ".join(lacking))
        log("  A Wizard101 install only holds what the game has streamed so "
            "far. The rest can be fetched from KingsIsle's patch server by "
            "running again with %s; read the README first." % want)


# --------------------------------------------------------------------------
# command line

def _regex(text):
    try:
        return re.compile(text, re.I) if text else None
    except re.error as ex:
        raise WizError("bad --only pattern: %s" % ex)


def _expand_cats(values):
    cats = set()
    for v in values or []:
        cats.update(CATEGORIES if v == "all" else [v])
    return cats


def _base_url(args, install, log):
    if getattr(args, "base_url", None):
        return args.base_url if args.base_url.endswith("/") else args.base_url + "/"
    url, src = discover_base_url(install)
    if url:
        log("server address from %s" % src)
    return url


def _finish(out_root, db, run, log):
    summary = build_summary(db)
    summary["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    summary["output"] = os.path.abspath(out_root)
    summary["this_run"] = run
    problems = []
    ex = run.get("extract") or {}
    dl = run.get("download") or {}
    ve = run.get("verify") or {}
    if ex.get("archive_errors"):
        problems.append("%d archives could not be read" % ex["archive_errors"])
    if dl.get("tables_failed") or dl.get("requests_failed"):
        problems.append("%d server requests failed"
                        % (dl.get("tables_failed", 0) + dl.get("requests_failed", 0)))
    if dl.get("bad_files"):
        problems.append("%d downloaded files failed their checksum" % dl["bad_files"])
    if ve.get("failed"):
        problems.append("%d output files failed verification" % ve["failed"])
    summary["problems"] = problems
    with open(os.path.join(out_root, STATE_DIR, "last_run.json"), "w",
              encoding="utf-8") as o:
        json.dump(summary, o, indent=2)
    print_summary(summary, log)
    for p in problems:
        log("PROBLEM: %s" % p)
    log("output: %s" % os.path.abspath(out_root))
    return 1 if problems else 0


def cmd_rip(args, log):
    install = find_install(args.install)
    out_root = os.path.abspath(args.out)
    cats = _expand_cats(args.download)
    log("install: %s" % install)
    with closing(open_state(out_root)) as db:
        remote = load_filelist(install, db)
        if not remote:
            log("note: no PatchInfo\\LatestFileList.bin in the install, so "
                "archives that are not on disk cannot be counted")
        run = {"command": "rip", "install": install}
        run["extract"] = stage_extract(
            install, out_root, db, remote, deep=args.deep,
            only=_regex(args.only), log=log)
        if cats:
            run["download"] = stage_download(
                out_root, db, remote, _base_url(args, install, log), cats,
                workers=args.workers, connect=args.connect_ip,
                alt_nodes=not args.no_alt_nodes, only=_regex(args.only),
                log=log)
        run["verify"] = stage_verify(out_root, db, prune=args.prune, log=log)
        run["manifest"] = stage_manifest(out_root, db, log=log)
        if not args.no_page:
            run["page"] = stage_page(out_root, db, log=log)
        return _finish(out_root, db, run, log)


def cmd_page(args, log):
    out_root = os.path.abspath(args.out)
    with closing(open_state(out_root, create=False)) as db:
        result = stage_page(out_root, db, log=log)
    return 0 if result["written"] else 1


def cmd_extract(args, log):
    install = find_install(args.install)
    out_root = os.path.abspath(args.out)
    log("install: %s" % install)
    with closing(open_state(out_root)) as db:
        remote = load_filelist(install, db)
        run = {"command": "extract", "install": install}
        run["extract"] = stage_extract(
            install, out_root, db, remote, deep=args.deep,
            only=_regex(args.only), log=log)
        return _finish(out_root, db, run, log)


def cmd_download(args, log):
    install = find_install(args.install)
    out_root = os.path.abspath(args.out)
    with closing(open_state(out_root, create=False)) as db:
        remote = load_filelist(install, db)
        run = {"command": "download", "install": install}
        run["download"] = stage_download(
            out_root, db, remote, _base_url(args, install, log),
            _expand_cats(args.categories), workers=args.workers,
            connect=args.connect_ip, alt_nodes=not args.no_alt_nodes,
            dry_run=args.dry_run, only=_regex(args.only), log=log)
        return _finish(out_root, db, run, log)


def cmd_verify(args, log):
    out_root = os.path.abspath(args.out)
    with closing(open_state(out_root, create=False)) as db:
        run = {"command": "verify"}
        run["verify"] = stage_verify(out_root, db, prune=args.prune, log=log)
        return _finish(out_root, db, run, log)


def cmd_manifest(args, log):
    out_root = os.path.abspath(args.out)
    with closing(open_state(out_root, create=False)) as db:
        stage_manifest(out_root, db, log=log)
    return 0


def cmd_status(args, log):
    out_root = os.path.abspath(args.out)
    with closing(open_state(out_root, create=False)) as db:
        summary = build_summary(db)
    summary["output"] = out_root
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print_summary(summary, print)
    return 0


def build_parser():
    ap = argparse.ArgumentParser(
        prog="wizaudio",
        description="Rip sound effects, music and voice-over from a Wizard101 "
                    "install without modifying it. Start with `rip`.")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="command")

    def common(p, install=True):
        if install:
            p.add_argument("--install", metavar="DIR",
                           help="Wizard101 folder (the one holding Bin and "
                                "Data); found automatically if omitted")
        p.add_argument("--out", metavar="DIR", default="wizard101-audio",
                       help="output folder (default: ./wizard101-audio)")
        p.add_argument("-q", "--quiet", action="store_true")

    def net(p):
        p.add_argument("--base-url", metavar="URL",
                       help="patch server address ending in /LatestBuild/ "
                            "(default: read from the launcher log)")
        p.add_argument("--connect-ip", metavar="IP",
                       help="talk to this server node of the patch host")
        p.add_argument("--no-alt-nodes", action="store_true",
                       help="never look up other server nodes via public DNS")
        p.add_argument("--workers", type=int, default=4, metavar="N",
                       help="parallel connections (default 4)")

    cat_choices = CATEGORIES + ("all",)
    p = sub.add_parser("rip", help="do everything: extract, optionally "
                                   "download, verify, write the manifest")
    common(p)
    net(p)
    p.add_argument("--download", nargs="+", choices=cat_choices, metavar="CAT",
                   help="also fetch missing audio of these categories from "
                        "the patch server: music sfx dialogue, or all")
    p.add_argument("--prune", action="store_true",
                   help="delete output files that no longer match the game")
    p.add_argument("--deep", action="store_true",
                   help="look for audio inside every file type (slower)")
    p.add_argument("--only", metavar="REGEX", help="only archives matching this")
    p.add_argument("--no-page", action="store_true",
                   help="do not write Listen.html, the listening page")
    p.set_defaults(fn=cmd_rip)

    p = sub.add_parser("extract", help="stage 1: extract what is on disk")
    common(p)
    p.add_argument("--deep", action="store_true")
    p.add_argument("--only", metavar="REGEX")
    p.set_defaults(fn=cmd_extract)

    p = sub.add_parser("download", help="stage 2: fetch missing audio from "
                                        "the patch server (run extract first)")
    common(p)
    net(p)
    p.add_argument("categories", nargs="+", choices=cat_choices, metavar="CAT",
                   help="music sfx dialogue, or all")
    p.add_argument("--dry-run", action="store_true",
                   help="only report how much would be downloaded (still "
                        "fetches the small file tables)")
    p.add_argument("--only", metavar="REGEX")
    p.set_defaults(fn=cmd_download)

    p = sub.add_parser("verify", help="stage 3: re-check every output file")
    common(p, install=False)
    p.add_argument("--prune", action="store_true")
    p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("manifest", help="stage 4: rewrite _manifest.csv")
    common(p, install=False)
    p.set_defaults(fn=cmd_manifest)

    p = sub.add_parser("page", help="stage 5: write or refresh Listen.html, "
                                    "the offline listening page")
    common(p, install=False)
    p.set_defaults(fn=cmd_page)

    p = sub.add_parser("status", help="show what the output folder holds")
    common(p, install=False)
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_status)
    return ap


def main(argv=None):
    if sys.version_info < (3, 8):
        print("wizaudio needs Python 3.8 or newer", file=sys.stderr)
        return 2
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    args = build_parser().parse_args(argv)

    def log(msg):
        if not args.quiet:
            print(msg, flush=True)

    try:
        return args.fn(args, log)
    except WizError as ex:
        print("wizaudio: %s" % ex, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("wizaudio: interrupted; progress so far is saved, run the same "
              "command again to continue", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
