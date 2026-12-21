# fpp-matrixscroller REST API

All endpoints are proxied through FPP at:

```
http://<fpp-ip>/api/plugin/fpp-matrixscroller/<endpoint>
```

The plugin daemon listens directly on port `32329` if you want to bypass the FPP proxy:

```
http://<fpp-ip>:32329/api/plugin/matrixscroller/<endpoint>
```

---

## Status

### `GET /status`

Returns the current running state of the daemon and all configured panels.

**Response**
```json
{
  "running": true,
  "auto_color_helper": true,
  "current_song": "Artist - Title",
  "media_meta": {
    "title": "Title",
    "artist": "Artist",
    "album": "Album",
    "genre": "Genre",
    "date": "2024"
  },
  "panels": [
    {
      "id": "panel_1",
      "name": "Panel 1",
      "enabled": true,
      "model": "YardMatrix",
      "color": "#20FF40",
      "color_source": "auto",
      "auto_color": {
        "helper": true,
        "color": "#20FF40",
        "lit": true,
        "nodes": 1200,
        "live": true,
        "live_note": "",
        "errors": []
      },
      "mode": "media",
      "message": "Title - Artist",
      "song_key": "MySong",
      "running": true
    }
  ]
}
```

`color` is the colour of the scroll on the panel now and `color_source` where it came from: `auto` (the props, see [Auto Color](README.md#auto-color)), `override` (a song override's colour) or `fixed` (the panel's own colour). `auto_color` is `null` unless the panel has Auto Color on with props chosen; then it reports what the props show right now, which the next scroll will take:

| Field | Meaning |
|-------|---------|
| `helper` | The auto colour helper is running (also `auto_color_helper` at the top). `false`: the panel uses its own colour |
| `color` | The props' colour; while they're dark, the last one, which the text holds. `""` until they first light up after fppd starts |
| `lit` | The props are lit now (a dark gap under 1.5 s keeps them lit) |
| `nodes` | Pixels followed, across all the props found |
| `live` | The text is being recoloured during the scroll right now |
| `live_note` | Why live colour can't run (e.g. the matrix is on another player), `""` when it can or it's off |
| `errors` | Props the helper couldn't follow, e.g. `model 'Arches' not found` |

A panel's `song_key` is the `song_overrides` key in use (e.g. `TuneToPixel2.fseq`) when an override matches what is playing; otherwise, in `media` mode, it is the playing media or sequence name without its extension, and `""` in any other mode.

**Panel `mode` values**

| Value | Meaning |
|-------|---------|
| `media` | Media is playing, song info is scrolling |
| `no_media` | No media (or only a sequence without audio, when `sequence_only` is `idle`) for longer than `no_media_timeout` seconds |
| `override` | A manual message override is active |
| `""` | Panel stopped / daemon just started |

---

## Configuration

### `GET /config`

Returns the full active configuration.

**Response**
```json
{
  "global": {
    "schema_version": 1,
    "enable_output": true,
    "fpp_host": "localhost",
    "poll_interval": 1.0,
    "no_media_timeout": 5.0,
    "sequence_only": "idle"
  },
  "panels": [
    {
      "id": "panel_1",
      "name": "Panel 1",
      "enabled": true,
      "model": "YardMatrix",
      "color": "#ff0000",
      "font": "DejaVuSans",
      "fontsize": 10,
      "position": "R2L",
      "pixelspersecond": 15,
      "repeat_delay": 0,
      "auto_color": { "enabled": true, "models": ["Arches", "MegaTree"], "mode": "dominant", "smoothing": 1.0, "live": true },
      "media": {
        "enabled": true,
        "pre_roll":  { "enabled": false, "text": "" },
        "tune_to":   { "enabled": true,  "text": "Tune To:" },
        "artist":    { "enabled": true },
        "title":     { "enabled": true },
        "album":     { "enabled": false },
        "post_roll": { "enabled": false, "text": "" },
        "gap":       { "enabled": true,  "text": " | " }
      },
      "no_media": {
        "enabled": true,
        "pre_roll":  { "enabled": false, "text": "" },
        "tune_to":   { "enabled": true,  "text": "Tune To:" },
        "post_roll": { "enabled": false, "text": "" },
        "gap":       { "enabled": true,  "text": " | " }
      },
      "song_overrides": {
        "MySong": {
          "enabled": true,
          "color": "#00ff00",
          "font": "DejaVuSans",
          "fontsize": 12,
          "position": "L2R",
          "pixelspersecond": 20,
          "artist": "Override Artist",
          "title": "Override Title",
          "album": ""
        }
      }
    }
  ]
}
```

**Panel fields**

| Field | Type | Description |
|-------|------|-------------|
| `repeat_delay` | float | Seconds to pause after a scroll completes before restarting. Default `0`. |

---

### `POST /config`

Replace and save the full configuration. Triggers an immediate panel rebuild.

**Request body:** same schema as the `GET /config` response.

**Response**
```json
{ "status": "ok" }
```

---

### `POST /reload`

Reload configuration from disk without restarting the daemon. Useful after editing the config file directly.

**Request body:** none required.

**Response**
```json
{ "status": "reloaded" }
```

---

## Version

### `GET /version`

Returns the git commit hash of the currently deployed plugin code.

**Response**
```json
{ "commit": "b718ed1" }
```

Useful for confirming which version is running after an update.

---

## Output Toggle

### `POST /output`

Enable or disable all overlay output without a full config round-trip. Equivalent to toggling the **Enable Output** checkbox in the web UI.

**Request body**: `enable` is `true`, `false` or `"toggle"`.
```json
{ "enable": true }
```

**Response** (the new state)
```json
{ "status": "ok", "enable_output": true }
```

> When disabled, all panel effects are stopped and the matrix is cleared. Config is preserved — re-enabling resumes immediately on the next poll.

### `POST /panel`

Turn one panel on or off, or toggle it, and save the change. Equivalent to the panel's **Enabled** checkbox. A disabled panel's matrix is cleared.

**Request body**: `enabled` is `true`, `false` or `"toggle"`.
```json
{ "panel_id": "panel_1", "enabled": false }
```

**Response** (the new state); `404` if no panel has that `panel_id`
```json
{ "status": "ok", "panel_id": "panel_1", "enabled": false }
```

---

## Message Overrides

### `POST /message`

Send or clear a manual text override on a specific panel. While an override is active the panel ignores normal media/no-media logic.

**Request body**: `duration` (seconds) is optional. With it the message clears itself after that long; without it (or `0`) it stays until cleared.
```json
{
  "panel_id": "panel_1",
  "message": "Welcome to the show!",
  "duration": 30
}
```

Clear override (returns panel to normal song display):
```json
{
  "panel_id": "panel_1",
  "message": null
}
```

**Response**
```json
{
  "status": "ok",
  "panel_id": "panel_1",
  "message": "Welcome to the show!"
}
```

---

### `POST /message/all`

Send or clear the same manual override on **every configured panel** at once.

**Request body**: `duration` is optional, as for `/message`.
```json
{ "message": "Welcome to the show!", "duration": 30 }
```

Clear all overrides:
```json
{ "message": null }
```

**Response**
```json
{
  "status": "ok",
  "panels": ["panel_1", "panel_2"],
  "message": "Welcome to the show!"
}
```

---

## Command Dropdowns

These feed the option dropdowns of the plugin's FPP commands. Each returns an object of `{ value: label }`.

| Endpoint | Returns |
|----------|---------|
| `GET /panels` | `{ "panel_1": "Panel 1", ... }` |
| `GET /panel-targets` | `{ "all": "All panels", "panel_1": "Panel 1", ... }` |
| `GET /snapshots` | `{ "plugin.fpp-matrixscroller.backup.pre-show.json": "pre-show", ... }` |

---

## Models & Fonts

### `GET /models`

Returns the list of pixel overlay models available in FPP.

**Response**
```json
[
  { "Name": "YardMatrix", "Width": 64, "Height": 16, "ChannelCount": 3072 },
  { "Name": "SidePanel",  "Width": 32, "Height": 16, "ChannelCount": 1536 }
]
```

---

### `GET /fonts`

Returns the fonts FPP's Text effect can use, as FPP's own `/api/overlays/fonts` lists them. On FPP 10.2 and later this includes TrueType fonts, so fonts installed as system packages show up too. The list is empty if FPP doesn't answer.

**Response**
```json
["DejaVuSans", "FreeSans", "NimbusSans-Regular"]
```

---

### `GET /music`

Returns the list of music files available in FPP.

**Response**
```json
{
  "files": [
    { "name": "MySong.mp3" },
    { "name": "AnotherSong.mp3" }
  ]
}
```

---

### `GET /sequences`

Returns the list of sequence (FSEQ) files available in FPP, for song/sequence override keys.

**Response**
```json
{
  "files": [
    { "name": "MySong.fseq" },
    { "name": "Intermission.fseq" }
  ]
}
```

---

## Daemon Control

### `GET /daemon/start`

Start the daemon if it is not already running. No-op if already running.

**Response**
```json
{ "status": "running" }
```

| `status` value | Meaning |
|----------------|---------|
| `running` | Daemon was already running |
| `already_running` | Daemon responded before launch attempt |
| `starting` | Process launched but not yet responding |

---

### `POST /daemon/restart`

Restart the daemon in-place (`os.execv`). The HTTP response is sent before the process re-execs, so the connection will close — allow ~2 seconds before polling `/status`.

**Response** *(sent before restart)*
```json
{ "status": "restarting" }
```

---

### `POST /daemon/stop`

Stop the daemon gracefully (`SIGTERM`). The HTTP response is sent before shutdown.

**Response** *(sent before stop)*
```json
{ "status": "stopping" }
```

---

## Config Backup & Restore

Backup files are stored in the plugin's data folder:
```
/home/fpp/media/plugindata/fpp-matrixscroller/backups/plugin.fpp-matrixscroller.backup.YYYYMMDD-HHMMSS.json
```

### `GET /backups`

List all available backup files, newest first.

**Response**
```json
[
  "plugin.fpp-matrixscroller.backup.20260101-220000.json",
  "plugin.fpp-matrixscroller.backup.20251201-180000.json"
]
```

---

### `POST /backup`

Create a new timestamped backup of the current config.

**Request body:** none required.

**Response**
```json
{ "status": "ok", "filename": "plugin.fpp-matrixscroller.backup.20260101-220000.json" }
```

---

### `GET /backup/download?filename=<name>`

Return the contents of a specific backup file as JSON.

**Query parameter:** `filename` — the exact filename from `GET /backups`.

**Response:** the full config JSON of that backup.

**Error (404)**
```json
{ "error": "Backup not found or invalid filename" }
```

---

### `POST /restore`

Restore config from a backup file. Applies immediately and triggers a panel rebuild.

**Request body**
```json
{ "filename": "plugin.fpp-matrixscroller.backup.20260101-220000.json" }
```

**Response**
```json
{ "status": "ok", "filename": "plugin.fpp-matrixscroller.backup.20260101-220000.json" }
```

**Error (400)**
```json
{ "error": "Invalid or missing backup file" }
```

---

### `POST /backup/delete`

Delete a single backup file.

**Request body**
```json
{ "filename": "plugin.fpp-matrixscroller.backup.20260101-220000.json" }
```

**Response**
```json
{ "status": "ok", "filename": "plugin.fpp-matrixscroller.backup.20260101-220000.json" }
```

---

### `POST /backup/delete-all`

Delete all backup files.

**Request body:** none required.

**Response**
```json
{ "status": "ok", "deleted": 3 }
```

---

## Error Responses

All endpoints return JSON. Common error shapes:

```json
{ "error": "matrixscroller daemon not running" }   // 200 — daemon offline
{ "error": "Invalid JSON" }                         // 400
{ "error": "panel_id required" }                    // 400
{ "error": "enable field required" }                // 400
{ "error": "Invalid or missing backup file" }       // 400
{ "error": "Backup not found or invalid filename" } // 404
{ "error": "daemon not initialized" }               // 503
```

> **Note:** When the daemon is offline, the FPP PHP proxy returns `{ "error": "matrixscroller daemon not running" }` with HTTP 200 rather than a 5xx. Check for the `error` key in addition to HTTP status.
