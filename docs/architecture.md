# Architecture

Foto Nerve Shatter is a local web app: a Python backend built on the standard library's `http.server` (no framework, no build step) that serves both the API and a static vanilla-JS frontend.

## Stack

- **Backend**: Python 3.12+, `http.server.ThreadingHTTPServer`, bound to `127.0.0.1` (port 5900 by default; `PORT` in `app.conf` or a command-line argument changes it).
- **Frontend**: plain HTML / CSS / JS, Josefin Sans + IBM Plex Mono fonts, dark theme.
- **Imaging**: Pillow (JPEG/PNG/TIFF/WebP/BMP/GIF decode), rawpy/LibRaw (RAW), pillow-heif (HEIC/HEIF). Without rawpy or pillow-heif the app still runs; those formats get a structural check only or are reported as `Unsupported`.
- **Blur Check**: numpy for the sharpness measures; onnxruntime (optional) for the AI quality model.

## Files

| Path | Responsibility |
|---|---|
| `app.py` | Entry point only: installs missing dependencies, then starts the server |
| `backend/` | The application (see below) |
| `index.html` | Layout: header, directory browser, scan controls, results, card grids |
| `css/styles.css` | All styles (dark theme, CSS variables) |
| `js/*.js` | Client logic, split by feature (see below) |
| `app.conf` | App name, title, port, and the AI model's download URL; read by `server.sh`, the launchers, and `backend/config.py` |
| `server.sh`, `launcher/` | Start/stop script and the macOS launchers that call it |
| `.venv/` | The app's Python environment, created on first launch (not in git) |
| `models/` | The AI quality model (downloaded in-app; not in git) and its license |
| `tools/export_quality_model.py` | One-off build script for the AI model; the app never runs it |

### Backend (`backend/`)

Modules import each other absolutely (`from backend.x import ...`).

| Module | Responsibility |
|---|---|
| `server.py` | `ScannerHandler` (a `SimpleHTTPRequestHandler`): static files from the project folder, everything under `/api/` handled explicitly. The JPEG repair path lives here (`_handle_repair_jpeg`) |
| `integrity/` | One checker per format family (`jpeg.py`, `png.py`, `heic.py`, `raw.py`, `video.py`, `generic.py`), dispatched by extension in `check_image()`; `check_integrity()` wraps it for the scans that report integrity alongside other results |
| `scan.py` | Scan Directory (`scan_directory_gen`) and the pre-scan media count (`count_media_gen`) |
| `metadata_report.py` | Report-only metadata inspection for one JPEG/PNG (#111): metadata table, segment/chunk inventory, integrity result, what a later scrub would remove. Reads only, never writes |
| `exif.py` | Metadata extraction (ExifTool when available, else the built-in reader), orientation, and the Exif Info scan (`exif_scan_gen`) |
| `exiftool.py` | ExifTool: the app's own copy in the user's cache folder (downloaded at launch when missing or older than `EXIFTOOL_MIN_VERSION`, checksum-verified; another exiftool only until then), one stay-open process via PyExifTool, status, updates |
| `thumbnails.py` | Card thumbnails with an in-memory LRU cache |
| `preview.py` | Lightbox previews: upright JPEGs at screen size (2560 px) or full resolution, from the same sources Blur Check scores (RAW embedded preview, companion JPEG/HEIC, sensor data), with a size-capped cache |
| `blur/` | Blur Check: `calibration.py` (every tunable number), `loading.py`, `sharpness.py`, `quality_model.py`, `score.py` (`measure_blur`), `scan.py` (`blur_scan_gen`) |
| `tiff.py` | TIFF structure parsing for NEF/ARW and embedded preview extraction |
| `repair.py` | JPEG salvage (`salvage_jpeg`) |
| `config.py` | `APP_DIR` (the project root), `app.conf` settings, `WORKER_THREADS` |
| `formats.py` | Supported extensions, grouped by checker |
| `jobs.py` | Per-scan cancellation bookkeeping, `run_in_threads` (the scans' busy thread pool), and `log_scan` (logs each scan's start and summary) |
| `log.py` | Logging setup: the rotating `~/Library/Logs/<APP_NAME>/app.log`, the console, `LOG_LEVEL`; see [Logging](logging.md) |

### Frontend (`js/`)

Plain global scripts (no build step, no ES modules), loaded in order by `index.html` with `core.js` first and `main.js` last. Top-level `let`/`const` declarations are shared across them. Buttons use inline `onclick` handlers in `index.html`; dynamically rendered rows and cards use click delegation in `main.js`.

| File | Responsibility |
|---|---|
| `core.js` | Shared constants and helpers (`escHtml`, `formatSize`, `statusLabel`, the integrity tag helpers), the library check, the busy lock that disables controls during a scan, thumbnail URLs, the settings menu |
| `browse.js` | Directory browser modal and the pre-scan media count |
| `history.js` | Saved Scan Directory results (IndexedDB) and the Previous scans dropdown |
| `recovery.js` | Export Preview, Repair JPG, and Salvage Image actions |
| `scan.js` | Scan Directory (SSE), results rendering, filtering, folder toggle, CSV export |
| `exif.js` | Exif Info (SSE), lazy-loaded thumbnail card grid, CSV export |
| `metadata-report.js` | Metadata report panel for one JPEG/PNG card (#111), report only |
| `blur.js` | Blur Check (SSE), cards, threshold slider, AI model status and download, CSV export |
| `lightbox.js` | Full-screen preview of image cards (plain JS, markup in `index.html`): steps through the visible cards, screen-size image with click-to-zoom to the full-resolution one, caption and Reveal button |
| `mount.js` | Volume mount/unmount watcher |
| `main.js` | Click delegation for result rows and cards, and startup (loads last) |

## Startup

Zero configuration. `app.py` runs the app in its own virtual environment, `.venv/`: on first launch it creates it and restarts itself inside it (`os.execv`, so `server.sh`'s PID stays valid). It then installs `requirements.txt`, but only when the file's SHA-256 differs from the one stored in `.venv/.requirements.sha256`, i.e. on first launch and after Dependabot (or you) change it; other launches skip installing. Required lines are installed together (the app won't start without them); lines marked `# optional` one at a time, so a failure only turns that feature off (e.g. no onnxruntime: Blur Check uses basic scoring; no PyExifTool: Exif Info uses its built-in reader). Packages are installed with [uv](https://docs.astral.sh/uv/): pip installs uv itself into `.venv` first (the `uv` line in `requirements.txt`, so Dependabot updates it too), then uv installs everything in one call, with `--native-tls` so it trusts the macOS keychain like curl (TLS-inspecting proxies). If that call fails, it installs the required packages, then each optional one separately. If uv can't be installed, plain pip does the same. uv downloads in parallel and links packages from its cache (`~/.cache/uv`), so a reinstall after a `requirements.txt` change takes about half a second. Before installing, `ensure_exiftool()` starts ExifTool's background download if the app's copy is missing or older than `EXIFTOOL_MIN_VERSION` (it needs nothing from pip). Measured here, with empty caches: serving after 6 s (pip alone: 10 to 17 s); after a `requirements.txt` change: 0.4 s. `server.sh` allows up to 10 minutes for slow connections.

## Scans

Scan Directory, Exif Info, and Blur Check are generators that walk a directory, check files on a pool of `WORKER_THREADS` (4) threads kept continuously busy (`run_in_threads` in `jobs.py`: two files per thread in flight, a new one started as soon as any finishes), and yield events that the server streams to the browser as Server-Sent Events. Exif Info and Blur Check run the same integrity check as Scan Directory on every file and merge its result into theirs.

## API endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/scan?dir=` | SSE: Scan Directory progress and issues |
| GET | `/api/exif-scan?dir=` | SSE: Exif Info metadata per file |
| GET | `/api/blur-scan?dir=` | SSE: Blur Check scores per photo |
| GET | `/api/count?token=` | SSE: how many photos and videos a scan of the selected directory would process; the token is the server-issued folder selection from `POST /api/select-folder`, counting consumes it, and no `dir=` is accepted |
| GET | `/api/integrity` | Integrity check of one file; the server-issued selection goes in the `X-Fotonervic-Selection` header (issued by `POST /api/integrity-selection`), and no `path=` is accepted |
| GET | `/api/metadata-report` | Report-only metadata inspection of one JPEG/PNG file, scan-issued token in the `X-Fotonervic-Report` header; writes nothing |
| GET | `/api/thumbnail?path=` | JPEG thumbnail, generated on demand and cached (LRU, 1000 entries) |
| GET | `/api/preview?path=[&full=1]` | Lightbox: upright JPEG at screen size, or full resolution with `full=1` |
| GET | `/api/export` | CSV of the last Scan Directory's issues |
| GET | `/api/browse?path=` | Directory listing for the folder browser |
| GET | `/api/libs` | Which imaging libraries (Pillow, rawpy, pillow-heif) are available |
| GET | `/api/mount-status?path=` | SSE: mount/unmount events for the directory's volume |
| GET | `/api/exiftool` | ExifTool status: installed (where, which version), newest version, download progress |
| POST | `/api/exiftool/download` | Download or update the app's ExifTool (to the latest release) |
| GET | `/api/quality-model` | AI model status: runtime installed, model present, download progress |
| POST | `/api/quality-model/download` | Start downloading the AI model |
| POST | `/api/cancel` | Cancel the running Scan Directory |
| POST | `/api/exif-cancel` | Cancel the running Exif Info scan |
| POST | `/api/blur-cancel` | Cancel the running Blur Check |
| POST | `/api/reveal` | Reveal a file or folder in Finder/Explorer |
| POST | `/api/extract-preview` | Extract the embedded JPEG preview from a RAW file |
| POST | `/api/repair-jpeg` | Re-encode a truncated JPEG cleanly |
| POST | `/api/salvage-image` | Reconstruct a JPEG with a destroyed header |
| POST | `/api/register-root` | JSON `{"dir": ...}`: re-register a saved scan's folder after a server restart; the folder must exist |
| POST | `/api/select-folder` | JSON `{"dir": ...}`: explicit typed/browsed folder selection; returns the server-issued selection token and canonical directory. Selecting alone registers no scanned root and authorizes no later file reads; counting consumes the selection |
| POST | `/api/integrity-selection` | JSON `{"path": ...}`: issue a fresh selection for one file under a registered root, bound to its identity, for `GET /api/integrity`; the stored pathname alone is not authorization |
| POST | `/api/clear-cache` | Empty the thumbnail and preview caches and the browser's HTTP cache for the app |

## Request flow

```
Browser ──/api/count─────────► shows how many files a scan will process
        ──/api/mount-status──► shows drive connected / ejected
        ──/api/scan──────────► streams issues as each file is checked
        ──/api/exif-scan─────► streams metadata cards
        ──/api/blur-scan─────► streams blur scores
        ──/api/thumbnail─────► lazy, only for cards scrolled into view
        ──/api/preview───────► lightbox: screen size, then full resolution on zoom
        ──/api/repair-jpeg───► returns a downloadable repaired file
```

CSV exports are built in the browser from the results already on the page.

## Concurrency model

`ThreadingHTTPServer` handles each connection on its own thread; scans fan out further with a `ThreadPoolExecutor`. Each scan type has one state object, and starting a scan cancels the previous one of the same type; the frontend's busy lock also disables the other scan buttons while one runs. RAW integrity checks run in a pool of 4 worker processes (`backend/integrity/__init__.py`): decoding sensor data takes 0.1 to 2 s per file, and capturing LibRaw's corruption offset means redirecting stderr, which is process-wide, so in threads they'd run one at a time. Each worker has its own stderr, so they run in parallel (about 4x faster on RAW-heavy folders). The pool is checked with a ping when it starts (if processes don't work, checks run in-process); a worker that crashes on a damaged file only takes down itself (the file is retried alone before being reported as crashing the decoder); workers exit when the server does, however it ends. The check only unpacks (decompresses) the sensor data, which is where LibRaw finds damage; it doesn't demosaic. The AI model limits its own thread count so four parallel photos don't oversubscribe the CPU.

## Privacy

100% local. The server binds to `127.0.0.1` only: no account, no telemetry. Your photos never leave the machine. The only network requests are:

- the web fonts
- Python packages from PyPI, on first launch and when `requirements.txt` changes
- ExifTool from exiftool.org/SourceForge, when the app's copy is missing or too old, plus a once-a-day check of exiftool.org's version number so the panel can offer updates
- the AI quality model from GitHub, once, if you click **Download model** in Blur Check
