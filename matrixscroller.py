#!/usr/bin/env python3
"""
fpp-matrixscroller daemon
Watches FPP status and drives pixel overlay text effects on N matrix panels
using FPP's native Overlay Model Effect command API directly.
Exposes a REST API on port 32329 for config and status.
"""

import json
import logging
import logging.handlers
import os
import re
import signal
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Dict, List, Optional
from urllib.parse import unquote, quote, parse_qs

# ── Paths ────────────────────────────────────────────────────────────────────
# FPP exports MEDIADIR/LOGDIR to the processes it launches; fall back to the
# default install paths when run by hand.
PLUGIN_DIR   = os.path.dirname(os.path.abspath(__file__))
MEDIA_DIR    = os.environ.get("MEDIADIR", "/home/fpp/media")
LOG_DIR      = os.environ.get("LOGDIR", os.path.join(MEDIA_DIR, "logs"))
CONFIG_PATH  = os.path.join(MEDIA_DIR, "config", "plugin.fpp-matrixscroller.json")
BACKUP_DIR   = os.path.join(MEDIA_DIR, "plugindata", "fpp-matrixscroller", "backups")
DEFAULT_CFG  = os.path.join(PLUGIN_DIR, "config.json")
# FPP rotates logs named plugin-<repoName>.log
LOG_PATH     = os.path.join(LOG_DIR, "plugin-fpp-matrixscroller.log")
_OLD_LOG_PATH = os.path.join(LOG_DIR, "fpp-matrixscroller.log")
API_PORT     = 32329
# Written four times a second by the auto colour helper (src/AutoColorPlugin.cpp,
# loaded by fppd), which uses the same path.
AUTO_COLOR_PATH = ("/dev/shm/fpp-matrixscroller-autocolor.json" if os.path.isdir("/dev/shm")
                   else "/tmp/fpp-matrixscroller-autocolor.json")
AUTO_COLOR_STALE = 3.0   # seconds without a write: the helper isn't running

def _get_git_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "-C", PLUGIN_DIR, "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=3,
        )
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except Exception:
        return "unknown"

GIT_COMMIT = _get_git_commit()

# ── Logging ──────────────────────────────────────────────────────────────────
os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
# Before the plugin- prefix the log had no name FPP rotates; carry its history
# over. The start scripts' stderr redirect has usually created the new log
# already, so put the old lines in front of whatever it holds.
if os.path.exists(_OLD_LOG_PATH):
    try:
        with open(_OLD_LOG_PATH, "rb") as f:
            history = f.read()
        current = b""
        if os.path.exists(LOG_PATH):
            with open(LOG_PATH, "rb") as f:
                current = f.read()
        with open(LOG_PATH, "wb") as f:
            f.write(history + current)
        os.remove(_OLD_LOG_PATH)
    except OSError:
        pass
# WatchedFileHandler reopens the file after FPP's rotation renames it
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.handlers.WatchedFileHandler(LOG_PATH)],
)
log = logging.getLogger("matrixscroller")

# ── Config helpers ────────────────────────────────────────────────────────────

def load_config() -> dict:
    """Load config from user path, fall back to plugin default."""
    for path in [CONFIG_PATH, DEFAULT_CFG]:
        if os.path.exists(path):
            try:
                with open(path) as f:
                    cfg = json.load(f)
                log.info("Loaded config from %s", path)
                if _migrate_config(cfg):
                    save_config(cfg)
                return cfg
            except Exception as e:
                log.error("Failed to load config from %s: %s", path, e)
    log.warning("No config found, using empty defaults")
    return {"global": {}, "panels": []}


def save_config(cfg: dict):
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=4)
    log.info("Config saved to %s", CONFIG_PATH)


# ── Config migrations ─────────────────────────────────────────────────────────
# Increment SCHEMA_VERSION and add a migration block each time the config
# schema changes in a way that existing configs won't handle automatically.

SCHEMA_VERSION = 1

def _migrate_config(cfg: dict) -> bool:
    """Apply sequential schema migrations in place. Returns True if any were applied."""
    g = cfg.setdefault("global", {})
    version = int(g.get("schema_version", 0))
    migrated = False

    if version < 1:
        # v0 → v1: add repeat_delay to every panel that lacks it
        for panel in cfg.get("panels", []):
            panel.setdefault("repeat_delay", 0)
        g["schema_version"] = 1
        migrated = True
        log.info("Config migrated to schema version 1")

    return migrated


_BACKUP_PREFIX = "plugin.fpp-matrixscroller.backup."

def _migrate_snapshots():
    """Move snapshots saved beside the config (before they had their own
    plugindata folder) into BACKUP_DIR. Safe to run on every start."""
    config_dir = os.path.dirname(CONFIG_PATH)
    try:
        old = [f for f in os.listdir(config_dir)
               if f.startswith(_BACKUP_PREFIX) and f.endswith(".json")]
    except OSError:
        return
    if not old:
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    for f in old:
        dest = os.path.join(BACKUP_DIR, f)
        if not os.path.exists(dest):
            try:
                os.replace(os.path.join(config_dir, f), dest)
            except OSError as e:
                log.error("Could not move snapshot %s: %s", f, e)
    log.info("Moved %d snapshot(s) to %s", len(old), BACKUP_DIR)


def apply_log_level():
    """Set Python log level from FPP's LogLevel_Plugin setting."""
    # Read through FPP's API, not its settings file (whose format is internal)
    data = fpp_get("localhost", "/api/settings/LogLevel_Plugin")
    level_str = str((data or {}).get("value") or "info").strip().lower()
    level =(logging.DEBUG    if level_str in ("debug", "excess") else
             logging.WARNING  if level_str == "warn"  else
             logging.ERROR    if level_str == "error" else
             logging.INFO)
    logging.getLogger().setLevel(level)


# ── FPP API helpers ───────────────────────────────────────────────────────────

def fpp_get(host: str, path: str, timeout: float = 2.0) -> Optional[dict]:
    url = f"http://{host}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read())
    except Exception as e:
        log.debug("FPP GET %s failed: %s", url, e)
        return None


def get_fpp_status(host: str) -> Optional[dict]:
    return fpp_get(host, "/api/fppd/status")


def get_fpp_models(host: str) -> list:
    data = fpp_get(host, "/api/overlays/models")
    if isinstance(data, list):
        return data
    return []


def fpp_post_command(host: str, payload: dict) -> Optional[dict]:
    """POST to FPP's /api/command endpoint. Returns parsed response or None on error."""
    url  = f"http://{host}/api/command"
    data = json.dumps(payload).encode()
    try:
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            body = resp.read()
            try:
                return json.loads(body) or {}
            except Exception:
                return {}  # non-JSON response is still a success
    except Exception as e:
        log.debug("FPP command POST failed: %s", e)
        return None


def fpp_put(host: str, path: str, payload: dict) -> bool:
    """PUT JSON to a FPP API path. Returns True on success."""
    url  = f"http://{host}{path}"
    data = json.dumps(payload).encode()
    try:
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(req, timeout=3.0):
            return True
    except Exception as e:
        log.debug("FPP PUT %s failed: %s", path, e)
        return False


# ── Font detection ────────────────────────────────────────────────────────────

# Only .pfb Type1 fonts work with FPP 10's compiled fppd / GraphicsMagick.
# TrueType (.ttf) files exist on disk but mapFont() silently fails to resolve them.
# FPP's /api/overlays/fonts lists those too, so scan for .pfb files instead.
_FONT_DIRS = [
    "/usr/share/fonts/X11/Type1/",
    "/usr/local/share/fonts/",
]
_FONT_EXTENSIONS = {".pfb"}

_detected_fonts: Optional[List[str]] = None
_detected_fonts_lock = threading.Lock()


def _scan_font_dir(directory: str, found: dict):
    """Recursively collect {name: path} for font files, skipping symlinks."""
    try:
        for entry in os.scandir(directory):
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                _scan_font_dir(entry.path + "/", found)
            elif entry.is_file(follow_symlinks=False):
                base, ext = os.path.splitext(entry.name)
                if ext.lower() in _FONT_EXTENSIONS:
                    found[base] = entry.path
    except OSError:
        pass


def detect_fonts() -> List[str]:
    """
    Return a sorted list of font names that have actual files on disk in the
    same directories FPP scans. Results are cached after the first call.
    """
    global _detected_fonts
    with _detected_fonts_lock:
        if _detected_fonts is not None:
            return _detected_fonts
        found: dict = {}
        for d in _FONT_DIRS:
            _scan_font_dir(d, found)
        _detected_fonts = sorted(found.keys())
        log.debug("Font detection: %d fonts found on disk", len(_detected_fonts))
        return _detected_fonts


_HEX_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")


def read_auto_colors() -> Optional[dict]:
    """The auto colour helper's latest colours, {panel id: {"color", "lit",
    "nodes", "mode", "errors"}}, or None when the helper isn't writing them
    (not built, not loaded by fppd, or fppd stopped)."""
    try:
        if time.time() - os.stat(AUTO_COLOR_PATH).st_mtime > AUTO_COLOR_STALE:
            return None
        with open(AUTO_COLOR_PATH) as f:
            data = json.load(f)
        panels = data.get("panels")
        return panels if isinstance(panels, dict) else {}
    except (OSError, ValueError):
        return None


def auto_color_settings(panel_cfg: dict) -> Optional[dict]:
    """The panel's auto_color block when Auto Color is on with props to follow."""
    ac = panel_cfg.get("auto_color")
    if isinstance(ac, dict) and ac.get("enabled") and ac.get("models"):
        return ac
    return None


def get_fpp_media_meta(host: str, filename: str) -> dict:
    """Return format.tags dict from FPP's ffprobe endpoint for a media file."""
    encoded = quote(filename, safe='')
    data = fpp_get(host, f"/api/media/{encoded}/meta", timeout=5.0)
    if isinstance(data, dict):
        return data.get("format", {}).get("tags", {})
    return {}


def get_fpp_sequence_media(host: str, sequence: str) -> Optional[str]:
    """Return the media basename recorded in an FSEQ's 'mf' header, "" if it has
    none (an animation-only sequence), or None if FPP could not be asked."""
    name = os.path.splitext(os.path.basename(sequence))[0]
    data = fpp_get(host, f"/api/sequence/{quote(name, safe='')}/meta", timeout=5.0)
    if not isinstance(data, dict):
        return None
    mf = (data.get("variableHeaders", {}) or {}).get("mf", "") or ""
    # xLights records the path on the machine that rendered it: / or \ separated
    return re.split(r"[\\/]", mf.strip())[-1]


# ── Text sanitisation ─────────────────────────────────────────────────────────

_CHAR_MAP = {
    '–': '-',    # en dash
    '—': ' - ',  # em dash
    '‘': "'",    # left single quote
    '’': "'",    # right single quote
    '“': '"',    # left double quote
    '”': '"',    # right double quote
    '…': '...',  # ellipsis
    '·': '.',    # middle dot
    '®': '(R)',  # registered sign
    '™': '(TM)', # trade mark sign
}

def _sanitize_text(text: str) -> str:
    """Transliterate Unicode to ASCII so all chars are renderable by bitmap fonts."""
    for ch, repl in _CHAR_MAP.items():
        text = text.replace(ch, repl)
    normalized = unicodedata.normalize('NFKD', text)
    return normalized.encode('ascii', errors='ignore').decode('ascii').strip()


# ── Message builder ───────────────────────────────────────────────────────────

def build_message(panel_cfg: dict, mode: str, metadata: Optional[dict] = None) -> str:
    """
    Assemble the scroll message from enabled fields.
    mode: 'media' or 'no_media'
    metadata: dict with keys artist/title/album/fallback (media mode only)
    """
    fields = panel_cfg.get(mode, {})
    gap_cfg = fields.get("gap", {})
    gap = gap_cfg.get("text", " | ") if gap_cfg.get("enabled", True) else " "

    parts = []

    pre = fields.get("pre_roll", {})
    if pre.get("enabled") and pre.get("text", "").strip():
        parts.append(pre["text"].strip())

    tune = fields.get("tune_to", {})
    if tune.get("enabled") and tune.get("text", "").strip():
        parts.append(tune["text"].strip())

    if mode == "media" and metadata:
        song_parts = []
        artist_en = fields.get("artist", {}).get("enabled", True)
        title_en  = fields.get("title",  {}).get("enabled", True)
        album_en  = fields.get("album",  {}).get("enabled", False)
        if title_en and metadata.get("title"):
            song_parts.append(metadata["title"])
        if artist_en and metadata.get("artist"):
            song_parts.append(metadata["artist"])
        if album_en and metadata.get("album"):
            song_parts.append(metadata["album"])
        # Use filename fallback only when a song-identity field is enabled but
        # the MP3 has no embedded ID3 tags for any of them.
        if not song_parts and (artist_en or title_en) and metadata.get("fallback"):
            song_parts.append(metadata["fallback"])
        if song_parts:
            parts.append(" - ".join(song_parts))

    post = fields.get("post_roll", {})
    if post.get("enabled") and post.get("text", "").strip():
        parts.append(post["text"].strip())

    return gap.join(parts) if parts else ""


# ── Panel controller ──────────────────────────────────────────────────────────

class PanelController:
    """Manages a single matrix panel's matrixtools subprocess."""

    def __init__(self, panel_cfg: dict, global_cfg: dict):
        self.cfg = panel_cfg
        self.gcfg = global_cfg
        self._lock = threading.Lock()
        self.current_message = ""
        self.current_mode = ""
        self.current_song_key = ""
        self._last_cmd_sig = ""
        self._last_sent_at: float = 0.0   # used only for the 1-second startup guard
        self._effect_active: bool = False
        self._effect_done_at: float = 0.0  # monotonic time when effect completion was first detected
        self._warned_no_model: bool = False  # warn once per config, not on every poll
        self._warned_no_helper: bool = False  # Auto Color on but the helper isn't running: warn once
        self._helper_missing_since: Optional[float] = None  # monotonic time the helper's file was first missed
        self._last_color: str = ""            # the colour of the scroll last sent
        self._color_source: str = ""          # where it came from: auto, fixed or override

    def _get_song_overrides(self, song_key: str) -> dict:
        """Return the song_overrides entry matching song_key (case-insensitive, extension-optional)."""
        overrides_dict = self.cfg.get("song_overrides", {})
        if not song_key or not overrides_dict:
            return {}
        if song_key in overrides_dict:
            return overrides_dict[song_key]
        song_key_lower = song_key.lower()
        for k, v in overrides_dict.items():
            if os.path.splitext(k)[0].lower() == song_key_lower or k.lower() == song_key_lower:
                return v
        return {}

    def match_override_key(self, candidates: List[str]) -> str:
        """Return the song_overrides key for the first candidate filename that has one.

        Candidates run most specific first (sequence, media, mf audio name). Each
        prefers an exact filename match, then a match ignoring extension, so an
        override keyed by an MP3 also applies on a remote that only knows the FSEQ.
        """
        overrides_dict = self.cfg.get("song_overrides") or {}
        if not isinstance(overrides_dict, dict) or not overrides_dict:
            return ""
        for cand in candidates:
            name = cand.lower()
            stem = os.path.splitext(cand)[0].lower()
            for k in overrides_dict:
                if k.lower() == name:
                    return k
            for k in overrides_dict:
                if os.path.splitext(k)[0].lower() == stem or k.lower() == stem:
                    return k
        return ""

    def _pick_color(self, ov: dict):
        """(colour, source) for a scroll about to start. A song override's
        colour wins; then, with Auto Color on, the props' colour from the
        helper, held at the last one while they're dark; else, or when the
        helper isn't running or the props haven't lit yet, the panel's own
        colour."""
        fixed = self.cfg.get("color", "#ff0000")
        if ov.get("color"):
            return ov["color"], "override"
        if not auto_color_settings(self.cfg):
            return fixed, "fixed"
        colors = read_auto_colors()
        if colors is None:
            # The helper writes its file within a quarter second of seeing a
            # panel turn Auto Color on, so only warn once it has stayed away.
            now = time.monotonic()
            if self._helper_missing_since is None:
                self._helper_missing_since = now
            if not self._warned_no_helper and now - self._helper_missing_since > AUTO_COLOR_STALE:
                log.warning("Panel '%s': Auto Color is on but the colour helper isn't running "
                            "(not built, or fppd not restarted since install); using the panel colour",
                            self.cfg.get("name"))
                self._warned_no_helper = True
            return fixed, "fixed"
        self._warned_no_helper = False
        self._helper_missing_since = None
        entry = colors.get(self.cfg.get("id", "")) or {}
        color = entry.get("color") or ""
        if _HEX_COLOR.match(color):   # the props' colour, or the last one while they're dark
            return color, "auto"
        return fixed, "fixed"

    def _build_effect_payload(self, message: str, overrides: dict = None, color: str = "") -> dict:
        """Build the REST payload for PUT /api/overlays/model/{name}/text."""
        cfg = self.cfg
        ov  = overrides or {}
        return {
            "Message":        message,
            "Position":       ov.get("position")            or cfg.get("position",        "R2L"),
            "Font":           ov.get("font")                or cfg.get("font",            "NimbusSans-Regular"),
            "FontSize":       int(ov.get("fontsize")        or cfg.get("fontsize",        10)),
            "AntiAlias":      False,
            "PixelsPerSecond": int(ov.get("pixelspersecond") or cfg.get("pixelspersecond", 15)),
            "Color":          color or ov.get("color")      or cfg.get("color",           "#ff0000"),
            "AutoEnable":     True,
        }

    def _check_effect_done(self) -> bool:
        """Return True when FPP's overlay effect has completed.

        Polls GET /api/overlays/model/{name} and checks effectRunning.
        A 1-second startup guard prevents false-positives immediately after send.
        """
        if time.monotonic() - self._last_sent_at < 1.0:
            return False  # Too soon after send; effect may not have started yet
        model = self.cfg.get("model", "")
        host  = self.gcfg.get("fpp_host", "localhost")
        if not model:
            return True
        data = fpp_get(host, f"/api/overlays/model/{quote(model, safe='')}")
        if data is None:
            return False  # FPP unreachable; assume still running
        # FPP returns effectRunning (bool) and isActive (0/1) — not a "State" field.
        # effectRunning=false means the scroll effect has finished.
        return not data.get("effectRunning", True)

    def _stop_effect(self):
        """Stop any running effect and disable the overlay model."""
        host  = self.gcfg.get("fpp_host", "localhost")
        model = self.cfg.get("model", "")
        if not model:
            return
        # Disabling the model alone leaves the running Text effect attached:
        # FPP reuses it (stale x/y, so the next send starts mid-scroll), and an
        # effect that finishes while the model is disabled waits forever for an
        # output pass, reporting effectRunning=true so we never resend.
        # Stop Effects drops it; the State PUT then cancels the deferred stop
        # FPP queues on an enabled model and disables the model.
        fpp_post_command(host, {"command": "Overlay Model Effect",
                                "args": [model, "false", "Stop Effects"]})
        fpp_put(host, f"/api/overlays/model/{quote(model, safe='')}/state", {"State": 0})

    def start(self, message: str, mode: str, song_key: str = ""):
        """Send the scroll command; re-send whenever FPP signals the effect is done."""
        with self._lock:
            if not self.cfg.get("enabled", True):
                return

            overrides = self._get_song_overrides(song_key) if mode == "media" else {}

            # Song override can disable this panel for a specific song
            if mode == "media" and overrides.get("enabled") is False:
                self._stop_effect()
                self.current_message = ""
                self.current_mode = mode
                self.current_song_key = song_key
                self._last_sent_at = 0.0
                self._effect_active = False
                return

            model = self.cfg.get("model", "")
            if not model:
                if not self._warned_no_model:
                    log.warning("Panel '%s' has no model set, skipping", self.cfg.get("name"))
                    self._warned_no_model = True
                return
            if not message:
                log.debug("Panel '%s' empty message, clearing", self.cfg.get("name"))
                self._stop_effect()
                self.current_message = ""
                self.current_mode = mode
                self.current_song_key = song_key
                self._last_sent_at = 0.0
                self._effect_active = False
                return

            cfg = self.cfg
            ov  = overrides or {}
            # The auto colour itself is left out: it is picked at each send, so a
            # new colour shows from the next repeat instead of restarting the scroll.
            cmd_sig = "|".join(str(x) for x in [
                ov.get("color") or ("auto" if auto_color_settings(cfg) else cfg.get("color", "#ff0000")),
                ov.get("font")            or cfg.get("font",            "NimbusSans-Regular"),
                ov.get("fontsize")        or cfg.get("fontsize",        10),
                ov.get("position")        or cfg.get("position",        "R2L"),
                ov.get("pixelspersecond") or cfg.get("pixelspersecond", 15),
            ])

            content_changed = (
                message  != self.current_message or
                mode     != self.current_mode    or
                song_key != self.current_song_key or
                cmd_sig  != self._last_cmd_sig
            )

            if not content_changed:
                # Same content: only re-send when FPP reports the effect has completed.
                if not self._check_effect_done():
                    self._effect_done_at = 0.0
                    return
                # Effect is done — honour repeat_delay before restarting.
                repeat_delay = float(cfg.get("repeat_delay", 0))
                if repeat_delay > 0:
                    if self._effect_done_at == 0.0:
                        self._effect_done_at = time.monotonic()
                    if time.monotonic() - self._effect_done_at < repeat_delay:
                        return

            host = self.gcfg.get("fpp_host", "localhost")
            log.debug("Panel '%s' [%s] song=%r: %s", cfg.get("name"), mode, song_key or "—", message)
            # Always stop before sending so FPP creates a fresh TextMovementEffect
            # with the correct starting position rather than reusing stale x/y state.
            self._stop_effect()
            color, source = self._pick_color(ov)
            payload = self._build_effect_payload(message, overrides, color)
            model_enc = quote(self.cfg.get("model", ""), safe="")
            if fpp_put(host, f"/api/overlays/model/{model_enc}/text", payload):
                self.current_message = message
                self.current_mode = mode
                self.current_song_key = song_key
                self._last_cmd_sig = cmd_sig
                self._last_color = color
                self._color_source = source
                if source == "auto":
                    log.debug("Panel '%s' auto colour %s", cfg.get("name"), color)
                self._last_sent_at = time.monotonic()
                self._effect_done_at = 0.0
                self._effect_active = True
            else:
                log.error("Failed to send overlay command for panel '%s'", cfg.get("name"))

    def stop(self):
        with self._lock:
            self._stop_effect()
            self.current_message = ""
            self.current_mode = ""
            self.current_song_key = ""
            self._last_cmd_sig = ""
            self._last_sent_at = 0.0
            self._effect_done_at = 0.0
            self._effect_active = False

    def status(self, auto_colors: Optional[dict] = None) -> dict:
        """auto_colors: read_auto_colors() once for all panels (None: helper not running)."""
        with self._lock:
            overrides = self._get_song_overrides(self.current_song_key) if self.current_mode == "media" else {}
            if self._effect_active and self._last_color:
                active_color, source = self._last_color, self._color_source
            else:
                active_color = overrides.get("color") or self.cfg.get("color", "#ff0000")
                source = "override" if overrides.get("color") else "fixed"
            auto = None
            ac = auto_color_settings(self.cfg)
            if ac:
                entry = (auto_colors or {}).get(self.cfg.get("id", "")) or {}
                # Live colour running: the matrix shows the props' colour now,
                # not the colour the scroll started in.
                if entry.get("live") and _HEX_COLOR.match(entry.get("color") or ""):
                    active_color, source = entry["color"], "auto"
                auto = {
                    "helper": auto_colors is not None,   # the helper is running
                    "color": entry.get("color", ""),     # the props' colour, held while dark ("" until first lit)
                    "lit": bool(entry.get("lit")),
                    "nodes": entry.get("nodes", 0),
                    "live": bool(entry.get("live")),         # recolouring the text during the scroll now
                    "live_note": entry.get("live_note", ""), # why it can't, "" when it can
                    "errors": entry.get("errors", []),
                }
        return {
            "id": self.cfg.get("id"),
            "name": self.cfg.get("name"),
            "enabled": self.cfg.get("enabled", True),
            "model": self.cfg.get("model", ""),
            "color": active_color,
            "color_source": source,
            "auto_color": auto,
            "mode": self.current_mode,
            "message": self.current_message,
            "song_key": self.current_song_key,
            "running": self._effect_active,
        }

    def force_resend(self):
        """Thread-safe reset so the next poll triggers a fresh send."""
        with self._lock:
            self.current_message = ""

    def update_cfg(self, panel_cfg: dict, global_cfg: dict = None):
        with self._lock:
            self.cfg = panel_cfg
            self._warned_no_model = False
            self._warned_no_helper = False
            self._helper_missing_since = None
            if global_cfg is not None:
                self.gcfg = global_cfg
            self._stop_effect()
            self.current_message = ""
            self.current_mode = ""
            self.current_song_key = ""
            self._last_cmd_sig = ""
            self._last_sent_at = 0.0
            self._effect_done_at = 0.0
            self._effect_active = False

    def effect_is_done(self) -> bool:
        """Public wrapper around _check_effect_done for use in poll_once."""
        with self._lock:
            return self._check_effect_done()


# ── Main daemon ───────────────────────────────────────────────────────────────

class MatrixScrollerDaemon:

    def __init__(self):
        _migrate_snapshots()
        self.config = load_config()
        apply_log_level()
        self.panels: Dict[str, PanelController] = {}
        self._running = False
        self._lock = threading.Lock()
        self._no_media_since: Dict[str, Optional[float]] = {}
        self._message_overrides: Dict[str, Optional[str]] = {}
        self._override_expires: Dict[str, float] = {}  # panel id -> monotonic time a timed message ends
        self._current_song = ""
        self._output_enabled: Optional[bool] = None  # last seen enable_output, None until first poll
        self._media_meta: dict = {}               # format.tags for current song
        self._media_meta_key: str = ""            # song_key for which meta was fetched
        self._seq_media: Optional[str] = None     # FSEQ 'mf' media basename for current sequence
        self._seq_media_key: str = ""             # sequence for which _seq_media was fetched
        self._rebuild_panels()

    def _global(self) -> dict:
        return self.config.get("global", {})

    def _rebuild_panels(self):
        """Sync panel controllers to current config."""
        with self._lock:
            cfg_panels = {p["id"]: p for p in self.config.get("panels", [])}

            # Remove panels no longer in config
            for pid in list(self.panels.keys()):
                if pid not in cfg_panels:
                    self.panels[pid].stop()
                    del self.panels[pid]

            # Add or update panels
            for pid, pcfg in cfg_panels.items():
                if pid in self.panels:
                    self.panels[pid].update_cfg(pcfg, self._global())
                else:
                    self.panels[pid] = PanelController(pcfg, self._global())
                    self._no_media_since[pid] = None
                    self._message_overrides[pid] = None

    def reload_config(self):
        self.config = load_config()
        apply_log_level()
        self._rebuild_panels()
        log.debug("Config reloaded")

    def set_override(self, panel_id: str, message: Optional[str], duration: float = 0):
        """Set or clear a manual message override for a panel.
        A duration (seconds) clears it again on its own; 0 keeps it until cleared."""
        with self._lock:
            self._message_overrides[panel_id] = message
            if message is not None and duration > 0:
                self._override_expires[panel_id] = time.monotonic() + duration
            else:
                self._override_expires.pop(panel_id, None)
        if panel_id in self.panels:
            self.panels[panel_id].force_resend()

    def _expire_overrides(self):
        """Clear message overrides whose duration has run out."""
        now = time.monotonic()
        with self._lock:
            expired = [pid for pid, t in self._override_expires.items() if now >= t]
            for pid in expired:
                self._message_overrides[pid] = None
                del self._override_expires[pid]
        for pid in expired:
            log.info("Message on panel '%s' expired", pid)
            if pid in self.panels:
                self.panels[pid].force_resend()

    def set_panel_enabled(self, panel_id: str, enabled) -> Optional[bool]:
        """Turn one panel on/off (enabled: True, False or "toggle") and save it.
        Returns the new state, or None if no panel has that id."""
        for pcfg in self.config.get("panels", []):
            if pcfg.get("id") == panel_id:
                new = (not pcfg.get("enabled", True)) if enabled == "toggle" else bool(enabled)
                pcfg["enabled"] = new
                save_config(self.config)
                with self._lock:
                    panel = self.panels.get(panel_id)
                if panel is not None:
                    panel.update_cfg(pcfg, self._global())  # stops a running effect
                log.info("Panel '%s' %s", panel_id, "enabled" if new else "disabled")
                return new
        return None

    def panel_names(self) -> dict:
        """{panel id: panel name}, for FPP command dropdowns."""
        return {p.get("id"): p.get("name") or p.get("id")
                for p in self.config.get("panels", []) if p.get("id")}

    def snapshot_names(self) -> dict:
        """{snapshot filename: snapshot name}, for FPP command dropdowns."""
        return {f: f[len(_BACKUP_PREFIX):-len(".json")] for f in self.list_backups()}

    def _get_current_song_key(self, status: dict) -> str:
        """Return the current media filename without extension for song_overrides lookup."""
        for field in ("current_song", "current_sequence"):
            val = (status.get(field) or "").strip()
            if val:
                return os.path.splitext(os.path.basename(unquote(val)))[0]
        return ""

    def _get_metadata(self, status: dict, file_tags: dict = None) -> dict:
        """Extract and sanitize metadata, preferring file_tags over status.mediameta."""
        # file_tags come from /api/media/{file}/meta (ffprobe) and are more complete
        meta   = file_tags or status.get("mediameta", {}) or {}
        artist = _sanitize_text((meta.get("artist") or "").strip())
        title  = _sanitize_text((meta.get("title")  or "").strip())
        album  = _sanitize_text((meta.get("album")  or "").strip())
        fallback = ""
        # A remote without the media file reports no current_song; the FSEQ's
        # mf header still names the song, usually better than the FSEQ name.
        for val in (status.get("current_song"), self._seq_media, status.get("current_sequence")):
            val = (val or "").strip()
            if val:
                fallback = _sanitize_text(os.path.splitext(os.path.basename(val))[0])
                break
        return {"artist": artist, "title": title, "album": album, "fallback": fallback}

    def _update_seq_media(self, host: str, status: dict):
        """Fetch the current sequence's mf header once per sequence."""
        seq = (status.get("current_sequence") or "").strip()
        if seq == "Global Pause":
            seq = ""  # not a file, nothing to look up
        if seq == self._seq_media_key and self._seq_media is not None:
            return
        self._seq_media = get_fpp_sequence_media(host, seq) if seq else ""
        self._seq_media_key = seq
        if seq:
            log.debug("Sequence '%s' media: %r", seq, self._seq_media)

    def _has_audio(self, status: dict) -> bool:
        """True when the playing item has audio, on a master or a remote.

        A master reports current_song for media.  A remote reports it only when
        the media file is on the remote too, so also trust the FSEQ's mf header.
        If the header could not be read, assume audio (the pre-#16 behaviour).
        """
        if (status.get("current_song") or "").strip():
            return True
        return self._seq_media is None or bool(self._seq_media)

    def _is_item_playing(self, status: dict) -> bool:
        """True while a playlist item (sequence and/or media) is playing."""
        if status.get("status", 0) != 1:
            return False
        # FPP names the gap between playlist items "Global Pause"; nothing is playing
        if (status.get("current_sequence") or "") == "Global Pause" and not status.get("current_song"):
            return False
        return True

    def _is_playing(self, status: dict) -> bool:
        """True when the playing item counts as media for every panel."""
        if not self._is_item_playing(status):
            return False
        if self._global().get("sequence_only", "idle") == "media":
            return True
        return self._has_audio(status)

    def _override_candidates(self, status: dict) -> List[str]:
        """Filenames a song_overrides key may name, most specific first."""
        found = []
        for val in (status.get("current_sequence"), status.get("current_song"), self._seq_media):
            val = os.path.basename(unquote((val or "").strip()))
            if val and val not in found:
                found.append(val)
        return found

    def poll_once(self):
        self._expire_overrides()
        if not self._global().get("enable_output", True):
            # Stop once on the transition rather than hitting FPP every poll
            if self._output_enabled is not False:
                for panel in self.panels.values():
                    panel.stop()
                self._output_enabled = False
            return
        self._output_enabled = True

        host = self._global().get("fpp_host", "localhost")
        no_media_timeout = float(self._global().get("no_media_timeout", 5.0))

        status = get_fpp_status(host)
        if status is None:
            return  # FPP unreachable, leave current state

        now = time.monotonic()  # captured after network calls to avoid overstating no-media elapsed

        self._update_seq_media(host, status)
        item_playing = self._is_item_playing(status)
        playing  = self._is_playing(status)
        song_key = self._get_current_song_key(status) if item_playing else ""
        candidates = self._override_candidates(status) if item_playing else []

        # When the song changes, fetch richer file-level tags from FPP's ffprobe endpoint.
        # status.mediameta is often empty; /api/media/{file}/meta has full ID3/vorbis tags.
        # An FSEQ has no tags to probe, so only a real media file is looked up.
        if item_playing and song_key and song_key != self._media_meta_key:
            filename = (status.get("current_song") or "").strip()
            if filename:
                tags = get_fpp_media_meta(host, os.path.basename(unquote(filename)))
                self._media_meta = tags
                log.debug("Fetched media meta for '%s': %s", song_key,
                          {k: v for k, v in tags.items() if k in ("title","artist","album","genre","date")})
            else:
                self._media_meta = {}
            self._media_meta_key = song_key
        elif not item_playing:
            self._media_meta = {}
            self._media_meta_key = ""

        metadata = self._get_metadata(status, self._media_meta) if item_playing else {}
        has_metadata = bool(
            metadata.get("artist") or metadata.get("title") or metadata.get("fallback")
        )
        has_content = playing and has_metadata

        if has_content:
            a, t = metadata.get("artist", ""), metadata.get("title", "")
            self._current_song = f"{a} - {t}" if a and t else t or a or metadata.get("fallback", "")
        else:
            self._current_song = ""

        with self._lock:
            panels_snapshot = list(self.panels.items())
            overrides = dict(self._message_overrides)

        for pid, panel in panels_snapshot:
            # Manual override wins
            override = overrides.get(pid)
            if override is not None:
                panel.start(override, "override")
                continue

            media_enabled    = panel.cfg.get("media",    {}).get("enabled", True)
            no_media_enabled = panel.cfg.get("no_media", {}).get("enabled", True)

            # An override naming this item makes it media for this panel, even a
            # sequence without audio that sequence_only would otherwise idle.
            ov_key = panel.match_override_key(candidates) if candidates else ""
            panel_key = ov_key or song_key

            if has_content or (ov_key and has_metadata):
                # Reset no-media timer
                self._no_media_since[pid] = None
                if media_enabled:
                    meta_for_panel = dict(metadata)
                    so = panel._get_song_overrides(panel_key) if panel_key else {}
                    for field in ("artist", "title", "album"):
                        if so.get(field):
                            meta_for_panel[field] = _sanitize_text(so[field])
                    msg = build_message(panel.cfg, "media", meta_for_panel)
                    panel.start(msg, "media", panel_key)
                else:
                    panel.stop()
            else:
                # Start no-media timer if not already started
                if self._no_media_since.get(pid) is None:
                    self._no_media_since[pid] = now

                elapsed = now - self._no_media_since[pid]
                effect_done = panel.effect_is_done()
                if elapsed >= no_media_timeout or effect_done:
                    # Timeout expired OR current effect already finished — don't leave matrix dark
                    if no_media_enabled:
                        msg = build_message(panel.cfg, "no_media")
                        panel.start(msg, "no_media")
                    else:
                        panel.stop()
                # else: grace period still active and effect still running — let it finish

    def run(self):
        self._running = True
        log.info("matrixscroller daemon starting")

        while self._running:
            poll_interval = float(self._global().get("poll_interval", 1.0))
            try:
                self.poll_once()
            except Exception as e:
                log.error("Poll error: %s", e)
            time.sleep(poll_interval)

        log.info("matrixscroller daemon stopped")

    def stop(self):
        self._running = False
        with self._lock:
            for panel in self.panels.values():
                panel.stop()

    def get_status(self) -> dict:
        with self._lock:
            panels = list(self.panels.values())
        auto_colors = read_auto_colors()
        panels_status = [p.status(auto_colors) for p in panels]
        return {
            "running": self._running,
            "auto_color_helper": auto_colors is not None,
            "current_song": self._current_song,
            "media_meta": self._media_meta,
            "panels": panels_status,
        }

    def get_config(self) -> dict:
        return self.config

    def update_config(self, new_cfg: dict):
        save_config(new_cfg)
        self.config = new_cfg
        self._rebuild_panels()

    def get_models(self) -> list:
        host = self._global().get("fpp_host", "localhost")
        return get_fpp_models(host)

    def list_backups(self) -> list:
        try:
            files = [f for f in os.listdir(BACKUP_DIR)
                     if f.startswith(_BACKUP_PREFIX) and f.endswith(".json")]
            return sorted(files, reverse=True)
        except Exception:
            return []

    def create_backup(self, name: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:64]
        filename = f"{_BACKUP_PREFIX}{safe}.json"
        path = os.path.join(BACKUP_DIR, filename)
        os.makedirs(BACKUP_DIR, exist_ok=True)
        with open(path, "w") as f:
            json.dump(self.config, f, indent=4)
        log.debug("Config backed up to %s", path)
        return filename

    def get_backup_content(self, filename: str) -> Optional[dict]:
        if (not filename.startswith(_BACKUP_PREFIX)
                or "/" in filename or ".." in filename
                or not filename.endswith(".json")):
            return None
        path = os.path.join(BACKUP_DIR, filename)
        if not os.path.exists(path):
            return None
        try:
            with open(path) as f:
                return json.load(f)
        except Exception:
            return None

    def delete_backup(self, filename: str) -> bool:
        if (not filename.startswith(_BACKUP_PREFIX)
                or "/" in filename or ".." in filename
                or not filename.endswith(".json")):
            return False
        path = os.path.join(BACKUP_DIR, filename)
        if not os.path.exists(path):
            return False
        try:
            os.remove(path)
            log.info("Backup deleted: %s", path)
            return True
        except Exception as e:
            log.error("Failed to delete backup %s: %s", filename, e)
            return False

    def set_output(self, enabled) -> bool:
        """Enable or disable overlay output (True, False or "toggle") without a
        full config round-trip. Returns the new state."""
        g = self.config.setdefault("global", {})
        new = (not g.get("enable_output", True)) if enabled == "toggle" else bool(enabled)
        g["enable_output"] = new
        save_config(self.config)
        log.info("Output %s", "enabled" if new else "disabled")
        return new

    def set_override_all(self, message: Optional[str], duration: float = 0) -> list:
        """Set or clear a manual message override on every configured panel."""
        with self._lock:
            panel_ids = list(self.panels.keys())
        for panel_id in panel_ids:
            self.set_override(panel_id, message, duration)
        return panel_ids

    def delete_all_backups(self) -> int:
        count = sum(1 for f in self.list_backups() if self.delete_backup(f))
        log.info("Deleted %d backup(s)", count)
        return count

    def restore_backup(self, filename: str) -> bool:
        if (not filename.startswith(_BACKUP_PREFIX)
                or "/" in filename or ".." in filename
                or not filename.endswith(".json")):
            return False
        path = os.path.join(BACKUP_DIR, filename)
        if not os.path.exists(path):
            return False
        try:
            with open(path) as f:
                cfg = json.load(f)
            self.update_config(cfg)
            log.info("Config restored from %s", path)
            return True
        except Exception as e:
            log.error("Failed to restore backup %s: %s", filename, e)
            return False


# ── REST API ──────────────────────────────────────────────────────────────────

_daemon: Optional[MatrixScrollerDaemon] = None


def _duration(body: dict) -> float:
    """The optional "duration" (seconds) of a message request; 0 if absent or invalid."""
    try:
        return max(0.0, float(body.get("duration") or 0))
    except (TypeError, ValueError):
        return 0.0


class ApiHandler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        log.debug("HTTP %s", fmt % args)

    def _send_json(self, code: int, data):
        body = json.dumps(data, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Optional[dict]:
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        try:
            return json.loads(self.rfile.read(length))
        except Exception:
            return None

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")

        if _daemon is None:
            self._send_json(503, {"error": "daemon not initialized"})
            return

        if path == "/api/plugin/matrixscroller/status":
            self._send_json(200, _daemon.get_status())

        elif path == "/api/plugin/matrixscroller/config":
            self._send_json(200, _daemon.get_config())

        elif path == "/api/plugin/matrixscroller/models":
            self._send_json(200, _daemon.get_models())

        elif path == "/api/plugin/matrixscroller/fonts":
            self._send_json(200, detect_fonts())

        elif path == "/api/plugin/matrixscroller/version":
            self._send_json(200, {"commit": GIT_COMMIT})

        elif path == "/api/plugin/matrixscroller/backups":
            self._send_json(200, _daemon.list_backups())

        # Dropdowns for the plugin's FPP commands ({value: label})
        elif path == "/api/plugin/matrixscroller/panels":
            self._send_json(200, _daemon.panel_names())

        elif path == "/api/plugin/matrixscroller/panel-targets":
            self._send_json(200, {"all": "All panels", **_daemon.panel_names()})

        elif path == "/api/plugin/matrixscroller/snapshots":
            self._send_json(200, _daemon.snapshot_names())

        elif path == "/api/plugin/matrixscroller/backup/download":
            qs = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            filename = qs.get("filename", [""])[0]
            content = _daemon.get_backup_content(filename)
            if content is None:
                self._send_json(404, {"error": "Backup not found or invalid filename"})
            else:
                self._send_json(200, content)

        else:
            self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")

        if _daemon is None:
            self._send_json(503, {"error": "daemon not initialized"})
            return

        if path == "/api/plugin/matrixscroller/config":
            body = self._read_json()
            if body is None:
                self._send_json(400, {"error": "Invalid JSON"})
                return
            _daemon.update_config(body)
            self._send_json(200, {"status": "ok"})

        elif path == "/api/plugin/matrixscroller/message":
            # Body: {"panel_id": "panel_1", "message": "Hello!", "duration": 30}
            # message=null clears; duration (seconds, optional) clears it on its own
            body = self._read_json()
            if body is None:
                self._send_json(400, {"error": "Invalid JSON"})
                return
            panel_id = body.get("panel_id")
            message  = body.get("message")  # None clears override
            if not panel_id:
                self._send_json(400, {"error": "panel_id required"})
                return
            duration = _duration(body)
            _daemon.set_override(panel_id, message, duration)
            self._send_json(200, {"status": "ok", "panel_id": panel_id, "message": message, "duration": duration})

        elif path == "/api/plugin/matrixscroller/panel":
            # Body: {"panel_id": "panel_1", "enabled": true | false | "toggle"}
            body = self._read_json()
            if body is None or not body.get("panel_id") or "enabled" not in body:
                self._send_json(400, {"error": "panel_id and enabled required"})
                return
            enabled = body["enabled"]
            if enabled != "toggle" and not isinstance(enabled, bool):
                self._send_json(400, {"error": "enabled must be true, false or \"toggle\""})
                return
            new = _daemon.set_panel_enabled(body["panel_id"], enabled)
            if new is None:
                self._send_json(404, {"error": "No panel with that panel_id"})
            else:
                self._send_json(200, {"status": "ok", "panel_id": body["panel_id"], "enabled": new})

        elif path == "/api/plugin/matrixscroller/reload":
            _daemon.reload_config()
            self._send_json(200, {"status": "reloaded"})

        elif path == "/api/plugin/matrixscroller/backup":
            body = self._read_json() or {}
            name = body.get("name", "").strip()
            if not name:
                self._send_json(400, {"error": "name field required"})
                return
            filename = _daemon.create_backup(name)
            self._send_json(200, {"status": "ok", "filename": filename})

        elif path == "/api/plugin/matrixscroller/restore":
            body = self._read_json()
            if body is None:
                self._send_json(400, {"error": "Invalid JSON"})
                return
            filename = body.get("filename", "")
            if _daemon.restore_backup(filename):
                self._send_json(200, {"status": "ok", "filename": filename})
            else:
                self._send_json(400, {"error": "Invalid or missing backup file"})

        elif path == "/api/plugin/matrixscroller/backup/delete":
            body = self._read_json()
            if body is None:
                self._send_json(400, {"error": "Invalid JSON"})
                return
            filename = body.get("filename", "")
            if _daemon.delete_backup(filename):
                self._send_json(200, {"status": "ok", "filename": filename})
            else:
                self._send_json(400, {"error": "Invalid or missing backup file"})

        elif path == "/api/plugin/matrixscroller/backup/delete-all":
            count = _daemon.delete_all_backups()
            self._send_json(200, {"status": "ok", "deleted": count})

        elif path == "/api/plugin/matrixscroller/output":
            # Body: {"enable": true | false | "toggle"}
            body = self._read_json()
            if body is None or "enable" not in body:
                self._send_json(400, {"error": "enable field required"})
                return
            new = _daemon.set_output("toggle" if body["enable"] == "toggle" else bool(body["enable"]))
            self._send_json(200, {"status": "ok", "enable_output": new})

        elif path == "/api/plugin/matrixscroller/message/all":
            body = self._read_json()
            if body is None:
                self._send_json(400, {"error": "Invalid JSON"})
                return
            message = body.get("message")  # None clears all overrides
            duration = _duration(body)
            panels = _daemon.set_override_all(message, duration)
            self._send_json(200, {"status": "ok", "panels": panels, "message": message, "duration": duration})

        elif path == "/api/plugin/matrixscroller/daemon/stop":
            self._send_json(200, {"status": "stopping"})
            threading.Thread(
                target=lambda: (time.sleep(0.5), os.kill(os.getpid(), signal.SIGTERM)),
                daemon=True,
            ).start()

        elif path == "/api/plugin/matrixscroller/daemon/restart":
            self._send_json(200, {"status": "restarting"})
            threading.Thread(
                target=lambda: (time.sleep(0.5), os.execv(sys.executable, [sys.executable] + sys.argv)),
                daemon=True,
            ).start()

        else:
            self._send_json(404, {"error": "Not found"})


def run_api_server():
    server = HTTPServer(("127.0.0.1", API_PORT), ApiHandler)
    log.info("REST API listening on port %d", API_PORT)
    server.serve_forever()


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    global _daemon

    _daemon = MatrixScrollerDaemon()

    # Start REST API in background thread
    api_thread = threading.Thread(target=run_api_server, daemon=True)
    api_thread.start()

    # Handle SIGTERM / SIGINT gracefully
    def handle_signal(sig, frame):
        log.info("Received signal %d, shutting down", sig)
        _daemon.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    _daemon.run()


if __name__ == "__main__":
    main()
