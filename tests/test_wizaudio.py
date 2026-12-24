"""Offline tests for wizaudio. Everything here is made up: the archives are
built in a temp folder and the "patch server" is a local HTTP server, so no
game data and no KingsIsle server is involved.

    python -m unittest discover -s tests -v
"""
import contextlib
import gzip
import hashlib
import http.server
import io
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
import unittest
import urllib.parse
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wizaudio as W  # noqa: E402

BUILD = "r1.Test_Build"
URL_PATH = "/WizPatcher/V_%s/LatestBuild/" % BUILD


def quiet(*_a):
    pass


def noise(seed, n):
    """n deterministic pseudo-random bytes."""
    out, i = b"", 0
    while len(out) < n:
        out += hashlib.sha256(("%s:%d" % (seed, i)).encode()).digest()
        i += 1
    return out[:n]


def mp3(seed, n=3000):
    return b"ID3\x03\x00\x00\x00\x00\x00\x0a" + noise(seed, n)


def mp3_bare(seed, frames=4):
    # MPEG-1 Layer III, 128 kbit/s, 44.1 kHz: 417-byte frames, no ID3 tag
    return b"".join(b"\xff\xfb\x90\x00" + noise("%s%d" % (seed, i), 413)
                    for i in range(frames))


def ogg(seed, n=2500):
    return b"OggS\x00\x02" + noise(seed, n)


def wav(seed, n=4000):
    body = noise(seed, n)
    return (b"RIFF" + struct.pack("<I", 36 + n) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, 22050, 44100, 2, 16)
            + b"data" + struct.pack("<I", n) + body)


def ogg_page(granule, payload, seq=0, flags=0):
    segs, n = [], len(payload)
    while n >= 255:
        segs.append(255)
        n -= 255
    segs.append(n)
    return (b"OggS\x00" + bytes([flags]) + struct.pack("<qIII", granule, 1, seq, 0)
            + bytes([len(segs)]) + bytes(segs) + payload)


def ogg_vorbis(rate, samples):
    """A structurally real Ogg Vorbis file (the audio packets are noise)."""
    ident = b"\x01vorbis" + struct.pack("<IBIiiiB", 0, 1, rate, 0, 0, 0, 0xB8) + b"\x01"
    return (ogg_page(0, ident, 0, 2) + ogg_page(0, b"\x03vorbis" + noise("c", 40), 1)
            + ogg_page(samples // 2, noise("a", 300), 2)
            + ogg_page(-1, noise("mid-packet", 120), 3)
            + ogg_page(samples, noise("b", 300), 4, 4))


def ogg_opus(samples_48k, pre_skip=312):
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, 2, pre_skip, 44100, 0, 0)
    return (ogg_page(0, head, 0, 2) + ogg_page(0, b"OpusTags" + noise("t", 20), 1)
            + ogg_page(samples_48k + pre_skip, noise("o", 200), 2, 4))


def mp3_xing(frames, kind=b"Xing"):
    # first frame: MPEG-1 Layer III stereo, so the VBR header sits 32 bytes in
    first = b"\xff\xfb\x90\x00" + bytes(32) + kind + struct.pack(">II", 1, frames)
    first += bytes(417 - len(first))
    return first + mp3_bare("after-xing", 3)


def utf16_text(text):
    return b"\xff\xfe" + text.encode("utf-16-le")


def build_wad(entries, version=1, absent=()):
    """entries: [(name, data, zipped)]. Returns (full, local, table_len):
    `full` is the complete archive as the server has it, `local` is the same
    archive with the entries named in `absent` left as zero placeholders."""
    stored = [(zlib.compress(d) if z else d) for _n, d, z in entries]
    table_len = 13 + (1 if version >= 2 else 0) + sum(
        21 + len(n.encode()) + 1 for n, _d, _z in entries)
    head = b"KIWAD" + struct.pack("<II", version, len(entries))
    if version >= 2:
        head += b"\x01"
    off, table, full, local = table_len, b"", b"", b""
    for (name, data, zipped), blob in zip(entries, stored):
        nm = name.encode() + b"\0"
        table += struct.pack("<IIIBII", off, len(data),
                             len(blob) if zipped else 0xFFFFFFFF,
                             1 if zipped else 0, W.ki_crc(blob), len(nm)) + nm
        full += blob
        local += bytes(len(blob)) if name in absent else blob
        off += len(blob)
    assert len(head + table) == table_len
    return head + table + full, head + table + local, table_len


def dml_table(name, fields, rows):
    tmpl = b""
    for fname, ftype in fields:
        tmpl += struct.pack("<H", len(fname)) + fname.encode() + bytes([ftype, 0x28])
    tmpl += (struct.pack("<H", 12) + b"_TargetTable" + bytes([9, 0x28])
             + struct.pack("<H", len(name)) + name.encode())
    out = struct.pack("<I", len(rows)) + b"\x02\x01" + struct.pack("<H", len(tmpl) + 4) + tmpl
    for row in rows:
        body = b""
        for (_fname, ftype), v in zip(fields, row):
            body += (struct.pack("<H", len(v)) + v.encode()) if ftype == 9 else struct.pack("<I", v)
        out += b"\x02\x02" + struct.pack("<H", len(body) + 4) + body
    return out


FILE_FIELDS = [("SrcFileName", 9), ("TarFileName", 9), ("FileType", 3),
               ("Size", 3), ("HeaderSize", 3), ("CompressedHeaderSize", 3),
               ("CRC", 3), ("HeaderCRC", 3)]


def make_filelist(archives):
    """archives: {name: (full_bytes, table_len)} -> LatestFileList.bin bytes"""
    data = dml_table("_TableList", [("Name", 9)],
                     [("About",)] + [(n[:-4],) for n in archives])
    data += dml_table("About", [("Version", 3)], [(1,)])
    data += dml_table("Base", FILE_FIELDS,
                      [("Bin/WizardGraphicalClient.exe", "", 1, 123, 0, 0, 7, 0)])
    for n, (full, tlen) in archives.items():
        data += dml_table(n[:-4], FILE_FIELDS, [(
            "Data/GameData/" + n, "", 3, len(full), tlen,
            len(gzip.compress(full[:tlen])), 0, W.ki_crc(full[:tlen]))])
    return data


class CDN:
    """A stand-in patch server: byte ranges, 403 for anything it does not
    have (like the real one), and an optional rule for dropping connections
    without answering (like a broken server node)."""

    def __init__(self, files, drop=None):
        self.files = dict(files)
        self.drop = drop or (lambda path, rng: False)
        self.requests = []
        cdn = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a):
                pass

            def do_GET(self):
                path = urllib.parse.unquote(self.path)
                rng = None
                h = self.headers.get("Range")
                if h:
                    m = re.match(r"bytes=(\d+)-(\d+)$", h)
                    rng = (int(m.group(1)), int(m.group(2)))
                cdn.requests.append((path, rng))
                if cdn.drop(path, rng):
                    self.close_connection = True
                    return  # hang up without a response
                body = cdn.files.get(path)
                if body is None:
                    msg = b"<html>Access Denied</html>"
                    self.send_response(403)
                    self.send_header("Content-Length", str(len(msg)))
                    self.end_headers()
                    self.wfile.write(msg)
                    return
                if rng:
                    part = body[rng[0]:rng[1] + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", "bytes %d-%d/%d"
                                     % (rng[0], rng[1], len(body)))
                else:
                    part = body
                    self.send_response(200)
                self.send_header("Content-Length", str(len(part)))
                self.end_headers()
                self.wfile.write(part)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.url = "http://127.0.0.1:%d%s" % (self.port, URL_PATH)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def game_v1():
    """A tiny made-up game: name -> (entries, version, absent names, on disk,
    has a separate .hdr.gz on the server)."""
    return {
        "Root.wad": ([
            ("Sound/Menu.mp3", mp3("menu"), False),
            ("GUI/Button.xml", b"<gui>" + b"x" * 500 + b"</gui>", True),
            ("Locale/English/Strings.lang", utf16_text("hello " * 400), True),
        ], 2, (), True, True),
        "Music-WorldData.wad": ([
            ("WC/Theme.mp3", mp3("wc-theme", 6000), False),
            ("WC/Combat.ogg", ogg("wc-combat", 5000), False),
            ("KT/Theme.ogg", ogg("kt-theme", 5000), False),
        ], 1, ("WC/Combat.ogg", "KT/Theme.ogg"), True, True),
        "Sound_Dynamic-WorldData.wad": ([
            ("Sound/Ambient/Wind.wav", wav("wind"), True),
            ("Sound/Ambient/Rain.wav", wav("rain"), True),
            ("Sound/Ambient/Bugs_LP_01", wav("bugs"), True),
            ("Character/Anim01", b"\x3b\x47\x61\x6d\x65" + noise("anim", 900), True),
            ("Sound/Mislabelled.mp3", wav("mislabelled", 800), False),
            ("Sound/Loose", wav("loose", 700), True),
            ("Sound/Bare.mp3", mp3_bare("bare"), False),
        ], 1, ("Sound/Ambient/Rain.wav", "Sound/Ambient/Bugs_LP_01",
               "Character/Anim01"), True, True),
        "Sound_Dialogue_WC-WorldData.wad": ([
            ("Sound/Dialogue/Hello_01.mp3", mp3("hello1"), False),
            ("Sound/Dialogue/Hello_02.mp3", mp3("hello2"), False),
        ], 1, ("Sound/Dialogue/Hello_02.mp3",), True, True),
        "Darkmoor-WorldData.wad": ([
            ("Sound/Howl.wav", wav("howl"), True),
            ("Sound/Music/DM_Theme.mp3", mp3("dm-theme", 7000), False),
            ("StateObjects/thing.nif", noise("nif", 3000), True),
        ], 1, (), False, True),
        "Sound_Dialogue_DM-WorldData.wad": ([
            ("Sound/Dialogue/Boo_01.mp3", mp3("boo1"), False),
        ], 1, (), False, False),
    }


class Fixture:
    """Builds the made-up install on disk and the matching server files."""

    def __init__(self, tmp, game):
        self.tmp = tmp
        self.install = os.path.join(tmp, "Wizard101")
        self.out = os.path.join(tmp, "out")
        self.gamedata = os.path.join(self.install, "Data", "GameData")
        for d in (self.gamedata, os.path.join(self.install, "PatchInfo"),
                  os.path.join(self.install, "Bin"),
                  os.path.join(self.install, "PatchClient", "BankA")):
            os.makedirs(d, exist_ok=True)
        self.server_files = {}
        self.apply(game)

    def apply(self, game):
        """(Re)write the install and server content for this build."""
        self.game = game
        self.payload = {}
        archives = {}
        for name, (entries, version, absent, on_disk, has_gz) in game.items():
            full, local, tlen = build_wad(entries, version, absent)
            archives[name] = (full, tlen)
            path = os.path.join(self.gamedata, name)
            if on_disk:
                with open(path, "wb") as f:
                    f.write(local)
            elif os.path.exists(path):
                os.remove(path)
            self.server_files[URL_PATH + "Data/GameData/" + name] = full
            gz = URL_PATH + "Data/GameData/" + name + ".hdr.gz"
            if has_gz:
                self.server_files[gz] = gzip.compress(full[:tlen])
            else:
                self.server_files.pop(gz, None)
            for n, d, _z in entries:
                self.payload[(name, n)] = d
        with open(os.path.join(self.install, "PatchInfo", "LatestFileList.bin"), "wb") as f:
            f.write(make_filelist(archives))
        with open(os.path.join(self.install, "Bin", "revision.dat"), "w") as f:
            f.write(BUILD + "\n")

    def write_log(self, url):
        with open(os.path.join(self.install, "PatchClient", "BankA",
                               "WizardLauncher.Log.txt"), "w") as f:
            f.write("12/23/26 17:55:41 [STAT] CORE_PATCH_SYS  Patcher.cpp 0869 "
                    "UrlPrefix=%s\n" % url.rstrip("/"))
            f.write("12/23/26 17:55:44 [STAT] CORE_HTTP_FILE x.cpp 2598 "
                    "WadDownloadEngine::OpenUrl (%sData/GameData/Root.wad).\n" % url)

    def install_fingerprint(self):
        fp = {}
        for d, _dirs, files in os.walk(self.install):
            for fn in files:
                p = os.path.join(d, fn)
                with open(p, "rb") as f:
                    fp[p] = (hashlib.sha256(f.read()).hexdigest(),
                             os.stat(p).st_mtime_ns)
        return fp

    def read_out(self, rel):
        with open(os.path.join(self.out, *rel.split("/")), "rb") as f:
            return f.read()

    def out_files(self):
        found = set()
        for d, dirs, files in os.walk(self.out):
            if d == self.out:
                dirs[:] = [x for x in dirs if x != W.STATE_DIR]
                continue
            for fn in files:
                found.add(os.path.relpath(os.path.join(d, fn), self.out).replace(os.sep, "/"))
        return found


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wizaudio-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fx = Fixture(self.tmp, game_v1())
        self._servers = []
        self._dbs = []

    def tearDown(self):
        for db in self._dbs:
            db.close()
        for s in self._servers:
            s.close()

    def cdn(self, drop=None, files=None):
        s = CDN(self.fx.server_files if files is None else files, drop)
        self._servers.append(s)
        return s

    def db(self):
        db = W.open_state(self.fx.out)
        self._dbs.append(db)
        return db

    def extract(self, db, **kw):
        remote = W.load_filelist(self.fx.install, db)
        return remote, W.stage_extract(self.fx.install, self.fx.out, db, remote,
                                       log=quiet, **kw)

    def download(self, db, remote, url, cats, **kw):
        kw.setdefault("node_finder", lambda host: [])
        return W.stage_download(self.fx.out, db, remote, url, cats, log=quiet,
                                backoff=0.01, **kw)

    def statuses(self, db):
        return {(w, n): s for w, n, s in db.execute(
            "SELECT wad, name, status FROM audio")}


class ExtractFromDisk(Base):
    def test_extracts_only_real_verified_audio(self):
        before = self.fx.install_fingerprint()
        db = self.db()
        _remote, stats = self.extract(db)
        self.assertEqual(stats["archive_errors"], 0)
        expected = {
            "Root/Sound/Menu.mp3": ("Root.wad", "Sound/Menu.mp3"),
            "Music-WorldData/WC/Theme.mp3": ("Music-WorldData.wad", "WC/Theme.mp3"),
            "Sound_Dynamic-WorldData/Sound/Ambient/Wind.wav":
                ("Sound_Dynamic-WorldData.wad", "Sound/Ambient/Wind.wav"),
            "Sound_Dynamic-WorldData/Sound/Mislabelled.mp3":
                ("Sound_Dynamic-WorldData.wad", "Sound/Mislabelled.mp3"),
            # no extension, but the bytes are a WAV: found by content
            "Sound_Dynamic-WorldData/Sound/Loose.wav":
                ("Sound_Dynamic-WorldData.wad", "Sound/Loose"),
            "Sound_Dynamic-WorldData/Sound/Bare.mp3":
                ("Sound_Dynamic-WorldData.wad", "Sound/Bare.mp3"),
            "Sound_Dialogue_WC-WorldData/Sound/Dialogue/Hello_01.mp3":
                ("Sound_Dialogue_WC-WorldData.wad", "Sound/Dialogue/Hello_01.mp3"),
        }
        self.assertEqual(self.fx.out_files(), set(expected))
        for rel, key in expected.items():
            self.assertEqual(self.fx.read_out(rel), self.fx.payload[key], rel)
        st = self.statuses(db)
        # placeholders are recognised as "not downloaded", never written
        self.assertEqual(st[("Music-WorldData.wad", "WC/Combat.ogg")], "absent")
        self.assertEqual(st[("Sound_Dynamic-WorldData.wad", "Sound/Ambient/Rain.wav")], "absent")
        # text that starts with a UTF-16 byte order mark is not an MP3
        self.assertNotIn(("Root.wad", "Locale/English/Strings.lang"), st)
        self.assertNotIn(("Root.wad", "GUI/Button.xml"), st)
        # the install is byte-for-byte and timestamp-for-timestamp untouched
        self.assertEqual(self.fx.install_fingerprint(), before)

    def test_second_run_writes_nothing(self):
        db = self.db()
        _r, first = self.extract(db)
        _r, second = self.extract(db)
        self.assertEqual(first["written"], 7)
        self.assertEqual(second["written"], 0)
        self.assertEqual(second["kept"], 7)

    def test_only_limits_archives_and_the_summary_says_so(self):
        db = self.db()
        _r, stats = self.extract(db, only=re.compile("^Root", re.I))
        self.assertEqual(stats["archives"], 1)
        self.assertEqual(self.fx.out_files(), {"Root/Sound/Menu.mp3"})
        s = W.build_summary(db)
        self.assertEqual(s["archives"]["on_disk"], 4)
        self.assertEqual(s["archives"]["on_disk_not_read"], 3)
        self.assertFalse(any(s["complete"].values()))

    def test_damaged_entry_is_not_written(self):
        path = os.path.join(self.fx.gamedata, "Music-WorldData.wad")
        with open(path, "rb") as f:
            data = bytearray(f.read())
        data[-1 - len(ogg("kt-theme", 5000)) - len(ogg("wc-combat", 5000)) - 10] ^= 0xFF
        with open(path, "wb") as f:
            f.write(data)
        db = self.db()
        self.extract(db)
        self.assertEqual(self.statuses(db)[("Music-WorldData.wad", "WC/Theme.mp3")],
                         "crc_mismatch")
        self.assertNotIn("Music-WorldData/WC/Theme.mp3", self.fx.out_files())

    def test_hostile_names_stay_inside_output(self):
        entries = [("../../evil.mp3", mp3("e1"), False),
                   ("C:/Windows/evil2.mp3", mp3("e2"), False),
                   ("Sound/CON.mp3", mp3("e3"), False),
                   ("Sound/A.mp3", mp3("e4"), False),
                   ("sound/a.mp3", mp3("e5"), False),
                   ("Sound/dots. /b.mp3", mp3("e6"), False)]
        game = {"Root.wad": (entries, 1, (), True, True)}
        fx = Fixture(os.path.join(self.tmp, "hostile"), game)
        db = W.open_state(fx.out)
        self._dbs.append(db)
        remote = W.load_filelist(fx.install, db)
        stats = W.stage_extract(fx.install, fx.out, db, remote, log=quiet)
        self.assertEqual(stats["written"], 6)
        files = fx.out_files()
        self.assertEqual(len(files), 6)
        root = os.path.realpath(fx.out)
        for rel in files:
            self.assertTrue(rel.startswith("Root/"), rel)
            real = os.path.realpath(os.path.join(fx.out, *rel.split("/")))
            self.assertTrue(real.startswith(root + os.sep), real)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "evil.mp3")))
        # every payload survived under some name, including the two that
        # differ only by letter case
        got = sorted(hashlib.sha256(fx.read_out(r)).hexdigest() for r in files)
        want = sorted(hashlib.sha256(d).hexdigest() for _n, d, _z in entries)
        self.assertEqual(got, want)

    def test_verify_catches_tampering_and_next_run_repairs(self):
        db = self.db()
        self.extract(db)
        good = self.fx.read_out("Root/Sound/Menu.mp3")
        target = os.path.join(self.fx.out, "Root", "Sound", "Menu.mp3")
        with open(target, "wb") as f:
            f.write(good[:-1] + bytes([good[-1] ^ 1]))
        v = W.stage_verify(self.fx.out, db, log=quiet)
        self.assertEqual((v["failed"], v["verified"]), (1, 6))
        _r, again = self.extract(db)
        self.assertEqual(again["written"], 1)
        self.assertEqual(self.fx.read_out("Root/Sound/Menu.mp3"), good)
        self.assertEqual(W.stage_verify(self.fx.out, db, log=quiet)["failed"], 0)

    def test_untracked_files_reported_then_pruned(self):
        db = self.db()
        self.extract(db)
        stray = os.path.join(self.fx.out, "Root", "Sound", "Old.mp3")
        with open(stray, "wb") as f:
            f.write(b"left over from an older build")
        v = W.stage_verify(self.fx.out, db, log=quiet)
        self.assertEqual((v["untracked"], v["pruned"]), (1, 0))
        self.assertTrue(os.path.exists(stray))
        v = W.stage_verify(self.fx.out, db, prune=True, log=quiet)
        self.assertEqual(v["pruned"], 1)
        self.assertFalse(os.path.exists(stray))
        self.assertEqual(len(self.fx.out_files()), 7)


class Download(Base):
    def test_fills_gaps_by_category(self):
        server = self.cdn()
        db = self.db()
        remote, _s = self.extract(db)
        s = W.build_summary(db)
        self.assertEqual(s["archives"]["not_on_disk"], 2)
        self.assertEqual(s["archives"]["contents_unknown"], 2)
        self.assertFalse(any(s["complete"].values()))

        d = self.download(db, remote, server.url, {"music", "sfx"})
        self.assertEqual((d["tables_failed"], d["requests_failed"], d["bad_files"]),
                         (0, 0, 0))
        got = {
            "Music-WorldData/WC/Combat.ogg": ("Music-WorldData.wad", "WC/Combat.ogg"),
            "Music-WorldData/KT/Theme.ogg": ("Music-WorldData.wad", "KT/Theme.ogg"),
            "Sound_Dynamic-WorldData/Sound/Ambient/Rain.wav":
                ("Sound_Dynamic-WorldData.wad", "Sound/Ambient/Rain.wav"),
            # extension-less placeholder: fetched, found to be a WAV
            "Sound_Dynamic-WorldData/Sound/Ambient/Bugs_LP_01.wav":
                ("Sound_Dynamic-WorldData.wad", "Sound/Ambient/Bugs_LP_01"),
            # from an archive that was never on disk
            "Darkmoor-WorldData/Sound/Howl.wav": ("Darkmoor-WorldData.wad", "Sound/Howl.wav"),
            "Darkmoor-WorldData/Sound/Music/DM_Theme.mp3":
                ("Darkmoor-WorldData.wad", "Sound/Music/DM_Theme.mp3"),
        }
        files = self.fx.out_files()
        for rel, key in got.items():
            self.assertIn(rel, files)
            self.assertEqual(self.fx.read_out(rel), self.fx.payload[key], rel)
        self.assertEqual(len(files), 7 + len(got))
        st = self.statuses(db)
        # the other extension-less placeholder turned out not to be audio
        self.assertEqual(st[("Sound_Dynamic-WorldData.wad", "Character/Anim01")], "not_audio")
        # voice-over was not asked for
        self.assertEqual(st[("Sound_Dialogue_WC-WorldData.wad", "Sound/Dialogue/Hello_02.mp3")], "absent")
        self.assertEqual(st[("Sound_Dialogue_DM-WorldData.wad", "Sound/Dialogue/Boo_01.mp3")], "absent")
        s = W.build_summary(db)
        self.assertEqual(s["complete"], {"music": True, "sfx": True, "dialogue": False})
        self.assertEqual(s["audio"]["dialogue"]["missing"], 2)
        self.assertEqual(s["archives"]["contents_unknown"], 0)
        # a whole archive is never requested: every .wad request is a range
        for path, rng in server.requests:
            if path.endswith(".wad"):
                self.assertIsNotNone(rng, path)

        d = self.download(db, remote, server.url, {"dialogue"})
        self.assertEqual(d["written"], 2)
        self.assertTrue(all(W.build_summary(db)["complete"].values()))
        v = W.stage_verify(self.fx.out, db, log=quiet)
        self.assertEqual((v["failed"], v["untracked"], v["verified"]), (0, 0, 15))
        # running it again asks the server for nothing but the preflight
        before = len(server.requests)
        d = self.download(db, remote, server.url, set(W.CATEGORIES))
        self.assertEqual((d["requests"], d["tables_fetched"]), (0, 0))
        self.assertLessEqual(len(server.requests) - before, 2)

    def test_dry_run_downloads_no_audio(self):
        server = self.cdn()
        db = self.db()
        remote, _s = self.extract(db)
        d = self.download(db, remote, server.url, set(W.CATEGORIES), dry_run=True)
        self.assertEqual(d["written"], 0)
        self.assertEqual(d["planned_files"], 9)
        self.assertEqual(len(self.fx.out_files()), 7)

    def test_broken_node_falls_back_to_another(self):
        # the first node hangs up on anything in the music archive past its
        # file table, and denies one whole archive: what the real CDN did
        def drop(path, rng):
            return path.endswith("Music-WorldData.wad") and rng and rng[0] > 200

        files = dict(self.fx.server_files)
        del files[URL_PATH + "Data/GameData/Darkmoor-WorldData.wad"]
        del files[URL_PATH + "Data/GameData/Darkmoor-WorldData.wad.hdr.gz"]
        sick = self.cdn(drop=drop, files=files)
        healthy = self.cdn()
        db = self.db()
        remote, _s = self.extract(db)
        d = self.download(db, remote, sick.url, set(W.CATEGORIES),
                          node_finder=lambda host: ["127.0.0.1:%d" % healthy.port])
        self.assertEqual((d["tables_failed"], d["requests_failed"]), (0, 0))
        self.assertEqual(len(d["nodes_used"]), 2)
        self.assertTrue(all(W.build_summary(db)["complete"].values()))
        self.assertEqual(W.stage_verify(self.fx.out, db, log=quiet)["failed"], 0)
        # without permission to look for other nodes it reports the failures
        fx2 = Fixture(os.path.join(self.tmp, "second"), game_v1())
        db2 = W.open_state(fx2.out)
        self._dbs.append(db2)
        remote2 = W.load_filelist(fx2.install, db2)
        W.stage_extract(fx2.install, fx2.out, db2, remote2, log=quiet)
        d2 = W.stage_download(fx2.out, db2, remote2, sick.url, set(W.CATEGORIES),
                              alt_nodes=False, log=quiet, backoff=0.01)
        self.assertGreater(d2["tables_failed"] + d2["requests_failed"], 0)
        self.assertFalse(W.build_summary(db2)["complete"]["music"])

    def test_wrong_build_on_server_is_refused(self):
        other = game_v1()
        for name in other:
            entries = other[name][0]
            entries.append(("Sound/Extra.mp3", mp3("extra-" + name), False))
        tmp2 = os.path.join(self.tmp, "newer")
        newer = Fixture(tmp2, other)
        server = self.cdn(files=newer.server_files)
        db = self.db()
        remote, _s = self.extract(db)
        with self.assertRaises(W.WizError) as cm:
            self.download(db, remote, server.url, set(W.CATEGORIES))
        self.assertIn("do not match", str(cm.exception))
        self.assertEqual(len(self.fx.out_files()), 7)

    def test_unreachable_server_is_reported(self):
        server = self.cdn(files={})
        db = self.db()
        remote, _s = self.extract(db)
        with self.assertRaises(W.WizError):
            self.download(db, remote, server.url, set(W.CATEGORIES))


class AfterAPatch(Base):
    def test_rerun_picks_up_changes_only(self):
        server = self.cdn()
        db = self.db()
        remote, _s = self.extract(db)
        self.download(db, remote, server.url, set(W.CATEGORIES))
        self.assertEqual(len(self.fx.out_files()), 15)

        # "patch": one track changed, one removed, one added (not on disk),
        # and an archive that used to be server-only got a new sound
        game = game_v1()
        game["Music-WorldData.wad"] = ([
            ("WC/Theme.mp3", mp3("wc-theme-remastered", 6100), False),
            ("KT/Theme.ogg", ogg("kt-theme", 5000), False),
            ("WC/New.ogg", ogg("wc-new", 4000), False),
        ], 1, ("KT/Theme.ogg", "WC/New.ogg"), True, True)
        game["Darkmoor-WorldData.wad"][0].append(("Sound/Bats.wav", wav("bats"), True))
        self.fx.apply(game)
        server.files.clear()
        server.files.update(self.fx.server_files)
        del server.requests[:]

        remote, ex = self.extract(db)
        self.assertEqual(ex["written"], 1)   # the remastered theme, from disk
        # everything else in the on-disk archives is left alone, including
        # KT/Theme.ogg, which was downloaded before and has not changed
        self.assertEqual(ex["kept"], 10)
        dl = self.download(db, remote, server.url, set(W.CATEGORIES))
        self.assertEqual(dl["written"], 2)   # WC/New.ogg and Sound/Bats.wav
        self.assertEqual(dl["tables_fetched"], 1)  # only the archive that changed
        v = W.stage_verify(self.fx.out, db, log=quiet)
        self.assertEqual(v["failed"], 0)
        self.assertEqual(v["untracked_examples"], ["Music-WorldData/WC/Combat.ogg"])
        self.assertEqual(self.fx.read_out("Music-WorldData/WC/Theme.mp3"),
                         mp3("wc-theme-remastered", 6100))
        self.assertEqual(self.fx.read_out("Music-WorldData/KT/Theme.ogg"),
                         ogg("kt-theme", 5000))
        W.stage_verify(self.fx.out, db, prune=True, log=quiet)
        self.assertNotIn("Music-WorldData/WC/Combat.ogg", self.fx.out_files())
        self.assertEqual(len(self.fx.out_files()), 16)
        self.assertTrue(all(W.build_summary(db)["complete"].values()))


class ListeningPage(Base):
    def page_text(self):
        with open(os.path.join(self.fx.out, W.PAGE_NAME), encoding="utf-8", newline="") as f:
            return f.read()

    def page_list(self, text=None):
        m = re.search(r'<script type="application/json" id="data">(.*?)</script>',
                      text or self.page_text(), re.S)
        return json.loads(m.group(1))

    def full_rip(self):
        server = self.cdn()
        db = self.db()
        remote, _s = self.extract(db)
        self.download(db, remote, server.url, set(W.CATEGORIES))
        return db

    def test_page_lists_exactly_what_was_extracted(self):
        db = self.full_rip()
        r = W.stage_page(self.fx.out, db, log=quiet)
        self.assertEqual((r["written"], r["changed"], r["sounds"]), (True, True, 15))
        text = self.page_text()
        # one self-contained file: the list is filled in, nothing is fetched from anywhere,
        # and nothing points at where it was built
        self.assertNotIn(W.PAGE_PLACEHOLDER, text)
        self.assertIsNone(re.search(r"https?://|file://|<link\b|<script[^>]+\bsrc=|@import|<img\b", text))
        self.assertNotIn(os.path.basename(self.tmp), text)
        self.assertNotIn("\r", text)
        for needed in ('id="list"', 'id="q"', 'id="au"', "encodeURIComponent", "Check that these files are here"):
            self.assertIn(needed, text)
        data = self.page_list(text)
        self.assertEqual(data["build"], BUILD)
        self.assertEqual(data["categories"], list(W.CATEGORIES))
        listed = {}
        for folder, name, dur, size, cat in data["items"]:
            listed[data["folders"][folder] + "/" + name] = (dur, size, data["categories"][cat])
        self.assertEqual(set(listed), self.fx.out_files())
        # each folder path is stored once
        self.assertEqual(len(data["folders"]), len(set(data["folders"])))
        self.assertEqual(listed["Music-WorldData/WC/Theme.mp3"][2], "music")
        self.assertEqual(listed["Darkmoor-WorldData/Sound/Music/DM_Theme.mp3"][2], "music")
        self.assertEqual(listed["Sound_Dialogue_DM-WorldData/Sound/Dialogue/Boo_01.mp3"][2], "dialogue")
        self.assertEqual(listed["Sound_Dynamic-WorldData/Sound/Ambient/Bugs_LP_01.wav"][2], "sfx")
        # playing time and size come from the files themselves
        wind = wav("wind")
        self.assertEqual(listed["Sound_Dynamic-WorldData/Sound/Ambient/Wind.wav"],
                         (round((len(wind) - 44) * 1000 / 44100), len(wind), "sfx"))
        self.assertEqual(listed["Sound_Dynamic-WorldData/Sound/Bare.mp3"][0], W.duration_ms(mp3_bare("bare")))
        # the page is not a stray file: verifying and pruning leave it alone
        v = W.stage_verify(self.fx.out, db, prune=True, log=quiet)
        self.assertEqual((v["untracked"], v["failed"]), (0, 0))
        self.assertEqual(self.page_text(), text)

    def test_page_is_rewritten_only_when_the_list_changes(self):
        db = self.full_rip()
        W.stage_page(self.fx.out, db, log=quiet)
        path = os.path.join(self.fx.out, W.PAGE_NAME)
        stamp = os.stat(path).st_mtime_ns
        r = W.stage_page(self.fx.out, db, log=quiet)
        self.assertEqual((r["written"], r["changed"]), (True, False))
        self.assertEqual(os.stat(path).st_mtime_ns, stamp)
        os.remove(os.path.join(self.fx.out, "Root", "Sound", "Menu.mp3"))
        W.stage_verify(self.fx.out, db, log=quiet)   # notices the missing file
        r = W.stage_page(self.fx.out, db, log=quiet)
        self.assertEqual((r["changed"], r["sounds"]), (True, 14))
        self.assertNotIn("Menu.mp3", self.page_text())

    def test_a_file_name_cannot_break_out_of_the_data_block(self):
        data = {"build": "", "categories": list(W.CATEGORIES),
                "folders": ["A/</script><script>alert(1)</script>"],
                "items": [[0, "x<y>&z.mp3", 0, 1, 1]]}
        text = W.render_page(data).decode("utf-8")
        self.assertEqual(text.count("</script>"), 2)   # the data block and the page's own script
        self.assertEqual(self.page_list(text), data)

    def test_the_script_only_reaches_for_what_is_on_the_page(self):
        # there is no browser in the test run, so this catches the slip that would break the page
        # silently: the script asking for an element or a drawing that the markup does not have
        with open(W.PAGE_TEMPLATE, encoding="utf-8") as f:
            html = f.read()
        ids = re.findall(r'\bid="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)), "an id is used twice")
        made_by_the_script = {"starCount"}                    # the count beside "Starred"
        wanted = set(re.findall(r"\$\('([^']+)'\)", html))
        self.assertGreater(len(wanted), 20)
        self.assertEqual(sorted(wanted - set(ids) - made_by_the_script), [])
        drawn = re.findall(r'<symbol id="i-([a-z]+)"', html)
        self.assertEqual(len(drawn), len(set(drawn)), "a drawing is defined twice")
        used = (set(re.findall(r'href="#i-([a-z]+)"', html)) | set(re.findall(r"icon\('([a-z]+)'\)", html))
                | set(re.findall(r"'#i-([a-z]+)'", html)))
        self.assertEqual(sorted(used - set(drawn)), [], "a drawing is used but not defined")
        self.assertEqual(sorted(set(drawn) - used), [], "a drawing is defined but never used")

    def test_missing_template_skips_the_page_without_failing(self):
        db = self.db()
        self.extract(db)
        r = W.stage_page(self.fx.out, db, log=quiet,
                         template_path=os.path.join(self.tmp, "not-here.html"))
        self.assertFalse(r["written"])
        self.assertFalse(os.path.exists(os.path.join(self.fx.out, W.PAGE_NAME)))

    def test_older_output_gets_playing_times_when_verified(self):
        db = self.db()
        self.extract(db)
        db.execute("UPDATE audio SET duration_ms=NULL")
        db.commit()
        W.stage_verify(self.fx.out, db, log=quiet)
        got = dict(db.execute("SELECT out_rel, duration_ms FROM audio WHERE status='ok'"))
        self.assertEqual(got["Sound_Dynamic-WorldData/Sound/Ambient/Wind.wav"],
                         round((len(wav("wind")) - 44) * 1000 / 44100))
        self.assertTrue(all(v is not None for v in got.values()))


class CommandLine(Base):
    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = W.main(list(argv))
        return code, out.getvalue()

    def test_page_command_and_no_page_switch(self):
        code, text = self.run_cli("rip", "--install", self.fx.install, "--out", self.fx.out,
                                  "--no-page")
        self.assertEqual(code, 0, text)
        page = os.path.join(self.fx.out, W.PAGE_NAME)
        self.assertFalse(os.path.exists(page))
        code, text = self.run_cli("page", "--out", self.fx.out)
        self.assertEqual(code, 0, text)
        self.assertTrue(os.path.exists(page))
        self.assertIn("7 sounds", text)
        code, text = self.run_cli("page", "--out", os.path.join(self.tmp, "never-ripped"))
        self.assertEqual(code, 2)

    def test_rip_end_to_end(self):
        server = self.cdn()
        self.fx.write_log(server.url)
        before = self.fx.install_fingerprint()
        code, text = self.run_cli("rip", "--install", self.fx.install,
                                  "--out", self.fx.out)
        self.assertEqual(code, 0, text)
        self.assertIn("complete: music NO", text)
        self.assertEqual(len(server.requests), 0)  # no network unless asked
        code, text = self.run_cli("rip", "--install", self.fx.install,
                                  "--out", self.fx.out, "--download", "all",
                                  "--no-alt-nodes")
        self.assertEqual(code, 0, text)
        self.assertIn("complete: music yes, sfx yes, dialogue yes", text)
        with open(os.path.join(self.fx.out, W.STATE_DIR, "last_run.json")) as f:
            last = json.load(f)
        self.assertEqual(last["complete"], {"music": True, "sfx": True, "dialogue": True})
        self.assertEqual(last["problems"], [])
        self.assertEqual(last["build"], BUILD)
        with open(os.path.join(self.fx.out, W.MANIFEST_NAME), encoding="utf-8-sig") as f:
            rows = f.read().strip().splitlines()
        self.assertEqual(len(rows), 1 + 15)
        self.assertTrue(rows[0].endswith(",duration_ms"))
        # a normal run also leaves the listening page in the output folder
        self.assertEqual(last["this_run"]["page"]["sounds"], 15)
        self.assertTrue(os.path.isfile(os.path.join(self.fx.out, W.PAGE_NAME)))
        code, text = self.run_cli("status", "--out", self.fx.out, "--json")
        self.assertEqual(json.loads(text)["audio"]["music"]["extracted"], 4)
        self.assertEqual(self.fx.install_fingerprint(), before)

    def test_usage_errors_exit_2(self):
        code, text = self.run_cli("rip", "--install", os.path.join(self.tmp, "nope"),
                                  "--out", self.fx.out)
        self.assertEqual(code, 2)
        self.assertIn("does not look like a Wizard101 install", text)
        code, text = self.run_cli("verify", "--out", os.path.join(self.tmp, "empty"))
        self.assertEqual(code, 2)

    def test_download_needs_server_address(self):
        code, _t = self.run_cli("extract", "--install", self.fx.install,
                                "--out", self.fx.out, "-q")
        self.assertEqual(code, 0)
        code, text = self.run_cli("download", "all", "--install", self.fx.install,
                                  "--out", self.fx.out)
        self.assertEqual(code, 2)
        self.assertIn("patch server address", text)


class Units(unittest.TestCase):
    def test_sniff(self):
        self.assertEqual(W.sniff(mp3("a")[:64]), "mp3")
        self.assertEqual(W.sniff(ogg("a")[:64]), "ogg")
        self.assertEqual(W.sniff(wav("a")[:64]), "wav")
        self.assertEqual(W.sniff(mp3_bare("a")[:4096], strict=True), "mp3")
        bom = utf16_text("some localized text " * 50)
        self.assertIsNone(W.sniff(bom[:4096], strict=True))
        self.assertIsNone(W.sniff(b"<xml>", strict=True))
        self.assertIsNone(W.sniff(b"RIFF\x10\x00\x00\x00AVI LIST", strict=True))
        self.assertIsNone(W.sniff(b"", strict=True))

    def test_playing_time(self):
        # WAV: exact, from the header (22,050 Hz 16-bit mono is 44,100 bytes a second)
        self.assertEqual(W.duration_ms(wav("a", 44100)), 1000)
        self.assertEqual(W.duration_ms(wav("a", 4410)), 100)
        # Ogg: exact, from the last page that finishes a packet
        self.assertEqual(W.duration_ms(ogg_vorbis(44100, 88200)), 2000)
        self.assertEqual(W.duration_ms(ogg_vorbis(22050, 11025)), 500)
        self.assertEqual(W.duration_ms(ogg_opus(96000)), 2000)
        # MP3 with a frame count: exact (1,000 frames of 1,152 samples at 44.1 kHz)
        self.assertEqual(W.duration_ms(mp3_xing(1000)), 26122)
        self.assertEqual(W.duration_ms(mp3_xing(1000, b"Info")), 26122)
        # MP3 without one: estimated from the bit rate, here within a few milliseconds
        plain = mp3_bare("cbr", 40)
        self.assertAlmostEqual(W.duration_ms(plain), 40 * 1152 * 1000 / 44100, delta=5)
        tagged = b"ID3\x03\x00\x00\x00\x00\x00\x14" + bytes(20) + plain + b"TAG" + bytes(125)
        self.assertEqual(W.duration_ms(tagged), W.duration_ms(plain))
        # anything it cannot read is "unknown", never a guess or a crash
        for junk in (b"", b"ID3", noise("junk", 5000), b"RIFF\x00\x00\x00\x00WAVE", b"OggS" + bytes(10),
                     ogg("not-really", 500), utf16_text("hello " * 100)):
            self.assertIsNone(W.duration_ms(junk))

    def test_category(self):
        self.assertEqual(W.category("Sound_Dialogue_GEN-WorldData.wad", "Sound/Dialogue/X.mp3"), "dialogue")
        self.assertEqual(W.category("Mob-WorldData.wad", "Sound/Dialogue/X.mp3"), "dialogue")
        self.assertEqual(W.category("Music-WorldData.wad", "WC/Theme.mp3"), "music")
        self.assertEqual(W.category("Azteca-WorldData.wad", "Sound/Music/AZ.mp3"), "music")
        self.assertEqual(W.category("Sound-WorldData.wad", "Sound/WC_Commons.mp3"), "sfx")

    def test_file_list_round_trip(self):
        full, _local, tlen = build_wad([("a.mp3", mp3("a"), False)])
        tables = W.parse_dml_tables(make_filelist({"Zone-One.wad": (full, tlen)}))
        self.assertEqual(tables["About"], [{"Version": 1}])
        rec = tables["Zone-One"][0]
        self.assertEqual(rec["SrcFileName"], "Data/GameData/Zone-One.wad")
        self.assertEqual((rec["Size"], rec["HeaderSize"]), (len(full), tlen))
        self.assertEqual(rec["HeaderCRC"], W.ki_crc(full[:tlen]))
        with self.assertRaises(ValueError):
            W.parse_dml_tables(make_filelist({"Zone-One.wad": (full, tlen)})[:-3])

    def test_archive_versions_and_checksum(self):
        for version in (1, 2):
            full, _local, tlen = build_wad(
                [("a.wav", wav("a"), True), ("b.mp3", mp3("b"), False)], version)
            v, flags, entries = W.read_journal(io.BytesIO(full))
            self.assertEqual(v, version)
            self.assertEqual(flags, 1 if version == 2 else None)
            self.assertEqual([e[0] for e in entries], ["a.wav", "b.mp3"])
            name, off, size, zsize, is_zip, crc = entries[0]
            status, data, adler = W.decode_entry(full[off:off + zsize], zsize, size, is_zip, crc)
            self.assertEqual((status, data), ("ok", wav("a")))
            self.assertEqual(adler, zlib.adler32(wav("a")))
        self.assertEqual(W.decode_entry(bytes(50), 50, 50, 0, 123)[0], "absent")
        with self.assertRaises(W.WadError):
            W.read_journal(io.BytesIO(b"PK\x03\x04 not an archive"))

    def test_coalesce(self):
        rows = [(None, None, None, 0, 100), (None, None, None, 100, 50),
                (None, None, None, 100000, 10), (None, None, None, 100010, 10)]
        self.assertEqual([(s, e, len(r)) for s, e, r in W.coalesce(rows)],
                         [(0, 150, 2), (100000, 100020, 2)])
        self.assertEqual(len(W.coalesce(rows, max_gap=1 << 20, max_span=1 << 30)), 1)


if __name__ == "__main__":
    unittest.main()
