import os
import sys
import tkinter
import tkinter.filedialog

# Make sibling repos importable (Xeno_ui, etc.) when running from source.
# In PyInstaller EXE mode this is harmless (the dirs simply won't exist).
_GIT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _GIT_ROOT not in sys.path:
    sys.path.insert(0, _GIT_ROOT)

# --- TKINTER DIALOG SUBPROCESS DISPATCHER ---
# This must stay at the very top of the file. When the EXE launches a subprocess 
# for a file dialog, we execute the script and exit immediately before the 
# FastAPI server or the process cleanup logic (which would kill the parent) starts.
if os.environ.get("WYSIWYG_DIALOG_MODE") == "true" or "--tkinter-dialog" in sys.argv:
    if "-c" in sys.argv:
        try:
            if hasattr(sys, '_MEIPASS'):
                sys.path.append(sys._MEIPASS)
            idx = sys.argv.index("-c")
            if idx + 1 < len(sys.argv):
                exec(sys.argv[idx + 1], globals())
        except Exception as e:
            print(f"Dialog execution error: {e}", file=sys.stderr)
    sys.exit(0)

import httpx
import socket
import shutil
import re
import json
import hashlib
import hmac
import os
import sys
import signal
import subprocess
import threading
import time
import asyncio
import logging
from logging.handlers import RotatingFileHandler
import psutil 
from datetime import datetime
from fastapi import FastAPI, Form, Body, Request, Response, UploadFile, File
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, StreamingResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from html_format import format_discogs_to_html

# --- Adds feature (Amazon Adds scraper) ---
_ADDS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Adds")
if _ADDS_DIR not in sys.path:
    sys.path.insert(0, _ADDS_DIR)
try:
    import Amazon_add_scraper as _amazon_add
except Exception as _e:  # pragma: no cover - module may be absent in some builds
    _amazon_add = None
    logging.warning(f"Amazon_add_scraper unavailable: {_e}")


app = FastAPI()

# --- Extension Scrape Bridge ---
# In window mode this uses the PySide6 signal bridge. In browser mode we
# broadcast the requested URL to any open browser tabs over Server-Sent Events,
# so the active tab performs the scrape (no native window required).
try:
    from PySide6.QtCore import QObject, Signal
    class ScrapeBridge(QObject):
        trigger_scrape = Signal(str)
    scrape_bridge = ScrapeBridge()
except ImportError:
    scrape_bridge = None

# Browser-mode subscribers (open tabs listening via EventSource)
scrape_subscribers = set()

@app.get("/api/extension-version")
async def extension_version():
    """Returns the ChromeExt version bundled with this app build. The browser
    extension polls this and calls chrome.runtime.reload() when it differs from
    its own version.json (so installer-driven extension updates apply without a
    manual Reload on chrome://extensions)."""
    import json as _json
    vp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ChromeExt", "version.json")
    try:
        with open(vp, encoding="utf-8") as f:
            data = _json.load(f)
        return {"version": data.get("version", "0"), "source": vp}
    except Exception as e:
        return {"version": "0", "error": str(e)}

@app.post("/api/extension-scrape")
async def extension_scrape(data: dict = Body(...)):
    url = data.get("url")
    if not url:
        return {"status": "error", "message": "Missing URL"}
    # Notify every connected browser tab (browser mode)
    if scrape_subscribers:
        for q in list(scrape_subscribers):
            try:
                await q.put(url)
            except Exception:
                pass
        return {"status": "success"}
    # Fall back to the native PySide6 bridge (window mode)
    if scrape_bridge:
        scrape_bridge.trigger_scrape.emit(url)
        return {"status": "success"}
    return JSONResponse(status_code=503, content={"status": "error", "message": "No listener connected"})

@app.get("/api/extension-scrape/stream")
async def extension_scrape_stream():
    """SSE stream: pushes scrape URLs sent from the browser extension to this tab."""
    q = asyncio.Queue()
    scrape_subscribers.add(q)
    async def event_gen():
        try:
            yield "retry: 3000\n\n"
            while True:
                url = await q.get()
                yield f"data: {json.dumps({'url': url})}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            scrape_subscribers.discard(q)
    return StreamingResponse(event_gen(), media_type="text/event-stream")

# Track child processes to kill on shutdown
CHILD_PROCESSES = {}

def resource_path(relative_path):
    """ Get absolute path to resource, works for dev and for PyInstaller """
    if getattr(sys, 'frozen', False):
        # --- FROZEN (PyInstaller) ---
        base_local = os.path.dirname(sys.executable)
        try:
            base_bundled = sys._MEIPASS # pyright: ignore[reportAttributeAccessIssue]
        except Exception:
            base_bundled = os.path.abspath(".")
            
        local_path = os.path.join(base_local, relative_path)
        bundled_path = os.path.join(base_bundled, relative_path)
        
        # Logic: Always prefer local file if it exists (allows user overrides/config)
        if os.path.exists(local_path):
            return local_path
        if os.path.exists(bundled_path):
            return bundled_path
        return local_path
    else:
        # --- DEV MODE ---
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), relative_path)
# Helper to mount static directories safely
def mount_static_dir(app_instance, folder_name, mount_path, name):
    path = resource_path(folder_name)
    if not os.path.exists(path):
        logging.warning(f"Static directory {folder_name} not found at {path}. Creating local fallback.")
        os.makedirs(path, exist_ok=True)
    app_instance.mount(mount_path, StaticFiles(directory=path), name=name)

mount_static_dir(app, "Uberpaste", "/UberPaste", "uberpaste_static")
mount_static_dir(app, "WysiScan", "/WysiScan", "wysiscan_static")

def get_local_path(filename):
    if getattr(sys, 'frozen', False):
        base_path = os.path.dirname(sys.executable)
    else:
        base_path = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_path, filename)

def backup_pre_overwrite(path, prefix):
    if not os.path.exists(path):
        return None
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = os.path.join(os.path.dirname(path), f"{prefix}_pre_{stamp}.json")
    shutil.copy2(path, backup)
    # Keep only the 5 most recent backups for this prefix; prune older ones.
    try:
        d = os.path.dirname(path)
        backups = sorted(
            (f for f in os.listdir(d)
             if f.startswith(f"{prefix}_pre_") and f.endswith(".json")),
            reverse=True,
        )
        for old in backups[5:]:
            try:
                os.remove(os.path.join(d, old))
            except OSError:
                pass
    except OSError:
        pass
    return backup

def init_cost_calc():
    path = get_local_path("cost_calc.json")
    if not os.path.exists(path):
        default = {"Cost_calulation": ["Like New", "Sealed", "VG+/Good", "VG+/Like New"]}
        with open(path, "w") as f:
            json.dump(default, f, indent=4)

def get_current_version_str():
    path = resource_path("version.json")
    if os.path.exists(path):
        try:
            with open(path, "r") as f:
                v = json.load(f)
                return f"{v.get('major', 1)}.{v.get('minor', 0)}.{v.get('patch', 0)}.{v.get('build', 0)}"
        except:
            pass
    return "1.2.0.0"

def _load_env_file():
    """Minimal .env loader (no external dependency). Reads KEY=VALUE pairs
    from a .env file next to this script or executable
    into os.environ if the variable isn't already set. .env is gitignored so
    secrets never enter version control."""
    base = (
        os.path.dirname(sys.executable)
        if getattr(sys, "frozen", False)
        else os.path.dirname(os.path.abspath(__file__))
    )
    path = os.path.join(base, ".env")
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k, v = k.strip(), v.strip().strip('"').strip("'")
                    if k and k not in os.environ:
                        os.environ[k] = v
        except OSError:
            pass

_load_env_file()

# Live Discogs token is sourced from the environment / .env (gitignored),
# never hardcoded or bundled here. For packaged builds, provide .env beside the executable.
DISCOGS_TOKEN = os.environ.get("DISCOGS_TOKEN", "")
# Load version dynamically for User-Agent
HEADERS = {"User-Agent": f"WYSIWYG/{get_current_version_str()}", "Authorization": f"Discogs token={DISCOGS_TOKEN}"}
CHANGELOG_FILE = "changelog.txt"
# --- COLOUR ENGINE (vinyl / F0T) -- see docs/WORK_LOG.md entry 93 ------------
# The pristine italic free text of formats[0].text for the current listing. It
# is overwritten on every scrape and read by the colour engine in app.js. The
# colour rules for noise/fencing live in colourrules.json.
F0T_FILE = "f0t_last.txt"
COLOUR_RULES_FILE = "colourrules.json"
# Used when colourrules.json is missing so the engine still behaves sensibly.
DEFAULT_COLOUR_RULES = {
    "noise": ["180g", "180 gram", "gatefold", "numbered", "stereo", "mono",
              "remastered", "club edition", "white label"],
    "stops": ["vinyl", "lp", "cd", "cassette", "dvd", "blu-ray", "box set",
              "all media", "gatefold", "insert", "poster", "edition", "album",
              "compilation", "single", "ep", "reissue", "repress", "remastered",
              "limited edition"],
}


def write_f0t_file(f0t_text, colour_map_texts, formats_data, note_lines):
    """Store formats[0].text for the current listing, verbatim.

    `[F0T]` is always the pristine formats[0].text. `[F0T MAPS]` lists the free
    text of every Vinyl entry (one per line, in Discogs order) so a release with
    two coloured discs yields two colour maps that the engine stitches together
    with " + ". `[FORMATS]` is the raw formats array as JSON, used to group a box
    set's media ("2xCD + DVD-Video + 3xLP ...") - colour still comes only from
    the maps above. `[NOTES]` is reference material.

    The file is overwritten on every scrape so it always describes the current
    listing.
    """
    try:
        path = get_local_path(F0T_FILE)
        body = str(f0t_text or "").strip("\r\n")
        maps = []
        for text in (colour_map_texts or []):
            clean = str(text or "").strip()
            if clean:
                maps.append(clean.replace("\r", " ").replace("\n", " "))
        formats_json = json.dumps(formats_data or [], ensure_ascii=False, separators=(",", ":"))
        notes = "\n".join(str(x) for x in (note_lines or []))
        with open(path, "w", encoding="utf-8") as f:
            f.write("[F0T]\n")
            f.write(body + "\n")
            f.write("[F0T MAPS]\n")
            for text in maps:
                f.write(text + "\n")
            f.write("[FORMATS]\n")
            f.write(formats_json + "\n")
            f.write("[NOTES]\n")
            f.write(notes + "\n")
        return True
    except Exception as e:
        logging.warning(f"Could not write {F0T_FILE}: {e}")
        return False
# --- end COLOUR ENGINE (vinyl / F0T) ----------------------------------------

HISTORY_FILE = "wysiwyg_history.json"
LAST_HEARTBEAT = time.time()
PAGE_HIDDEN = False
ACTIVE_TABS = {}  # tab_id -> {"last": epoch, "hidden": bool}
TAB_REGISTERED_ONCE = False  # a browser has connected at least once since launch

def init_conditions():
    local_path = get_local_path("Conditions.json")

    # Never probe the network at startup. Defaults are created locally; the
    # editor's "Update from server" / Conditions screen pulls the live file.
    if not os.path.exists(local_path):
        default = {"lp": [], "cd": [], "cassette": [], "media": [], "mediaCondition": []}
        try:
            with open(local_path, "w") as f:
                json.dump(default, f, indent=4)
            print("Conditions.json initialized with defaults.")
        except Exception:
            pass

DEFAULT_SERVER_ROOT = r"\\192.168.0.108\FYRShare\Tools\FYRTools"
POSSIBLE_ROOTS = [
    DEFAULT_SERVER_ROOT,
    r"Z:\Tools\FYRTools"
]
_SERVER_PATHS_CACHE = None

def get_server_conditions_path(lowercase=False):
    _, server_dir = resolve_server_paths()
    return os.path.join(server_dir, "conditions.json" if lowercase else "Conditions.json")

def get_server_colourmap_path():
    _, server_dir = resolve_server_paths()
    return os.path.join(server_dir, "colourmap.json")

DEFAULT_COLOURMAP = {"colour": [], "texture": []}

def get_reports_path():
    # reports.txt lives one level above FYRTools on the same share.
    return os.path.join(os.path.dirname(DEFAULT_SERVER_ROOT), "reports.txt")

def resolve_server_paths():
    """Resolve the FYR share lazily; never touch the network at import/startup."""
    global _SERVER_PATHS_CACHE
    if _SERVER_PATHS_CACHE is not None:
        return _SERVER_PATHS_CACHE
    for path in POSSIBLE_ROOTS:
        try:
            if os.path.exists(path):
                _SERVER_PATHS_CACHE = (path, os.path.join(path, "WYSIWYG"))
                return _SERVER_PATHS_CACHE
        except OSError:
            continue
    # Not cached: the share may come online later, so retry on the next call.
    return (POSSIBLE_ROOTS[0], os.path.join(POSSIBLE_ROOTS[0], "WYSIWYG"))

def get_server_version_path():
    _, server_dir = resolve_server_paths()
    return os.path.join(server_dir, "version.json")

def get_installer_path():
    _, server_dir = resolve_server_paths()
    return os.path.join(server_dir, "INSTALL_WYSIWYG.exe")


def get_server_patches_dir():
    """Published loose-file patches live beside the installer: WYSIWYG\\patches."""
    _, server_dir = resolve_server_paths()
    return os.path.join(server_dir, "patches")


def _version_key(obj):
    return tuple(int((obj or {}).get(k, 0)) for k in ("major", "minor", "patch", "build"))


def get_local_version_key():
    try:
        with open(resource_path("version.json"), "r") as f:
            return _version_key(json.load(f))
    except Exception:
        return (0, 0, 0, 0)


def list_server_patches():
    """Newest-first published patches: version, note and folder.

    Each patch is a folder with a patch.json written by patches\\make_patch.ps1.
    Unreadable folders are skipped - a broken patch must never break the check.
    """
    root = get_server_patches_dir()
    found = []
    try:
        names = os.listdir(root)
    except OSError:
        # Not published yet, or the share is offline.
        return found

    for name in names:
        folder = os.path.join(root, name)
        manifest = os.path.join(folder, "patch.json")
        if not os.path.isfile(manifest):
            continue
        try:
            with open(manifest, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            version = {k: int((data.get("version") or {}).get(k, 0))
                       for k in ("major", "minor", "patch", "build")}
        except Exception as e:
            logging.error(f"Ignoring unreadable patch manifest {manifest}: {e}")
            continue
        found.append({
            "version": version,
            "key": _version_key(version),
            "note": str(data.get("note") or ""),
            "folder": folder,
        })

    found.sort(key=lambda patch: patch["key"], reverse=True)
    return found


def load_json_data(filename):
    path = resource_path(filename)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r") as f:
            return json.load(f)
    except Exception:
        return None

def save_to_history(entry):
    history = []
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r") as f: history = json.load(f)
        except: history = []
    if not any(item.get('url') == entry['url'] for item in history):
        history.insert(0, entry)
        with open(HISTORY_FILE, "w") as f: json.dump(history[:20], f, indent=4)

# --- VERSION ENDPOINTS ---
@app.get("/api/version")
async def get_version_endpoint():
    path = resource_path("version.json")
    local_version = {"major": 1, "minor": 2, "patch": 0, "build": 0}
    
    if os.path.exists(path):
        try:
            with open(path, "r") as f: local_version = json.load(f)
        except Exception as e:
            logging.error(f"Failed to load local version.json: {e}")

    # Server/update check is deliberately NOT done here: it would touch the
    # network during page load. The UI calls /api/server-version afterwards.
    local_version["update_available"] = False
    return local_version

@app.get("/api/server-version")
async def get_server_version_endpoint():
    """Lazy update check. Called by the UI after load, never blocks startup.

    Two things can be published on the share: the full installer (version.json
    next to INSTALL_WYSIWYG.exe) and loose-file patches (one folder per version
    under patches/). A patch is preferred whenever it is at least as new as the
    installer, because it needs no reinstall. A strictly newer installer wins.
    """
    try:
        local_key = get_local_version_key()
        result = {"update_available": False, "patch_available": False}

        installer_version = None
        installer_key = None
        server_path = get_server_version_path()
        if os.path.exists(server_path):
            with open(server_path, "r") as f:
                installer_version = json.load(f)
            installer_key = _version_key(installer_version)

        newest_patch = next(iter(list_server_patches()), None)
        patch_is_newer = bool(newest_patch and newest_patch["key"] > local_key)
        patch_is_better = patch_is_newer and (
            not installer_key or installer_key <= newest_patch["key"])

        if patch_is_better:
            # Only one route is offered: a patch already carries the same files
            # as an installer of the same or older version.
            patch_version = newest_patch["version"]
            result["patch_available"] = True
            result["patch_version"] = patch_version
            result["patch_version_text"] = ".".join(
                str(patch_version[k]) for k in ("major", "minor", "patch", "build"))
            result["patch_note"] = newest_patch["note"]
        elif installer_key and installer_key > local_key:
            result["update_available"] = True
            result["server_version"] = installer_version

        return result
    except Exception as e:
        logging.error(f"Error checking server version: {e}")
        return {"update_available": False, "patch_available": False}


@app.post("/run-patch")
async def run_patch_endpoint():
    """Apply the newest published patch, the same way the patch folder does.

    The applier copies and verifies while the app is still running, then starts
    a fresh instance which replaces this one ("Found old instance"). A batch
    window shows the progress and stays open on failure.
    """
    try:
        local_key = get_local_version_key()
        candidates = [p for p in list_server_patches() if p["key"] > local_key]
        if not candidates:
            return JSONResponse(status_code=404, content={
                "status": "error", "message": "No newer patch is published."})

        patch = candidates[0]
        applier = os.path.join(patch["folder"], "apply_patch.ps1")
        if not os.path.isfile(applier):
            return JSONResponse(status_code=404, content={
                "status": "error",
                "message": "That patch has no apply_patch.ps1 - rebuild and republish it."})

        version = patch["version"]
        version_text = ".".join(str(version[k]) for k in
                                ("major", "minor", "patch", "build"))

        import tempfile
        bat_path = os.path.join(tempfile.gettempdir(), "update_wysiwyg_patch.bat")
        with open(bat_path, "w", encoding="utf-8") as f:
            f.write("@echo off\n"
                    "title WYSIWYG update\n"
                    "timeout /t 2 /nobreak >nul\n"
                    f"echo Patching WYSIWYG to {version_text} ...\n"
                    "echo.\n"
                    f'powershell -NoProfile -ExecutionPolicy Bypass -File "{applier}" '
                    f'-PatchDir "{patch["folder"]}" -Yes\n'
                    "set RC=%errorlevel%\n"
                    'echo [%date% %time%] updater exit %RC%>>"%TEMP%\\wysiwyg_patch_apply.log"\n'
                    'if not "%RC%"=="0" (\n'
                    "  echo.\n"
                    "  echo Patch failed. Details: %TEMP%\\wysiwyg_patch_apply.log\n"
                    "  pause\n"
                    "  exit /b %RC%\n"
                    ")\n"
                    "echo.\n"
                    "echo Done - the update is applied.\n"
                    "timeout /t 4 /nobreak >nul\n")

        os.startfile(bat_path)
        return {"status": "success", "version_text": version_text}
    except Exception as e:
        logging.error(f"Error starting patch: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.get("/api/changelog")
async def get_changelog_endpoint():
    path = resource_path(CHANGELOG_FILE)
    if not os.path.exists(path):
        return {"entries": []}
    try:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        # Split by "### " which we use as delimiter
        raw_entries = content.split("### ")
        entries = []
        for raw in raw_entries:
            if not raw.strip(): continue
            entries.append("### " + raw.strip())

        def entry_sort_key(entry):
            header = entry.splitlines()[0] if entry else ""
            vm = re.search(r'v?(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?', header)
            version = tuple(int(p) if p else 0 for p in vm.groups()) if vm else (0, 0, 0, 0)
            dm = re.search(r'(\d{4})-(\d{2})-(\d{2})', header)
            date = tuple(int(p) for p in dm.groups()) if dm else (0, 0, 0)
            return (date, version)

        entries.sort(key=entry_sort_key, reverse=True)
        return {"entries": entries[:3]}
    except:
        return {"entries": []}

@app.post("/api/version")
async def update_version_endpoint(data: dict = Body(...)):
    path = get_local_path("version.json")
    try:
        new_version = {
            "major": int(data.get("major", 0)),
            "minor": int(data.get("minor", 0)),
            "patch": int(data.get("patch", 0)),
            "build": int(data.get("build", 0))
        }
        with open(path, "w") as f: json.dump(new_version, f, indent=4)
        
        # Handle Changelog
        cl_text = data.get("changelog", "").strip()
        if cl_text:
            changelog_path = get_local_path(CHANGELOG_FILE)
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
            v_str = f"v{new_version['major']}.{new_version['minor']}.{new_version['patch']}.{new_version['build']}"
            entry = f"\n### {v_str} - {timestamp}\n{cl_text}\n"
            with open(changelog_path, "a", encoding="utf-8") as f: f.write(entry)
            
        return {"status": "success", "version": new_version}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.post("/api/add-report")
async def add_report_endpoint(request: Request):
    try:
        data = await request.json()
        text = (data.get("text") or "").strip()
        if not text:
            return JSONResponse(status_code=400, content={"status": "error", "message": "No report text provided."})
        # Network share path (UNC). Use forward-slashes so Python's pathlib handles it on Windows.
        report_path = get_reports_path()
        report_dir = os.path.dirname(report_path)
        try:
            os.makedirs(report_dir, exist_ok=True)
        except Exception:
            pass
        separator = "-" * 47
        entry = f"{text}\n{separator}\n"
        # Append; create the file if it doesn't exist.
        with open(report_path, "a", encoding="utf-8") as f:
            f.write(entry)
        return {"status": "success"}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.post("/open-listings-folder")
async def open_listings_folder_endpoint():
    listings_dir = get_local_path("Listings")
    if not os.path.exists(listings_dir):
        os.makedirs(listings_dir)
        
    # Try to open today's file first
    filename = datetime.now().strftime("%Y-%m-%d") + "_Listings.txt"
    file_path = os.path.join(listings_dir, filename)
    
    try:
        if os.path.exists(file_path):
            os.startfile(file_path)
        else:
            os.startfile(listings_dir)
        return {"status": "success"}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.post("/open-update-folder")
async def open_update_folder_endpoint():
    _, folder_path = resolve_server_paths()
    try:
        if os.path.exists(folder_path):
            os.startfile(folder_path)
            return {"status": "success"}
        return JSONResponse(status_code=404, content={"status": "error", "message": "Folder not found"})
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.post("/show-about")
async def show_about():
    """Spawn the Xeno_ui About dialog in a subprocess."""
    try:
        from Xeno_ui.about import show_about_subprocess
        show_about_subprocess("WYSIWYG")
        return {"status": "success"}
    except ImportError:
        return JSONResponse(
            status_code=500,
            content={"status": "error", "message": "Xeno_ui not available — ensure C:\\Git\\Xeno_ui exists"},
        )
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.post("/api/push-version")
async def push_version_endpoint():
    _, server_dir = resolve_server_paths()
    files = ["version.json", "changelog.txt"]
    
    if not os.path.exists(server_dir):
        return JSONResponse(status_code=404, content={"status": "error", "message": f"Server directory not found. Tried accessing: {server_dir}"})

    try:
        copied_files = []
        for filename in files:
            local_path = get_local_path(filename)
            server_path = os.path.join(server_dir, filename)
            
            if os.path.exists(local_path):
                shutil.copy2(local_path, server_path)
                copied_files.append(filename)
        
        if not copied_files:
             return JSONResponse(status_code=404, content={"status": "error", "message": "No local version files found to push."})

        return {"status": "success", "message": f"Pushed to server: {', '.join(copied_files)}"}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.get("/api/view-requests")
async def view_requests_endpoint():
    root_dir, _ = resolve_server_paths()
    file_path = os.path.join(root_dir, "Feature Requests", "requests.txt")
    
    if not os.path.exists(file_path):
        return {"status": "error", "message": "Requests file not found on server."}
    
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
        return {"status": "success", "content": content}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.post("/run-installer")
async def run_installer_endpoint():
    try:
        installer_path = get_installer_path()
        if os.path.exists(installer_path):
            import tempfile
            bat_path = os.path.join(tempfile.gettempdir(), "update_wysiwyg.bat")
            
            # Write a batch file that kills the running processes and then launches the installer.
            # This completely decouples the installer process from the parent process handle inheritance.
            with open(bat_path, "w", encoding="utf-8") as f:
                f.write(f'@echo off\n'
                        f'timeout /t 1 /nobreak >nul\n'
                        f'taskkill /F /IM WYSIWYG.exe\n'
                        f'taskkill /F /IM WysiScan.exe\n'
                        f'timeout /t 1 /nobreak >nul\n'
                        f'start "" "{installer_path}"\n'
                        f'exit\n')
            
            os.startfile(bat_path)
            return {"status": "success"}
        return JSONResponse(status_code=404, content={"status": "error", "message": f"Installer not found at {installer_path}"})
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.post("/run-uberpaste")
async def run_uberpaste_endpoint():
    # Check if UberPaste is already running by iterating through processes
    for p in psutil.process_iter(['cmdline']):
        try:
            if p.info['cmdline']:
                cmd_str = ' '.join(p.info['cmdline'])
                if 'UberPaste.py' in cmd_str or '--uberpaste' in cmd_str:
                    logging.info("UberPaste process found, not starting a new one.")
                    return {"status": "success", "message": "UberPaste is already running."}
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass # Process ended before we could inspect it

    try:
        if getattr(sys, 'frozen', False):
            # Running as compiled EXE: Dispatch to self with flag
            subprocess.Popen([sys.executable, "--uberpaste"])
        else:
            # Running as script
            uberpaste_script_path = resource_path(os.path.join("Uberpaste", "UberPaste.py"))
            python_executable = sys.executable

            if not os.path.exists(uberpaste_script_path):
                logging.error(f"UberPaste script not found at {uberpaste_script_path}")
                return JSONResponse(status_code=404, content={"status": "error", "message": "UberPaste script not found."})

            # Use Popen to run the script in a new, non-blocking process.
            # We no longer track it as a child process to be killed on shutdown.
            subprocess.Popen([python_executable, uberpaste_script_path])

        return {"status": "success", "message": "UberPaste launched."}
    except Exception as e:
        logging.error(f"Failed to launch UberPaste: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.post("/run-wysiscan")
def run_wysiscan_endpoint():
    try:
        # Standardized port for WysiScan (8010)
        target_port = 8010
        if is_port_in_use(target_port):
            logging.info(f"WysiScan server is already running on port {target_port}.")
            return {"status": "success", "message": "WysiScan is already running."}

        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0

        if getattr(sys, 'frozen', False):
            # Running as compiled EXE: Dispatch to self with flag
            proc = subprocess.Popen([sys.executable, "--wysiscan", "--launched-by-main"], creationflags=creationflags)
        else:
            # Running as script
            wysiscan_script_path = resource_path(os.path.join("WysiScan", "scanner_server.py"))
            python_executable = sys.executable

            if not os.path.exists(wysiscan_script_path):
                logging.error(f"WysiScan script not found at {wysiscan_script_path}")
                return JSONResponse(status_code=404, content={"status": "error", "message": "WysiScan script not found."})

            # Use Popen to run the script in a new, non-blocking process
            # Pass an argument to prevent it from opening its own browser window
            proc = subprocess.Popen([python_executable, wysiscan_script_path, "--launched-by-main"],
                                    creationflags=creationflags)

        CHILD_PROCESSES["wysiscan"] = proc

        # Wait for the server to actually listen before the UI opens its window,
        # otherwise the popup can hit "connection refused".
        for _ in range(60):  # up to ~15s
            if is_port_in_use(target_port):
                return {"status": "success", "message": "WysiScan launched."}
            if proc.poll() is not None:
                CHILD_PROCESSES.pop("wysiscan", None)
                logging.error(f"WysiScan exited during startup (code {proc.returncode}).")
                return JSONResponse(status_code=500, content={
                    "status": "error",
                    "message": f"WysiScan exited during startup (code {proc.returncode}). See WysiScan\\wysiscan_debug.log."
                })
            time.sleep(0.25)

        return JSONResponse(status_code=500, content={
            "status": "error",
            "message": "WysiScan did not start listening on port 8010 in time."
        })
    except Exception as e:
        logging.error(f"Failed to launch WysiScan: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.get("/history-list")
async def get_history_list():
    history = []
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r") as f:
                history = json.load(f)
        except:
            history = []
    
    # Enforce 20 item limit on load to prevent bloat
    if len(history) > 20:
        history = history[:20]
        with open(HISTORY_FILE, "w") as f: json.dump(history, f, indent=4)

    html = '<button hx-post="/clear-history" hx-target="#historyList" style="margin-bottom:10px; background:#dc3545; color:white; border:none; padding:5px; border-radius:4px; cursor:pointer; font-size:11px; width:100%;">Clear History</button>'

    if not history:
        return HTMLResponse(html + "<p style='font-size:12px; color:#666;'>No history yet.</p>")
    
    html += '<div style="display:flex; flex-direction:column; gap:8px;">'
    for entry in history:
        # We escape the text to prevent JSON/HTML breakage
        safe_text = entry.get('raw_text', '').replace('"', '&quot;').replace('`', '\\`').replace('\n', '\\n')
        html += f"""
            <div style="background:white; padding:8px; border-radius:4px; border:1px solid #ccc; cursor:pointer;"
                 onclick="loadHistoryItem(`{safe_text}`)">
                <div style="font-weight:bold; font-size:11px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">{entry['title']}</div>
            </div>
        """
    html += '</div>'
    return HTMLResponse(html)

@app.post("/clear-history")
async def clear_history():
    if os.path.exists(HISTORY_FILE):
        os.remove(HISTORY_FILE)
    return HTMLResponse("<p style='font-size:12px; color:#666;'>History cleared.</p>")
    
@app.get("/settings")
async def get_settings():
    data = load_json_data("data.json")
    if data is None:
        return {"Condition of Media": [], "Format Tags": [], "Edition": []}
    return data

@app.post("/save-settings")
async def save_settings(new_data: dict = Body(...)):
    local_path = get_local_path("data.json")
    try:
        with open(local_path, "w") as f:
            json.dump(new_data, f, indent=4)
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.post("/update-menus")
async def update_menus():
    _, base_server_path = resolve_server_paths()
    # Files update-menus may pull. Conditions.json is handled separately (merge /
    # overwrite in the Update Menus modal) but its mtime counts toward the
    # freshness gate, so a changed conditions file still unlocks an update.
    # version.json is deliberately NOT pulled here: a patched client's version is
    # newer than the full installer's, and overwriting it would downgrade it.
    pull_files = ["data.json", "colourmap.json", "changelog.txt"]
    updated = []

    try:
        if not os.path.exists(base_server_path):
            return JSONResponse(status_code=404, content={"status": "error", "message": "Server path not found."})

        # Freshness gate: based solely on mtimes of data.json / Conditions.json /
        # colourmap.json. If the newest of those on the server is older than the
        # newest of those locally, there is nothing newer to pull.
        def server_cond_path():
            p = os.path.join(base_server_path, "Conditions.json")
            if os.path.exists(p):
                return p
            p2 = os.path.join(base_server_path, "conditions.json")
            return p2 if os.path.exists(p2) else None

        server_mtimes = []
        for f in ("data.json", "colourmap.json"):
            p = os.path.join(base_server_path, f)
            if os.path.exists(p):
                server_mtimes.append(os.path.getmtime(p))
        cp = server_cond_path()
        if cp:
            server_mtimes.append(os.path.getmtime(cp))

        local_mtimes = []
        for f in ("data.json", "colourmap.json"):
            p = get_local_path(f)
            if os.path.exists(p):
                local_mtimes.append(os.path.getmtime(p))
        lp = get_local_path("Conditions.json")
        if os.path.exists(lp):
            local_mtimes.append(os.path.getmtime(lp))

        server_newest = max(server_mtimes) if server_mtimes else 0.0
        local_newest = max(local_mtimes) if local_mtimes else 0.0

        if server_newest and server_newest < local_newest:
            msg = "Server files are older than local. Update aborted."
            return JSONResponse(content={"status": "error", "message": msg})

        for filename in pull_files:
            server_path = os.path.join(base_server_path, filename)
            local_path = get_local_path(filename)
            if not os.path.exists(server_path):
                continue
            # Per-file: only overwrite when the server copy is newer (or local
            # is missing). Admin-only files should never be clobbered by an older
            # server copy.
            if os.path.exists(local_path):
                try:
                    if os.path.getmtime(server_path) < os.path.getmtime(local_path):
                        continue
                except OSError:
                    pass
            shutil.copy2(server_path, local_path)
            updated.append(filename)

        if not updated:
            return JSONResponse(status_code=404, content={"status": "error", "message": "No files found on server."})

        return {"status": "success", "message": f"Updated from server: {', '.join(updated)}"}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.post("/upload-menus")
async def upload_menus():
    _, server_dir = resolve_server_paths()
    server_path = os.path.join(server_dir, "data.json")
    local_path = get_local_path("data.json")

    try:
        if not os.path.exists(local_path):
            return JSONResponse(status_code=404, content={"status": "error", "message": "Local data.json not found."})

        if os.path.exists(server_path):
            backup_pre_overwrite(server_path, "data")

        shutil.copy2(local_path, server_path)
        return {"status": "success", "message": "Menus uploaded to server."}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.post("/submit-request")
async def submit_request(data: dict = Body(...)):
    name = data.get("name", "Anonymous")
    request_text = data.get("request", "")
    
    if not request_text:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Request cannot be empty."})
    
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entry = f"[{timestamp}] Name: {name}\nRequest: {request_text}\n{'-'*50}\n"
    
    root_dir, _ = resolve_server_paths()
    file_path = os.path.join(root_dir, "Feature Requests", "requests.txt")
    
    try:
        # Ensure directory exists if possible
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "a", encoding="utf-8") as f:
            f.write(entry)
        return {"status": "success", "message": "Request submitted successfully."}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.get("/api/get-requests-json")
async def get_requests_json():
    try:
        root_dir, _ = resolve_server_paths()
        file_path = os.path.join(root_dir, "Feature Requests", "requests.txt")
        
        if not os.path.exists(file_path):
            return []
    except Exception as e:
        return [{"error": f"Path Access Error: {str(e)}"}]
    
    requests_list = []
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
        
        # Split by separator used in submit_request
        raw_entries = content.split("-" * 50)
        
        for i, entry in enumerate(raw_entries):
            if not entry.strip(): continue
            
            # Simple parsing
            lines = entry.strip().split('\n')
            timestamp = ""
            name = ""
            req_text = ""
            
            for line in lines:
                if line.startswith("[") and "] Name:" in line:
                    parts = line.split("] Name:", 1)
                    timestamp = parts[0].strip("[")
                    name = parts[1].strip()
                elif line.startswith("Request:"):
                    req_text = line.split("Request:", 1)[1].strip()
                else:
                    if req_text:
                        req_text += "\n" + line.strip()
            
            if req_text:
                requests_list.append({
                    "id": i,
                    "timestamp": timestamp,
                    "name": name,
                    "request": req_text
                })
                
        return requests_list
    except Exception as e:
        return [{"error": str(e)}]

@app.post("/api/resolve-request")
async def resolve_request(data: dict = Body(...)):
    req_id = int(data.get("id", -1))
    if req_id < 0:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid ID"})

    root_dir, _ = resolve_server_paths()
    file_path = os.path.join(root_dir, "Feature Requests", "requests.txt")
    
    if not os.path.exists(file_path):
        return JSONResponse(status_code=404, content={"status": "error", "message": "Requests file not found"})

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
        
        raw_entries = content.split("-" * 50)
        valid_entries = [e for e in raw_entries if e.strip()]
        
        if req_id >= len(valid_entries):
             return JSONResponse(status_code=404, content={"status": "error", "message": "Request ID not found"})
        
        # Extract text for changelog before deleting
        resolved_entry_raw = valid_entries[req_id]
        req_text_match = re.search(r'Request:(.*)', resolved_entry_raw, re.DOTALL)
        req_text = req_text_match.group(1).strip() if req_text_match else "Unknown Request"

        # Remove and Save
        valid_entries.pop(req_id)
        new_content = ""
        for e in valid_entries:
            new_content += e.strip() + "\n" + ("-" * 50) + "\n"
            
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(new_content)
            
        # Update Changelog
        changelog_path = get_local_path(CHANGELOG_FILE)
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        log_entry = f"\n### Resolved Request - {timestamp}\n-- Resolved: {req_text}\n"
        
        with open(changelog_path, "a", encoding="utf-8") as f:
            f.write(log_entry)
            
        return {"status": "success", "message": "Request resolved and added to changelog."}
        
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.get("/ready")
async def get_ready_status():
    """Endpoint to check if the FastAPI server is ready."""
    return {"status": "ready"}

@app.get("/")
async def serve_index(): 
    return FileResponse(resource_path("index.html"))

@app.get("/opener")
async def serve_opener():
    return RedirectResponse(url="/")

@app.get("/editor")
async def serve_editor():
    return FileResponse(resource_path("editor.html"))

@app.get("/admin")
async def serve_admin():
    path = resource_path("admin.html")
    if not os.path.exists(path):
        return HTMLResponse(f"<h1>Error: admin.html not found</h1><p>Expected location: {path}</p>", status_code=404)
    return FileResponse(path)

@app.post("/api/scrape-json")
async def scrape_discogs_json(data: dict = Body(...)):
    url = data.get("url")
    if not url:
        return JSONResponse(status_code=400, content={"status": "error", "message": "URL is required."})

    release_id = None
    is_master = False
    listing_data = None

    match = re.search(r'release/(\d+)', url)
    if match:
        release_id = match.group(1)

    async with httpx.AsyncClient() as client:
        if not release_id:
            match_listing = re.search(r'(?:sell|shop)/item/(\d+)', url)
            if match_listing:
                try:
                    l_resp = await client.get(f"https://api.discogs.com/marketplace/listings/{match_listing.group(1)}", headers=HEADERS)
                    if l_resp.status_code == 200:
                        listing_data = l_resp.json()
                        release_id = str(listing_data.get('release', {}).get('id', ''))
                except Exception:
                    pass # Ignore listing errors and proceed

            if not release_id:
                match_master = re.search(r'master/(\d+)', url)
                if match_master:
                    m_resp = await client.get(f"https://api.discogs.com/masters/{match_master.group(1)}", headers=HEADERS)
                    if m_resp.status_code == 200:
                        release_id = str(m_resp.json().get('main_release', ''))
                        is_master = True

        if not release_id:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid URL. Must be a Release, Master, or Marketplace Item link."})

        try:
            resp = await client.get(f"https://api.discogs.com/releases/{release_id}", headers=HEADERS)
            if resp.status_code != 200:
                error_message = f"Discogs API Error: Status {resp.status_code}"
                return JSONResponse(status_code=resp.status_code, content={"status": "error", "message": error_message})

            release_data = resp.json()

            response_payload = {
                "release": release_data,
                "listing": listing_data,
                "is_master": is_master
            }

            return JSONResponse(content={"status": "success", "data": response_payload})

        except Exception as e:
            logging.error(f"Scrape JSON Error: {e}", exc_info=True)
            return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


@app.get("/search")
async def serve_search():
    return FileResponse(resource_path("search.html"))

@app.get("/fyrlogo.png")
async def serve_logo():
    return FileResponse(resource_path("fyrlogo.png"))

@app.get("/fyrglogo.png")
async def serve_logo_typo():
    return FileResponse(resource_path("fyrlogo.png"))

@app.get("/wysiwyglogo.png")
async def serve_logo_wysiwyg():
    return FileResponse(resource_path("fyrlogo.png"))

@app.get("/fyr-sign-front.png")
async def serve_fyr_sign_front():
    return FileResponse(resource_path("fyr-sign-front.png"))

@app.get("/styles.css")
async def serve_css():
    return FileResponse(resource_path("styles.css"))

@app.get("/app.js")
async def serve_js():
    # no-cache: browsers heuristically cache FileResponse JS, which has repeatedly
    # served stale app.js after edits during local use; revalidate every load.
    return FileResponse(resource_path("app.js"), headers={"Cache-Control": "no-cache"})

@app.get("/style-guide")
async def serve_style_guide():
    return FileResponse(resource_path("style_guide.html"))

@app.post("/save-css")
async def save_css_endpoint(data: dict = Body(...)):
    css_content = data.get("css", "")
    if not css_content:
        return JSONResponse(status_code=400, content={"status": "error", "message": "No CSS content provided"})
    
    local_path = get_local_path("styles.css")
    try:
        with open(local_path, "w", encoding="utf-8") as f:
            f.write(css_content)
        return {"status": "success", "message": "CSS saved successfully"}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.get("/allpass.json")
async def get_password_file():
    file_path = get_local_path("allpass.json")
    no_cache = {"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"}
    if os.path.exists(file_path):
        return FileResponse(file_path, headers=no_cache)
    return Response(status_code=404)


def _password_matches(stored, supplied):
    if not isinstance(stored, str) or not stored:
        return False
    if stored.startswith("pbkdf2_sha256$"):
        try:
            _, iterations, salt, digest = stored.split("$")
            calc = hashlib.pbkdf2_hmac(
                "sha256", supplied.encode("utf-8"), bytes.fromhex(salt), int(iterations)
            ).hex()
            return hmac.compare_digest(calc, digest)
        except Exception:
            return False
    return hmac.compare_digest(stored, supplied)


@app.post("/api/verify-password")
async def verify_password(data: dict = Body(...)):
    file_path = get_local_path("allpass.json")
    supplied = data.get("password", "") or ""
    if not os.path.exists(file_path):
        return JSONResponse(status_code=404, content={"status": "error", "message": "Admin file not present"})
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            creds = json.load(f)
    except Exception:
        return JSONResponse(status_code=500, content={"status": "error", "message": "Admin file unreadable"})
    if _password_matches(creds.get("editor"), supplied):
        return {"status": "success", "role": "editor"}
    if _password_matches(creds.get("admin"), supplied):
        return {"status": "success", "role": "admin"}
    return {"status": "error", "role": None}

@app.get("/api/variable-conditions")
async def get_variable_conditions():
    """Return the saved MEDIA CONDITION variable conditions from allpass.json.
    Returns 404 if the admin file is not present (feature disabled)."""
    file_path = get_local_path("allpass.json")
    if not os.path.exists(file_path):
        return Response(status_code=404)
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return {
            "media_condition": data.get("media_condition", ""),
            "is_oop": data.get("is_oop", False)
        }
    except Exception:
        return {"media_condition": "", "is_oop": False}

@app.post("/api/save-variable-conditions")
async def save_variable_conditions(data: dict = Body(...)):
    """Persist MEDIA CONDITION variable conditions into allpass.json.
    Only works when the admin file is present."""
    file_path = get_local_path("allpass.json")
    if not os.path.exists(file_path):
        return JSONResponse(status_code=403, content={"status": "error", "message": "Admin file not present"})
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            existing = json.load(f)
    except Exception:
        existing = {}
    existing["media_condition"] = data.get("media_condition", "")
    existing["is_oop"] = bool(data.get("is_oop", False))
    try:
        with open(file_path, 'w', encoding='utf-8') as f:
            json.dump(existing, f, indent=2)
        return {"status": "success"}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.get("/media_formats.json")
async def get_media_formats():
    file_path = resource_path("media_formats.json")
    
    if os.path.exists(file_path):
        return FileResponse(file_path)
    return Response(status_code=404)

@app.get("/api/cost_calc.json")
async def get_cost_calc():
    file_path = resource_path("cost_calc.json")
    if os.path.exists(file_path):
        return FileResponse(file_path)
    return Response(status_code=404)

@app.get("/api/conditions")
async def get_conditions(master: bool = False):
    no_cache = {"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"}
    if master:
        server_path = get_server_conditions_path()
        if os.path.exists(server_path):
            return FileResponse(server_path, headers=no_cache)
        return JSONResponse(content={"cassette": [], "cd": [], "lp": [], "media": [], "mediaCondition": []}, headers=no_cache)
    
    file_path = get_local_path("Conditions.json")
    if os.path.exists(file_path):
        return FileResponse(file_path, headers=no_cache)
    # Return empty default if file missing
    return JSONResponse(content={"cassette": [], "cd": [], "lp": [], "media": [], "mediaCondition": []}, headers=no_cache)

@app.post("/api/save-conditions")
async def save_conditions(data: dict = Body(...), master: bool = False):
    if master:
        server_path = get_server_conditions_path()
        try:
            with open(server_path, "w") as f:
                json.dump(data, f, indent=4)
            return {"status": "success", "message": "Master file updated on server."}
        except Exception as e:
            return {"status": "error", "message": f"Failed to save to server: {e}"}

    file_path = get_local_path("Conditions.json")
    try:
        with open(file_path, "w") as f:
            json.dump(data, f, indent=4)
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.post("/api/admin/sync-conditions")
async def sync_conditions(data: dict = Body(...)):
    # User requested this admin edit screen should NOT edit local, only server.
    server_path = get_server_conditions_path()
    try:
        backup_pre_overwrite(server_path, "conditions")
        with open(server_path, "w") as f:
            json.dump(data, f, indent=4)
        return {"status": "success", "message": "Master file updated on server."}
    except Exception as e:
        return {"status": "error", "message": f"Server update failed: {e}"}


# --- Colour / texture map (editor.html > Colours) -----------------------------
@app.get("/api/colourmap")
async def get_colourmap(master: bool = False):
    no_cache = {"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"}
    path = get_server_colourmap_path() if master else get_local_path("colourmap.json")
    if os.path.exists(path):
        return FileResponse(path, headers=no_cache)
    return JSONResponse(content=DEFAULT_COLOURMAP, headers=no_cache)


@app.post("/api/save-colourmap")
async def save_colourmap(data: dict = Body(...)):
    path = get_local_path("colourmap.json")
    try:
        with open(path, "w") as f:
            json.dump(data, f, indent=4)
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.post("/api/admin/sync-colourmap")
async def sync_colourmap(data: dict = Body(...)):
    # Like conditions: this screen writes the master copy on the share only.
    server_path = get_server_colourmap_path()
    try:
        backup_pre_overwrite(server_path, "colourmap")
        with open(server_path, "w") as f:
            json.dump(data, f, indent=4)
        return {"status": "success", "message": "Colour map updated on server."}
    except Exception as e:
        return {"status": "error", "message": f"Server update failed: {e}"}


# --- COLOUR ENGINE (vinyl / F0T) -- see docs/WORK_LOG.md entry 93 ------------
@app.get("/api/f0t")
async def get_f0t():
    """The formats[0].text of the last scrape, as written by write_f0t_file()."""
    no_cache = {"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"}
    path = get_local_path(F0T_FILE)
    if os.path.exists(path):
        return FileResponse(path, media_type="text/plain", headers=no_cache)
    return Response(content="[F0T]\n\n[NOTES]\n", media_type="text/plain", headers=no_cache)


@app.get("/api/colourrules")
async def get_colour_rules():
    """Noise / fencing rules for the colour engine (colourrules.json)."""
    no_cache = {"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"}
    path = get_local_path(COLOUR_RULES_FILE)
    if os.path.exists(path):
        return FileResponse(path, headers=no_cache)
    return JSONResponse(content=DEFAULT_COLOUR_RULES, headers=no_cache)
# --- end COLOUR ENGINE (vinyl / F0T) ----------------------------------------


@app.post("/api/merge-conditions")
async def merge_conditions(merge: bool = False):
    local_path = get_local_path("Conditions.json")
    server_path = get_server_conditions_path()
    
    if not os.path.exists(server_path):
        alt_path = get_server_conditions_path(lowercase=True)
        if os.path.exists(alt_path):
            server_path = alt_path
        else:
            return {"status": "error", "message": "Server master file not found."}

    if not merge:
        try:
            with open(server_path, "r", encoding="utf-8") as f:
                server_data = json.load(f)
            if not isinstance(server_data, dict):
                return {"status": "error", "message": "Server Conditions.json must contain a JSON object."}

            # Preserve the user's local favourites: a condition the user starred
            # keeps its star even when the list is overwritten from the server.
            # Match by (media_type, text) since text is the dedup identity.
            local_favs = set()
            if os.path.exists(local_path):
                try:
                    with open(local_path, "r", encoding="utf-8") as f:
                        ld = json.load(f)
                    if isinstance(ld, dict):
                        for cat, items in ld.items():
                            if not isinstance(items, list):
                                continue
                            for it in items:
                                if not isinstance(it, dict):
                                    continue
                                if it.get("favorite"):
                                    mt = str(it.get("media_type", "")).strip().lower()
                                    txt = str(it.get("text", "") or it.get("title", "")).strip().lower()
                                    local_favs.add((mt, txt))
                except Exception:
                    pass

            if isinstance(server_data, dict):
                for cat, items in server_data.items():
                    if not isinstance(items, list):
                        continue
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        mt = str(it.get("media_type", "")).strip().lower()
                        txt = str(it.get("text", "") or it.get("title", "")).strip().lower()
                        if (mt, txt) in local_favs:
                            it["favorite"] = True

            with open(local_path, "w", encoding="utf-8") as f:
                json.dump(server_data, f, indent=4)
            return {"status": "success", "message": "Conditions overwritten from server."}
        except Exception as e:
            return {"status": "error", "message": f"Overwrite failed: {e}"}

    local_data = {}
    if os.path.exists(local_path):
        try:
            with open(local_path, "r", encoding="utf-8") as f: local_data = json.load(f)
        except: pass

    server_data = {}
    try:
        with open(server_path, "r", encoding="utf-8") as f: server_data = json.load(f)
    except:
        return {"status": "error", "message": "Could not read master file on server."}

    # Dynamic merge logic covering all categories (including mediaCondition & media)
    all_cats = list(dict.fromkeys(list(server_data.keys()) + list(local_data.keys())))
    if not all_cats:
        all_cats = ["lp", "cd", "cassette", "media", "mediaCondition", "boxSleeve"]

    merged_data = {}
    for cat in all_cats:
        local_list = local_data.get(cat, [])
        server_list = server_data.get(cat, [])
        if not isinstance(local_list, list): local_list = []
        if not isinstance(server_list, list): server_list = []

        # Dedup by text (the user-facing description), falling back to title.
        # Two entries that share a text are the same condition regardless of
        # title differences.
        combined = {}
        order = []
        for item in server_list:
            if not isinstance(item, dict):
                continue
            key = str(item.get("text", "") or item.get("title", "")).strip().lower()
            mt = str(item.get("media_type", "")).strip().lower()
            key = (mt, key)
            if key in combined:
                # Keep local favourite status if either side is starred.
                if item.get("favorite"):
                    combined[key]["favorite"] = True
            else:
                combined[key] = dict(item)
                order.append(key)

        for item in local_list:
            if not isinstance(item, dict):
                continue
            key = str(item.get("text", "") or item.get("title", "")).strip().lower()
            mt = str(item.get("media_type", "")).strip().lower()
            key = (mt, key)
            if key in combined:
                # Preserve the local favourite flag when merging.
                if item.get("favorite"):
                    combined[key]["favorite"] = True
            else:
                combined[key] = dict(item)
                order.append(key)

        final_list = [combined[k] for k in order]
        final_list.sort(key=lambda x: (x.get("media_type", ""), x.get("title", "").lower()))
        merged_data[cat] = final_list

    # Save locally
    try:
        with open(local_path, "w") as f:
            json.dump(merged_data, f, indent=4)
        return {"status": "success", "message": "Conditions merged with server updates.", "data": merged_data}
    except Exception as e:
        return {"status": "error", "message": f"Merge failed: {e}"}


@app.api_route("/heartbeat", methods=["GET", "POST"])
async def heartbeat(request: Request):
    global LAST_HEARTBEAT, PAGE_HIDDEN, TAB_REGISTERED_ONCE
    now = time.time()
    LAST_HEARTBEAT = now
    try:
        data = await request.json()
        if isinstance(data, dict):
            tab_id = data.get("tab_id")
            if tab_id:
                if data.get("closed"):
                    ACTIVE_TABS.pop(tab_id, None)
                else:
                    ACTIVE_TABS[tab_id] = {"last": now, "hidden": bool(data.get("hidden"))}
                    TAB_REGISTERED_ONCE = True
            PAGE_HIDDEN = bool(data.get("hidden"))
    except Exception:
        PAGE_HIDDEN = False
    return {"status": "ok"}


HEARTBEAT_JS = """
(function () {
    var TAB_ID = sessionStorage.getItem('wysiwyg_tab_id');
    if (!TAB_ID) {
        TAB_ID = Date.now().toString(36) + Math.random().toString(36).slice(2);
        sessionStorage.setItem('wysiwyg_tab_id', TAB_ID);
    }
    function send(extra, keepalive) {
        fetch('/heartbeat', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            keepalive: !!keepalive,
            body: JSON.stringify(Object.assign({ tab_id: TAB_ID, hidden: document.hidden }, extra || {}))
        }).catch(function () { });
    }
    send();
    setInterval(send, 3000);
    document.addEventListener('visibilitychange', function () { send(); });
    window.addEventListener('pagehide', function () { send({ closed: true }, true); });
})();
"""

@app.get("/heartbeat.js")
async def heartbeat_js():
    return Response(content=HEARTBEAT_JS, media_type="application/javascript",
                    headers={"Cache-Control": "no-store"})

@app.exception_handler(Exception)
async def validation_exception_handler(request: Request, exc: Exception):
    # This is a global catch-all to prevent "Internal Server Error" HTML responses
    # from breaking the frontend which expects JSON.
    return JSONResponse(
        status_code=500,
        content={"status": "error", "message": f"An unexpected server error occurred: {exc}"},
    )

@app.post("/format-html")
async def format_html_route(raw_text: str = Form(None)):
    try:
        if not raw_text or raw_text.strip() == "":
            return Response(content="No tracklist data found.", media_type="text/plain")
            
        # Filter out time durations from the Tracklist section
        lines = raw_text.split('\n')
        cleaned_lines = []
        in_tracklist = False
        for line in lines:
            if "Tracklist" in line:
                in_tracklist = True
            
            if in_tracklist:
                line = re.sub(r'\s+\d{1,2}:\d{2}$', '', line.rstrip())
            
            cleaned_lines.append(line)
        
        raw_text = "\n".join(cleaned_lines)

        # This calls your logic in html_format.py
        formatted_html = format_discogs_to_html(raw_text)
        
        # Return raw text so it fills the textarea correctly
        return Response(content=formatted_html, media_type="text/plain")
        
    except Exception as e:
        return Response(content=f"Error: {str(e)}", media_type="text/plain")
        

_MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _format_discogs_date(value):
    """Turn Discogs' ISO date into the form its page shows.

    "2014-04-19" -> "Apr 19, 2014". Partial dates keep what is known
    ("2014-04" -> "Apr 2014", "2014" -> "2014"); anything that is not an ISO
    date is returned untouched. Month names are fixed here rather than taken
    from strftime, so the output does not depend on the machine's locale.
    """
    text = str(value or "").strip()
    match = re.fullmatch(r"(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?", text)
    if not match:
        return text
    year, month, day = match.group(1), match.group(2), match.group(3)
    if month and 1 <= int(month) <= 12:
        month_name = _MONTH_ABBR[int(month) - 1]
        if day and 1 <= int(day) <= 31:
            return f"{month_name} {int(day)}, {year}"     # "Apr 19, 2014"
        return f"{month_name} {year}"                      # "Apr 2014"
    return year                                            # "2014"


@app.post("/scrape")
async def scrape_discogs(url: str = Form(...)):
    release_id = None  
    is_master = False
    from_marketplace = False
    listing_data = None
    match = re.search(r'release/(\d+)', url)
    if match: release_id = match.group(1)

    async with httpx.AsyncClient() as client:
        if not release_id:
            # Check for Marketplace Item URL (sell/item/12345 or shop/item/12345)
            match_listing = re.search(r'(?:sell|shop)/item/(\d+)', url)
            if match_listing:
                from_marketplace = True
                l_resp = await client.get(f"https://api.discogs.com/marketplace/listings/{match_listing.group(1)}", headers=HEADERS)
                if l_resp.status_code == 200: 
                    listing_data = l_resp.json()
                    release_id = str(listing_data.get('release', {}).get('id', ''))
            
            # Check for Master Release URL (master/12345)
            if not release_id:
                match_master = re.search(r'master/(\d+)', url)
                if match_master:
                    m_resp = await client.get(f"https://api.discogs.com/masters/{match_master.group(1)}", headers=HEADERS)
                    if m_resp.status_code == 200:
                        release_id = str(m_resp.json().get('main_release', ''))
                        is_master = True
        
        if not release_id: return HTMLResponse("<span style='color:red;'>Invalid URL. Must be a Release, Master, or Marketplace Item link.</span>")

        try: 
            resp = await client.get(f"https://api.discogs.com/releases/{release_id}", headers=HEADERS)
            if resp.status_code != 200:
                error_message = f"Discogs API returned status code: {resp.status_code}."
                if resp.status_code == 404:
                    if from_marketplace:
                        error_message = "Error 404 (Not Found). This marketplace listing appears to be linked to a 'Draft' release. Draft releases are not accessible via the Discogs API, so this item cannot be scraped automatically."
                    else:
                        error_message = "Error 404 (Not Found). The release ID may be incorrect, the page removed, or it could be a draft release which is not accessible via the API."
                elif resp.status_code == 401:
                    error_message = "Error 401 (Unauthorized). The Discogs API token may be invalid or expired."
                elif resp.status_code == 429:
                    error_message = "Error 429 (Too Many Requests). We're making too many requests to Discogs. Please wait a minute before trying again."
                
                return HTMLResponse(f"""
                    <div style="background:#ffebee; border:1px solid #c62828; color:#c62828; padding:10px; border-radius:4px;">
                        <strong style="font-size:12px;">Scrape Failed</strong>
                        <p style="margin:5px 0 0 0; font-size:11px;">{error_message}</p>
                    </div>
                """)
            data = resp.json()
            artist_str = ""
            for a in data.get('artists', []):
                name = a.get('anv') or a.get('name') or 'Unknown'
                name = re.sub(r'\s*\(\d+\)$', '', name).strip()
                artist_str += name
                if a.get('join'):
                    j = a.get('join').strip()
                    if j == ',': artist_str += ', '
                    else: artist_str += f" {j} "
            artist = artist_str.strip() if artist_str else re.sub(r'\s*\(\d+\)$', '', data.get('artists_sort', 'Unknown')).strip()
            album = data.get('title', 'Unknown')
            

            labels_data = data.get('labels') or []
            
            # 1. Clean and Collect
            temp_labels = []
            for l in labels_data:
                name = l.get('name', 'N/A')
                cat = l.get('catno', 'N/A')
                
                name = name.replace('*', '')
                name = re.sub(r'\s*\(\d+\)', '', name)
                name = re.sub(r'Not On Label.*', '', name, flags=re.IGNORECASE).strip()
                if name.upper() == "N/A":
                    name = ""
                
                cat = str(cat).strip() if cat is not None else ""
                if cat.lower() == "none" or cat == "":
                    cat = ""
                
                if name or cat:
                    temp_labels.append({"name": name, "cat": cat})

            # --- Label Formatting Logic ---
            cat_counts = {}
            for item in temp_labels:
                cat = item.get('cat')
                if cat:
                    cat_counts[cat] = cat_counts.get(cat, 0) + 1

            has_shared_cat = any(count > 1 for count in cat_counts.values())
            has_multiple_distinct_cats = len(cat_counts) > 1
            is_complex_case = has_shared_cat and has_multiple_distinct_cats

            if is_complex_case:
                # New logic for releases with multiple labels sharing a cat#, alongside other labels with their own cat#
                grouped_by_cat = {}
                cat_order = []
                for item in temp_labels:
                    cat_key = item.get('cat')
                    if not cat_key: cat_key = 'N/A' # Group labels without cat# together
                    
                    if cat_key not in grouped_by_cat:
                        grouped_by_cat[cat_key] = []
                        cat_order.append(cat_key)
                    grouped_by_cat[cat_key].append(item['name'])

                parts = []
                for cat in cat_order:
                    # Deduplicate names while preserving order of first appearance
                    unique_names = []
                    for n in grouped_by_cat[cat]:
                        if n not in unique_names:
                            unique_names.append(n)
                    names_str = " / ".join(unique_names)
                    
                    if cat == 'N/A':
                        parts.append(names_str)
                    else:
                        parts.append(f"{names_str} - {cat}".strip())
                
                label_str = f"Label: {' - '.join(parts)}"
            else:
                # Original logic for all other cases
                grouped_labels = []
                for item in temp_labels:
                    found = False
                    for group in grouped_labels:
                        if group['name'] == item['name']:
                            found = True
                            if item['cat'] and item['cat'] not in group['cats']:
                                group['cats'].append(item['cat'])
                            break
                    if not found:
                        new_group = {'name': item['name'], 'cats': []}
                        if item['cat']:
                            new_group['cats'].append(item['cat'])
                        grouped_labels.append(new_group)

                if not grouped_labels:
                    label_str = "Label: "
                else:
                    is_shared = False
                    shared_cats_str = ""

                    if len(grouped_labels) > 1:
                        first_group_cats = grouped_labels[0]['cats']
                        all_match = True
                        if not first_group_cats: # If first group has no cat#, it can't match
                            all_match = False
                        else:
                            for group in grouped_labels[1:]:
                                if group['cats'] != first_group_cats:
                                    all_match = False
                                    break
                        if all_match:
                            is_shared = True
                            shared_cats_str = " / ".join(first_group_cats)

                    if is_shared:
                        names = " / ".join([g['name'] for g in grouped_labels])
                        label_str = f"Label: {names} - {shared_cats_str}".strip()
                    else:
                        has_multi_cats = any(len(g['cats']) > 1 for g in grouped_labels)
                        sep = " - " if has_multi_cats else " / "

                        parts = []
                        for group in grouped_labels:
                            if group['cats']:
                                cat_str = " / ".join(group['cats'])
                                # Name and catalogue number read as "Name - CAT#".
                                parts.append(f"{group['name']} - {cat_str}".strip())
                            else:
                                parts.append(group['name'])
                        label_str = f"Label: {sep.join(parts)}"
            
            # --- 4. Format line: mirror Discogs' own list --------------------
            # The release page lists these parts in Discogs' order, e.g.
            # "Vinyl, LP, Compilation, Limited Edition, Pink Marbled", so keep that
            # order instead of re-sorting into editions + media blocks. "Album" is
            # dropped (it says nothing for a listing) and anything repeated is kept
            # once. Multi-disc quantities stay in the 2xLP / 2xCD shape the
            # description builder looks for (\d+x).
            def _discogs_format_parts(fmt_list):
                parts = []
                seen = set()
                # Discogs shows the total across entries ("2 × Vinyl" for two
                # single-disc entries), so sum the count per medium name before
                # de-duplicating. Release 8345075 lists two Vinyl entries of qty
                # 1 each and used to lose the count entirely, so the description
                # read "LP Vinyl" instead of "2xLP Vinyl".
                def _name_of(entry):
                    return (entry.get('name') or '').strip()

                def _qty_of(entry):
                    try:
                        return max(int(entry.get('qty') or 1), 1)
                    except (TypeError, ValueError):
                        return 1

                # Group by medium AND vinyl variant: 9xLP + 7" are two
                # different formats and must not sum into 10xLP. Repeated
                # identical entries (two LP qty 1) still total up.
                def _variant_key(entry):
                    name = _name_of(entry).lower()
                    if name == 'vinyl':
                        descs = [str(x).strip().lower() for x in (entry.get('descriptions') or [])]
                        size = next((d for d in descs if re.fullmatch(r'\d{1,2}"', d)), '')
                        if not size and 'lp' in descs:
                            size = 'lp'
                        return name + '|' + size
                    return name

                totals = {}
                for f in fmt_list or []:
                    key = _variant_key(f)
                    if key:
                        totals[key] = totals.get(key, 0) + _qty_of(f)

                for f in fmt_list or []:
                    name = _name_of(f)
                    qty = totals.get(_variant_key(f), 1)
                    items = [f"{qty}x{name}" if (name and qty > 1) else name]
                    items += [str(x).strip() for x in (f.get('descriptions') or [])]
                    text = (f.get('text') or '').strip()
                    if text:
                        items += [x.strip() for x in re.split(r'[,/]', text)]
                    for item in items:
                        if not item or item.lower() == 'album':
                            continue
                        key = item.lower()
                        if key in seen:
                            continue
                        seen.add(key)
                        parts.append(item)
                return parts

            formats_str = ", ".join(_discogs_format_parts(data.get('formats')))
            if not formats_str: formats_str = "Unknown Format"

            tracks = data.get('tracklist', [])
            track_count = len([t for t in tracks if t.get('type_') != 'heading'])
            tracklist_str = "\n".join([f"{t.get('position','')} {t.get('title','')} {t.get('duration','')}".strip() for t in tracks])

            country = data.get('country') or ""
            country = str(country).strip()
            if country.lower() in ["n/a", "none"]:
                country = ""
            
            released = data.get('released') or ""
            if released == "N/A": released = ""
            # Discogs sends an ISO date ("2014-04-19"); the page shows
            # "Apr 19, 2014", so match that.
            released = _format_discogs_date(released)

            # Genre and Style come straight from Discogs, in its own order.
            genres = ", ".join([g for g in (data.get('genres') or []) if g])
            styles = ", ".join([s for s in (data.get('styles') or []) if s])

            # --- COLOUR ENGINE (vinyl / F0T) -- see docs/WORK_LOG.md entry 93 ---
            # Store the pristine formats[0].text for this listing, plus the free
            # text of every other Vinyl entry (a two-disc coloured release has
            # one colour map per disc). Colour logic reads those and nothing else.
            fmt_list = data.get('formats') or []
            first_fmt = fmt_list[0] if fmt_list else {}
            vinyl_texts = [f.get('text') for f in fmt_list
                           if str(f.get('name') or '').strip().lower() == 'vinyl'
                           and str(f.get('text') or '').strip()]
            write_f0t_file(first_fmt.get('text') or "", vinyl_texts, fmt_list, [
                f"title: {artist} - {album}",
                f"formats[0].name: {first_fmt.get('name', '')}",
                f"formats[0].descriptions: {', '.join(first_fmt.get('descriptions') or [])}",
                f"vinyl entries: {len(vinyl_texts)}",
                f"country: {country}",
                f"released: {released}",
            ])
            # --- end COLOUR ENGINE (vinyl / F0T) -------------------------------


            meta_lines = [label_str, f"Format: {formats_str}", f"Country: {country}", f"Released: {released}"]
            if genres: meta_lines.append(f"Genre: {genres}")
            if styles: meta_lines.append(f"Style: {styles}")
            meta_lines.append(f"Track Count: {track_count}")

            raw_text_tool = f"{artist} - {album}\n" + "\n".join(meta_lines) + f"\n\nTracklist\n{tracklist_str}"

            if is_master:
                raw_text_tool = "--- Scraped via Master Release ---\n" + raw_text_tool

            save_to_history({"title": f"{artist} - {album}", "url": url, "raw_text": raw_text_tool})

            # Prepare data for JS injection (JSON encoded to handle special chars/newlines safely)
            json_raw_text = json.dumps(raw_text_tool).replace("</", "<\\/")
            json_tracklist = json.dumps(tracklist_str).replace("</", "<\\/")

            # Blue-bar title: ARTIST - TITLE - BARCODE -$PRICE
            # Barcode prefers the Discogs "Barcode (Scanned)" identifier and
            # falls back to a plain "Barcode"; spaces/dashes are stripped so a
            # UPC shows as one number (0 7777-90544-4 2 -> 077779054442).
            barcode = ""
            barcode_fallback = ""
            for ident in data.get('identifiers') or []:
                if not isinstance(ident, dict):
                    continue
                if str(ident.get('type') or '').strip().lower() != 'barcode':
                    continue
                raw_value = str(ident.get('value') or '')
                digits = re.sub(r'\D', '', raw_value)
                value = digits if len(digits) >= 8 else re.sub(r'[^0-9A-Za-z]', '', raw_value)
                if not value:
                    continue
                if 'scanned' in str(ident.get('description') or '').lower():
                    barcode = value
                    break
                if not barcode_fallback:
                    barcode_fallback = value
            barcode = barcode or barcode_fallback

            price_text = ""
            price = listing_data.get('price') if isinstance(listing_data, dict) else None
            if isinstance(price, dict):
                price = price.get('value')
            try:
                if price not in (None, ""):
                    price_text = f"{float(price):.2f}"
            except (TypeError, ValueError):
                price_text = ""

            item_title = f"{artist} - {album}"
            if barcode:
                item_title += f" - {barcode}"
            if price_text:
                item_title += f" -${price_text}"
            json_item_title = json.dumps(item_title).replace("</", "<\\/")
            json_barcode = json.dumps(barcode).replace("</", "<\\/")
            json_price = json.dumps(price_text).replace("</", "<\\/")

            response_content = f"""
            <script>
                (function() {{
                    // Inject data dynamically to avoid layout shifts in the response container
                    let container = document.getElementById('scrapedDataContainer');
                    if (container) container.remove();
                    
                    container = document.createElement('div');
                    container.id = 'scrapedDataContainer';
                    container.style.display = 'none';
                    
                    const pre = document.createElement('pre');
                    pre.id = 'scraperResultText';
                    pre.textContent = {json_raw_text};
                    
                    const textarea = document.createElement('textarea');
                    textarea.id = 'hiddenTracklist';
                    textarea.value = {json_tracklist};
                    
                    container.appendChild(pre);
                    container.appendChild(textarea);
                    document.body.appendChild(container);

                    // Try to find the button by ID, then by text content
                    let scrapeBtn = document.getElementById('scrapeBtn') || document.getElementById('scrape-button');
                    if (!scrapeBtn) {{
                        const buttons = document.getElementsByTagName('button');
                        for (let btn of buttons) {{
                            if (btn.innerText.trim() === 'Scrape') {{
                                scrapeBtn = btn;
                                break;
                            }}
                        }}
                    }}

                    if (scrapeBtn) {{
                        const originalText = scrapeBtn.innerText || scrapeBtn.value;
                        const isInput = scrapeBtn.tagName === 'INPUT';
                        
                        if (isInput) scrapeBtn.value = '✅ Scraped!';
                        else scrapeBtn.innerHTML = '✅ Scraped!';
                        
                        scrapeBtn.disabled = true;
                        
                        setTimeout(() => {{
                            if (isInput) scrapeBtn.value = originalText;
                            else scrapeBtn.innerHTML = originalText;
                            scrapeBtn.disabled = false;
                        }}, 2000);
                    }}
                    
                    const rawText = document.getElementById('scraperResultText')?.textContent || '';
                    const headerEl = document.getElementById('scrapedItemHeader');
                    if (headerEl) {{
                        const titleText = {json_item_title};
                        headerEl.textContent = titleText;
                        headerEl.title = titleText;
                    }}
                    // Mirror the last scraped item into the top-right bar indicator.
                    if (typeof setCurrentItem === 'function') {{
                        setCurrentItem({json_item_title});
                    }}
                    // Expose the barcode/price so the Walmart Adds menu can carry
                    // them across without re-scraping.
                    try {{
                        localStorage.setItem('wysiwyg_current_barcode', {json_barcode});
                        localStorage.setItem('wysiwyg_current_price', {json_price});
                    }} catch (e) {{}}
                    // COLOUR ENGINE: the vinyl colour phrase comes from
                    // f0t_last.txt, so load it (and the dictionaries) before the
                    // builder parses. Everything else runs as it always did.
                    const finishScrape = function () {{
                        const autoGen = document.getElementById('autoGenerateToggle');
                        if (autoGen && autoGen.checked && typeof generateListingData === 'function') {{
                            setTimeout(function () {{ generateListingData(); }}, 50);
                        }}
                    }};
                    const runParse = function () {{
                        if (rawText && typeof parsePastedData === 'function') {{
                            parsePastedData(rawText);
                        }}
                        finishScrape();
                    }};
                    if (typeof prepareColourAssets === 'function') {{
                        prepareColourAssets().then(runParse, runParse);
                    }} else {{
                        runParse();
                    }}

                    // Also refresh the history list automatically
                    if (window.htmx) htmx.trigger('#historyList', 'load');

                }})();
            </script>
            """
            return HTMLResponse(content=response_content)
        except Exception as e:
            return HTMLResponse(f"Scraper Error: {str(e)}")

# --- Adds > Amazon: Discogs API -> Amazon Adds scraper ---
def _discogs_release_to_raw_text(release: dict) -> str:
    """Flatten a Discogs API release object into the raw-text shape the
    Amazon_add_scraper module expects (Artist - Title / Label: / Format: / ...)."""
    artists = release.get('artists') or []
    artist_str = " ".join((a.get('anv') or a.get('name') or '').strip() for a in artists).strip()
    title = release.get('title', '') or ''
    header = f"{artist_str} - {title}" if artist_str else title

    label_parts = []
    for l in (release.get('labels') or []):
        name = (l.get('name') or '').strip()
        if _amazon_add is not None:
            name = _amazon_add.clean_name(name)
        cat = (l.get('catno') or '').strip()
        if name and cat:
            label_parts.append(f"{name} \u2013 {cat}")
        elif name:
            label_parts.append(name)
    label_line = "Label: " + ", ".join(label_parts) if label_parts else "Label:"

    fmt_parts = []
    for f in (release.get('formats') or []):
        name = f.get('name', '') or ''
        descs = " ".join(f.get('descriptions', []) or [])
        text = (f.get('text', '') or '')
        blob = " ".join(x for x in [name, descs, text] if x).strip()
        if blob:
            fmt_parts.append(blob)
    fmt_line = "Format: " + ", ".join(fmt_parts)

    country = release.get('country', '') or ''
    released = release.get('released', '') or ''
    genres = ", ".join(release.get('genres') or [])
    styles = ", ".join(release.get('styles') or [])

    lines = [header, label_line, fmt_line]
    if country:
        lines.append(f"Country: {country}")
    if released:
        lines.append(f"Released: {released}")
    if genres:
        lines.append(f"Genre: {genres}")
    if styles:
        lines.append(f"Style: {styles}")
    # Barcode(s) as Discogs presents them (Scanned + any Text display)
    barcodes = [b for b in (release.get("barcode") or "").split(";") if b.strip()] if isinstance(release.get("barcode"), str) else []
    for ident in (release.get("identifiers") or []):
        if (ident.get("type") or "").lower() == "barcode":
            val = (ident.get("value") or "").strip()
            if val:
                barcodes.append(val)
    if barcodes:
        lines.append("Barcode: " + ", ".join(barcodes))
    lines.append("Tracklist:")
    for t in (release.get('tracklist') or []):
        pos = (t.get('position', '') or '').strip()
        ttitle = (t.get('title', '') or '').strip()
        dur = (t.get('duration', '') or '').strip()
        line = f"{pos} {ttitle}".strip()
        if dur:
            line += f" {dur}"
        lines.append(line)
    return "\n".join(lines)


@app.get("/adds/amazon")
async def serve_adds_amazon():
    """Serves the Amazon Adds tab page."""
    return FileResponse(resource_path("Adds/amazon_add_page.html"))


# --- Adds > native "always on top" pin --------------------------------------
# The Adds page runs in an ordinary browser window, and a web page has no way to
# make its own OS window stay on top of other applications. So the 📌 button
# asks the local app to do it natively: we find the window by its caption (the
# page title) and flip SetWindowPos(HWND_TOPMOST).
_GWL_EXSTYLE = -20
_WS_EX_TOPMOST = 0x00000008
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010

_USER32 = None


def _user32():
    """user32 with explicit argtypes so 64-bit HWND values survive the call."""
    import ctypes
    from ctypes import wintypes
    global _USER32
    if _USER32 is None:
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u.GetWindowTextLengthW.restype = ctypes.c_int
        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowTextW.restype = ctypes.c_int
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsWindowVisible.restype = wintypes.BOOL
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        u.GetWindowLongW.restype = ctypes.c_long
        u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        u.SetWindowPos.restype = wintypes.BOOL
        _USER32 = u
    return _USER32


def _win_pseudo_hwnd(value):
    """HWND_TOPMOST/-NOTOPMOST arrive as -1/-2; ctypes needs the unsigned form."""
    import ctypes
    return ctypes.c_void_p(value & (2 ** (8 * ctypes.sizeof(ctypes.c_void_p)) - 1))


def _win_find_by_title(title):
    """Visible top-level window whose caption is `title` (or starts with it, so a
    Chrome profile suffix such as 'Title - Work' still matches). The foreground
    window wins if several match."""
    import ctypes
    from ctypes import wintypes
    user32 = _user32()
    exact, prefix = [], []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum_proc(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            caption = buf.value
            if caption == title:
                exact.append(hwnd)
            elif caption.startswith(title):
                prefix.append(hwnd)
        return True

    user32.EnumWindows(_enum_proc, 0)
    candidates = exact or prefix
    if not candidates:
        return None
    foreground = user32.GetForegroundWindow()
    return foreground if foreground in candidates else candidates[0]


def _win_is_topmost(hwnd):
    return bool(_user32().GetWindowLongW(hwnd, _GWL_EXSTYLE) & _WS_EX_TOPMOST)


def _win_set_topmost(hwnd, on):
    import ctypes
    user32 = _user32()
    ok = user32.SetWindowPos(hwnd, _win_pseudo_hwnd(-1 if on else -2), 0, 0, 0, 0,
                             _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE)
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())


@app.get("/api/window-pin")
async def window_pin_state(title: str = ""):
    """Reports whether the window with this caption is currently always-on-top."""
    if os.name != "nt":
        return JSONResponse(status_code=501, content={"status": "error", "message": "Windows only."})
    title = (title or "").strip()
    if not title:
        return JSONResponse(status_code=400, content={"status": "error", "message": "title is required."})
    hwnd = _win_find_by_title(title)
    if not hwnd:
        return {"status": "success", "found": False, "topmost": None}
    return {"status": "success", "found": True, "topmost": _win_is_topmost(hwnd)}


@app.post("/api/window-pin")
async def window_pin_set(data: dict = Body(...)):
    """Turns always-on-top on/off for the window with the given caption."""
    if os.name != "nt":
        return JSONResponse(status_code=501, content={"status": "error", "message": "Windows only."})
    title = (data.get("title") or "").strip()
    if not title:
        return JSONResponse(status_code=400, content={"status": "error", "message": "title is required."})
    hwnd = _win_find_by_title(title)
    if not hwnd:
        return {"status": "error", "message": f"Window not found: {title}"}
    try:
        _win_set_topmost(hwnd, bool(data.get("topmost")))
    except Exception as e:
        return {"status": "error", "message": str(e)}
    return {"status": "success", "found": True, "topmost": _win_is_topmost(hwnd)}


@app.get("/adds/discogs")
async def serve_adds_discogs():
    """Serves the Discogs Adds tab page (never cached, so fixes deploy instantly)."""
    from fastapi.responses import Response
    path = resource_path("Adds/discogs_add_page.html")
    with open(path, "rb") as f:
        body = f.read()
    return Response(
        content=body,
        media_type="text/html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                  "Pragma": "no-cache", "Expires": "0"},
    )


@app.post("/api/adds/discogs")
async def adds_discogs_build(request: Request):
    """Same-origin endpoint: Gemini extracts data from scanned media images,
    then runs discogs_add_macro to build the 8 Discogs submission tables.

    Streams progress as NDJSON (one JSON object per line) so the client can show
    status live (e.g. 503 busy-retries) instead of waiting for the whole call:
      {"type":"progress","event":{"type":"start",...}}
      {"type":"progress","event":{"type":"combo","index":0,"model":"..."}}
      {"type":"progress","event":{"type":"busy","attempt":1,"model":"..."}}
      ...
      {"type":"result","status":"success","phase":...,"extracted":...,"info":...,"tables":...}
      {"type":"error","status":502,"message":"..."}
    """
    import asyncio as _asyncio
    _DONE = object()

    async def _stream(form, saved_paths):
        import json as _json
        def _line(obj):
            return _json.dumps(obj, ensure_ascii=False) + "\n"

        # --- Extraction prompt (lives next to this file in the repo root). ---
        prompt_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "WysiScan", "discogs_extract_prompt.txt")
        if not os.path.isfile(prompt_path):
            prompt_path = os.path.join(APP_DIR if "APP_DIR" in dir() else os.path.dirname(os.path.abspath(__file__)),
                                       "discogs_extract_prompt.txt")
        extract_prompt = ""
        if os.path.isfile(prompt_path):
            with open(prompt_path, "r", encoding="utf-8") as pf:
                extract_prompt = pf.read()
        else:
            extract_prompt = ("Extract physical media data as JSON (title, artist, label, catalog "
                              "numbers, barcode, matrix, credits, tracklist, etc.).")

        # --- Gemini extraction via shared key+model pool (gemini_pool.py) ---
        # Run the (blocking) pool call in an executor; forward its progress
        # events to the client as they happen via an asyncio queue.
        import gemini_pool
        loop = _asyncio.get_event_loop()
        queue = _asyncio.Queue()

        def _on_progress(ev):
            try:
                loop.call_soon_threadsafe(queue.put_nowait, ev)
            except Exception:
                pass

        def _run():
            try:
                res = gemini_pool.gemini_generate(
                    prompt_text=extract_prompt, image_paths=saved_paths,
                    timeout=40, on_progress=_on_progress)
            finally:
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, _DONE)
                except Exception:
                    pass
            return res

        fut = loop.run_in_executor(None, _run)
        # Stream progress events until the pool call finishes.
        while True:
            ev = await queue.get()
            if ev is _DONE:
                break
            yield _line({"type": "progress", "event": ev})

        text, info = await fut
        if text is None:
            yield _line({"type": "error", "status": 502,
                         "message": info.get("error", "Gemini extraction failed.")})
            return
        raw = text
        print(f"DEBUG - Discogs Gemini OK via {info}")

        # Strip markdown fences if present, then parse JSON.
        raw = raw.strip()
        if raw.startswith("```"):
            raw = raw.split("```", 2)[1]
            if raw.lower().startswith("json"):
                raw = raw[4:]
        try:
            extracted_data = json.loads(raw)
        except Exception as e:
            # Fallback: when Gemini returns prose/transcript instead of JSON,
            # wrap the raw text as raw_text so the macro's parse_raw_text can
            # structure it into the 8 Discogs tables.
            print(f"DEBUG - Gemini did not return JSON, falling back to raw text parse: {e}")
            extracted_data = {"raw_text": raw.strip()}
            print(f"DEBUG - fallback raw_text len: {len(extracted_data['raw_text'])}")

        # User-asserted media format from the form dropdown (overrides fragile
        # OCR detection). Valid: CD / Cassette / LP / DVD / Boxset.
        try:
            _uf = (await request.form()).get("user_format", "").strip()
        except Exception:
            _uf = ""
        if _uf and _uf.lower() in ("cd", "cassette", "lp", "dvd", "boxset"):
            extracted_data["core_format"] = _uf.capitalize()
            print(f"DEBUG - user_format override: {extracted_data['core_format']}")

        # --- Dump the raw OCR extraction to the Adds folder for inspection/debugging. ---
        try:
            from datetime import datetime as _dt
            _adds_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Adds")
            os.makedirs(_adds_dir, exist_ok=True)
            # Latest always available as "discogs_last_extract.json"; timestamped history too.
            _ts = _dt.now().strftime("%Y%m%d_%H%M%S")
            _dump_paths = [
                os.path.join(_adds_dir, "discogs_last_extract.json"),
                os.path.join(_adds_dir, f"discogs_extract_{_ts}.json"),
            ]
            for _dp in _dump_paths:
                with open(_dp, "w", encoding="utf-8") as dfh:
                    json.dump(extracted_data, dfh, indent=2, ensure_ascii=False)
            print(f"DEBUG - wrote raw extraction to {_dump_paths[0]}")
        except Exception as e:
            print(f"DEBUG - could not write extract dump: {e}")

        # --- Phase 2: run the Discogs Add macro (Python structures the data). ---
        try:
            adds_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Adds")
            if adds_dir not in sys.path:
                sys.path.insert(0, adds_dir)
            import importlib.util
            # Load discogs_add.py DIRECTLY from the source file path every
            # request. This bypasses sys.path ambiguity and the __pycache__
            # (.pyc) entirely, so a stale/frozen copy can never be executed --
            # every edit to Adds/discogs_add.py takes effect on the next
            # extract (after a server restart), with no .pyc trap.
            _adds_py = os.path.join(adds_dir, "discogs_add.py")
            _spec = importlib.util.spec_from_file_location("discogs_add", _adds_py)
            discogs_add_mod = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(discogs_add_mod)
            print("DEBUG discogs keys:", list(extracted_data.keys()))
            print("DEBUG raw_text len:", len(extracted_data.get("raw_text") or ""))
            try:
                print("DEBUG parse artist:", discogs_add_mod.parse_raw_text(extracted_data.get("raw_text") or "").get("artist"))
            except Exception as pe:
                print("DEBUG parse err:", pe)
            result = discogs_add_mod.discogs_add_macro(extracted_data=extracted_data)
        except Exception as e:
            import traceback as _tb
            print("DEBUG - Discogs macro error:\n" + _tb.format_exc())
            yield _line({"type": "error", "status": 500,
                         "message": f"Macro failed: {e}"})
            return

        # Phase flag lets the client UI distinguish OCR-only vs. full macro output.
        # 'tables' must be the 8 tables dict directly (not nested under a wrapper).
        # 'info' carries Gemini pool diagnostics so the UI can tell the user which
        # model/attempt actually produced the result (e.g. after 503 retries).
        yield _line({
            "type": "result",
            "status": "success",
            "phase": "tables",
            "extracted": extracted_data,
            "info": info if isinstance(info, dict) else {},
            "tables": result.get("tables", result) if isinstance(result, dict) else {},
        })

    try:
        form = await request.form()
        uploads = form.getlist("images")
        print(f"DEBUG - /api/adds/discogs: {len(uploads)} upload(s) received")
        if not uploads:
            async def _e():
                yield json.dumps({"type": "error", "status": 400,
                                   "message": "No images uploaded."}, ensure_ascii=False) + "\n"
            return StreamingResponse(_e(), media_type="application/x-ndjson",
                                     headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                                              "Pragma": "no-cache", "Expires": "0"})
        if len(uploads) > 8:
            async def _e():
                yield json.dumps({"type": "error", "status": 400,
                                   "message": "Maximum of 8 images allowed."}, ensure_ascii=False) + "\n"
            return StreamingResponse(_e(), media_type="application/x-ndjson",
                                     headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                                              "Pragma": "no-cache", "Expires": "0"})

        import tempfile
        tmpdir = tempfile.mkdtemp(prefix="discogs_add_")
        saved_paths = []
        for up in uploads:
            if hasattr(up, "filename") and hasattr(up, "file"):
                dest = os.path.join(tmpdir, os.path.basename(up.filename) or f"img_{len(saved_paths)}.jpg")
                with open(dest, "wb") as out:
                    content = await up.read()
                    out.write(content)
                saved_paths.append(dest)
            elif isinstance(up, str) and os.path.isfile(up):
                saved_paths.append(up)
        if not saved_paths:
            async def _e():
                yield json.dumps({"type": "error", "status": 400,
                                   "message": "Could not read uploaded images."}, ensure_ascii=False) + "\n"
            return StreamingResponse(_e(), media_type="application/x-ndjson",
                                     headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                                              "Pragma": "no-cache", "Expires": "0"})

        return StreamingResponse(
            _stream(form, saved_paths),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                     "Pragma": "no-cache", "Expires": "0"},
        )
    except Exception as e:
        import traceback as _tb
        print("DEBUG - /api/adds/discogs error:\n" + _tb.format_exc())
        async def _e():
            yield json.dumps({"type": "error", "status": 500,
                              "message": str(e)}, ensure_ascii=False) + "\n"
        return StreamingResponse(_e(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                                          "Pragma": "no-cache", "Expires": "0"})





@app.post("/api/adds/amazon-scrape")
async def adds_amazon_scrape(data: dict = Body(...)):
    if not _amazon_add:
        return JSONResponse(status_code=503,
                            content={"status": "error", "message": "Amazon scraper module unavailable."})
    url = (data.get("url") or "").strip()
    if not url:
        return JSONResponse(status_code=400,
                            content={"status": "error", "message": "URL is required."})

    # Resolve the release id from a Discogs link (release / master / marketplace item)
    # using the same logic as the existing scrape endpoints.
    release_id = None
    match = re.search(r'release/(\d+)', url)
    if match:
        release_id = match.group(1)

    async with httpx.AsyncClient() as client:
        listing_price = None
        listing_location = None
        listing_comments = None
        if not release_id:
            ml = re.search(r'(?:sell|shop)/item/(\d+)', url)
            if ml:
                try:
                    lr = await client.get(f"https://api.discogs.com/marketplace/listings/{ml.group(1)}",
                                          headers=HEADERS)
                    if lr.status_code == 200:
                        lj = lr.json()
                        release_id = str(lj.get('release', {}).get('id', ''))
                        # Capture the seller's listed price + location (SKU) so the
                        # Amazon offer fields are populated from the actual listing.
                        price_obj = lj.get('price') or {}
                        if price_obj.get('value') is not None:
                            listing_price = f"{price_obj['value']:.2f}"
                        listing_location = (lj.get('location') or '').strip() or None
                        # The seller's listing comment IS the item's actual
                        # condition description (e.g. "Used Like New 1994 Mexican
                        # Import Cassette Very Good+ ..."). Feed it to Item Condition.
                        listing_comments = (lj.get('comments') or '').strip() or None
                except Exception:
                    pass
            if not release_id:
                mm = re.search(r'master/(\d+)', url)
                if mm:
                    mr = await client.get(f"https://api.discogs.com/masters/{mm.group(1)}",
                                          headers=HEADERS)
                    if mr.status_code == 200:
                        release_id = str(mr.json().get('main_release', ''))

        if not release_id:
            return JSONResponse(status_code=400, content={
                "status": "error",
                "message": "Invalid URL. Must be a Release, Master, or Marketplace Item (shop/item/...) link."})

        try:
            resp = await client.get(f"https://api.discogs.com/releases/{release_id}", headers=HEADERS)
        except Exception as e:
            return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

        if resp.status_code != 200:
            msg = f"Discogs API returned status code: {resp.status_code}."
            if resp.status_code == 404:
                msg = ("Error 404 (Not Found). The release may be a Draft (not accessible via the API) "
                       "or the link is invalid.")
            elif resp.status_code == 401:
                msg = "Error 401 (Unauthorized). The Discogs API token may be invalid or expired."
            elif resp.status_code == 429:
                msg = "Error 429 (Too Many Requests). Please wait a minute before trying again."
            return JSONResponse(status_code=resp.status_code, content={"status": "error", "message": msg})

        release = resp.json()

    raw_text = _discogs_release_to_raw_text(release)
    # Pass the marketplace listing price/location/comments when available (shop/item URLs).
    text = _amazon_add.scrape_to_text(raw_text, price=listing_price, location=listing_location,
                                     comments=listing_comments)
    return {"status": "success", "text": text}


def kill_stray_wysiwyg_processes():
    """Kills leftover WYSIWYG executable processes, excluding the current one."""
    own_pid = os.getpid()
    targets = {"wysiwyg.exe", "wysiwyg-browser.exe", "wysiwyg browser.exe"}
    for proc in psutil.process_iter(['name', 'pid']):
        try:
            name = (proc.info.get('name') or '').lower()
            if name in targets and proc.info.get('pid') != own_pid:
                logging.info(f"Killing stray process: {name} (pid {proc.info['pid']})")
                proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass


@app.post("/shutdown")
async def shutdown():
    # Terminate tracked child processes
    for name, proc in CHILD_PROCESSES.items():
        if proc and proc.poll() is None:
            try:
                logging.info(f"Terminating child process: {name}")
                proc.terminate()
            except Exception as e:
                logging.error(f"Error terminating {name}: {e}")

    # Kill any stray WYSIWYG processes left behind
    try:
        kill_stray_wysiwyg_processes()
    except Exception as e:
        logging.error(f"Error killing stray WYSIWYG processes: {e}")

    threading.Thread(target=lambda: (time.sleep(1), os.kill(os.getpid(), signal.SIGTERM))).start()
    return HTMLResponse("<h3>Shutdown Successful.</h3>")
@app.post("/market-search")


async def market_search(data: dict = Body(...)):
    artist = data.get("artist", "").strip()
    title = data.get("title", "").strip()
    upc = data.get("upc", "").strip()

    # Determine the best search string
    search_query = upc if upc else (f"{artist} {title}" if artist and title else (artist or title))

    if not search_query:
        # Return HTML instead of JSON to prevent the "Unexpected Token" error
        return HTMLResponse("<p style='color:red;'>Please enter a UPC or Artist name.</p>")

    # Generate links
    amazon_link = f"https://www.amazon.com/s?k={search_query.replace(' ', '+')}"
    discogs_link = f"https://www.discogs.com/search/?q={search_query.replace(' ', '+')}&type=all"

    # The exact HTML to inject into the "lookupResults" div
    html_content = f"""
        <div style="background: var(--bg-content, white); color: var(--text-main, #333); border: 1px solid var(--border-color, #ddd); padding: 15px; border-radius: 8px;">
            <h4 style="margin-top:0; color: var(--text-main, #333);">Market Links for: "{search_query}"</h4>
            <div style="display: flex; gap: 10px;">
                <a href="{amazon_link}" target="_blank" style="flex:1; text-align:center; background:#FF9900; color:black; padding:10px; text-decoration:none; border-radius:4px; font-weight:bold;">Check Amazon</a>
                <a href="{discogs_link}" target="_blank" style="flex:1; text-align:center; background:#333; color:white; padding:10px; text-decoration:none; border-radius:4px; font-weight:bold;">Check Discogs</a>
            </div>
        </div>
    """
    
    return HTMLResponse(content=html_content)
    
def get_today_counts_data():
    # Determine filename based on today's date
    filename = datetime.now().strftime("%Y-%m-%d") + "_Listings.txt"
    today_str = datetime.now().strftime("%Y-%m-%d")
    filename = today_str + "_Listings.txt"
    
    # Save to a "Listings" subfolder to keep root clean
    listings_dir = get_local_path("Listings")
    if not os.path.exists(listings_dir):
        os.makedirs(listings_dir)
    
    # Cleanup old files (reset logic: delete yesterday's/old files)
    try:
        for f in os.listdir(listings_dir):
            if f.endswith("_Listings.txt") and f != filename:
                try:
                    os.remove(os.path.join(listings_dir, f))
                except Exception as e:
                    logging.error(f"Failed to delete old listing file {f}: {e}")
    except Exception as e:
        logging.error(f"Error cleaning up listings folder: {e}")

    file_path = os.path.join(listings_dir, filename)
    
    counts = {"Listed": 0, "Amazon Adds": 0, "Discogs Adds": 0, "Duplicates": 0}
    
    # Read existing counts if file exists
    if os.path.exists(file_path):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split(":")
                    if len(parts) == 2:
                        key = parts[0].strip()
                        try:
                            val = int(parts[1].strip())
                            counts[key] = val
                        except: pass
        except: pass
    return counts, file_path

@app.get("/api/get-counters")
async def get_counters_endpoint():
    counts, _ = get_today_counts_data()
    return counts

@app.post("/api/increment-counter")
async def increment_counter(data: dict = Body(...)):
    counter_type = data.get("type")
    label = data.get("label")
    counts, file_path = get_today_counts_data()

    if label:
        counts[label] = counts.get(label, 0) + 1
    else:
        # Fallback for old/default types
        if counter_type == "L":
            counts["Listed"] = counts.get("Listed", 0) + 1
        elif counter_type == "AA":
            counts["Amazon Adds"] = counts.get("Amazon Adds", 0) + 1
        elif counter_type == "DA":
            counts["Discogs Adds"] = counts.get("Discogs Adds", 0) + 1
        elif counter_type == "D":
            counts["Duplicates"] = counts.get("Duplicates", 0) + 1
        
    try:
        with open(file_path, "w", encoding="utf-8") as f:
            for k, v in counts.items():
                f.write(f"{k}: {v}\n")
        return {"status": "success", "counts": counts}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

def is_port_in_use(port):
    """Checks if a local port is listening."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.1)  # Prevent hanging if port is unresponsive
        # Returns 0 if connection successful (port in use)
        return s.connect_ex(('127.0.0.1', port)) == 0

_SERVICE_STATUS_CACHE = {"ts": 0.0, "data": None}

@app.get("/api/service-status")
async def get_service_status():
    """Checks if external tools are currently running (cached ~20s)."""
    global _SERVICE_STATUS_CACHE
    now = time.time()
    if _SERVICE_STATUS_CACHE["data"] is not None and now - _SERVICE_STATUS_CACHE["ts"] < 20:
        return _SERVICE_STATUS_CACHE["data"]

    uberpaste = False
    wysiscan = False
    wysichat = False
    
    # Check WysiScan by port 8010 (Standardized)
    target_port = 8010
    wysiscan = is_port_in_use(target_port)

    try:
        for p in psutil.process_iter(['name', 'cmdline']):
            try:
                if not p.info['cmdline']: continue
                # Join cmdline to string for easier searching
                cmd = ' '.join(p.info['cmdline'])
                
                # Check for UberPaste (Script or Frozen)
                if "UberPaste.py" in cmd or "--uberpaste" in cmd:
                    uberpaste = True
                
                # Check for WysiChat (Script or Frozen)
                if 'WysiChat.exe' in p.info['name'] or 'WysiChat' in cmd or '--wysichat' in cmd:
                    wysichat = True

                if uberpaste and wysichat: # Early exit if all found
                    break 
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
    except Exception:
        pass

    _SERVICE_STATUS_CACHE = {
        "ts": time.time(),
        "data": {"wysiscan": wysiscan, "uberpaste": uberpaste, "wysichat": wysichat},
    }
    return _SERVICE_STATUS_CACHE["data"]

# --- LOGGING CONFIGURATION ---
logging.basicConfig(
    handlers=[RotatingFileHandler('wysiwyg_debug.log', maxBytes=5*1024*1024, backupCount=5)],
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

if __name__ == "__main__":
    import uvicorn # Already imported
    import webbrowser # Already imported
    import os # Already imported
    import sys # Already imported
    
    logging.info(f"Executable entry point called with sys.argv: {sys.argv}")

    # --- Dialog runner used by the embedded scanner's Browse buttons ---
    if "--run-script" in sys.argv:
        import runpy
        script_path = sys.argv[sys.argv.index("--run-script") + 1]
        result_path = sys.argv[sys.argv.index("--run-result") + 1]
        with open(result_path, "w", encoding="utf-8") as fh:
            previous_stdout = sys.stdout
            sys.stdout = fh
            try:
                runpy.run_path(script_path, run_name="__main__")
            finally:
                sys.stdout = previous_stdout
        sys.exit(0)

    # --- DISPATCHER FOR SUB-PROCESSES (FROZEN MODE) ---
    if getattr(sys, 'frozen', False):
        if "-c" in sys.argv:
            try:
                if hasattr(sys, '_MEIPASS'):

                    sys.path.append(sys._MEIPASS)
                c_index = sys.argv.index("-c")
                code_to_run = sys.argv[c_index + 1]
                exec(code_to_run)
                sys.exit()
            except Exception as e:
                import traceback
                logging.error(f"Failed to execute dynamic code via -c: {e}\n{traceback.format_exc()}")
                with open("wysiwyg_debug.log", "a", encoding="utf-8") as f_log:
                    f_log.write(f"\nCRITICAL - Dynamically executed code crash via -c: {e}\n{traceback.format_exc()}\n")
                sys.exit(1)

        if "--uberpaste" in sys.argv:
            # Add sys._MEIPASS to path so we can import the bundled modules
            if hasattr(sys, '_MEIPASS'):

                sys.path.append(sys._MEIPASS)
            # Import and run UberPaste
            from Uberpaste.UberPaste import main as run_uberpaste
            run_uberpaste()
            sys.exit()
            
        if "--wysiscan" in sys.argv:
            try:
                if hasattr(sys, '_MEIPASS'):

                    sys.path.append(sys._MEIPASS)
                # Import and run WysiScan
                from WysiScan.scanner_server import run_server as run_wysiscan
                run_wysiscan()
                sys.exit()
            except Exception as e:
                import traceback
                logging.error(f"WysiScan failed under --wysiscan: {e}\n{traceback.format_exc()}")
                with open("wysiwyg_debug.log", "a", encoding="utf-8") as f_log:
                    f_log.write(f"\nCRITICAL - WysiScan subprocess crash: {e}\n{traceback.format_exc()}\n")
                sys.exit(1)

        if "--imageconvert" in sys.argv:
            try:
                if hasattr(sys, '_MEIPASS'):

                    sys.path.append(sys._MEIPASS)
                sys.argv.remove("--imageconvert")
                from WysiScan.imageconvert.app import main as run_imageconvert
                run_imageconvert()
                sys.exit()
            except Exception as e:
                import traceback
                logging.error(f"Image Converter failed under --imageconvert: {e}\n{traceback.format_exc()}")
                with open("wysiwyg_debug.log", "a", encoding="utf-8") as f_log:
                    f_log.write(f"\nCRITICAL - Image Converter subprocess crash: {e}\n{traceback.format_exc()}\n")
                sys.exit(1)

    # Prevent multiple instances of the main application
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        
        global _instance_mutex
        # Use Local namespace (no "Global\" prefix) to avoid ERROR_ACCESS_DENIED when run as non-admin
        ctypes.set_last_error(0)
        _instance_mutex = kernel32.CreateMutexW(None, False, "Local\\WYSIWYG_SINGLE_INSTANCE_MUTEX")
        last_error = ctypes.get_last_error()
        if last_error == 183 or (not _instance_mutex and last_error == 5):  # ERROR_ALREADY_EXISTS (183) or ERROR_ACCESS_DENIED (5)
            if is_port_in_use(8008):
                # Another instance owns the mutex and is serving on port 8008. Re-open existing tab.
                logging.info(f"Another instance is already running (error {last_error}). Focusing existing tab.")
                try:
                    import webbrowser
                    webbrowser.open("http://127.0.0.1:8008/opener")
                except Exception:
                    pass
                sys.exit(0)
            else:
                logging.warning(f"Single instance mutex exists (error {last_error}) but port 8008 is not in use. Continuing startup.")

    logging.info("--- APPLICATION STARTING ---")

    # --- ROBUST PROCESS CLEANUP ---
    # Only clean up other instances if running as the frozen application (Production)
    if getattr(sys, 'frozen', False):
        try:
            current_pid = os.getpid()
            logging.info(f"Current Process ID: {current_pid}")
            
            for proc in psutil.process_iter(['pid', 'name']):
                try:
                    # Check for other instances of lister.exe
                    if proc.info['name'] == "WYSIWYG.exe" and proc.info['pid'] != current_pid:
                        logging.info(f"Found old instance (PID {proc.info['pid']}). Terminating...")
                        proc.terminate()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        except Exception as e:
            logging.error(f"Cleanup Error: {e}")

    init_cost_calc()
    
    # --- UBERPASTE STARTUP ---
    def auto_start_uberpaste():
        logging.info("Auto-starting UberPaste...")
        for p in psutil.process_iter(['cmdline']):
            try:
                if p.info['cmdline']:
                    cmd_str = ' '.join(p.info['cmdline'])
                    if 'UberPaste.py' in cmd_str or '--uberpaste' in cmd_str:
                        return
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
        try:
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
            if getattr(sys, 'frozen', False):
                subprocess.Popen([sys.executable, "--uberpaste"], creationflags=flags)
            else:
                up_path = resource_path(os.path.join("Uberpaste", "UberPaste.py"))
                if os.path.exists(up_path):
                    subprocess.Popen([sys.executable, up_path], creationflags=flags)
        except Exception as e:
            logging.error(f"Auto-start UberPaste failed: {e}")

    threading.Timer(1.5, auto_start_uberpaste).start()

    init_conditions()

    # --- LAUNCH MODE: browser by default, PySide6 window via --window ---
    # Must be defined BEFORE starting the server thread (it reads BIND_HOST).
    USE_WINDOW = "--window" in sys.argv
    BIND_HOST = "0.0.0.0" if "--host" in sys.argv else "127.0.0.1"

    # --- SERVER STARTUP ---
    def start_uvicorn():
        try:
            logging.info("Starting Uvicorn server...")
            uvicorn.run(app, host=BIND_HOST, port=8008, log_config=None, access_log=False)
        except Exception as e:
            logging.critical(f"SERVER CRASHED: {e}", exc_info=True)

    server_thread = threading.Thread(target=start_uvicorn, daemon=True)
    server_thread.start()

    # Wait until local FastAPI server is listening on port 8008
    for _ in range(50):
        if is_port_in_use(8008):
            break
        time.sleep(0.1)

    # --- PYSIDE6 GUI STARTUP (opt-in) ---
    if USE_WINDOW:
        # The process is already DPI-aware (python.exe manifest), so Qt's own
        # SetProcessDpiAwarenessContext() and monitor-interface probes fail with
        # harmless errors. Silence that platform-plugin noise only.
        os.environ.setdefault(
            "QT_LOGGING_RULES",
            "qt.qpa.window.warning=false;qt.qpa.screen.warning=false",
        )
        from PySide6.QtCore import QUrl, QTimer, QSettings, Qt
        from PySide6.QtGui import QIcon, QFontDatabase
        from PySide6.QtWidgets import (QApplication, QMainWindow, QDialog, QFormLayout,
                                     QSlider, QSpinBox, QComboBox, QPushButton,
                                     QHBoxLayout, QVBoxLayout, QLabel)
        from PySide6.QtWebEngineWidgets import QWebEngineView
        from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings, QWebEngineProfile

        class GuiAdjustDialog(QDialog):
            def __init__(self, parent, view):
                super().__init__(parent)
                self.setWindowTitle("GUI Adjust Settings")
                self.resize(380, 200)
                self.view = view
                self.qsettings = QSettings("FYR", "WYSIWYG")
            
                layout = QVBoxLayout(self)
                form = QFormLayout()
            
                # Zoom factor (50% - 200%)
                self.zoom_slider = QSlider(Qt.Orientation.Horizontal)
                self.zoom_slider.setRange(50, 200)
                current_zoom = int(self.qsettings.value("zoom_factor", 100))
                self.zoom_slider.setValue(current_zoom)
                self.zoom_label = QLabel(f"{current_zoom}%")
                self.zoom_slider.valueChanged.connect(self.on_zoom_changed)
                zoom_row = QHBoxLayout()
                zoom_row.addWidget(self.zoom_slider)
                zoom_row.addWidget(self.zoom_label)
                form.addRow("GUI Zoom:", zoom_row)
            
                # Font size (10px - 30px)
                self.font_size_spin = QSpinBox()
                self.font_size_spin.setRange(10, 30)
                current_size = int(self.qsettings.value("font_size", 12))
                self.font_size_spin.setValue(current_size)
                self.font_size_spin.valueChanged.connect(self.on_font_size_changed)
                form.addRow("Font Size (px):", self.font_size_spin)
            
                # Font Family
                self.font_combo = QComboBox()
                common_fonts = ["Arial", "Segoe UI", "Inter", "Roboto", "Helvetica", "Times New Roman", "Courier New", "Verdana"]
                system_fonts = QFontDatabase.families()
                all_fonts = []
                for f in common_fonts:
                    if f in system_fonts:
                        all_fonts.append(f)
                for f in system_fonts:
                    if f not in all_fonts:
                        all_fonts.append(f)
                self.font_combo.addItems(all_fonts)
                current_font = self.qsettings.value("font_family", "Arial")
                idx = self.font_combo.findText(current_font)
                if idx >= 0:
                    self.font_combo.setCurrentIndex(idx)
                self.font_combo.currentTextChanged.connect(self.on_font_family_changed)
                form.addRow("Font Family:", self.font_combo)
            
                layout.addLayout(form)
            
                btn_box = QHBoxLayout()
                close_btn = QPushButton("Close")
                close_btn.clicked.connect(self.accept)
                btn_box.addStretch()
                btn_box.addWidget(close_btn)
                layout.addLayout(btn_box)
            
            def on_zoom_changed(self, val):
                self.zoom_label.setText(f"{val}%")
                self.view.setZoomFactor(val / 100.0)
                self.qsettings.setValue("zoom_factor", val)
            
            def on_font_size_changed(self, val):
                s = self.view.settings()
                s.setFontSize(QWebEngineSettings.FontSize.DefaultFontSize, val)
                self.qsettings.setValue("font_size", val)
            
            def on_font_family_changed(self, family):
                s = self.view.settings()
                s.setFontFamily(QWebEngineSettings.FontFamily.StandardFont, family)
                self.qsettings.setValue("font_family", family)

        class CustomWebPage(QWebEnginePage):
            def __init__(self, profile, parent=None):
                super().__init__(profile, parent)
                self.windows = []
                self.permissionRequested.connect(self.handle_permission)

            def handle_permission(self, permission):
                permission.grant()

            def createWindow(self, type_):
                new_window = QMainWindow()
                new_window.resize(1200, 900)
            
                icon_path = resource_path("fyr-logo.ico")
                if os.path.exists(icon_path):
                    new_window.setWindowIcon(QIcon(icon_path))
                
                new_view = QWebEngineView(new_window)
                new_view.settings().setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanAccessClipboard, True)
                new_page = CustomWebPage(self.profile(), new_view)
                new_view.setPage(new_page)
                new_window.setCentralWidget(new_view)
                new_page.windowCloseRequested.connect(new_window.close)
            
                self.windows.append(new_window)
            
                original_close = new_window.closeEvent
                def close_event(event):
                    if new_window in self.windows:
                        self.windows.remove(new_window)
                    if original_close:
                        original_close(event)
                new_window.closeEvent = close_event

                new_window.show()
                return new_page

        qt_app = QApplication(sys.argv)
        profile = QWebEngineProfile("wysiwyg_profile")
    
        main_window = QMainWindow()
        version_str = get_current_version_str()
        main_window.setWindowTitle(f"WYSIWYG - v{version_str}")
        main_window.resize(1400, 950)
    
        icon_path = resource_path("fyr-logo.ico")
        if os.path.exists(icon_path):
            main_window.setWindowIcon(QIcon(icon_path))
        
        main_view = QWebEngineView(main_window)
        main_view.settings().setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanAccessClipboard, True)
        main_page = CustomWebPage(profile, main_view)
        main_view.setPage(main_page)
        main_view.setUrl(QUrl("http://127.0.0.1:8008"))
    
        main_window.setCentralWidget(main_view)
    
        # Apply stored GUI settings
        qsettings = QSettings("FYR", "WYSIWYG")
        zoom = int(qsettings.value("zoom_factor", 100))
        main_view.setZoomFactor(zoom / 100.0)
        font_size = int(qsettings.value("font_size", 12))
        main_view.settings().setFontSize(QWebEngineSettings.FontSize.DefaultFontSize, font_size)
        font_family = qsettings.value("font_family", "Arial")
        main_view.settings().setFontFamily(QWebEngineSettings.FontFamily.StandardFont, font_family)
        main_page.windowCloseRequested.connect(main_window.close)
    
        # --- Native Windows Menu Bar ---
        menu_bar = main_window.menuBar()
    
        # File Menu
        file_menu = menu_bar.addMenu("&File")
        refresh_action = file_menu.addAction("&Refresh")
        refresh_action.triggered.connect(lambda: main_view.reload())
        update_menus_action = file_menu.addAction("&Update Menus")
        update_menus_action.triggered.connect(lambda: main_view.page().runJavaScript("document.getElementById('updateMenusBtn')?.click();"))
        file_menu.addSeparator()
        quit_action = file_menu.addAction("&Quit")
        quit_action.triggered.connect(main_window.close)
    
        # Tools Menu
        tools_menu = menu_bar.addMenu("&Tools")
        wysiscan_action = tools_menu.addAction("&Wysiscan")
        wysiscan_action.triggered.connect(lambda: main_view.page().runJavaScript("document.getElementById('runWysiScanBtn')?.click();"))
        price_calc_action = tools_menu.addAction("&Price Calc")
        price_calc_action.triggered.connect(lambda: main_view.page().runJavaScript("document.getElementById('openCalcBtn')?.click();"))
        uberpaste_action = tools_menu.addAction("&UberPaste")
        uberpaste_action.triggered.connect(lambda: main_view.page().runJavaScript("document.getElementById('runUberPasteBtn')?.click();"))
    
        # View Menu
        view_menu = menu_bar.addMenu("&View")
        darkmode_action = view_menu.addAction("&Darkmode on/off")
        darkmode_action.triggered.connect(lambda: main_view.page().runJavaScript("document.getElementById('themeBtn')?.click();"))
        gui_adjust_action = view_menu.addAction("&Gui Adjust")
        gui_adjust_action.triggered.connect(lambda: GuiAdjustDialog(main_window, main_view).exec())
    
        # Admin Menu
        admin_menu = menu_bar.addMenu("&Admin")
        editor_action = admin_menu.addAction("&Editor")
        editor_action.triggered.connect(lambda: main_view.page().runJavaScript("document.getElementById('editorBtn')?.click();"))
    
        # Help Menu
        help_menu = menu_bar.addMenu("&Help")
        help_menu.addAction("&Change Log")
        help_menu.addAction("&About")
    
        # Periodic synchronization of button states
        def update_menu_states():
            js = """
            (function() {
                return {
                    wysiscan: !!document.getElementById('runWysiScanBtn')?.disabled,
                    uberpaste: !!document.getElementById('runUberPasteBtn')?.disabled
                };
            })()
            """
            def on_result(res):
                if res:
                    wysiscan_action.setDisabled(res.get("wysiscan", False))
                    uberpaste_action.setDisabled(res.get("uberpaste", False))
            main_view.page().runJavaScript(js, on_result)
        
        menu_timer = QTimer(main_window)
        menu_timer.setInterval(1000)
        menu_timer.timeout.connect(update_menu_states)
        menu_timer.start()
    
        if scrape_bridge:
            def on_scrape_triggered(url):
                main_window.showNormal()
                main_window.activateWindow()
                main_window.raise_()
                js = f"""
                (function() {{
                    const urlInput = document.getElementById('discogsUrlInput');
                    const scrapeBtn = document.getElementById('scrapeBtn');
                    if (urlInput && scrapeBtn) {{
                        urlInput.value = {json.dumps(url)};
                        urlInput.dispatchEvent(new Event('input', {{ bubbles: true }}));
                        scrapeBtn.click();
                    }}
                }})();
                """
                main_view.page().runJavaScript(js)
            scrape_bridge.trigger_scrape.connect(on_scrape_triggered)
    
        def main_close_event(event):
            for name, proc in CHILD_PROCESSES.items():
                if proc and proc.poll() is None:
                    try:
                        logging.info(f"Terminating child process: {name}")
                        proc.terminate()
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            logging.warning(f"Process {name} did not exit on terminate. Killing it.")
                            proc.kill()
                            proc.wait()
                    except Exception as e:
                        logging.error(f"Error terminating {name}: {e}")
            event.accept()
        
        main_window.closeEvent = main_close_event
        main_window.show()
    
        exit_code = qt_app.exec()
    
        # Explicit cleanup to prevent profile deletion warnings
        main_view.setPage(None)
        main_page.setParent(None)
        del main_page
        del main_view
        del profile
    
        sys.exit(exit_code)

    else:
        # --- BROWSER MODE (default) ---
        # Server is already running on a daemon thread. Point a real browser at it.
        import webbrowser
        view_host = '127.0.0.1' if BIND_HOST == '0.0.0.0' else BIND_HOST
        url = f"http://{view_host}:8008/opener"
        logging.info(f"Opening WYSIWYG in default browser at {url}")
        try:
            webbrowser.open(url)
        except Exception as e:
            logging.warning(f"Could not auto-open browser ({e}). Open {url} manually.")

        # Exit automatically once every browser tab has closed. Tabs register on
        # load and send a keepalive "closed" beacon on pagehide, so a reload
        # re-registers within the grace period and does not kill the server.
        #
        # The timings are deliberately generous. The old version killed the app
        # when `now - LAST_HEARTBEAT > 12`, and LAST_HEARTBEAT is set at import, so
        # the first page load had 12 s - a cold machine (300 MB install, cold
        # browser, slow DNS for the htmx CDN) missed it and the server vanished
        # while the tab was still opening. The same 12 s also killed the server
        # after a reload slower than 12 s, and after a laptop sleep/resume, when
        # the stale tab was pruned before the browser's next 3 s ping arrived.
        STARTUP_GRACE = 60        # seconds to wait for the first browser connection
        NO_TAB_GRACE = 30         # seconds with no tabs before shutting down
        VISIBLE_STALE = 120       # a visible tab that stops pinging is really gone
        HIDDEN_STALE = 4 * 3600   # a backgrounded / frozen tab can sit for hours

        def exit_after(reason):
            logging.info(reason)
            try:
                os.kill(os.getpid(), signal.SIGTERM)
            except Exception:
                os._exit(0)

        def monitor_heartbeat():
            started = time.time()
            last_prune = 0.0
            time.sleep(8)  # allow the browser to load and send the first heartbeat
            while True:
                time.sleep(2)
                now = time.time()
                pruned = False
                for tid, info in list(ACTIVE_TABS.items()):
                    limit = HIDDEN_STALE if info.get("hidden") else VISIBLE_STALE
                    if now - info.get("last", 0) > limit:
                        ACTIVE_TABS.pop(tid, None)
                        pruned = True
                # A tab that was just pruned may be a sleeping laptop waking up:
                # count the prune itself as activity, so the browser's next ping
                # (3 s later) can re-register before the app decides to exit.
                if pruned:
                    last_prune = now
                # Nothing is killed before a browser has shown up at all: the
                # startup allowance covers a slow first load, and a browser that
                # never opens still gets cleaned up after it expires.
                if not TAB_REGISTERED_ONCE:
                    if now - started > STARTUP_GRACE:
                        exit_after(f"No browser connected within {STARTUP_GRACE}s. Shutting down WYSIWYG.")
                        break
                    continue
                if ACTIVE_TABS:
                    continue
                if now - max(LAST_HEARTBEAT, last_prune) > NO_TAB_GRACE:
                    exit_after(f"No browser tab heartbeat for {NO_TAB_GRACE}s "
                               f"({len(ACTIVE_TABS)} tabs registered). Shutting down WYSIWYG.")
                    break

        threading.Thread(target=monitor_heartbeat, daemon=True).start()

        # Keep the process alive so the server thread keeps serving.
        while True:
            try:
                time.sleep(3600)
            except KeyboardInterrupt:
                logging.info("Shutdown requested via keyboard interrupt.")
                break
            except Exception as e:
                logging.error(f"Error in keep-alive loop: {e}")
