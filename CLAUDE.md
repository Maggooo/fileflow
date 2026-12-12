# FileFlow

File organizer with a self-contained web UI. Single Python file, zero required
external dependencies (Pillow is optional, used only for EXIF/XMP photo dates;
pillow-heif is optional on top of it, for HEIC).

## Running

```bash
python3 fileflow.py
```

Opens `http://127.0.0.1:7491` automatically. Ctrl+C to stop.

## Structure

Everything lives in [fileflow.py](fileflow.py) — there is no other source file
besides the tests in [test_fileflow.py](test_fileflow.py):

- **Organizing logic** (`organizeaza`, `obtine_data_creare`, `hash_fisier`,
  `rezolva_conflict`, `colecteaza_fisiere`) — pure functions, no server
  dependency. This is where file-moving/copying/dedup/filtering behavior lives.
  `obtine_data_creare` returns `(data, incredere, explicatie)` — `incredere` is
  a 0-100 score for photos (`EXTENSII_EXIF`) and videos (`EXTENSII_VIDEO`), based
  on whether metadata, file name, folder name and file date confirm each other
  (folder names only confirm or fill in, never override a capture date or a
  file name; last-modified/import metadata is a weak date); it is `None`
  for other file types, where only the file date exists. `organizeaza` shows the
  score in the report and routes files below `PRAG_INCREDERE` into
  `FOLDER_FARA_METADATA` when `separa_fara_data` is on.
  Copy and move files only through `copiaza`/`muta`, never `shutil` directly:
  they remove the truncated file left behind by an interrupted copy.
- **Undo journal** (`Jurnal`, `citeste_jurnal`, `lista_jurnale`, `anuleaza`) —
  one JSONL file per source folder per run in `~/.fileflow/jurnale/`
  (`cfg["surse"]` is a list; `valideaza_cfg` rejects overlapping sources). Anything that removes a file
  from the source must call `jurnal.adauga(...)` *before* touching the disk, and
  `inchide_op` if the operation then fails. `anuleaza` must never overwrite.
- **`HTML`** — the entire frontend (HTML/CSS/JS) as one triple-quoted string,
  served inline by the server. There is no separate static file or build step.
- **`Handler`** (`http.server.BaseHTTPRequestHandler` subclass) — routes
  `/`, `/foldere`, `/scaneaza`, `/start`, `/stop`, `/progress`, `/jurnale`, `/undo`. See README.md's "How it
  works" section for the endpoint table.
- **`state`** — a single global dict shared between request threads and
  the background worker thread spawned per `/start` or `/undo` call. The server is a
  `ThreadingHTTPServer`; `state_lock` guards the "already running" check so
  only one job can run at a time (`/start` returns 409 if already running).
  A `threading.Event` in `state["stop_event"]` lets `/stop` cancel the job.

## Conventions to preserve

- **Identifiers are Romanian** (`sursa`, `destinatie`, `metoda`, `sterge_mici`,
  `omit_duplicate`, etc.), and the UI text is Romanian. Keep new code
  consistent with this rather than mixing in English names.
- **No external deps in the core path.** Pillow is wrapped in
  `try/except ImportError` and gated behind `PIL_DISPONIBIL` — any new optional
  dependency should follow the same pattern, never a hard `import`.
- **Token auth**: `TOKEN = secrets.token_hex(16)` is generated once at process
  start and required (via `X-FileFlow-Token` header, checked with
  `secrets.compare_digest`) on state-changing/disclosing routes (`/start`,
  `/stop`, `/undo`, `/scaneaza`, `/foldere`, `/jurnale`). New routes that read from the filesystem or trigger
  actions should be protected the same way; `/` and `/progress` are
  intentionally open since they don't accept attacker-controlled paths.
  All routes also validate the `Host` header (anti DNS-rebinding), and
  `_send` attaches security headers (CSP, X-Frame-Options, nosniff) — keep
  both on any new route, and don't add external resources to `HTML` (the CSP
  and the offline-first design both forbid them). Anything interpolated into
  `innerHTML` on the frontend must go through `esc()`.
- Keep README.md's "How it works" endpoint table and "Run" command in sync
  whenever routes or the entry-point filename change — they drifted out of
  sync before (README referenced a nonexistent `organizator.py`).

## Testing changes

Run `python3 -m unittest` (stdlib only; works in temp folders with `HOME` and
the journal folder redirected, so it never touches real files). Add a test for
any change to moving, deleting, dedup or undo behavior.

The frontend has no automated tests. Verify it manually:
1. Run `python3 fileflow.py`, use the UI against a scratch source/destination
   folder.
2. Check `dry_run` mode reflects exactly what a real run would do.
3. Re-run against the same source/destination to confirm conflict resolution
   (`rezolva_conflict`) and duplicate detection (`omit_duplicate`) behave.
