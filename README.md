# 📁 FileFlow

> A file organizer with a modern web UI — zero external dependencies, single Python file.

![Python](https://img.shields.io/badge/python-3.8+-blue?style=flat-square&logo=python)
![License](https://img.shields.io/badge/license-MIT-green?style=flat-square)
![Zero deps](https://img.shields.io/badge/dependencies-zero-purple?style=flat-square)
![Platform](https://img.shields.io/badge/platform-linux%20%7C%20macOS%20%7C%20windows-lightgrey?style=flat-square)

---

## Demo

![FileFlow configuration screen](docs/screenshot-1.png)

FileFlow runs entirely on your machine (`127.0.0.1`) — there's no hosted live
demo, since the tool reads and moves/deletes files based on paths you type in,
which wouldn't be safe to expose on a public server. Run it locally instead:
see [Getting started](#getting-started) below — it takes one command.

---

## What it does

FileFlow scans a source folder and copies or moves its files into a destination
folder, using whichever of the three organizing modes you pick:

**Extension / year / month** (default) — sorts files by type and date, using
the file's actual creation date:

```
Source/                  Destination/
├── photo.jpg            ├── jpg/2024/03-March/photo.jpg
├── report.pdf            ├── pdf/2023/11-November/report.pdf
└── clip.mp4              └── mp4/2024/01-January/clip.mp4
```

**Year / month** — sorts by date only, so photos and videos from the same trip
stay together whatever their format:

```
Source/                  Destination/
├── IMG_1.heic           └── 2024/03-March/
├── IMG_2.jpg                ├── IMG_1.heic
└── clip.mp4                 ├── IMG_2.jpg
                             └── clip.mp4
```

**Keep folder structure** — mirrors the source tree exactly, 1:1, with no
reorganizing — only the other options (copy/move, extension filters, small-file
deletion, dedup, dry-run) still apply to decide *which* files get processed:

```
Source/                  Destination/
├── photo.jpg            ├── photo.jpg
└── vacation/             └── vacation/
    └── clip.mp4              └── clip.mp4
```

---

## Features

- **Modern web UI** — opens automatically in your browser, no installation needed
- **Folder picker** — browse to the source and destination folders with the mouse, with shortcuts to USB sticks and other drives, or type the paths
- **Copy or move** — choose what happens to the originals
- **Multiple sources** — organize several folders (e.g. Pictures, Downloads and a USB stick) into one destination in a single run, with duplicates detected across all of them. Sources can't overlap; in folder-structure mode each one keeps its own folder, and each one can be undone separately
- **Three organizing modes** — sort by extension/year/month, by year/month only, or mirror the source folder structure exactly (empty folders included, optionally with the source folder itself), with no reorganizing
- **Scan & pick extensions** — click "Scanează sursa" to list every extension actually found in the source (with a file count for each) as clickable chips, instead of typing extensions by hand and risking a typo
- **Filter by extension** — include only specific extensions or exclude others (e.g. `tmp log`); the chips above fill this in for you, but it stays editable as plain text too
- **Delete small files** — configurable size threshold (e.g. under 50 KB), with optional backup
- **Duplicate detection** — by file content (BLAKE2 hash), both within the source and against files already in the destination, so repeated runs only add what's new; only files with matching sizes are hashed, so large collections scan fast
- **Filename conflict resolution** — automatically appends a suffix if the file already exists
- **Dry-run mode** — full simulation with no actual changes made, including conflict-suffix previews
- **Live progress bar** — real-time updates as files are processed, with a Stop button to cancel a running job
- **Access warnings** — unreadable folders are counted and reported instead of being skipped silently
- **Date confidence score** — for photos and videos, the dates found in metadata, the file name and the folder name (`2020-03 Greece`) are checked against each other and the report shows how certain the result is, and why: 100% when metadata and file name agree, 80% metadata only, 60% file name only, 55% folder name only, 45% when the metadata only has a last-modified or import date, 40% when metadata and file name contradict each other, 20% when only the file date is left. A second source that confirms the date raises the score; a folder that contradicts it lowers it, but never overrides a capture date or a file name
- **Separate untrustworthy dates** — optionally, photos and videos scoring under 50% go into `fara_metadata/<ext>` (just `fara_metadata/` in year/month mode) instead of being sorted into a month that may be wrong; the results always show how many there are, even with this turned off
- **Safe copies** — checks free space before starting (except when skipping duplicates, where the needed size isn't known in advance), and a copy that fails midway doesn't leave a truncated file behind
- **Git repositories stay intact** — the two date-based modes leave any folder containing a git repo in place instead of scattering its files (use folder-structure mode to move one), and "delete small files" never touches files inside a repo
- **Undo** — every move or delete is journaled to `~/.fileflow/jurnale/` before it happens, so a run can be reverted from the UI, even after a restart or crash. Undo never overwrites existing files and can be resumed. Copies are not journaled (the originals are untouched), and small files deleted without backup cannot be recovered
- **Interactive report** — filterable and sortable table of all operations performed
- **Zero dependencies** — uses only the Python standard library

---

## Getting started

### Requirements

- Python 3.8+
- Nothing else

### Run

```bash
# Clone the repo
git clone https://github.com/Maggooo/fileflow.git
cd fileflow

# Start
python3 fileflow.py
```

Your browser opens automatically at `http://127.0.0.1:7491` (if that port is
taken, FileFlow tries the next free one up to 7500 and prints the URL).

### Linux — clean terminal output (suppress GPU/browser noise)

```bash
python3 fileflow.py 2>/dev/null
```

### Stop

Press `Ctrl+C` in the terminal.

---

## How it works

FileFlow spins up a minimal HTTP server using Python's built-in `http.server`, serves the entire web UI as inline HTML/CSS/JS, and exposes eight endpoints:

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/` | GET | Serves the web interface |
| `/foldere` | GET | Lists the subfolders of a folder, for the folder picker (requires token) |
| `/scaneaza` | GET | Scans the source folders (repeat the `sursa` parameter for several) and returns a count of files per extension plus the number of unreadable folders and of HEIC photos whose date can't be read (requires token) |
| `/start` | POST | Receives config and starts organizing in a background thread (requires token) |
| `/stop` | POST | Requests cancellation of the running job (requires token) |
| `/progress` | GET | Returns current state (progress + result) |
| `/jurnale` | GET | Lists the 10 most recent runs that can still be undone (requires token) |
| `/undo` | POST | Receives a run id from `/jurnale` and moves its files back in a background thread (requires token) |

The UI polls `/progress` every 400ms until the job is complete. State-changing or path-disclosing requests (`/start`, `/stop`, `/undo`, `/scaneaza`, `/foldere`, `/jurnale`) are protected by a random per-run token (`X-FileFlow-Token` header) generated at startup, so only the page served by that instance can trigger them. The server also validates the `Host` header (blocking DNS-rebinding attacks) and sends strict security headers (`Content-Security-Policy`, `X-Frame-Options`, `X-Content-Type-Options`); the page makes no external requests at all.

If [Pillow](https://pypi.org/project/Pillow/) is installed, FileFlow reads the EXIF `DateTimeOriginal` tag for more accurate photo dates, falling back to an embedded XMP capture date when EXIF has none. EXIF `DateTime` (last modified) and XMP `DateAcquired` (import date) are treated as weak dates. HEIC photos (the iPhone default) additionally need [pillow-heif](https://pypi.org/project/pillow-heif/). If no metadata date is found, a date in the photo's file name is used (`IMG-20240315-WA0001.jpg`, `Screenshot_2024-03-15...`, `15-03-2024`, `FB_IMG_1584267000000`; ambiguous ones like `03-04-2024` are ignored), then one in the name of a folder inside the source, and only then the file timestamp. For videos, the recording date stored inside MP4/MOV/M4V/3GP files is read without any library; if it contradicts the file name, the older date is used. Both libraries are optional enhancements — the core tool still has zero required dependencies.

---

## Repository structure

```
fileflow/
├── fileflow.py   # everything — server + logic + UI
├── test_fileflow.py   # tests — python3 -m unittest
├── docs/
│   └── screenshot-1.png
├── README.md
├── LICENSE
└── .gitignore
```

---

## License

MIT — see [LICENSE](LICENSE)
