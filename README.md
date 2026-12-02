# Radio Remote

[![CI](https://github.com/digitalfaber/radio-remote/actions/workflows/ci.yml/badge.svg)](https://github.com/digitalfaber/radio-remote/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

A browser-based remote control for **Frontier Silicon** smart radios (internet radio, DAB+, FM, Spotify Connect),
built around a Hama DIR3110 but compatible with most radios that speak the FSAPI / UNDOK protocol.

A small FastAPI server sits on your LAN between your browser and the radio: it translates a clean JSON API
into FSAPI calls, discovers the radio automatically, streams any of the tens of thousands of stations listed on
[Radio Browser](https://www.radio-browser.info) to the radio over UPnP/DLNA, and adds things the stock app
can't do: voice commands, a morning news brief read aloud by the radio, a "now playing" widget for a website,
auto-mute during phone calls.

> The user interface and the in-app guide (`/help`) are in Italian; the code, API and this README are in English.

| Desktop | Mobile | Mini player |
|---|---|---|
| ![Desktop UI](docs/screenshots/desktop.png) | ![Mobile UI](docs/screenshots/mobile.png) | ![Mini player](docs/screenshots/mini.png) |

## Features

- **Full remote**: power, volume, mute, source (Internet radio, DAB, FM, Spotify, music player, AUX), presets,
  play/pause/next, sleep timer, equalizer presets and custom bass/treble/loudness.
- **Browse** the radio's own menus (DAB station list, internet radio directory, FM scan) with search.
- **Discover**: search Radio Browser by name, tag, country and bitrate, then play any stream on the radio.
  HTTPS-only streams are proxied as plain HTTP, since many radios can't play TLS streams.
- **Favorites** stored server-side, reorderable, shared across all your devices.
- **Voice and natural-language commands** ("turn on, put on Radio Deejay and volume 12") using Claude tool use,
  plus AI-ranked station search. Optional: everything else works without an API key.
- **Morning news brief**: weather, today's calendar (iCal) and top headlines (RSS), written by Claude
  and synthesized to WAV (`say` on macOS, `espeak-ng` elsewhere), played by the radio at power-on or on a schedule.
- **Website widget**: a companion WordPress plugin ([`wordpress/df-now-playing`](wordpress/df-now-playing)) shows
  what's playing, pushed with a shared token. Only station, title and logo leave your network.
- **Phone-call ducking**: `/api/call/start` and `/api/call/end` (called from MacroDroid, Tasker or Shortcuts) mute
  or lower the radio during calls and restore it afterwards.
- **Self-healing connection**: if the radio changes IP, it is found again via SSDP, then a /24 scan.
- **Installable PWA**, compact **mini player** (`/mini`) and a **Chrome extension** for the toolbar.
- No frontend framework and no build step: vanilla HTML/CSS/JS, keyboard shortcuts, light and dark themes.

## Architecture

```mermaid
flowchart LR
    subgraph LAN
        B["Browser / PWA<br/>phone, desktop, Chrome extension"]
        P["Phone automation<br/>MacroDroid / Tasker"]
        S["Radio Remote<br/>FastAPI · uvicorn :8765"]
        R["Frontier Silicon radio<br/>e.g. Hama DIR3110"]
    end
    RB["Radio Browser API"]
    AI["Anthropic API<br/>(optional)"]
    SRC["Weather · iCal · RSS"]
    WP["WordPress site<br/>DF Now Playing plugin"]

    B -- "JSON API + static UI" --> S
    P -- "/api/call/start · end" --> S
    S -- "FSAPI (HTTP + PIN)" --> R
    S -- "SSDP discovery" --> R
    S -- "UPnP AVTransport:<br/>play stream URL / brief WAV" --> R
    R -- "pulls /stream/* proxy<br/>and /static/brief/*.wav" --> S
    S --> RB
    S --> AI
    S --> SRC
    S -- "now playing (token)" --> WP
```

FSAPI has no "play this URL" command, so arbitrary streams go through the radio's UPnP `AVTransport`
renderer. Because the radio pulls the media itself, the server must be reachable *from the radio*:
that is why the Docker setup uses host networking.

The FSAPI client serializes requests (these radios dislike concurrency), caches mode and preset metadata, and
retries once after rediscovery when the radio stops answering.

## Quick start

### Option A: Docker (Linux host, e.g. Raspberry Pi or NAS)

```bash
git clone https://github.com/digitalfaber/radio-remote.git
cd radio-remote
cp .env.example .env        # optional: RADIO_IP, RADIO_PIN, ANTHROPIC_API_KEY
docker compose up -d --build
```

Open `http://<host-ip>:8765`. State lives in `./data`.
Host networking is not available on Docker Desktop for macOS/Windows: there, use option B.

### Option B: Python (macOS or Linux)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app:app --host 0.0.0.0 --port 8765
```

On macOS you can keep it running as a LaunchAgent: see
[`deploy/radioremote.plist.example`](deploy/radioremote.plist.example).

For the news brief outside macOS, install `espeak-ng` (`apt install espeak-ng`); the Docker image already includes it.

## Configuration

Everything can be set from the UI (⚙ Settings). Environment variables provide the initial values:

| Variable | Default | Purpose |
|---|---|---|
| `RADIO_IP` | *(empty)* | Radio address. Empty means automatic discovery (SSDP, then /24 scan). |
| `RADIO_PIN` | `1234` | FSAPI PIN (Frontier factory default). |
| `ANTHROPIC_API_KEY` | *(empty)* | Enables voice commands, AI station search and the AI-written news brief. |
| `FRONTIER_VENDOR` | `hama` | Vendor prefix for the `<vendor>.wifiradiofrontier.com` portal check. |
| `RR_DATA_DIR` | app folder | Where state files and generated WAVs are stored. |
| `RR_PORT` | `8765` | Port used when building URLs the radio pulls from. |
| `RR_TZ` | `Europe/Rome` | Time zone for the brief schedule, calendar and weather. |
| `RR_TTS` | `auto` | `say` (macOS), `espeak` (espeak-ng), or `auto`. |

State files in `RR_DATA_DIR` (all git-ignored; the `*.example.json` files show their shape):

- `config.json`: radio IP/PIN and API key set from the UI
- `settings.json`: news brief, website widget, last used source
- `favorites.json`: saved stations
- `labels.json`: custom preset names and FM RDS names learned on air

Secrets are never sent back to the browser: the API returns only a masked hint (`…abc123`).

## Install as an app (PWA)

Open the page and use *Install app* / *Add to Home Screen*. Browsers allow installation and service workers
only on secure origins: `http://localhost` works as is; from other devices on the LAN, put the server behind
HTTPS (a reverse proxy with a local certificate, or Tailscale) to get the full PWA. Without HTTPS, a home
screen bookmark still works.

The microphone for voice commands has the same restriction.

## API

All endpoints return JSON. Highlights:

| Method | Endpoint | Body / notes |
|---|---|---|
| GET | `/api/state` | power, volume, mode, now playing, EQ, sleep |
| POST | `/api/power` · `/api/volume` · `/api/mute` | `{"on": true}` · `{"value": 12}` · `{"on": true}` |
| POST | `/api/mode` · `/api/preset` | `{"key": 4}` |
| POST | `/api/control` | `{"action": "play" \| "pause" \| "next" \| "prev" \| "stop"}` |
| POST | `/api/frequency` · `/api/sleep` | `{"khz": 104500}` · `{"minutes": 30}` |
| GET/POST | `/api/eq` · `/api/eq/custom` | presets, bands, loudness |
| GET/POST | `/api/browse` · `/api/browse/open` · `/back` · `/search` | radio menus |
| GET | `/api/stations/search?q=&tag=&cc=&min_br=` | Radio Browser search (AI-ranked with `ai=true`) |
| POST | `/api/stations/play` | play a stream on the radio over UPnP |
| GET/POST/DELETE | `/api/favorites` | favorites; `/api/favorites/order` to reorder |
| POST | `/api/command` | `{"text": "accendi e metti il DAB"}`: natural language via Claude |
| GET/POST | `/api/call/start?duck=4` · `/api/call/end` | phone-call mute or ducking |
| GET/POST | `/api/brief/*` | news brief config, preview, play, status |
| GET/POST | `/api/site/*` | website widget config and test |
| GET | `/api/discover` · `/api/config` | find radios on the LAN · current connection |
| GET | `/api/version` | |

## Development

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q
.venv/bin/ruff check .
```

Tests run without a radio: FSAPI responses are mocked with `httpx.MockTransport`, and state goes to a
temporary `RR_DATA_DIR`. CI runs the tests on Python 3.11 to 3.13, a [gitleaks](https://github.com/gitleaks/gitleaks)
secret scan, and a Docker build with a smoke test.

To install the WordPress plugin, zip its folder and upload it from *Plugins → Add New → Upload*:
`cd wordpress && zip -r df-now-playing.zip df-now-playing`.

## Disclaimer

This is an independent project. It is **not affiliated with, endorsed by or supported by** Hama GmbH & Co KG,
Frontier Smart Technologies (Frontier Silicon), or the makers of UNDOK. All product names and trademarks are the
property of their respective owners and are used only to describe compatibility.

FSAPI is an undocumented local API and firmware updates may change it. Use at your own risk.

## License

[MIT](LICENSE) © Digital Faber · [digitalfaber.it](https://digitalfaber.it)
