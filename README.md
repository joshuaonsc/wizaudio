# wizaudio

Rip the sound effects, music and voice-over out of a Wizard101 install into
ordinary `.mp3`, `.ogg` and `.wav` files, without modifying the install.

It is one Python file that uses only the standard library. It reads the
game's `.wad` archives itself, so no separate unpacker is needed.

It has only been tested against an install made with KingsIsle's own
Wizard101 launcher. The Steam version of the game has not been tested.

This project is not affiliated with or endorsed by KingsIsle Entertainment.
See [Legal](#legal) before you use or share anything it produces.

## Read this first

These five points decide whether a rip is complete. They apply equally to a
person and to an AI agent running the tool on someone's behalf.

1. **An install does not contain all of the game's audio.** Wizard101
   streams content on demand. The launcher keeps the *file table* of every
   archive up to date, but the sound data itself is only downloaded when the
   game needs it. Sounds you have not met in game are empty placeholders
   inside their archive, and archives for zones you never visited are not on
   disk at all. On the long-used install this tool was developed against
   (build `r816570.Wizard_1_620_0_Live`, December 2026), 42,017 of the
   game's 78,297 audio files were on disk.

2. **A complete rip therefore needs a download step, and it is off by
   default.** `--download` fetches the missing audio from KingsIsle's patch
   server, the same server the launcher uses. Because that contacts a third
   party's servers and may be restricted by their Terms of Use, the tool
   never does it unless asked. If you run this for someone else, get their
   agreement first. Details are under [The download step](#the-download-step).

3. **Patch first.** Run the official launcher until it offers *Play*, then
   close the launcher and the game. The tool takes the current build, the
   list of archives and the server address from files the launcher writes
   while patching. If the install is not on the build the server address
   points to, the download step refuses to run and says so.

4. **One command runs every step in the right order.** `rip` extracts,
   optionally downloads, verifies and writes a manifest. The individual
   steps exist as separate commands, but you do not need them. See
   [What `rip` does](#what-rip-does).

5. **Check the result instead of assuming it.** Every run ends with a
   `complete:` line per category, and writes the same information to
   `.wizaudio/last_run.json` in the output folder. Exit code 0 means the run
   had no errors; it does **not** mean the rip is complete. See
   [Checking the result](#checking-the-result).

## Requirements

- Windows. The tool was developed and tested on Windows 11 only.
- Python 3.8 or newer (developed and tested on 3.10). There is nothing to
  `pip install`.
- A Wizard101 install that the official launcher has patched. Only the
  standalone install from KingsIsle's own launcher has been tested. The
  Steam version has not been tested at all. It may work if you pass
  `--install`, but treat that as unverified.
- Disk space. On the build above: about 4 GB for all music and sound
  effects, and about 5.5 GB more for all voice-over.

## Quick start

```
python wizaudio.py rip
```

Extracts everything that is on disk, verifies it, writes the manifest and
prints what is still missing. No network access.

```
python wizaudio.py rip --download music sfx
```

The same, and then fetches the missing music and sound effects from
KingsIsle's patch server (1.23 GB on the install above).

```
python wizaudio.py rip --download all
```

Also fetches all voice-over (another 3.75 GB on the install above).

The install is found automatically from the `WIZARD101_DIR` environment
variable, the Windows uninstall entry, or the standard folders. Otherwise
pass `--install "D:\path\to\Wizard101"` (the folder that contains `Bin` and
`Data`). Output goes to `.\wizard101-audio` unless you pass `--out`.

## What `rip` does

| # | Stage | Standalone command | What it does | Network |
|---|---|---|---|---|
| 1 | Extract | `extract` | Reads every archive in `Data\GameData` and writes each audio entry whose bytes are on disk and match the archive's checksum. Records which entries are placeholders. | None |
| 2 | Download (only with `--download`) | `download CAT...` | Fetches the file tables of archives that are not on disk, then the missing audio by byte range. Each file is checked against its checksum before it is written. | KingsIsle's patch server |
| 3 | Verify | `verify` | Re-reads every output file and compares it with the archive's checksum. Reports output files that nothing accounts for. | None |
| 4 | Manifest | `manifest` | Writes `_manifest.csv`, one row per audio entry in the game. | None |

`rip` runs 1, then 2 if `--download` was given, then 3 and 4, and prints a
summary. `status` prints that summary again without doing anything.

If you run stages by hand, two rules apply:

- `extract` comes first, and must be run again after every game patch.
  `download` only trusts an archive on disk if `extract` has read it since
  it last changed.
- `download`, `verify`, `manifest` and `status` need the `.wizaudio` folder
  that `extract` creates inside the output folder.

An earlier version of this tool was six separate commands (`index`,
`filelist`, `extract`, `fetch`, `verify`, `manifest`) that had to be run in
order, with paths and the server address typed by hand. `rip` replaces that.
Instructions that mention those commands are obsolete.

### Options

| Option | Applies to | Meaning |
|---|---|---|
| `--install DIR` | `rip`, `extract`, `download` | Wizard101 folder. Found automatically if omitted. |
| `--out DIR` | all | Output folder. Default `./wizard101-audio`. |
| `--download CAT...` | `rip` | Categories to fetch: `music`, `sfx`, `dialogue`, or `all`. |
| `--prune` | `rip`, `verify` | Delete output files that no longer match the game. |
| `--deep` | `rip`, `extract` | Look for audio inside every file type. Slower. By default the very common non-audio types (`.xml`, `.dds`, `.nif`, `.kf`, `.kfm`) are skipped. |
| `--only REGEX` | `rip`, `extract`, `download` | Limit the run to archives whose file name matches. The summary will say the rip is incomplete. |
| `--dry-run` | `download` | Report how much would be downloaded. Still fetches the small file tables. |
| `--base-url URL` | `rip`, `download` | Patch server address ending in `/LatestBuild/`. Default: read from the launcher log. |
| `--connect-ip IP` | `rip`, `download` | Use this server node of the patch host. |
| `--no-alt-nodes` | `rip`, `download` | Never ask public DNS for other server nodes. |
| `--workers N` | `rip`, `download` | Parallel connections. Default 4. |
| `--json` | `status` | Print the summary as JSON. |
| `-q` | all | Quiet. |

## The download step

**Where the address comes from.** The launcher logs the patch server address
for the current build (`UrlPrefix=...` in
`PatchClient\BankA\WizardLauncher.Log*.txt`), and the build id is in
`Bin\revision.dat`. The address contains the build id, so it changes with
every game patch. That is why patching first matters. `--base-url` overrides
it.

**What is requested.**

- The file tables of archives that are not on disk. They are small: 977
  archives came to 2.5 MB on the build above.
- The byte ranges that hold missing audio in the categories you asked for.
  A whole archive is never downloaded, and nothing that is not audio is
  requested. The one exception is an entry with no file extension: its type
  can only be told from its bytes, so it is fetched and kept only if it
  turns out to be audio.

**What is checked.**

- Before anything else, one file table is fetched and compared with the
  launcher's list. If they differ, the server address is for a different
  build than the install, and the step stops.
- Every file is compared with the checksum in the archive's file table
  before it is written. The checksum is a CRC-32, which catches corruption,
  not deliberate tampering.
- The connection is plain HTTP, as the launcher's is. The patch host does
  not present a valid HTTPS certificate under its own name.

**If a server node misbehaves.** The patch host is served by a CDN with many
nodes. During development the node one connection was routed to refused 18
specific 2 MB segments of the music archive and 14 whole archives, while
other nodes of the same host served them. When requests are refused, the
tool asks three public DNS resolvers (`8.8.8.8`, `1.1.1.1`, `9.9.9.9`) for
other addresses of the same host and retries what is left through them. It
still asks for the same host name and verifies every file the same way.
`--no-alt-nodes` turns this off. `--connect-ip` picks a node by hand.

**Load on the server.** Four connections by default. Neighbouring entries
are merged into one request of up to 8 MB; a single larger file is one
request of its own. A second run asks only for what is still missing.

## Output

```
wizard101-audio/
  _manifest.csv
  .wizaudio/                     state and last_run.json; keep this folder
  Music-WorldData/WC/WizardCity2M.mp3
  Sound_Dynamic-WorldData/Sound/Ambient/...
  Sound_Dialogue_GEN-WorldData/Sound/Dialogue/...
  Root/Sound/Menu.mp3
```

- One folder per game archive, with the game's internal paths kept.
  Characters Windows does not allow are replaced with `_`. If two entries
  would land on the same path, the later one gets `~<number>` before its
  extension.
- Files are the game's own bytes. Nothing is converted or re-encoded.
- An entry with no extension that turns out to be audio gets the extension
  that matches its content.
- A few files are mislabelled by the game. On the build above, 29 files
  named `.mp3` contain WAV data. The manifest's `format` column gives the
  real format.

**Manifest columns.** `archive`, `path_in_archive`, `category`, `format`,
`bytes`, `status`, `source`, `extracted_to`.

- `status` is `extracted`, `not_downloaded`, `unexamined` (no extension and
  not downloaded, so not yet known to be audio), or an error such as
  `crc_mismatch` or `damaged`.
- `source` is `install` (read from disk) or `cdn` (downloaded).

**Categories are rough.** They come from archive and folder names only:

- `dialogue`: archives named `Sound_Dialogue*`, or a folder starting with
  `Dialogue`.
- `music`: the `Music-WorldData` archive, or `music` anywhere in the path.
- `sfx`: everything else. That includes ambience, and some older music
  tracks that the game keeps among its sounds, for example
  `Sound-WorldData/Sound/WizardCity1M.mp3`.

### Checking the result

The last lines of a run look like this:

```
build r816570.Wizard_1_620_0_Live
archives: 2761 on disk; 977 of the build's 3735 are not on disk (4.83 GB)
            extracted                 missing
music            1429    1.33 GB            0    0.00 GB
sfx             24403    2.61 GB            0    0.00 GB
dialogue        26004    1.77 GB        26461    3.75 GB
complete: music yes, sfx yes, dialogue NO
```

A category is `yes` only when nothing in it is missing **and** every archive
of the build has been looked at. After a plain `rip` with no `--download`,
every category says `NO`, because the contents of the archives that are not
on disk are still unknown.

`.wizaudio/last_run.json` holds the same facts for scripts (abridged here):

```json
{
  "build": "r816570.Wizard_1_620_0_Live",
  "archives": {"on_disk": 2761, "on_disk_not_read": 0, "in_current_build": 3735,
               "not_on_disk": 977, "contents_unknown": 0},
  "audio": {"music": {"extracted": 1429, "missing": 0, "unexamined": 0}},
  "complete": {"music": true, "sfx": true, "dialogue": false},
  "problems": []
}
```

Exit codes: `0` the run had no errors, `1` it finished with problems (listed
under `problems`), `2` it could not start (bad arguments or a missing
prerequisite), `130` interrupted.

## Updating after a game patch

Patch with the launcher, close it, and run the same `rip` command again
with the same `--out`. The state in `.wizaudio` makes this incremental:

- Files whose name, size and checksum are unchanged are left alone.
- Changed and new files are extracted, or downloaded if you pass
  `--download`.
- Files the game no longer has, and old versions of files whose new version
  has not been obtained yet, are reported as `untracked`. They stay in the
  output folder until you pass `--prune`.

If you delete `.wizaudio`, the next run starts from nothing: it re-extracts
everything from disk and downloads again whatever is not on disk.

## When something goes wrong

| Message or symptom | Cause | What to do |
|---|---|---|
| `could not find a Wizard101 install` | Not in the registry or a standard folder. | Pass `--install`. |
| `no PatchInfo\LatestFileList.bin` or `could not find the patch server address` | The launcher has not patched this install, or its logs are gone. | Run the launcher until *Play*, close it, retry. Or pass `--base-url`. |
| `the patch server's files do not match this install's file list` | The install is on a different build than the server address. | Patch with the launcher, then run `rip` again. |
| `no archive on disk matches the launcher's file list` | The install is in the middle of a patch. | Let the launcher finish, then run `rip` again. |
| `N server requests failed` | Network trouble, or a server node that refuses some files. | Run the same command again; it asks only for what is missing. If it persists, try `--connect-ip`. |
| `N archives could not be read` | An archive is damaged or was being rewritten. | Close the launcher and the game, run again. |
| `N output files failed verification` | A file in the output folder was changed or damaged. | Run `rip` again; it restores those files. |
| `untracked` files reported | Left over from an older build. | Keep them, or remove them with `--prune`. |
| Every category says `NO` after a plain `rip` | Expected. See point 1 at the top. | Add `--download`. |

## What it does to the install

Nothing. Game files are opened read-only, with sharing flags that let the
launcher and the game keep writing, replacing or deleting them at the same
time. Nothing is written inside the install folder, no file mappings are
created on game files, and the tool does not touch the game process, log in,
or change any setting.

Running it while the launcher is patching is safe for the install, but it
may catch archives half-updated. Entries that fail their checksum are simply
not written. Run it again when the launcher has finished.

## For AI agents and scripts

- Ask the person before using `--download`. It sends requests to a third
  party's servers and may be restricted by their Terms of Use. A plain `rip`
  needs no permission beyond reading the install.
- Make sure the install has been patched by the official launcher and that
  the launcher and game are closed. You cannot patch it yourself.
- If the install came from Steam, tell the person that this path is
  untested before you rely on the result.
- Run `rip` once. Do not chain the individual stage commands unless you are
  debugging.
- Decide success from `.wizaudio/last_run.json`, not from the exit code
  alone: `problems` must be empty, and `complete` must be `true` for each
  category the person asked for.
- If `complete` is `false` for a category that was downloaded, read
  `problems` and the table above. Re-running the same command is safe and
  resumes where it stopped.
- Never write, move or delete anything inside the install folder.
- Never commit the output folder or any game file to a repository. The
  `.gitignore` here already excludes them.
- Reuse the same `--out` folder for later runs and keep `.wizaudio` in it.

## How it works

The module docstring at the top of `wizaudio.py` documents the formats this
relies on: the KIWAD archive layout and its checksum, how placeholders look,
the launcher's binary file list, and how the patch server is addressed. They
were worked out from one live install. If a game update changes any of
them, the tool fails with a message or a checksum mismatch. It does not
write wrong files.

## Tests

```
python -m unittest discover -s tests -v
```

The tests build made-up archives in a temp folder and run a local stand-in
for the patch server. They use no game data and contact no outside server.
They cover extraction, placeholder detection, download by category, the
server-node fallback, refusing a mismatched build, re-running after a
patch, and hostile file names inside an archive.

## Limitations

- Tested on one Windows 11 machine, against one install of the US game
  made with KingsIsle's own launcher, on the build named above. The Steam
  version, other regions and the test realm have not been tried.
- Audio only. Textures, models and other assets are not extracted.
- Audio is recognised by file extension, plus a look at the content of
  files with no or unusual extensions. Audio hidden under a common
  non-audio extension would be found only with `--deep`, and only if it is
  on disk.
- Category labels are heuristics. See [Output](#output).
- The formats belong to the game and can change without notice.

## Legal

The code in this repository is released under the MIT License; see
[LICENSE](LICENSE). That license covers this tool only, not any game
content.

Wizard101 and its audio are the property of KingsIsle Entertainment. This
repository contains no game files, and none should be added to it.

Audio you extract remains KingsIsle's copyrighted material. Do not
redistribute it. Whether extracting it, or fetching it from the patch
server with a tool other than the official client, is permitted is governed
by KingsIsle's Terms of Use. Read them and decide for yourself. You use
this tool at your own risk.
