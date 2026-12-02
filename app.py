"""
Radio Remote — proxy web per radio Frontier Silicon (FSAPI), es. Hama DIR3110.
Serve una pagina HTML e un'API JSON che inoltra i comandi alla radio in LAN.

Config via variabili d'ambiente:
  RADIO_IP   IP iniziale della radio (vuoto = la cerca in LAN al primo avvio)
             Se la radio non risponde, il backend la cerca in LAN (SSDP, poi scansione /24)
             e salva il nuovo IP in config.json, che da quel momento ha la precedenza.
  RADIO_PIN  PIN FSAPI (default 1234, il PIN di fabbrica Frontier)
  RR_DATA_DIR  cartella dei file di stato (config/settings/labels/favorites, WAV del radiogiornale);
               default: la cartella dell'app
  RR_TZ      fuso orario del radiogiornale (default Europe/Rome)
  RR_TTS     motore voce del radiogiornale: auto (say su macOS, altrimenti espeak-ng) | say | espeak
"""
from __future__ import annotations  # compatibilità con Python 3.9 di macOS

import asyncio
import ipaddress
import json
import os
import socket
import time
import xml.etree.ElementTree as ET
from typing import Optional
from urllib.parse import urlparse, urljoin
from xml.sax.saxutils import escape as xml_escape
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

VERSION = "5.11.0"
RELEASE_DATE = "2026-12-02"

HERE = Path(__file__).parent
STATIC = HERE / "static"
DATA = Path(os.environ.get("RR_DATA_DIR") or HERE)
DATA.mkdir(parents=True, exist_ok=True)
CONFIG = DATA / "config.json"   # IP/PIN da pannello o discovery: precedenza sulle env
LABELS = DATA / "labels.json"   # nomi personalizzati dei preset e nomi RDS imparati in FM

import re
FREQ_RE = re.compile(r"^\s*(\d{2,3}(?:[.,]\d{1,3})?)\s*MHz\s*$", re.I)


def freq_khz(name: str):
    """'92.55MHz' -> 92550, altrimenti None."""
    m = FREQ_RE.match(name or "")
    return round(float(m.group(1).replace(",", ".")) * 1000) if m else None


def load_labels() -> dict:
    try:
        d = json.loads(LABELS.read_text())
    except Exception:
        d = {}
    d.setdefault("alias", {})   # "<idModo>|<nome sulla radio>" -> nome scelto dall'utente
    d.setdefault("rds", {})     # "<kHz>" -> nome RDS visto in onda
    return d


def save_labels(d: dict):
    LABELS.write_text(json.dumps(d, ensure_ascii=False, indent=1))


labels = load_labels()

SSDP_ST = "urn:schemas-frontier-silicon-com:undok:fsapi:1"
REDISCOVER_COOLDOWN = 60  # secondi tra due discovery automatiche


def load_config() -> dict:
    cfg = {
        "ip": os.environ.get("RADIO_IP", ""),
        "pin": os.environ.get("RADIO_PIN", "1234"),
        "anthropic_key": os.environ.get("ANTHROPIC_API_KEY", ""),
        "frontier_vendor": os.environ.get("FRONTIER_VENDOR", "hama"),   # <marca>.wifiradiofrontier.com
    }
    try:
        cfg.update({k: str(v) for k, v in json.loads(CONFIG.read_text()).items() if k in cfg})
    except Exception:
        pass
    return cfg


def save_config(ip: str = None, pin: str = None, **extra):
    """Aggiorna config.json senza perdere le altre chiavi."""
    try:
        cur = json.loads(CONFIG.read_text())
    except Exception:
        cur = {}
    if ip is not None:
        cur["ip"] = ip
    if pin is not None:
        cur["pin"] = pin
    cur.update(extra)
    CONFIG.write_text(json.dumps(cur))


# ---------------------------------------------------------------- discovery

def _ssdp_search(timeout: float = 3.0) -> list[str]:
    """M-SEARCH SSDP: restituisce gli IP delle radio Frontier che rispondono."""
    msg = (
        "M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
        f'MAN: "ssdp:discover"\r\nMX: 2\r\nST: {SSDP_ST}\r\n\r\n'
    ).encode()
    found = []
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.settimeout(timeout)
    try:
        sock.sendto(msg, ("239.255.255.250", 1900))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                break
            for line in data.decode(errors="ignore").splitlines():
                if line.lower().startswith("location:"):
                    host = urlparse(line.split(":", 1)[1].strip()).hostname
                    if host and host not in found:
                        found.append(host)
    finally:
        sock.close()
    return found


async def _probe(client: httpx.AsyncClient, ip: str, pin: str) -> str | None:
    """Prova FSAPI su un IP; restituisce il friendlyName o None."""
    try:
        r = await client.get(
            f"http://{ip}/fsapi/GET/netRemote.sys.info.friendlyName",
            params={"pin": pin}, timeout=1.0,
        )
        root = ET.fromstring(r.content)
        if root.findtext("status") == "FS_OK":
            return root.findtext("value/c8_array") or ""
    except Exception:
        pass
    return None


async def _subnet_scan(around_ip: str, pin: str) -> list[tuple[str, str]]:
    """Ripiego: interroga tutta la /24 dell'ultimo IP noto (circa 5 secondi)."""
    net = ipaddress.ip_network(f"{around_ip}/24", strict=False)
    sem = asyncio.Semaphore(64)
    async with httpx.AsyncClient() as client:
        async def one(ip):
            async with sem:
                name = await _probe(client, str(ip), pin)
                return (str(ip), name) if name is not None else None
        res = await asyncio.gather(*(one(ip) for ip in net.hosts()))
    return [r for r in res if r]


async def discover(prefer_name: str | None, last_ip: str, pin: str) -> list[tuple[str, str]]:
    """Restituisce [(ip, friendlyName)], con prima la radio che ha il nome atteso."""
    found = []
    try:
        ips = await asyncio.to_thread(_ssdp_search)
    except OSError:
        ips = []
    async with httpx.AsyncClient() as client:
        for ip in ips:
            name = await _probe(client, ip, pin)
            if name is not None:
                found.append((ip, name))
    if not found:
        try:   # senza IP noto, scansiona la /24 dell'host
            around = last_ip or local_ip_toward("192.0.2.1")
            found = await _subnet_scan(around, pin)
        except (OSError, ValueError):
            pass
    if prefer_name:
        found.sort(key=lambda x: x[1] != prefer_name)
    return found


class FsapiError(Exception):
    pass


def _child_value(el):
    """Converte <u8>/<u32>/<s8>/<e8>/<c8_array> nel tipo Python corrispondente."""
    if el is None:
        return None
    txt = el.text or ""
    if el.tag == "c8_array":
        return txt
    try:
        return int(txt)
    except ValueError:
        return txt


class Radio:
    """Client FSAPI minimale. Le chiamate sono serializzate: la radio non ama la concorrenza."""

    def __init__(self):
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(5.0))
        self.lock = asyncio.Lock()
        self.discover_lock = asyncio.Lock()
        cfg = load_config()
        self.ip = cfg["ip"]
        self.pin = cfg["pin"]
        self.name = None          # friendlyName, usato per riconoscere la radio giusta
        self._last_discovery = 0.0
        self.last_discovery_at = None   # epoch dell'ultima discovery, per il pannello
        self._modes = None
        self._steps = None
        self._fm = None
        self._eq = None

    async def rediscover(self, force: bool = False) -> bool:
        """Cerca la radio in LAN e aggiorna l'IP. True se l'ha trovata."""
        async with self.discover_lock:
            if not force and time.monotonic() - self._last_discovery < REDISCOVER_COOLDOWN:
                return False
            self._last_discovery = time.monotonic()
            self.last_discovery_at = time.time()
            found = await discover(self.name, self.ip, self.pin)
            if not found:
                return False
            ip, name = found[0]
            if ip != self.ip:
                self.apply(ip, self.pin)
            self.name = name
            return True

    def apply(self, ip: str, pin: str):
        """Imposta e salva IP/PIN; azzera le cache legate alla radio."""
        self.ip, self.pin = ip, pin
        save_config(ip, pin)
        self._modes = self._steps = self._fm = self._eq = self._eqb = None
        self._avt = None
        self.name = None

    async def _request(self, path: str, params: dict):
        async with self.lock:
            return await self.client.get(f"http://{self.ip}/fsapi/{path}", params=params)

    async def _call(self, path: str, **params):
        params["pin"] = self.pin
        if not self.ip and not await self.rediscover():
            raise FsapiError("radio non configurata: imposta RADIO_IP o usa Cerca radio")
        try:
            r = await self._request(path, params)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # Radio irraggiungibile: forse ha cambiato IP. Discovery e un solo nuovo tentativo.
            if not await self.rediscover():
                raise
            r = await self._request(path, params)
        r.raise_for_status()
        root = ET.fromstring(r.content)
        status = root.findtext("status")
        if status not in ("FS_OK", "FS_LIST_END"):
            raise FsapiError(f"{path}: {status}")
        return root, status

    async def get(self, node: str):
        root, _ = await self._call(f"GET/{node}")
        v = root.find("value")
        return _child_value(v[0]) if v is not None and len(v) else None

    async def set(self, node: str, value):
        await self._call(f"SET/{node}", value=value)

    async def list_page(self, node: str, start: int = -1, max_items: int = 100):
        """Una pagina di lista. Restituisce (items, finita)."""
        root, status = await self._call(f"LIST_GET_NEXT/{node}/{start}", maxItems=max_items)
        items = []
        if status == "FS_LIST_END":
            return items, True
        for item in root.findall("item"):
            d = {"key": int(item.get("key"))}
            for f in item.findall("field"):
                d[f.get("name")] = _child_value(f[0]) if len(f) else None
            items.append(d)
        # La radio restituisce meno voci di quante chieste (~30 per volta) anche se la lista
        # continua: la fine la decide solo il marcatore <listend/> (o una pagina vuota).
        return items, root.find("listend") is not None or not items

    async def list(self, node: str, max_items: int = 100):
        """Lista completa (fino a max_items), seguendo le pagine della radio."""
        items, end, start = [], False, -1
        while not end and len(items) < max_items:
            page, end = await self.list_page(node, start, max_items)
            if not page:
                break
            items += page
            start = page[-1]["key"]
        return items[:max_items]

    async def safe_get(self, node: str, default=None):
        try:
            return await self.get(node)
        except (FsapiError, httpx.HTTPError, ET.ParseError):
            return default

    async def modes(self):
        if self._modes is None:
            items = await self.list("netRemote.sys.caps.validModes")
            self._modes = [
                {"key": i["key"], "id": (i.get("id") or "").upper(),
                 "label": i.get("label") or i.get("id") or f"Modo {i['key']}"}
                for i in items
                if i.get("selectable", 1) == 1
            ]
        return self._modes

    async def mode_id(self, key) -> str:
        for m in await self.modes():
            if m["key"] == key:
                return m["id"] or str(key)
        return str(key)

    async def volume_steps(self):
        if self._steps is None:
            self._steps = await self.safe_get("netRemote.sys.caps.volumeSteps", 33) or 33
        return self._steps

    async def fm_range(self):
        if self._fm is None:
            self._fm = {
                "lower": await self.safe_get("netRemote.sys.caps.fmFreqRange.lower", 87500),
                "upper": await self.safe_get("netRemote.sys.caps.fmFreqRange.upper", 108000),
                "step": await self.safe_get("netRemote.sys.caps.fmFreqRange.stepSize", 50),
            }
        return self._fm

    async def eq_presets(self):
        if self._eq is None:
            try:
                items = await self.list("netRemote.sys.caps.eqPresets", 40)
                self._eq = [{"key": i["key"], "label": i.get("label") or f"EQ {i['key']}"} for i in items]
            except FsapiError:
                self._eq = []
        return self._eq

    async def eq_bands(self):
        """Bande di "Il mio EQ" (sulla DIR3110: Bassi e Alti, da -7 a +7)."""
        if getattr(self, "_eqb", None) is None:
            try:
                items = await self.list("netRemote.sys.caps.eqBands", 10)
                self._eqb = [{"key": i["key"], "label": i.get("label") or f"Banda {i['key']}",
                              "min": int(i.get("min", -7)), "max": int(i.get("max", 7))} for i in items]
            except (FsapiError, httpx.HTTPError):
                self._eqb = []
        return self._eqb

    # --- navigazione menu (preset, sfoglia, cerca) ---
    async def ensure_nav(self):
        """Abilita la navigazione solo se spenta: riabilitarla riporta il menu alla radice."""
        if await self.safe_get("netRemote.nav.state", 0) != 1:
            await self.set("netRemote.nav.state", 1)
            await self.nav_wait()

    async def nav_wait(self, timeout: float = 10.0):
        """Attende che la radio abbia finito di caricare il menu (nav.status == 1)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            st = await self.safe_get("netRemote.nav.status")
            if st is None or st == 1:
                return
            await asyncio.sleep(0.3)


radio = Radio()
app = FastAPI(title="Radio Remote")


@app.exception_handler(FsapiError)
async def fsapi_error(_: Request, exc: FsapiError):
    return JSONResponse(status_code=502, content={"detail": f"La radio ha rifiutato il comando ({exc})"})


@app.exception_handler(httpx.HTTPError)
async def http_error(_: Request, exc: httpx.HTTPError):
    return JSONResponse(status_code=504, content={"detail": f"Radio non raggiungibile (ultimo IP: {radio.ip}, discovery fallita)"})


class OnOff(BaseModel):
    on: bool


class Value(BaseModel):
    value: int


class Key(BaseModel):
    key: int


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/help")
async def help_page():
    return FileResponse(STATIC / "help.html")


@app.get("/api/version")
async def version():
    return {"app": "Radio Remote", "version": VERSION, "date": RELEASE_DATE, "by": "Digital Faber"}


def learn_rds(mode_id: str, frequency, play_name: str):
    """In FM, ricorda il nome della stazione (RDS) per frequenza."""
    if mode_id != "FM" or not frequency or frequency <= 0 or frequency >= 0xFFFFFFFF:
        return
    name = (play_name or "").strip()
    if not name or freq_khz(name) or re.fullmatch(r"[\d.,\s]*(MHz)?", name, re.I):
        return
    if labels["rds"].get(str(frequency)) != name:
        labels["rds"][str(frequency)] = name
        save_labels(labels)


@app.get("/api/state")
async def state():
    power = await radio.get("netRemote.sys.power")
    steps = await radio.volume_steps()
    name = await radio.safe_get("netRemote.sys.info.friendlyName", "Radio")
    radio.name = radio.name or name
    out = {
        "name": name,
        "ip": radio.ip,
        "power": bool(power),
        "volume": await radio.safe_get("netRemote.sys.audio.volume", 0),
        "volumeMax": steps - 1,
        "mute": bool(await radio.safe_get("netRemote.sys.audio.mute", 0)),
        "mode": await radio.safe_get("netRemote.sys.mode"),
        "modes": await radio.modes(),
        "playName": await radio.safe_get("netRemote.play.info.name", "") if power else "",
        "playText": await radio.safe_get("netRemote.play.info.text", "") if power else "",
        "graphic": await radio.safe_get("netRemote.play.info.graphicUri", "") if power else "",
        "artist": await radio.safe_get("netRemote.play.info.artist", "") if power else "",
        "album": await radio.safe_get("netRemote.play.info.album", "") if power else "",
        "playStatus": await radio.safe_get("netRemote.play.status", 0) if power else 0,
        "playCaps": await radio.safe_get("netRemote.play.caps", 0) if power else 0,
        "frequency": await radio.safe_get("netRemote.play.frequency") if power else None,
        "fmRange": await radio.fm_range(),
        "sleep": await radio.safe_get("netRemote.sys.sleep", 0),
        "eq": await radio.safe_get("netRemote.sys.audio.eqPreset"),
        "eqPresets": await radio.eq_presets(),
    }
    if power:
        learn_rds(await radio.mode_id(out["mode"]), out["frequency"], out["playName"])
        await remember_mode(out["mode"], out["playStatus"] == 2)
    out["external"] = await external_now_playing(out) if power else None
    # se la radio è ripartita da sola (cambio stazione/sorgente) non è più "ferma"
    if not power or (out["playStatus"] == 2 and not getattr(radio, "soft_stop", False)):
        radio.stopped = False
    out["stopped"] = bool(getattr(radio, "stopped", False))
    out["frontier"] = {k: FRONTIER[k] for k in ("ok", "ms", "at", "detail", "since")}
    out["brief"] = "playing" if BRIEF_STATUS.get("playing") else ("preparing" if BRIEF_STATUS.get("running") else None)
    return out


@app.post("/api/power")
async def set_power(body: OnOff):
    was_on = bool(await radio.safe_get("netRemote.sys.power", 0))
    await radio.set("netRemote.sys.power", int(body.on))
    if body.on and not was_on:
        asyncio.create_task(after_power_on())     # sorgente/stazione di default se serve
    return {"ok": True}


@app.post("/api/volume")
async def set_volume(body: Value):
    steps = await radio.volume_steps()
    await radio.set("netRemote.sys.audio.volume", max(0, min(body.value, steps - 1)))
    return {"ok": True}


@app.post("/api/mute")
async def set_mute(body: OnOff):
    await radio.set("netRemote.sys.audio.mute", int(body.on))
    return {"ok": True}


# ------------------------------------------------------------ telefonate
# Chiamati da un'app di automazione sul telefono (MacroDroid/Tasker): GET o POST, nessun body.
# start: salva muto/volume e silenzia (o abbassa a ?duck=N); end: ripristina solo se lo abbiamo cambiato noi.
CALL_LOG: list = []          # ultimi eventi, consultabili su /api/call/log
CALL_MAX_AGE = 3 * 3600      # una "chiamata" più vecchia di così è certamente finita


def _call_log(event: str, note: str):
    CALL_LOG.append({"t": time.strftime("%H:%M:%S"), "event": event, "note": note})
    del CALL_LOG[:-30]
    print(f"[call] {event}: {note}", flush=True)


async def _call_effect_active(saved: dict) -> bool:
    """Il muto/abbassamento che abbiamo applicato è ancora in vigore?"""
    if saved["mute"]:
        return False
    if saved["duck"] is None:
        return bool(await radio.safe_get("netRemote.sys.audio.mute", 0))
    return await radio.safe_get("netRemote.sys.audio.volume", 0) == min(saved["duck"], saved["volume"])


@app.api_route("/api/call/start", methods=["GET", "POST"])
async def call_start(duck: Optional[int] = None):
    saved = getattr(radio, "call_saved", None)
    if saved:
        if time.time() - saved["at"] < CALL_MAX_AGE and await _call_effect_active(saved):
            _call_log("start", "già attivo (squillo + risposta)")
            return {"ok": True, "note": "già attivo"}
        radio.call_saved = None                              # residuo di una fine chiamata mai arrivata
    if not await radio.safe_get("netRemote.sys.power", 0):
        _call_log("start", "radio spenta")
        return {"ok": True, "note": "radio spenta"}
    mute = bool(await radio.safe_get("netRemote.sys.audio.mute", 0))
    vol = await radio.safe_get("netRemote.sys.audio.volume", 0)
    radio.call_saved = {"mute": mute, "volume": vol, "duck": duck, "at": time.time()}
    if mute:
        _call_log("start", "già in muto: nessuna modifica")
        return {"ok": True, "note": "già in muto"}
    if duck is not None and duck < vol:
        await radio.set("netRemote.sys.audio.volume", max(0, duck))
        _call_log("start", f"volume {vol} → {duck}")
    elif duck is None:
        await radio.set("netRemote.sys.audio.mute", 1)
        _call_log("start", "muto")
    else:
        _call_log("start", f"volume già ≤ {duck}")
    return {"ok": True}


@app.api_route("/api/call/end", methods=["GET", "POST"])
async def call_end():
    saved = getattr(radio, "call_saved", None)
    radio.call_saved = None
    if not saved or saved["mute"]:
        _call_log("end", "niente da ripristinare")
        return {"ok": True, "note": "niente da ripristinare"}
    if not await _call_effect_active(saved):
        _call_log("end", "stato cambiato a mano durante la chiamata: lasciato com'è")
        return {"ok": True, "note": "modificato a mano"}
    if saved["duck"] is not None:
        await radio.set("netRemote.sys.audio.volume", saved["volume"])
        _call_log("end", f"volume ripristinato a {saved['volume']}")
    else:
        await radio.set("netRemote.sys.audio.mute", 0)
        _call_log("end", "audio ripristinato")
    return {"ok": True}


@app.get("/api/call/log")
async def call_log():
    try:
        lan = f"http://{local_ip_toward(radio.ip)}:{os.environ.get('RR_PORT', '8765')}"
    except Exception:
        lan = ""
    return {"active": bool(getattr(radio, "call_saved", None)), "events": CALL_LOG[::-1], "lan_url": lan}


# ---------------------------------------------------------- portale Frontier (Radio Internet)
FRONTIER = {"ok": None, "ms": None, "at": 0.0, "detail": "", "since": None}


def frontier_url() -> str:
    v = re.sub(r"[^a-z0-9-]", "", load_config().get("frontier_vendor", "hama").lower()) or "hama"
    return f"http://{v}.wifiradiofrontier.com/setupapp/{v}/asp/BrowseXML/loginXML.asp?token=0"


async def frontier_check() -> dict:
    """Il login che la radio fa all'avvio di Radio Internet: se non risponde, la radio si blocca."""
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=8, headers={"User-Agent": UA}) as c:
            r = await c.get(frontier_url())
        ok = r.status_code == 200 and "EncryptedToken" in r.text
        detail = "" if ok else f"HTTP {r.status_code}"
    except Exception as e:
        ok, detail = False, type(e).__name__
    if ok != FRONTIER["ok"]:
        if FRONTIER["ok"] is not None or not ok:
            print(f"[frontier] {'di nuovo raggiungibile' if ok else 'non risponde: ' + detail}", flush=True)
        FRONTIER["since"] = time.time()
    FRONTIER.update(ok=ok, ms=round((time.monotonic() - t0) * 1000), at=time.time(), detail=detail)
    return FRONTIER


async def frontier_loop():
    while True:
        try:
            await frontier_check()
        except Exception:
            pass
        await asyncio.sleep(300 if FRONTIER["ok"] else 60)


@app.get("/api/frontier")
async def frontier_status():
    return await frontier_check()


class ModeIn(BaseModel):
    key: int
    force: bool = False


@app.post("/api/mode")
async def set_mode(body: ModeIn):
    # Radio Internet con il portale giù blocca la radio per minuti: prima avviso
    if not body.force and await radio.mode_id(body.key) == "IR":
        fr = await frontier_check()
        if not fr["ok"]:
            return {"ok": False, "blocked": "frontier",
                    "detail": "Il portale Frontier non risponde: in Radio Internet la radio resterebbe bloccata. "
                              "Usa i Preferiti, oppure clicca di nuovo per passare comunque."}
    await radio.set("netRemote.sys.mode", body.key)
    return {"ok": True}


@app.get("/api/presets")
async def presets():
    # I preset sono legati alla sorgente attiva; serve la navigazione abilitata.
    try:
        await radio.ensure_nav()
        items = await radio.list("netRemote.nav.presets", 40)
    except FsapiError:
        return []  # sorgenti senza preset (BT, AUX...)
    mode_id = await radio.mode_id(await radio.safe_get("netRemote.sys.mode"))
    out = []
    for i in items:
        orig = (i.get("name") or "").strip()
        khz = freq_khz(orig)
        alias = labels["alias"].get(f"{mode_id}|{orig}") if orig else None
        rds = labels["rds"].get(str(khz)) if khz else None
        out.append({
            "key": i["key"],
            "name": orig,                       # nome come lo salva la radio
            "label": alias or rds or orig,      # nome da mostrare
            "custom": bool(alias),
            "freq": khz,
        })
    if mode_id == "IR" and out:                 # nomi dei preset internet: servono se il portale Frontier non risponde
        try:
            s = load_settings()
            names = {str(o["key"]): o["name"] for o in out if o["name"]}
            if s["last"].get("ir_presets") != names:
                s["last"]["ir_presets"] = names
                save_settings(s)
        except Exception:
            pass
    return out


async def rb_by_name(name: str) -> dict | None:
    """Stazione Radio Browser con lo stesso nome (la più ascoltata)."""
    want = re.sub(r"[^a-z0-9]", "", name.lower())
    if not want:
        return None
    for st in await rb_search(name=name.strip(), nameExact="true", limit=10):
        if re.sub(r"[^a-z0-9]", "", st["name"].lower()) == want:
            return st
    # nome leggermente diverso ("1.FM - Deep House" / "1.FM - Deep House Radio"): uno contiene l'altro
    for st in await rb_search(name=name.strip(), limit=20):
        got = re.sub(r"[^a-z0-9]", "", st["name"].lower())
        if got and (got.startswith(want) or want.startswith(got)) and min(len(got), len(want)) >= 6:
            return st
    return None


async def preset_fallback(key: int, name: str):
    """Se un preset di Radio Internet non parte entro qualche secondo (portale Frontier giù),
    avvia la stessa stazione da Radio Browser, mandando lo stream direttamente alla radio."""
    for _ in range(6):
        await asyncio.sleep(2)
        if await radio.safe_get("netRemote.play.status", 0) == 2:
            return
    try:
        st = await rb_by_name(name)
        if not st:
            print(f"[preset] {name}: non parte e non c'è su Radio Browser", flush=True)
            return
        # In Radio Internet, mentre aspetta il portale, la radio non esegue altri comandi:
        # prima la porto su una sorgente che non usa il portale (lettore musica o DAB).
        modes = await radio.modes()
        alt = next((m["key"] for m in modes if m["id"] in ("MP", "DMR", "UPNP")
                    or re.search(r"lettore|music", m["label"], re.I)), None) \
            or next((m["key"] for m in modes if m["id"] == "DAB"), None)
        if alt is not None:
            try:
                await radio.set("netRemote.sys.mode", alt)
                await asyncio.sleep(3)
            except Exception:
                pass
        await play_station(st)
        print(f"[preset] {name}: portale lento, avviata da Radio Browser ({st['name']})", flush=True)
    except Exception as e:
        print(f"[preset] {name}: ripiego non riuscito: {e!r}", flush=True)


@app.post("/api/preset")
async def select_preset(body: Key):
    mode = await radio.safe_get("netRemote.sys.mode")
    ir = await radio.mode_id(mode) == "IR" if mode is not None else False
    name = (load_settings()["last"].get("ir_presets") or {}).get(str(body.key)) if ir else None
    try:
        await radio.ensure_nav()
        await radio.set("netRemote.nav.action.selectPreset", body.key)
    except (FsapiError, httpx.HTTPError):
        if not name:
            raise
    if name:
        asyncio.create_task(preset_fallback(body.key, name))
    try:
        remember_preset(await radio.safe_get("netRemote.sys.mode"), body.key)
    except Exception:
        pass
    return {"ok": True}


# ------------------------------------------------------------- impostazioni

class Config(BaseModel):
    ip: str
    pin: str = "1234"


@app.get("/api/config")
async def get_config():
    async with httpx.AsyncClient() as client:
        name = await _probe(client, radio.ip, radio.pin)
    return {
        "ip": radio.ip,
        "pin": radio.pin,
        "connected": name is not None,
        "name": name,
        "lastDiscovery": radio.last_discovery_at,
        "ai": bool(ai_key()),
    }


@app.post("/api/config")
async def set_config(body: Config):
    try:
        ipaddress.ip_address(body.ip)
    except ValueError:
        return JSONResponse(status_code=400, content={"detail": "IP non valido"})
    async with httpx.AsyncClient() as client:
        name = await _probe(client, body.ip, body.pin)
    if name is None:
        return JSONResponse(status_code=400, content={
            "detail": f"Nessuna radio FSAPI risponde su {body.ip} con questo PIN"})
    radio.apply(body.ip, body.pin)
    radio.name = name
    return {"ok": True, "name": name}


@app.get("/api/discover")
async def list_radios():
    """Cerca le radio in LAN senza cambiare la configurazione."""
    radio.last_discovery_at = time.time()
    found = await discover(radio.name, radio.ip, radio.pin)
    return [{"ip": ip, "name": name, "current": ip == radio.ip} for ip, name in found]


# ------------------------------------------------------------ fase 2

# netRemote.play.control: 0 stop, 1 play, 2 pausa, 3 avanti, 4 indietro (in FM: scan su/giù)
CONTROL = {"stop": 0, "play": 1, "pause": 2, "next": 3, "prev": 4}


class Action(BaseModel):
    action: str


class Freq(BaseModel):
    khz: int


class Minutes(BaseModel):
    minutes: int


class Search(BaseModel):
    key: int
    term: str


@app.post("/api/control")
async def control(body: Action):
    if body.action not in CONTROL:
        return JSONResponse(status_code=400, content={"detail": "Azione non valida"})
    await radio.set("netRemote.play.control", CONTROL[body.action])
    return {"ok": True}


@app.post("/api/frequency")
async def set_frequency(body: Freq):
    fm = await radio.fm_range()
    step = fm["step"] or 50
    khz = max(fm["lower"], min(fm["upper"], round(body.khz / step) * step))
    await radio.set("netRemote.play.frequency", khz)
    return {"ok": True, "khz": khz}


@app.post("/api/sleep")
async def set_sleep(body: Minutes):
    await radio.set("netRemote.sys.sleep", max(0, body.minutes) * 60)
    return {"ok": True}


@app.post("/api/eq")
async def set_eq(body: Key):
    await radio.set("netRemote.sys.audio.eqPreset", body.key)
    return {"ok": True}


class EqCustom(BaseModel):
    band: Optional[int] = None
    value: Optional[int] = None
    loudness: Optional[bool] = None


@app.get("/api/eq/custom")
async def eq_custom_get():
    bands = []
    for b in await radio.eq_bands():
        v = await radio.safe_get(f"netRemote.sys.audio.eqCustom.param{b['key']}")
        if v is not None:
            bands.append({**b, "value": int(v)})
    loud = await radio.safe_get("netRemote.sys.audio.eqLoudness")
    return {"bands": bands, "loudness": None if loud is None else bool(loud)}


@app.post("/api/eq/custom")
async def eq_custom_set(body: EqCustom):
    if body.band is not None and body.value is not None:
        b = next((x for x in await radio.eq_bands() if x["key"] == body.band), None)
        if not b:
            return JSONResponse(status_code=400, content={"detail": "Banda non disponibile"})
        await radio.set(f"netRemote.sys.audio.eqCustom.param{b['key']}", max(b["min"], min(b["max"], body.value)))
    if body.loudness is not None:
        await radio.set("netRemote.sys.audio.eqLoudness", 1 if body.loudness else 0)
    return await eq_custom_get()


# --- Sfoglia / Cerca ---------------------------------------------------------
# Tipi di voce nel menu: 0 cartella, 1 riproducibile, 2 cartella di ricerca (altri: info/non gestiti)

async def _browse_list(start: int = -1, want: int = 150):
    """Carica pagine consecutive finché arriva a `want` voci o alla fine della lista."""
    await radio.nav_wait()
    items, end = [], False
    try:
        while not end and len(items) < want:
            page, end = await radio.list_page("netRemote.nav.list", start, 100)
            if not page:
                end = True
                break
            items += page
            start = page[-1]["key"]
    except FsapiError:
        end = True
    return {
        "depth": await radio.safe_get("netRemote.nav.depth"),
        "items": [{"key": i["key"], "name": (i.get("name") or "").strip(),
                   "type": i.get("type", 0)} for i in items],
        "more": not end,
    }


@app.get("/api/browse")
async def browse(start: int = -1):
    await radio.ensure_nav()
    return await _browse_list(start)


@app.post("/api/browse/open")
async def browse_open(body: Key):
    await radio.ensure_nav()
    await radio.set("netRemote.nav.action.navigate", body.key)
    return await _browse_list()


@app.post("/api/browse/back")
async def browse_back():
    await radio.ensure_nav()
    await radio.set("netRemote.nav.action.navigate", 0xFFFFFFFF)  # -1 = livello superiore
    return await _browse_list()


@app.post("/api/browse/home")
async def browse_home():
    await radio.set("netRemote.nav.state", 0)
    await radio.set("netRemote.nav.state", 1)
    return await _browse_list()


@app.post("/api/browse/play")
async def browse_play(body: Key):
    await radio.ensure_nav()
    await radio.set("netRemote.nav.action.selectItem", body.key)
    return {"ok": True}


@app.post("/api/browse/search")
async def browse_search(body: Search):
    await radio.ensure_nav()
    await radio.set("netRemote.nav.action.navigate", body.key)
    await radio.nav_wait()
    await radio.set("netRemote.nav.searchTerm", body.term)
    return await _browse_list()




# ------------------------------------------------------------ gestione preset
# Questo firmware supporta solo il salvataggio (netRemote.play.addPreset):
# eliminare e riordinare non sono disponibili via API.

class Alias(BaseModel):
    name: str            # nome del preset come lo salva la radio
    alias: str = ""      # vuoto = torna al nome originale


@app.post("/api/preset/save")
async def save_preset(body: Key):
    await radio.set("netRemote.play.addPreset", body.key)
    await asyncio.sleep(1.0)   # la radio scrive il preset in modo asincrono
    status = await radio.safe_get("netRemote.play.addPresetStatus")
    return {"ok": True, "status": status}


@app.post("/api/preset/alias")
async def set_alias(body: Alias):
    mode_id = await radio.mode_id(await radio.safe_get("netRemote.sys.mode"))
    k = f"{mode_id}|{body.name.strip()}"
    if body.alias.strip():
        labels["alias"][k] = body.alias.strip()
    else:
        labels["alias"].pop(k, None)
    save_labels(labels)
    return {"ok": True}


# ------------------------------------------------------------------- DAB
# Nodi verificati sulla DIR3110: nav.action.dabScan, nav.action.dabPrune, play.serviceIds.dabServiceId

class Dir(BaseModel):
    dir: int   # +1 successiva, -1 precedente


async def _dab_stations():
    """Lista stazioni DAB (radice del menu in modalità DAB), solo voci riproducibili."""
    await radio.set("netRemote.nav.state", 0)
    await radio.set("netRemote.nav.state", 1)
    await radio.nav_wait()
    items, end, start = [], False, -1
    while not end and len(items) < 500:
        page, end = await radio.list_page("netRemote.nav.list", start, 100)
        if not page:
            break
        items += page
        start = page[-1]["key"]
    return [{"key": i["key"], "name": (i.get("name") or "").strip()} for i in items if i.get("type", 1) == 1]


@app.post("/api/dab/step")
async def dab_step(body: Dir):
    stations = await _dab_stations()
    if not stations:
        return JSONResponse(status_code=404, content={"detail": "Nessuna stazione DAB in lista: fai una scansione completa"})
    cur = (await radio.safe_get("netRemote.play.info.name", "") or "").strip().lower()
    idx = next((n for n, s in enumerate(stations) if s["name"].lower() == cur), -1)
    nxt = stations[(idx + (1 if body.dir > 0 else -1)) % len(stations)] if idx >= 0 else stations[0]
    await radio.set("netRemote.nav.action.selectItem", nxt["key"])
    return {"ok": True, "name": nxt["name"]}


@app.post("/api/dab/scan")
async def dab_scan():
    await radio.ensure_nav()
    await radio.set("netRemote.nav.action.dabScan", 1)
    return {"ok": True}


@app.get("/api/dab/scan")
async def dab_scan_status():
    scanning = await radio.safe_get("netRemote.nav.action.dabScan", 0)
    nav_status = await radio.safe_get("netRemote.nav.status")
    return {"scanning": scanning == 1 or nav_status == 0}


@app.post("/api/dab/prune")
async def dab_prune():
    await radio.ensure_nav()
    await radio.set("netRemote.nav.action.dabPrune", 1)
    await radio.nav_wait(30)
    return {"ok": True}



# -------------------------------------------------------------------- FM
# La ricerca nativa della DIR3110 si ferma anche su frequenze disturbate.
# Scan "intelligente": a ogni fermata controllo segnale e RDS e, se non basta, riparto.
# Attenzione: su questa radio signalStrength è INVERSO (più basso = migliore; misurato
# 51 su una stazione pulita, 70 su una disturbata). Probabilmente è |dBm|.

class Seek(BaseModel):
    dir: int
    max_signal: int = 60   # valore grezzo massimo accettato (più basso = segnale migliore)
    max_hops: int = 20


async def _fm_signal():
    return {
        "khz": await radio.safe_get("netRemote.play.frequency"),
        "signal": await radio.safe_get("netRemote.play.signalStrength", 0),
        "rds": (await radio.safe_get("netRemote.play.serviceIds.fmRdsPi", 0) or 0) != 0,
    }


@app.get("/api/fm/signal")
async def fm_signal():
    return await _fm_signal()


async def _wait_freq_stable(timeout: float = 8.0):
    """La ricerca nativa sposta la frequenza per qualche istante: aspetto che si fermi."""
    last, same, end = None, 0, time.monotonic() + timeout
    while time.monotonic() < end:
        await asyncio.sleep(0.35)
        f = await radio.safe_get("netRemote.play.frequency")
        same = same + 1 if f == last else 0
        last = f
        if same >= 2:
            break
    return last


@app.post("/api/fm/seek")
async def fm_seek(body: Seek):
    start = await radio.safe_get("netRemote.play.frequency")
    hops = 0
    for hops in range(1, max(1, body.max_hops) + 1):
        await radio.set("netRemote.play.control", 3 if body.dir > 0 else 4)
        f = await _wait_freq_stable()
        await asyncio.sleep(1.2)            # tempo per agganciare l'RDS
        sig = await _fm_signal()
        if (0 < sig["signal"] <= body.max_signal) or sig["rds"]:
            return {**sig, "hops": hops, "found": True}
        if f == start:                      # giro completo della banda senza esito
            break
    return {**(await _fm_signal()), "hops": hops, "found": False}



# ======================================================================
# v5 · SCOPRI: stazioni da Radio Browser inviate alla radio via UPnP/DLNA
# ======================================================================
# Verificato sulla DIR3110: MediaRenderer + AVTransport su :8080/dd.xml, e uno stream
# MP3 su HTTP inviato con SetAVTransportURI + Play viene riprodotto.

UA = f"RadioRemote/{VERSION} (Digital Faber; digitalfaber.it)"
FAVORITES = DATA / "favorites.json"
RB_FALLBACK = ["de1.api.radio-browser.info", "nl1.api.radio-browser.info",
               "at1.api.radio-browser.info", "fi1.api.radio-browser.info"]
_rb_host = None
PROXY: dict[str, str] = {}          # token -> URL https da ripassare alla radio in http
_icy_task = None


# ------------------------------------------------------------ Radio Browser
async def rb_host() -> str:
    """Radio Browser chiede di scegliere un server dalla lista di all.api.radio-browser.info."""
    global _rb_host
    if _rb_host:
        return _rb_host
    hosts = []
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, "all.api.radio-browser.info", 443, 0, socket.SOCK_STREAM)
        for ip in {i[4][0] for i in infos}:
            try:
                hosts.append((await asyncio.to_thread(socket.gethostbyaddr, ip))[0])
            except OSError:
                pass
    except OSError:
        pass
    async with httpx.AsyncClient(timeout=5, headers={"User-Agent": UA}) as c:
        for h in hosts + RB_FALLBACK:
            try:
                if (await c.get(f"https://{h}/json/stats")).status_code == 200:
                    _rb_host = h
                    return h
            except httpx.HTTPError:
                continue
    raise HTTPError("Radio Browser non raggiungibile")


class HTTPError(Exception):
    pass


def _norm(st: dict) -> dict | None:
    url = st.get("url_resolved") or st.get("url") or ""
    if not url or st.get("hls") == 1 or url.endswith(".m3u8"):
        return None                                   # HLS: non supportato dalla radio
    tags = [t.strip() for t in (st.get("tags") or "").split(",") if t.strip()]
    return {
        "uuid": st.get("stationuuid"),
        "name": (st.get("name") or "").strip(),
        "url": url,
        "favicon": st.get("favicon") or "",
        "tags": tags[:5],
        "country": st.get("country") or "",
        "cc": (st.get("countrycode") or "").upper(),
        "codec": st.get("codec") or "",
        "homepage": (st.get("homepage") or "").strip()[:300],
        "bitrate": st.get("bitrate") or 0,
        "votes": st.get("votes") or 0,
        "clicks": st.get("clickcount") or 0,
        "https": url.startswith("https://"),
    }


async def rb_search(min_br: int = 0, **params) -> list[dict]:
    host = await rb_host()
    q = {"hidebroken": "true", "order": "clickcount", "reverse": "true", "limit": 40}
    q.update({k: v for k, v in params.items() if v not in (None, "")})
    if min_br > 0:
        q["bitrateMin"] = min_br                      # esclude anche le stazioni con bitrate ignoto (0)
    async with httpx.AsyncClient(timeout=10, headers={"User-Agent": UA}) as c:
        r = await c.get(f"https://{host}/json/stations/search", params=q)
        r.raise_for_status()
        out = []
        for st in r.json():
            n = _norm(st)
            if n and n["name"] and n["bitrate"] >= min_br:
                out.append(n)
        return out


def _dupkey(s: dict) -> str:
    """Stessa stazione registrata più volte su Radio Browser: stesso nome (normalizzato) e paese."""
    return re.sub(r"[^a-z0-9]", "", s["name"].lower()) + "|" + s.get("cc", "")


def _merge(*lists) -> list[dict]:
    seen, out = set(), []
    for lst in lists:
        for s in lst:
            keys = {s["uuid"], _dupkey(s)}
            if not keys & seen:
                seen |= keys
                out.append(s)
    return out


# ------------------------------------------------------------ Claude (AI)
CLAUDE_MODEL = "claude-haiku-5-5"


def ai_key() -> str:
    return load_config().get("anthropic_key", "")


LAST_STOP = {"reason": None}
THINKING_OFF = {"ok": True}          # diventa False se l'API rifiuta l'opzione


async def anthropic_messages(payload: dict, timeout: float = 30) -> httpx.Response:
    """POST /v1/messages con il ragionamento esteso disattivato: alcuni modelli lo attivano da soli
    e consuma il budget di token prima di scrivere la risposta. Se l'API non accetta l'opzione, si riprova senza."""
    headers = {"x-api-key": ai_key(), "anthropic-version": "2023-06-01", "content-type": "application/json"}
    async with httpx.AsyncClient(timeout=timeout) as c:
        if THINKING_OFF["ok"]:
            r = await c.post("https://api.anthropic.com/v1/messages", headers=headers,
                             json={**payload, "thinking": {"type": "disabled"}})
            if r.status_code == 400 and "thinking" in r.text:
                THINKING_OFF["ok"] = False
                print(f"[ai] opzione thinking rifiutata: {r.text[:160]}", flush=True)
            else:
                return r
        return await c.post("https://api.anthropic.com/v1/messages", headers=headers, json=payload)


async def claude(system: str, user: str, max_tokens: int = 600, timeout: float = 30, require_text: bool = False) -> str:
    if True:
        r = await anthropic_messages({"model": CLAUDE_MODEL, "max_tokens": max_tokens, "system": system,
                                      "messages": [{"role": "user", "content": user}]}, timeout)
        if r.status_code != 200:
            raise HTTPError(f"API Claude: {r.status_code} {r.text[:200]}")
        j = r.json()
        txt = "".join(b.get("text", "") for b in j.get("content", []) if b.get("type") == "text")
        LAST_STOP["reason"] = j.get("stop_reason")
        if require_text and not txt.strip():
            raise HTTPError(f"risposta vuota (stop_reason={j.get('stop_reason')}, blocchi={[b.get('type') for b in j.get('content', [])]})")
        return txt


def _json_from(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0)) if m else {}


AI_FILTERS = """Traduci la richiesta dell'utente in filtri per l'API di Radio Browser (radio-browser.info).
Rispondi SOLO con un oggetto JSON, senza testo attorno:
{"tags": [fino a 4 tag in inglese minuscolo come usati su Radio Browser, es. "jazz", "smooth jazz", "lounge", "chillout", "rock", "classic rock", "80s", "news", "talk", "classical", "ambient", "pop", "italian"],
 "countrycodes": [codici ISO 3166-1 alpha-2 solo se l'utente indica paesi o lingue legate a un paese, altrimenti []],
 "name": "parte del nome della stazione solo se l'utente ne cita una, altrimenti stringa vuota",
 "bitrate_min": "kbps minimi se l'utente chiede qualità audio (es. 'alta qualità' 192, 'qualità CD/lossless' 320, 'almeno 128k' 128), altrimenti 0",
 "note": "una frase breve in italiano che spiega cosa stai cercando"}"""

AI_RANK = """Sei un esperto di radio. Ti do una richiesta e una lista numerata di stazioni (nome | tag | paese | formato | voti).
Scegli fino a 15 stazioni che rispondono meglio alla richiesta, privilegiando pertinenza, qualità audio e popolarità,
ed evitando doppioni della stessa emittente. Rispondi SOLO con JSON: {"order": [indici in ordine di preferenza]}"""


async def ai_search(query: str, min_br: int = 0) -> dict:
    f = _json_from(await claude(AI_FILTERS, query, 300))
    try:
        min_br = max(min_br, int(f.get("bitrate_min") or 0))
    except (TypeError, ValueError):
        pass
    tags = [t for t in f.get("tags", []) if isinstance(t, str)][:4]
    ccs = [c for c in f.get("countrycodes", []) if isinstance(c, str)][:3] or [None]
    name = f.get("name") or ""
    tasks = []
    for t in tags or [None]:
        for cc in ccs:
            if t or cc:
                tasks.append(rb_search(min_br, tag=t, countrycode=cc, limit=30))
    if name:
        tasks.append(rb_search(min_br, name=name, limit=30))
    if not tasks:
        tasks.append(rb_search(min_br, name=query, limit=40))
    results = await asyncio.gather(*tasks, return_exceptions=True)
    cands = _merge(*[r for r in results if isinstance(r, list)])[:60]
    note = f.get("note", "")
    if min_br and str(min_br) not in note:
        note += f" (≥ {min_br} kbps)"
    if not cands:
        return {"note": note, "stations": [], "ai": True, "min_br": min_br}
    lines = "\n".join(f"{i}|{s['name']}|{', '.join(s['tags'])}|{s['cc']}|{s['codec']} {s['bitrate']}k|{s['votes']}"
                      for i, s in enumerate(cands))
    try:
        order = _json_from(await claude(AI_RANK, f"Richiesta: {query}\n\nStazioni:\n{lines}", 200)).get("order", [])
        ranked = _merge([cands[i] for i in order if isinstance(i, int) and 0 <= i < len(cands)])
    except Exception:
        ranked = []
    return {"note": note, "stations": (ranked or cands)[:20], "ai": True, "min_br": min_br}


# ------------------------------------------------------------ UPnP / DLNA
def local_ip_toward(target: str) -> str:
    """IP del Mac sulla rete da cui è raggiungibile la radio (serve per il proxy)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 80))
        return s.getsockname()[0]
    finally:
        s.close()


async def avtransport_url() -> str:
    if getattr(radio, "_avt", None):
        return radio._avt
    dd = f"http://{radio.ip}:8080/dd.xml"
    async with httpx.AsyncClient(timeout=5) as c:
        x = (await c.get(dd)).text
    m = re.search(r"<serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>.*?<controlURL>(.*?)</controlURL>", x, re.S)
    if not m:
        raise HTTPError("La radio non espone il servizio AVTransport")
    radio._avt = urljoin(dd, m.group(1))
    return radio._avt


async def soap(action: str, args: str):
    body = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">{args}</u:{action}>'
            '</s:Body></s:Envelope>')
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(await avtransport_url(), content=body.encode(), headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"urn:schemas-upnp-org:service:AVTransport:1#{action}"'})
    if r.status_code != 200:
        code = re.search(r"<errorCode>(\d+)</errorCode>", r.text)
        desc = re.search(r"<errorDescription>(.*?)</errorDescription>", r.text, re.S)
        c = code.group(1) if code else "?"
        d = (desc.group(1).strip() if desc else "") or UPNP_ERR.get(c, "errore sconosciuto")
        raise HTTPError(f"{action}: errore UPnP {c} ({d})")
    return r.text


UPNP_ERR = {"701": "transizione non consentita", "702": "nessun contenuto", "704": "formato non supportato",
            "705": "trasporto bloccato", "714": "tipo MIME non accettato", "716": "risorsa non raggiungibile",
            "718": "istanza non valida", "402": "argomenti non validi", "501": "azione fallita"}


def didl(name: str, url: str, mime: str, cls: str = "object.item.audioItem.audioBroadcast") -> str:
    return ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            f'<item id="0" parentID="-1" restricted="1"><dc:title>{xml_escape(name)}</dc:title>'
            f'<upnp:class>{cls}</upnp:class>'
            f'<res protocolInfo="http-get:*:{mime}:*">{xml_escape(url)}</res></item></DIDL-Lite>')


MIME = {"MP3": "audio/mpeg", "AAC": "audio/aac", "AAC+": "audio/aac", "OGG": "audio/ogg", "FLAC": "audio/flac"}


async def resolve_playlist(url: str) -> str:
    """Se l'URL è una playlist (.pls/.m3u/...), restituisce il primo stream che contiene."""
    low = url.lower().split("?")[0]
    if not low.endswith((".pls", ".m3u", ".xspf", ".asx")):
        return url
    try:
        async with httpx.AsyncClient(timeout=6, follow_redirects=True, headers={"User-Agent": UA}) as c:
            txt = (await c.get(url)).text[:20000]
        m = re.search(r"(https?://[^\s\"'<>]+)", txt)
        return m.group(1) if m else url
    except httpx.HTTPError:
        return url


def proxy_url(url: str, token: str) -> str:
    PROXY[token] = url
    return f"http://{local_ip_toward(radio.ip)}:{os.environ.get('RR_PORT', '8765')}/stream/{token}"


async def _set_uri(play_url: str, name: str, mime: str):
    """SetAVTransportURI con i metadati DIDL e, se rifiutato, senza."""
    uri = f"<InstanceID>0</InstanceID><CurrentURI>{xml_escape(play_url)}</CurrentURI>"
    try:
        await soap("SetAVTransportURI", uri + f"<CurrentURIMetaData>{xml_escape(didl(name, play_url, mime))}</CurrentURIMetaData>")
    except HTTPError:
        await soap("SetAVTransportURI", uri + "<CurrentURIMetaData></CurrentURIMetaData>")


async def play_station(st: dict):
    url = await resolve_playlist(st["url"])
    token = st.get("uuid") or str(abs(hash(url)))
    mime = MIME.get((st.get("codec") or "").upper(), "audio/mpeg")
    # alcuni renderer rifiutano un nuovo URL mentre ne stanno suonando un altro
    try:
        await soap("Stop", "<InstanceID>0</InstanceID>")
    except Exception:
        pass
    # 1) URL diretto (se http)  2) passando dal ponte sul Mac (https, redirect, header strani)
    attempts = ([] if url.startswith("https://") else [url]) + [proxy_url(url, token)]
    last, play_url = None, None
    for u in attempts:
        try:
            await _set_uri(u, st["name"], mime)
            play_url = u
            break
        except HTTPError as e:
            last = e
    if not play_url:
        raise last
    await soap("Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
    radio.external = {**st, "url": url, "play_url": play_url, "title": "", "title_at": 0.0, "since": time.time()}
    # Radio Browser chiede di segnalare gli ascolti (statistiche di popolarità)
    if str(st.get("uuid", "")).startswith("rr-"):      # contenuti locali (radiogiornale)
        return
    try:
        async with httpx.AsyncClient(timeout=5, headers={"User-Agent": UA}) as c:
            await c.get(f"https://{await rb_host()}/json/url/{st['uuid']}")
    except Exception:
        pass


# ------------------------------------------------------------ proxy HTTPS -> HTTP
@app.api_route("/stream/{token}", methods=["GET", "HEAD"])
async def stream_proxy(token: str, request: Request):
    url = PROXY.get(token)
    if not url:
        return JSONResponse(status_code=404, content={"detail": "stream sconosciuto"})
    if request.method == "HEAD":
        from fastapi.responses import Response
        return Response(status_code=200, media_type="audio/mpeg")
    client = httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=None), follow_redirects=True, headers={"User-Agent": UA})
    r = await client.send(client.build_request("GET", url), stream=True)

    async def body():
        try:
            async for chunk in r.aiter_raw():
                yield chunk
        finally:
            await r.aclose()
            await client.aclose()
    return StreamingResponse(body(), media_type=r.headers.get("content-type", "audio/mpeg"))


# ------------------------------------------------------------ titolo brano (ICY)
async def icy_title(url: str) -> str | None:
    """Legge il primo blocco di metadati ICY (StreamTitle) dallo stream e chiude."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0), follow_redirects=True,
                                     headers={"Icy-MetaData": "1", "User-Agent": UA}) as c:
            async with c.stream("GET", url) as r:
                mi = int(r.headers.get("icy-metaint", "0") or 0)
                if not mi:
                    return None
                buf = b""
                async for chunk in r.aiter_raw():
                    buf += chunk
                    if len(buf) > mi:
                        n = buf[mi] * 16
                        if len(buf) >= mi + 1 + n:
                            meta = buf[mi + 1:mi + 1 + n].decode("utf-8", "ignore")
                            m = re.search(r"StreamTitle='(.*?)';", meta)
                            return (m.group(1).strip() if m else "") or None
                    if len(buf) > mi + 5000:
                        return None
    except Exception:
        return None
    return None


async def _refresh_icy(ext: dict):
    t = await icy_title(ext["url"])
    ext["title"] = t or ""
    ext["title_at"] = time.time()


async def external_now_playing(state: dict):
    """Se la radio sta suonando uno stream inviato da noi, restituisce i dati della stazione."""
    global _icy_task
    ext = getattr(radio, "external", None)
    if not ext:
        return None
    known = {m["key"] for m in await radio.modes()}
    pn = (state.get("playName") or "").strip()
    if state.get("mode") in known and pn not in (ext["url"], ext["play_url"], ext["name"]):
        radio.external = None          # l'utente è passato a un'altra sorgente
        return None
    if time.time() - ext["title_at"] > 20 and (_icy_task is None or _icy_task.done()):
        _icy_task = asyncio.create_task(_refresh_icy(ext))
    return {k: ext.get(k) for k in ("uuid", "name", "favicon", "tags", "country", "cc", "codec", "bitrate", "title", "url", "homepage")}


# ------------------------------------------------------------ endpoint Scopri
class StationIn(BaseModel):
    uuid: str
    name: str
    url: str
    favicon: str = ""
    tags: list = []
    country: str = ""
    cc: str = ""
    codec: str = ""
    homepage: str = ""
    bitrate: int = 0
    votes: int = 0
    clicks: int = 0
    https: bool = False


@app.get("/api/stations/search")
async def stations_search(q: str = "", tag: str = "", cc: str = "", ai: bool = True, min_br: int = 0):
    try:
        if q and ai and ai_key():
            try:
                return await ai_search(q, min_br)
            except Exception as e:                       # AI non disponibile: ricerca classica
                res = await _classic(q, tag, cc, min_br)
                res["note"] = f"Ricerca AI non riuscita ({str(e)[:80]}): risultati della ricerca classica."
                return res
        return await _classic(q, tag, cc, min_br)
    except (HTTPError, httpx.HTTPError) as e:
        return JSONResponse(status_code=502, content={"detail": f"Ricerca stazioni non disponibile: {e}"})


async def _classic(q: str, tag: str, cc: str, min_br: int = 0) -> dict:
    tasks = []
    if q:
        tasks += [rb_search(min_br, name=q, countrycode=cc or None), rb_search(min_br, tag=q.lower(), countrycode=cc or None)]
    if tag:
        tasks.append(rb_search(min_br, tag=tag, countrycode=cc or None))
    if not tasks:
        tasks.append(rb_search(min_br, countrycode=cc or "IT"))
    res = await asyncio.gather(*tasks, return_exceptions=True)
    st = _merge(*[r for r in res if isinstance(r, list)])
    st.sort(key=lambda s: s["clicks"], reverse=True)
    return {"note": "", "stations": st[:40], "ai": False, "min_br": min_br}


@app.post("/api/stations/play")
async def stations_play(body: StationIn):
    if not await radio.safe_get("netRemote.sys.power", 0):
        await radio.set("netRemote.sys.power", 1)
        await asyncio.sleep(3)
    try:
        await play_station(body.model_dump() if hasattr(body, "model_dump") else body.dict())
    except (HTTPError, httpx.HTTPError) as e:
        return JSONResponse(status_code=502, content={"detail": f"La radio non ha accettato lo stream: {e}"})
    return {"ok": True}


# ------------------------------------------------------------ Preferiti
def load_favs() -> list:
    try:
        return json.loads(FAVORITES.read_text())
    except Exception:
        return []


def save_favs(favs: list):
    FAVORITES.write_text(json.dumps(favs, ensure_ascii=False, indent=1))


@app.get("/api/favorites")
async def favorites():
    return load_favs()


@app.post("/api/favorites")
async def favorites_add(body: StationIn):
    favs = [f for f in load_favs() if f["uuid"] != body.uuid]
    favs.append(body.model_dump() if hasattr(body, "model_dump") else body.dict())
    save_favs(favs)
    return favs


@app.delete("/api/favorites/{uuid}")
async def favorites_del(uuid: str):
    favs = [f for f in load_favs() if f["uuid"] != uuid]
    save_favs(favs)
    return favs


class Order(BaseModel):
    uuids: list


@app.post("/api/favorites/order")
async def favorites_order(body: Order):
    favs = {f["uuid"]: f for f in load_favs()}
    ordered = [favs.pop(u) for u in body.uuids if u in favs] + list(favs.values())
    save_favs(ordered)
    return ordered


# ------------------------------------------------------------ chiave API Claude
class AIKey(BaseModel):
    key: str


@app.post("/api/config/ai")
async def set_ai_key(body: AIKey):
    k = body.key.strip()
    if k:
        try:                                            # verifica con una chiamata minima
            async with httpx.AsyncClient(timeout=15) as c:
                r = await c.post("https://api.anthropic.com/v1/messages", headers={
                    "x-api-key": k, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                    json={"model": CLAUDE_MODEL, "max_tokens": 5, "messages": [{"role": "user", "content": "ok"}]})
            if r.status_code != 200:
                return JSONResponse(status_code=400, content={"detail": f"Chiave non valida o API non raggiungibile ({r.status_code})"})
        except httpx.HTTPError as e:
            return JSONResponse(status_code=400, content={"detail": f"API Claude non raggiungibile: {e}"})
    save_config(anthropic_key=k)
    return {"ok": True, "ai": bool(k)}



# ------------------------------------------------------------ Stop / Riprendi
# Verificato sulla DIR3110: in DAB e Internet Radio play.control=2 (pausa) restituisce FS_FAIL.
# Stop: provo play.control=0; se rifiutato anche quello, ripiego sul muto ("stop morbido").

class Resume(BaseModel):
    preset: Optional[int] = None    # preset da richiamare se la radio non accetta il "play"


@app.post("/api/stop")
async def stop():
    try:
        await radio.set("netRemote.play.control", 0)
        radio.soft_stop, how = False, "stop"
    except FsapiError:
        await radio.set("netRemote.sys.audio.mute", 1)
        radio.soft_stop, how = True, "mute"
    radio.stopped = True
    return {"ok": True, "how": how}


@app.post("/api/resume")
async def resume(body: Resume):
    if getattr(radio, "soft_stop", False):
        await radio.set("netRemote.sys.audio.mute", 0)
    else:
        try:
            await radio.set("netRemote.play.control", 1)
        except FsapiError:
            if body.preset is None:
                raise
            await radio.ensure_nav()
            await radio.set("netRemote.nav.action.selectPreset", body.preset)
    radio.stopped = radio.soft_stop = False
    return {"ok": True}



# ======================================================================
# v5.3 · COMANDI IN LINGUAGGIO NATURALE (voce dal Mac, o testo)
# ======================================================================
# Claude riceve la frase e lo stato attuale e sceglie una o più azioni (tool use);
# il backend le esegue con le stesse funzioni usate dal pannello.

CMD_TOOLS = [
    {"name": "power", "description": "Accende o mette in standby la radio.",
     "input_schema": {"type": "object", "properties": {"on": {"type": "boolean"}}, "required": ["on"]}},
    {"name": "volume", "description": "Imposta il volume a un livello assoluto (level) oppure lo alza/abbassa di delta passi. Un 'po'' = 3 passi.",
     "input_schema": {"type": "object", "properties": {"level": {"type": "integer"}, "delta": {"type": "integer"}}}},
    {"name": "mute", "description": "Attiva o disattiva il muto.",
     "input_schema": {"type": "object", "properties": {"on": {"type": "boolean"}}, "required": ["on"]}},
    {"name": "source", "description": "Cambia sorgente (es. Radio Internet, DAB, FM, Bluetooth, Spotify, AUX). Usa il nome più simile tra quelli disponibili.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "preset", "description": "Richiama un preset della sorgente attuale, per numero o per nome.",
     "input_schema": {"type": "object", "properties": {"number": {"type": "integer"}, "name": {"type": "string"}}}},
    {"name": "favorite", "description": "Fa partire una stazione dai Preferiti di Radio Remote, per nome.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "find_station", "description": "Cerca in tutto il mondo UNA stazione per nome, genere o atmosfera e la fa partire subito. Usala quando l'utente vuole ascoltare qualcosa ('metti', 'fammi sentire') e la stazione non è tra preset e preferiti.",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"},
         "min_bitrate": {"type": "integer", "description": "kbps minimi, solo se l'utente chiede alta qualità (es. 192) o un valore preciso"}}, "required": ["query"]}},
    {"name": "list_stations", "description": "Cerca stazioni per genere, atmosfera, paese o qualità e ne MOSTRA la lista nel pannello, senza farne partire nessuna. Usala quando l'utente chiede una lista, delle proposte o più stazioni ('lista di radio', 'quali radio', 'trovami delle radio', 'proponimi').",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string", "description": "la richiesta dell'utente, completa di genere/atmosfera/paese"},
         "min_bitrate": {"type": "integer", "description": "kbps minimi se l'utente indica una qualità"}}, "required": ["query"]}},
    {"name": "briefing", "description": "Radiogiornale personale: action 'play' lo fa partire, 'skip' lo interrompe e torna alla radio.",
     "input_schema": {"type": "object", "properties": {"action": {"type": "string", "enum": ["play", "skip"]}}, "required": ["action"]}},
    {"name": "stop", "description": "Ferma l'ascolto senza spegnere la radio.", "input_schema": {"type": "object", "properties": {}}},
    {"name": "resume", "description": "Riprende l'ascolto dopo uno stop.", "input_schema": {"type": "object", "properties": {}}},
    {"name": "sleep", "description": "Spegnimento automatico dopo N minuti (0 = annulla).",
     "input_schema": {"type": "object", "properties": {"minutes": {"type": "integer"}}, "required": ["minutes"]}},
    {"name": "fm", "description": "Sintonizza una frequenza FM in MHz (passa in FM se serve).",
     "input_schema": {"type": "object", "properties": {"mhz": {"type": "number"}}, "required": ["mhz"]}},
]

CMD_SYSTEM = """Sei il telecomando vocale di una radio di casa (Hama, gestita da Radio Remote).
Interpreta la richiesta in italiano (trascritta dal parlato: può contenere errori di trascrizione) e usa i tool.
Se servono più azioni (es. "accendi e metti Radio 24 a volume 10") chiamale tutte, nell'ordine giusto.
Se la radio è spenta e l'utente chiede di ascoltare qualcosa, accendila prima.
Preferisci preset e preferiti quando il nome corrisponde; altrimenti usa find_station per ascoltare subito,
list_stations quando l'utente chiede una lista o più proposte (in quel caso non far partire nulla).
Dopo i tool scrivi UNA frase breve in italiano che conferma cosa hai fatto. Se la richiesta non riguarda la radio, dillo in una frase senza usare tool."""


def _match(name: str, options: list[str]):
    """Indice dell'opzione più simile (contenimento, poi parole in comune)."""
    n = name.lower().strip()
    for i, o in enumerate(options):
        if o and (n == o.lower() or n in o.lower() or o.lower() in n):
            return i
    words = set(re.findall(r"\w+", n))
    best, score = None, 0
    for i, o in enumerate(options):
        sc = len(words & set(re.findall(r"\w+", (o or "").lower())))
        if sc > score:
            best, score = i, sc
    return best


async def _run_tool(name: str, a: dict, st: dict, extra: Optional[dict] = None) -> str:
    def ok(r):
        if isinstance(r, JSONResponse):
            raise HTTPError(json.loads(r.body).get("detail", "errore"))
        return r
    if name == "power":
        ok(await set_power(OnOff(on=bool(a.get("on")))))
        return "radio accesa" if a.get("on") else "radio in standby"
    if name == "volume":
        mx = st.get("volumeMax", 32)
        lvl = a.get("level") if a.get("level") is not None else st.get("volume", 0) + int(a.get("delta", 0))
        lvl = max(0, min(mx, int(lvl)))
        ok(await set_volume(Value(value=lvl)))
        if st.get("mute"):
            await set_mute(OnOff(on=False))
        return f"volume {lvl}"
    if name == "mute":
        ok(await set_mute(OnOff(on=bool(a.get("on")))))
        return "muto" if a.get("on") else "audio attivo"
    if name == "source":
        modes = st.get("modes", [])
        i = _match(a.get("name", ""), [m["label"] for m in modes])
        if i is None:
            raise HTTPError(f"sorgente '{a.get('name')}' non trovata")
        r = ok(await set_mode(ModeIn(key=modes[i]["key"])))
        if isinstance(r, dict) and r.get("blocked"):
            raise HTTPError("il portale Frontier non risponde: Radio Internet bloccherebbe la radio, usa i Preferiti")
        await asyncio.sleep(1.5)
        return f"sorgente {modes[i]['label']}"
    if name == "preset":
        pl = [p for p in (await presets()) if p["name"]]
        if a.get("number"):
            hit = next((p for p in pl if p["key"] == int(a["number"]) - 1), None)
        else:
            i = _match(a.get("name", ""), [p["label"] for p in pl])
            hit = pl[i] if i is not None else None
        if not hit:
            raise HTTPError("preset non trovato")
        ok(await select_preset(Key(key=hit["key"])))
        return f"preset {hit['key'] + 1} ({hit['label']})"
    if name == "favorite":
        favs = load_favs()
        i = _match(a.get("name", ""), [f["name"] for f in favs])
        if i is None:
            raise HTTPError(f"'{a.get('name')}' non è tra i preferiti")
        await play_station(favs[i])
        return f"preferito {favs[i]['name']}"
    if name == "briefing":
        if a.get("action") == "skip":
            return "radiogiornale: " + await skip_brief()
        asyncio.create_task(run_brief(manual=True))
        return "radiogiornale in preparazione"
    if name == "list_stations":
        q = a.get("query", "")
        mb = int(a.get("min_bitrate") or 0)
        res = await (ai_search(q, mb) if ai_key() else _classic(q, "", "", mb))
        if extra is not None:
            extra["list"] = {"query": q, "note": res.get("note", ""), "stations": res["stations"]}
        return f"lista di {len(res['stations'])} stazioni"
    if name == "find_station":
        q = a.get("query", "")
        mb = int(a.get("min_bitrate") or 0)
        res = await (ai_search(q, mb) if ai_key() else _classic(q, "", "", mb))
        if not res["stations"]:
            raise HTTPError(f"nessuna stazione trovata per '{q}'")
        await play_station(res["stations"][0])
        return f"stazione {res['stations'][0]['name']}"
    if name == "stop":
        await stop()
        return "ascolto fermato"
    if name == "resume":
        await resume(Resume())
        return "ascolto ripreso"
    if name == "sleep":
        ok(await set_sleep(Minutes(minutes=int(a.get("minutes", 0)))))
        return f"spegnimento tra {a.get('minutes')} minuti" if a.get("minutes") else "sleep annullato"
    if name == "fm":
        modes = st.get("modes", [])
        fmm = next((m for m in modes if m["id"] == "FM" or re.search(r"\bFM\b", m["label"])), None)
        if fmm and st.get("mode") != fmm["key"]:
            await set_mode(ModeIn(key=fmm["key"]))
            await asyncio.sleep(2)
        ok(await set_frequency(Freq(khz=round(float(a["mhz"]) * 1000))))
        return f"FM {float(a['mhz']):.2f} MHz".replace(".", ",")
    raise HTTPError(f"azione sconosciuta {name}")


class Command(BaseModel):
    text: str


@app.post("/api/command")
async def command(body: Command):
    text = body.text.strip()
    if not text:
        return JSONResponse(status_code=400, content={"detail": "Comando vuoto"})
    if not ai_key():
        return JSONResponse(status_code=400, content={"detail": "Serve la chiave API di Claude (Impostazioni → Ricerca AI)"})
    st = await state()
    ctx = {
        "accesa": st["power"], "sorgente": next((m["label"] for m in st["modes"] if m["key"] == st["mode"]), "stream"),
        "in_onda": (st.get("external") or {}).get("name") or st["playName"],
        "volume": st["volume"], "volume_max": st["volumeMax"], "muto": st["mute"],
        "sorgenti": [m["label"] for m in st["modes"]],
        "preset": [f"{p['key'] + 1}: {p['label']}" for p in (await presets() if st["power"] else []) if p["name"]][:30],
        "preferiti": [f["name"] for f in load_favs()][:40],
    }
    r = await anthropic_messages({"model": CLAUDE_MODEL, "max_tokens": 1000, "system": CMD_SYSTEM, "tools": CMD_TOOLS,
                                  "messages": [{"role": "user", "content": f"Stato attuale: {json.dumps(ctx, ensure_ascii=False)}\n\nRichiesta: {text}"}]}, 40)
    if r.status_code != 200:
        return JSONResponse(status_code=502, content={"detail": f"API Claude: {r.status_code}"})
    done, errors, said, extra = [], [], [], {}
    for b in r.json().get("content", []):
        if b.get("type") == "text" and b.get("text", "").strip():
            said.append(b["text"].strip())
        elif b.get("type") == "tool_use":
            try:
                done.append(await _run_tool(b["name"], b.get("input") or {}, st, extra))
                if b["name"] in ("power", "source"):
                    st = await state()            # le azioni successive vedono lo stato aggiornato
            except Exception as e:
                errors.append(f"{b['name']}: {e}")
    reply = " ".join(said) or (("Fatto: " + ", ".join(done) + ".") if done else "Non ho capito il comando.")
    if errors:
        reply += " Problemi: " + "; ".join(errors)
    return {"text": text, "reply": reply, "actions": done, "errors": errors, "list": extra.get("list")}


# ================================================================ v5.5
# Impostazioni estese (radiogiornale, sito web, ultime scelte) in settings.json.
SETTINGS = DATA / "settings.json"
BRIEF_DIR = DATA / "brief"
BRIEF_DIR.mkdir(parents=True, exist_ok=True)
TZ_NAME = os.environ.get("RR_TZ", "Europe/Rome")

BRIEF_DEFAULTS = {
    "enabled": False, "time": "07:30", "days": [0, 1, 2, 3, 4], "voice": "Alice", "volume": 12,
    "after": None,                       # {"type": "preset", "mode": k, "key": n, "label": ...} | {"type": "fav", "uuid": ...}
    "weather": True, "agenda": True, "agenda_mode": "summary", "news": True, "fun": True,
    "place": "Milano", "lat": 45.46, "lon": 9.19,   # coordinate approssimative, ricalcolate al cambio località
    "ical": "", "feeds": ["https://www.ansa.it/sito/notizie/topnews/topnews_rss.xml", "https://xml2.corriereobjects.it/rss/homepage.xml"],
    "headlines": "https://news.google.com/rss?hl=it&gl=IT&ceid=IT:it",   # classifica d'importanza (prime pagine)
    "max_news": 3, "listener": "",
    "exclude": [],      # eventi d'agenda da ignorare (parole contenute nel titolo)
    "length": "medium",                 # short ≈ 2 min · medium ≈ 4 min · long ≈ 6 min
    "rate": 175,                        # parole al minuto per 'say' (default di sistema ~185)
    "sting": "swoosh",                  # stacco tra le sezioni: swoosh | bell | none
    "gap": 0.6,                         # secondi di pausa attorno allo stacco
    "trigger": "power_on",              # power_on = alla prima accensione della giornata · schedule = all'orario
    "window_end": "12:00",              # power_on: solo se la prima accensione avviene entro quest'ora
    "prepare": "06:00",                 # power_on: ora in cui il radiogiornale viene preparato in anticipo
}
SITE_DEFAULTS = {"enabled": False, "url": "", "token": "",
                 "days": [0, 1, 2, 3, 4], "start": "09:00", "end": "19:00"}


def load_settings() -> dict:
    try:
        d = json.loads(SETTINGS.read_text())
    except Exception:
        d = {}
    d["brief"] = {**BRIEF_DEFAULTS, **d.get("brief", {})}
    swap = {"https://www.ansa.it/sito/ansait_rss.xml": "https://www.ansa.it/sito/notizie/topnews/topnews_rss.xml",
            "https://www.ilpost.it/feed/": "https://xml2.corriereobjects.it/rss/homepage.xml"}   # Il Post risponde 403 ai programmi
    d["brief"]["feeds"] = [swap.get(f, f) for f in d["brief"].get("feeds", [])]
    d["site"] = {**SITE_DEFAULTS, **d.get("site", {})}
    d.setdefault("last", {})
    return d


def save_settings(d: dict):
    tmp = SETTINGS.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1))
    tmp.replace(SETTINGS)


def _now():
    try:
        from zoneinfo import ZoneInfo
        from datetime import datetime
        return datetime.now(ZoneInfo(TZ_NAME))
    except Exception:
        from datetime import datetime
        return datetime.now()


def _hm(s: str) -> int:
    h, m = (s or "0:0").split(":")[:2]
    return int(h) * 60 + int(m)


def _secret_hint(s: str) -> str:
    return ("…" + s[-6:]) if s else ""


# ---------------------------------------------------------- sorgente di default
async def remember_mode(mode, playing: bool):
    """Ricorda l'ultima sorgente usata davvero (chiamata da /api/state)."""
    if mode is None or not playing or BRIEF_STATUS.get("running"):
        return
    s = load_settings()
    if s["last"].get("mode") != mode:
        s["last"]["mode"] = mode
        save_settings(s)


def remember_preset(mode, key: int):
    s = load_settings()
    s["last"].setdefault("preset", {})[str(mode)] = key
    save_settings(s)


async def after_power_on():
    """All'accensione: sorgente valida e, se non suona nulla, ultima stazione (o preset 1)."""
    try:
        await asyncio.sleep(3)
        modes = await radio.modes()
        keys = {m["key"] for m in modes}
        mode = await radio.safe_get("netRemote.sys.mode")
        last = load_settings()["last"]
        if mode not in keys:
            ir = next((m["key"] for m in modes if m["id"] == "IR"), modes[0]["key"] if modes else None)
            target = last.get("mode") if last.get("mode") in keys else ir
            if target is None:
                return
            await radio.set("netRemote.sys.mode", target)
            mode = target
            print(f"[default] sorgente non valida: impostata {target}", flush=True)
        await asyncio.sleep(5)
        if BRIEF_STATUS.get("running") or await radio.safe_get("netRemote.play.status", 0) == 2:
            return
        mid = await radio.mode_id(mode)
        if mid in ("IR", "DAB"):
            key = last.get("preset", {}).get(str(mode), 0)
            await radio.ensure_nav()
            await radio.set("netRemote.nav.action.selectPreset", key)
            print(f"[default] niente in onda: preset {key + 1}", flush=True)
    except Exception as e:
        print(f"[default] {e}", flush=True)


# ---------------------------------------------------------- radiogiornale: dati
WMO = {0: "sereno", 1: "prevalentemente sereno", 2: "parzialmente nuvoloso", 3: "coperto", 45: "nebbia", 48: "nebbia con brina",
       51: "pioviggine leggera", 53: "pioviggine", 55: "pioviggine intensa", 56: "pioviggine gelata", 57: "pioviggine gelata",
       61: "pioggia debole", 63: "pioggia", 65: "pioggia forte", 66: "pioggia gelata", 67: "pioggia gelata forte",
       71: "neve debole", 73: "neve", 75: "neve forte", 77: "nevischio", 80: "rovesci deboli", 81: "rovesci",
       82: "rovesci violenti", 85: "rovesci di neve", 86: "forti rovesci di neve", 95: "temporale",
       96: "temporale con grandine", 99: "temporale con forte grandine"}


async def geocode(place: str):
    async with httpx.AsyncClient(timeout=8, headers={"User-Agent": UA}) as c:
        r = await c.get("https://geocoding-api.open-meteo.com/v1/search",
                        params={"name": place, "count": 1, "language": "it", "format": "json"})
        res = (r.json().get("results") or [])
    return (res[0]["latitude"], res[0]["longitude"]) if res else None


async def get_weather(lat: float, lon: float) -> dict:
    params = {"latitude": lat, "longitude": lon, "timezone": TZ_NAME, "forecast_days": 1,
              "current": "temperature_2m,weather_code",
              "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"}
    last = None
    for attempt in range(3):                        # Open-Meteo ogni tanto risponde lento o con errore: riprovo
        try:
            async with httpx.AsyncClient(timeout=15, headers={"User-Agent": UA}) as c:
                r = await c.get("https://api.open-meteo.com/v1/forecast", params=params)
            j = r.json()
            if r.status_code != 200 or j.get("error"):
                raise RuntimeError(f"HTTP {r.status_code}: {str(j.get('reason') or '')[:80]}")
            if not (j.get("daily") or {}).get("weather_code"):
                raise RuntimeError("risposta senza previsioni")
            break
        except Exception as e:
            last = e
            print(f"[brief] meteo, tentativo {attempt + 1}: {e!r}"[:200], flush=True)
            await asyncio.sleep(3 * (attempt + 1))
    else:
        raise RuntimeError(f"meteo non disponibile ({last})")
    d, cur = j.get("daily", {}), j.get("current", {})
    first = lambda k: (d.get(k) or [None])[0]
    return {"ora_gradi": cur.get("temperature_2m"), "ora_cielo": WMO.get(cur.get("weather_code"), ""),
            "giornata_cielo": WMO.get(first("weather_code"), ""), "minima": first("temperature_2m_min"),
            "massima": first("temperature_2m_max"), "prob_pioggia_pct": first("precipitation_probability_max")}


def parse_ics_today(ics: str, today) -> list:
    """Eventi di oggi da un calendario iCal. Usa icalendar+recurring_ical_events se installati
    (gestiscono gli eventi ricorrenti); altrimenti un parser minimale senza ricorrenze."""
    out = []
    try:
        import icalendar
        import recurring_ical_events
        cal = icalendar.Calendar.from_ical(ics)
        for ev in recurring_ical_events.of(cal).at(today):
            start = ev.get("DTSTART").dt
            allday = not hasattr(start, "hour")
            if not allday and getattr(start, "tzinfo", None):
                try:
                    from zoneinfo import ZoneInfo
                    start = start.astimezone(ZoneInfo(TZ_NAME))
                except Exception:
                    pass
            out.append({"ora": None if allday else start.strftime("%H:%M"), "titolo": str(ev.get("SUMMARY", "")).strip()})
    except ImportError:
        text = re.sub(r"\r?\n[ \t]", "", ics)                     # unfold
        for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
            if re.search(r"^RRULE", block, re.M):
                continue
            m = re.search(r"^DTSTART[^:\n]*:(\d{8})(T(\d{2})(\d{2}))?", block, re.M)
            if not m or m.group(1) != today.strftime("%Y%m%d"):
                continue
            summ = re.search(r"^SUMMARY[^:\n]*:(.*)$", block, re.M)
            ora = f"{m.group(3)}:{m.group(4)}" if m.group(2) else None
            out.append({"ora": ora, "titolo": (summ.group(1).strip() if summ else "").replace("\\,", ",")})
    out.sort(key=lambda e: e["ora"] or "")
    return [e for e in out if e["titolo"]][:10]


EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]")


def speakable(s: str) -> str:
    """Prepara il testo per la sintesi vocale italiana: migliaia, simboli, unità."""
    s = re.sub(r"(?<=\d)\.(?=\d{3}(?!\d))", "", s)            # 1.800 → 1800 ; 12.500.000 → 12500000
    s = re.sub(r"(\d)\s*%", r"\1 per cento", s)
    s = re.sub(r"€\s*(\d[\d.,]*)", r"\1 euro", s)
    s = re.sub(r"(\d[\d.,]*)\s*€", r"\1 euro", s)
    s = re.sub(r"(\d)\s*°\s*C?(?!\w)", r"\1 gradi", s)
    s = re.sub(r"(?<=\d)\s*km/h", " chilometri orari", s)
    return s


def clean_speech(s: str) -> str:
    """Toglie emoji e spazi doppi, mantenendo i paragrafi (riga vuota) per le pause."""
    s = speakable(EMOJI_RE.sub("", s or ""))
    paras = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n", s)]
    return "\n\n".join(p for p in paras if p)


async def get_agenda(url: str) -> list:
    url = url.strip()
    if url.startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    async with httpx.AsyncClient(timeout=10, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get(url)
        r.raise_for_status()
    return parse_ics_today(r.text, _now().date())


def _strip_html(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = re.sub(r"&nbsp;|&#160;", " ", s)
    try:
        import html
        s = html.unescape(s)
    except Exception:
        pass
    return re.sub(r"\s+", " ", s).strip()


def parse_feed(xml_text: str, n: int) -> list:
    root = ET.fromstring(xml_text)
    items = []
    for it in root.iter():
        tag = it.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        get = lambda name: next((c.text or "" for c in it if c.tag.split("}")[-1] == name), "")
        title = _strip_html(get("title"))
        desc = _strip_html(get("encoded") or get("content") or get("description") or get("summary"))[:1500]
        if title:
            items.append({"titolo": title, "sommario": desc})
        if len(items) >= n:
            break
    return items


async def get_news(feeds: list, per_feed: int = 15) -> tuple:
    """Articoli dai feed (testo per raccontare le notizie) + statistiche per la diagnostica."""
    out, stats = [], []
    async with httpx.AsyncClient(timeout=10, follow_redirects=True, headers={"User-Agent": UA}) as c:
        for f in feeds:
            name = urlparse(f).netloc.replace("www.", "")
            try:
                r = await c.get(f)
                r.raise_for_status()
                items = parse_feed(r.text, per_feed)
                for it in items:
                    it["fonte"] = name
                    it["sommario"] = it["sommario"][:800]
                out += items
                stats.append(f"{name}: {len(items)} articoli")
            except Exception as e:
                stats.append(f"{name}: errore ({str(e)[:60]})")
    return out, stats


async def get_headlines(url: str, n: int = 12) -> tuple:
    """Prime pagine (es. Google News Italia), già ordinate per importanza: titolo, testata e titoli correlati."""
    async with httpx.AsyncClient(timeout=10, follow_redirects=True, headers={"User-Agent": UA}) as c:
        r = await c.get(url)
        r.raise_for_status()
    root = ET.fromstring(r.text)
    out = []
    for it in root.iter("item"):
        title = _strip_html(it.findtext("title") or "")
        rel = _strip_html(it.findtext("description") or "")
        if title:
            src = ""
            if " - " in title:                                   # "Titolo - Testata"
                title, src = title.rsplit(" - ", 1)
            out.append({"posizione": len(out) + 1, "titolo": title.strip(), "testata": src.strip(), "titoli_correlati": rel[:400]})
        if len(out) >= n:
            break
    return out, f"{urlparse(url).netloc}: {len(out)} titoli in classifica"


# ---------------------------------------------------------- radiogiornale: testo e voce
BRIEF_SYSTEM = """Sei la voce di un radiogiornale personale del mattino, letto da una sintesi vocale su una radio di casa.
Scrivi SOLO il testo da leggere, in italiano, tono cordiale e radiofonico, frasi brevi e chiare, ritmo calmo.
Lunghezza: quella indicata in "durata". Niente markdown, elenchi, emoji, sigle o simboli: scrivi "18 gradi", non "18°C"; "per cento", non "%".
Numeri: niente punti delle migliaia (scrivi 1800, 25000, oppure "1,8 milioni"); per gli orari scrivi "alle 10 e 30".
Dividi il testo in sezioni separate da una riga che contiene solo [STACCO]. Sezioni, nell'ordine:
1) saluto con giorno e data (non dire l'ora), poi meteo (se presente) in 2-3 frasi;
2) agenda (se presente): orari e impegni come forniti, in modo scorrevole;
3) una sezione per OGNI notizia, nel numero indicato in "numero_notizie": devono essere le notizie PIÙ IMPORTANTI DEL MOMENTO.
   Per sceglierle usa "prime_pagine" (già ordinate per importanza, la 1 è la più importante): prendi i temi più in alto,
   preferendo politica, economia, esteri, cronaca rilevante, scienza e tecnologia; salta cultura, spettacoli, sport e gossip
   a meno che non siano tra i primissimi temi del giorno. Due titoli sullo stesso fatto contano come un solo tema.
   Per raccontare ciascun tema cerca in "articoli" quelli che parlano dello stesso fatto e usa il loro testo;
   racconta ciascuna secondo "stile_notizie": prima il titolo detto in modo naturale, poi i fatti essenziali (chi, cosa, perché conta). Sii conciso.
   Non numerare le notizie e non usare formule come "prima notizia", "seconda notizia", "passiamo alla terza", "infine":
   lo stacco sonoro le separa già. Entra subito nel fatto.
   Se per un tema non c'è un articolo, raccontalo in poche frasi solo con il titolo e i titoli correlati.
   Se manca "prime_pagine", scegli tu gli articoli più importanti di attualità. Non aggiungere fatti che non sono nei dati;
4) curiosità (se c'è "accadde_oggi"): scegli UN fatto interessante e raccontalo in un breve paragrafo (3-4 frasi) usando solo "fatto" e "contesto"; se è in inglese, traducilo;
5) chiusura breve che annuncia la musica.
Usa solo i dati forniti: non inventare notizie, numeri o impegni. Se una sezione manca, saltala senza dirlo."""

GIORNI = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
MESI = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre"]


async def collect_brief_data(cfg: dict) -> dict:
    now = _now()
    data = {"ascoltatore": cfg.get("listener", ""), "data": f"{GIORNI[now.weekday()]} {now.day} {MESI[now.month - 1]}",
            "localita": cfg.get("place", "")}
    errors, sources = [], []

    async def weather():
        if cfg.get("weather"):
            data["meteo"] = await get_weather(cfg["lat"], cfg["lon"])

    async def agenda():
        if cfg.get("agenda") and cfg.get("ical") and cfg.get("agenda_mode") != "off":
            excl = [x.strip().lower() for x in cfg.get("exclude", []) if x.strip()]
            ev = [{"ora": e["ora"], "titolo": clean_speech(e["titolo"])} for e in await get_agenda(cfg["ical"])
                  if not any(x in e["titolo"].lower() for x in excl)]
            ev = [e for e in ev if e["titolo"]]
            data["agenda"] = ev if cfg.get("agenda_mode") == "full" else {"numero_impegni": len(ev), "primo_alle": next((e["ora"] for e in ev if e["ora"]), None)}

    async def news():
        if not cfg.get("news"):
            return
        data["numero_notizie"] = int(cfg.get("max_news", 3))
        if cfg.get("headlines"):
            try:
                data["prime_pagine"], st = await get_headlines(cfg["headlines"])
                sources.append(st)
            except Exception as e:
                sources.append(f"classifica: errore ({str(e)[:60]})")
        if cfg.get("feeds"):
            data["articoli"], st = await get_news(cfg["feeds"])
            sources.extend(st)

    async def fun():
        if cfg.get("fun"):
            data["accadde_oggi"] = await on_this_day(now)

    for name, fn in (("meteo", weather), ("agenda", agenda), ("notizie", news), ("curiosità", fun)):
        try:
            await fn()
        except Exception as e:
            errors.append(f"{name}: {str(e)[:120]}")
    data["durata"] = {"short": "circa 2 minuti (220-280 parole in tutto)", "medium": "circa 3 minuti (330-420 parole in tutto)",
                      "long": "circa 5 minuti (550-700 parole in tutto)"}.get(cfg.get("length"), "circa 3 minuti (330-420 parole in tutto)")
    data["stile_notizie"] = {"short": "titolo e una frase", "medium": "titolo e un breve paragrafo di 2-3 frasi",
                             "long": "titolo e due brevi paragrafi"}.get(cfg.get("length"), "titolo e un breve paragrafo di 2-3 frasi")
    return {"data": data, "errors": errors, "sources": sources}


async def on_this_day(now) -> list:
    """'Accadde oggi' da Wikipedia (italiana, con ripiego su quella inglese): fatti veri da raccontare."""
    path = f"feed/onthisday/events/{now.month:02d}/{now.day:02d}"
    async with httpx.AsyncClient(timeout=8, headers={"User-Agent": UA}) as c:
        for lang in ("it", "en"):
            try:
                r = await c.get(f"https://{lang}.wikipedia.org/api/rest_v1/{path}")
                if r.status_code != 200:
                    continue
                evs = r.json().get("events") or []
                out = []
                for e in evs[:25]:
                    pages = e.get("pages") or []
                    extract = " ".join((pg.get("extract") or "") for pg in pages[:2])[:700]
                    out.append({"anno": e.get("year"), "fatto": e.get("text", ""), "contesto": extract, "lingua": lang})
                if out:
                    return out
            except Exception:
                continue
    return []


def fallback_text(d: dict) -> str:
    head = f"Buongiorno{(' ' + d['ascoltatore']) if d.get('ascoltatore') else ''}, oggi è {d['data']}."
    m = d.get("meteo")
    if m and m.get("massima") is not None:
        head += f" A {d.get('localita')}: {m['giornata_cielo']}, minima {round(m['minima'])} e massima {round(m['massima'])} gradi."
    parts = [head]
    a = d.get("agenda")
    if isinstance(a, list) and a:
        parts.append("In agenda: " + "; ".join((f"alle {e['ora']} " if e["ora"] else "") + e["titolo"] for e in a) + ".")
    elif isinstance(a, dict) and a.get("numero_impegni"):
        parts.append(f"Hai {a['numero_impegni']} impegni oggi" + (f", il primo alle {a['primo_alle']}." if a.get("primo_alle") else "."))
    for n in (d.get("prime_pagine") or d.get("articoli") or [])[: d.get("numero_notizie", 3)]:
        parts.append(n["titolo"] + ". " + (n.get("sommario") or "")[:400])
    parts.append("Buona giornata, ora la musica.")
    return "\n[STACCO]\n".join(parts)


def split_segments(text: str) -> list:
    segs = [clean_speech(re.sub(r"[*#_`]", "", x)) for x in re.split(r"\s*\[\s*STACCO\s*\]\s*", text, flags=re.I)]
    return [x for x in segs if x]


async def brief_text(cfg: dict) -> dict:
    col = await collect_brief_data(cfg)
    if ai_key():
        try:
            txt = await claude(BRIEF_SYSTEM, "Dati di oggi (JSON):\n" + json.dumps(col["data"], ensure_ascii=False),
                               3000, timeout=120, require_text=True)
            segs = split_segments(txt)
            if LAST_STOP["reason"] == "max_tokens":
                col["errors"].append("testo interrotto da Claude per lunghezza (max_tokens): riduci la durata")
            elif LAST_STOP["reason"] not in (None, "end_turn"):
                col["errors"].append(f"Claude si è fermato in modo anomalo (stop_reason={LAST_STOP['reason']})")
            if segs:
                return {"text": "\n\n— — —\n\n".join(segs), "segments": segs, "errors": col["errors"], "ai": True,
                        "sources": col["sources"]}
            col["errors"].append("AI: testo vuoto dopo la pulizia")
        except Exception as e:
            col["errors"].append(f"AI non usata: {str(e)[:200]}")
            print(f"[brief] AI: {e}", flush=True)
    else:
        col["errors"].append("AI non usata: manca la chiave API")
    segs = split_segments(fallback_text(col["data"]))
    return {"text": "\n\n— — —\n\n".join(segs), "segments": segs, "errors": col["errors"], "ai": False,
            "sources": col["sources"]}


async def _run(*cmd):
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await p.communicate()
    if p.returncode != 0:
        raise HTTPError(f"{cmd[0]}: {err.decode(errors='ignore')[:200] or p.returncode}")
    return out.decode(errors="ignore")


SR = 24000                                  # 24 kHz: voce più aperta; i file restano brevi (blocchi da ~30 s)
CHUNK_WORDS = 75                            # parole per blocco audio (~30 s a ritmo calmo)


def _pcm(samples) -> bytes:
    import struct
    return b"".join(struct.pack("<h", max(-32767, min(32767, int(v * 32767)))) for v in samples)


def sting_pcm(kind: str) -> bytes:
    """Stacco sonoro sintetizzato (nessun file esterno): 'swoosh' = rumore filtrato con sweep, 'bell' = campanello."""
    import math
    import random
    if kind == "bell":
        n = int(0.9 * SR)
        out = []
        for i in range(n):
            t = i / SR
            env = math.exp(-4.5 * t)
            out.append(0.35 * env * (math.sin(2 * math.pi * 880 * t) + 0.5 * math.sin(2 * math.pi * 1320 * t) + 0.25 * math.sin(2 * math.pi * 1760 * t)) / 1.75)
        return _pcm(out)
    if kind == "swoosh":
        rnd = random.Random(7)
        n = int(0.8 * SR)
        y, raw = 0.0, []
        for i in range(n):
            t = i / n
            env = math.sin(math.pi * t) ** 2
            alpha = 0.03 + 0.45 * math.sin(math.pi * min(1.0, t * 1.15))      # filtro che si apre e si richiude
            y += alpha * (rnd.uniform(-1, 1) - y)
            raw.append(y * env)
        peak = max(abs(v) for v in raw) or 1
        return _pcm(v / peak * 0.45 for v in raw)
    return b""


def silence_pcm(seconds: float) -> bytes:
    return b"\x00\x00" * int(SR * max(0.0, seconds))


def tts_engine() -> str:
    """'say' (macOS) o 'espeak' (Linux/Docker, pacchetto espeak-ng). RR_TTS forza la scelta."""
    import shutil
    want = os.environ.get("RR_TTS", "auto").lower()
    if want in ("say", "espeak"):
        return want
    return "say" if shutil.which("say") and shutil.which("afconvert") else "espeak"


def resample_pcm16(pcm: bytes, src: int, dst: int) -> bytes:
    """Ricampionamento lineare PCM 16 bit mono (sufficiente per la voce sintetica)."""
    import array
    if src == dst or not pcm:
        return pcm
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    n = int(len(a) * dst / src)
    out = array.array("h", bytes(2 * n))
    last = len(a) - 1
    for i in range(n):
        x = i * src / dst
        j = int(x)
        f = x - j
        out[i] = int(a[j] * (1 - f) + a[min(j + 1, last)] * f)
    return out.tobytes()


async def _espeak_to_pcm(text: str, voice: str, rate: int, td: Path, idx: int) -> bytes:
    import wave
    txt, wav = td / f"{idx}.txt", td / f"{idx}.wav"
    txt.write_text(text)
    v = voice if voice in ESPEAK_VOICES else os.environ.get("RR_ESPEAK_VOICE", "it")
    await _run("espeak-ng", "-v", v, "-s", str(int(rate or 160)), "-f", str(txt), "-w", str(wav))
    with wave.open(str(wav)) as w:
        return resample_pcm16(w.readframes(w.getnframes()), w.getframerate(), SR)


ESPEAK_VOICES = ["it", "it+f3", "it+m3", "en", "en+f3"]


async def _say_to_pcm(text: str, voice: str, rate: int, td: Path, idx: int) -> bytes:
    import wave
    if tts_engine() == "espeak":
        return await _espeak_to_pcm(text, voice, rate, td, idx)
    txt, aiff, wav = td / f"{idx}.txt", td / f"{idx}.aiff", td / f"{idx}.wav"
    txt.write_text(text)
    args = ["say", "-v", voice or "Alice", "-f", str(txt), "-o", str(aiff)]
    if rate:
        args[1:1] = ["-r", str(int(rate))]
    await _run(*args)
    await _run("afconvert", "-f", "WAVE", "-d", f"LEI16@{SR}", "-c", "1", str(aiff), str(wav))
    with wave.open(str(wav)) as w:
        return w.readframes(w.getnframes())


def _write_wav(path: Path, pcm: bytes):
    import wave
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(bytes(pcm))


def _chunks(section: str, max_words: int = CHUNK_WORDS) -> list:
    """Divide una sezione in blocchi brevi (a fine paragrafo o frase) da leggere in file separati."""
    out, cur, n = [], [], 0
    for para in section.split("\n\n"):
        sentences = re.split(r"(?<=[.!?])\s+", para.strip()) if len(para.split()) > max_words else [para.strip()]
        for k, sent in enumerate(sentences):
            w = len(sent.split())
            if cur and n + w > max_words:
                out.append(cur)
                cur, n = [], 0
            cur.append(("\n\n" if k == 0 and cur else " ") + sent if cur else sent)
            n += w
    if cur:
        out.append(cur)
    return ["".join(c).strip() for c in out if "".join(c).strip()]


async def tts_sections(segments: list, voice: str, stamp: str, rate: int = 0, sting: str = "none", gap: float = 0.6) -> list:
    """Ogni sezione diventa uno o più WAV brevi (la radio si ferma sui file lunghi). Lo stacco apre ogni sezione."""
    import tempfile
    BRIEF_DIR.mkdir(exist_ok=True)
    for old in BRIEF_DIR.glob("brief-*.wav"):
        try:
            old.unlink()
        except Exception:
            pass
    st = sting_pcm(sting)
    out, idx = [], 0
    with tempfile.TemporaryDirectory() as td:
        for seg in segments:
            for c, chunk in enumerate(_chunks(seg)):
                pcm = bytearray(silence_pcm(0.3 if c == 0 else 0.1))
                if st and c == 0:
                    pcm += st + silence_pcm(gap * 0.6)
                for k, para in enumerate(chunk.split("\n\n")):
                    if k:
                        pcm += silence_pcm(0.35)
                    pcm += await _say_to_pcm(para, voice, rate, Path(td), idx * 100 + k)
                pcm += silence_pcm(gap if c == len(_chunks(seg)) - 1 else 0.15)
                path = BRIEF_DIR / f"brief-{stamp}-{idx:02d}.wav"
                _write_wav(path, pcm)
                out.append((path, len(pcm) / 2 / SR))
                idx += 1
    return out


async def tts_wav(text, voice: str, name: str, rate: int = 0, sting: str = "none", gap: float = 0.6) -> tuple:
    """Testo (o lista di sezioni) → un WAV 16 bit 22 kHz mono, con pause e stacco tra le sezioni.
    Il WAV è l'unico formato, tra quelli provati, che la radio accetta via DLNA."""
    import tempfile
    import wave
    segments = text if isinstance(text, list) else [text]
    BRIEF_DIR.mkdir(exist_ok=True)
    for old in BRIEF_DIR.glob(name.split("-")[0] + "-*.wav"):
        try:
            old.unlink()
        except Exception:
            pass
    out = BRIEF_DIR / f"{name}.wav"
    st = sting_pcm(sting)
    pcm = bytearray(silence_pcm(0.4))
    if st and len(segments) > 1:
        pcm += st + silence_pcm(0.3)                     # sigla d'apertura
    with tempfile.TemporaryDirectory() as td:
        for i, seg in enumerate(segments):
            if i:
                pcm += silence_pcm(gap) + (st + silence_pcm(gap * 0.6) if st else silence_pcm(gap))
            for k, para in enumerate(seg.split("\n\n")):        # pausa breve tra i paragrafi
                if k:
                    pcm += silence_pcm(0.35)
                pcm += await _say_to_pcm(para, voice, rate, Path(td), i * 100 + k)
    pcm += silence_pcm(0.8)
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(bytes(pcm))
    return out, len(pcm) / 2 / SR


async def say_voices() -> list:
    if tts_engine() == "espeak":
        return ESPEAK_VOICES
    try:
        out = await _run("say", "-v", "?")
    except Exception:
        return []
    voices = []
    for line in out.splitlines():
        m = re.match(r"^(.+?)\s+([a-z]{2}_[A-Z]{2})\s+#", line)
        if m and m.group(2) == "it_IT":
            voices.append(m.group(1).strip())
    return voices


BRIEF_STATUS = {"running": False, "playing": False, "last_at": None, "ok": None, "text": "", "errors": [], "seconds": None,
                "ai": None, "manual": None, "started": None}


BRIEF_CACHE = {}                     # radiogiornale preparato in anticipo: path, secs, text, at, ai, errors
BRIEF_CANCEL = asyncio.Event()
BRIEF_PRIOR = {}                     # cosa suonava prima, per "salta"


async def prepare_brief(cfg: dict) -> dict:
    res = await brief_text(cfg)
    stamp = time.strftime("%Y%m%d%H%M%S")
    parts = await tts_sections(res["segments"], cfg.get("voice"), stamp, cfg.get("rate", 165),
                               cfg.get("sting", "swoosh"), float(cfg.get("gap", 0.6)))
    secs = sum(p[1] for p in parts)
    BRIEF_CACHE.clear()
    BRIEF_CACHE.update(parts=parts, secs=secs, text=res["text"], ai=res["ai"], errors=res["errors"], at=time.time())
    print(f"[brief] pronto: {len(parts)} blocchi audio, {round(secs)} s, {'Claude' if res['ai'] else 'testo semplice'}", flush=True)
    for err in res["errors"]:
        print(f"[brief] dati mancanti: {err}", flush=True)
    return BRIEF_CACHE


WAV_MIMES = ["audio/wav", "audio/x-wav", "audio/mpeg"]   # l'ultimo è quello usato nella prima prova riuscita


async def play_local(url: str, name: str):
    """Manda alla radio un file del Mac (radiogiornale) e lo avvia."""
    try:
        await soap("Stop", "<InstanceID>0</InstanceID>")
    except Exception:
        pass
    uri = f"<InstanceID>0</InstanceID><CurrentURI>{xml_escape(url)}</CurrentURI>"
    last = None
    for mime in list(WAV_MIMES) + [None]:
        try:
            meta = xml_escape(didl(name, url, mime, "object.item.audioItem.musicTrack")) if mime else ""
            await soap("SetAVTransportURI", uri + f"<CurrentURIMetaData>{meta}</CurrentURIMetaData>")
            if mime and WAV_MIMES[0] != mime:            # ricorda il tipo accettato dalla radio
                WAV_MIMES.remove(mime)
                WAV_MIMES.insert(0, mime)
            break
        except HTTPError as e:
            last = e
    else:
        raise last
    await soap("Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
    radio.external = {"uuid": "rr-brief", "name": name, "url": url, "play_url": url, "favicon": "/static/logo.png",
                      "title": "", "title_at": time.time() + 3600, "since": time.time()}


async def transport_state() -> str:
    try:
        x = await soap("GetTransportInfo", "<InstanceID>0</InstanceID>")
        m = re.search(r"<CurrentTransportState>(\w+)</CurrentTransportState>", x or "")
        return m.group(1) if m else ""
    except Exception:
        return ""


async def wait_section(secs: float) -> bool:
    """Attende la fine della sezione: True se finita, False se interrotta (salta)."""
    start = time.monotonic()
    seen_playing, idle = False, 0
    while time.monotonic() - start < secs + 15:
        if BRIEF_CANCEL.is_set():
            return False
        st = await transport_state()
        if st == "PLAYING":
            seen_playing = True
            idle = 0
        elif st in ("STOPPED", "NO_MEDIA_PRESENT", "PAUSED_PLAYBACK") and (seen_playing or time.monotonic() - start > 6):
            idle += 1
            if idle >= 2:
                return True
        elif not st and time.monotonic() - start > secs + 1:     # la radio non risponde a GetTransportInfo
            return True
        try:
            await asyncio.wait_for(BRIEF_CANCEL.wait(), timeout=1.0)
            return False
        except asyncio.TimeoutError:
            pass
    return True


async def run_brief(manual: bool = False):
    if BRIEF_STATUS["running"]:
        return
    BRIEF_STATUS.update(running=True, errors=[], manual=manual, playing=False)
    BRIEF_CANCEL.clear()
    cfg = load_settings()["brief"]
    try:
        fresh = BRIEF_CACHE and BRIEF_CACHE.get("parts") and all(Path(p).exists() for p, _ in BRIEF_CACHE["parts"]) \
            and time.time() - BRIEF_CACHE.get("at", 0) < 3 * 3600
        prep = BRIEF_CACHE if (fresh and not manual) else await prepare_brief(cfg)
        BRIEF_STATUS.update(text=prep["text"], errors=list(prep["errors"]), ai=prep["ai"])
        if BRIEF_CANCEL.is_set():
            return
        if not await radio.safe_get("netRemote.sys.power", 0):
            await radio.set("netRemote.sys.power", 1)
            await asyncio.sleep(4)
        BRIEF_PRIOR.clear()
        BRIEF_PRIOR.update(mode=await radio.safe_get("netRemote.sys.mode"), external=getattr(radio, "external", None))
        if cfg.get("volume") is not None:
            await radio.set("netRemote.sys.audio.volume", int(cfg["volume"]))
        if await radio.safe_get("netRemote.sys.audio.mute", 0):
            await radio.set("netRemote.sys.audio.mute", 0)
        base = f"http://{local_ip_toward(radio.ip)}:{os.environ.get('RR_PORT', '8765')}/static/brief/"
        BRIEF_STATUS.update(seconds=round(prep["secs"]), playing=True, started=time.time(), section=0, sections=len(prep["parts"]))
        dlna_mode = None
        for n, (path, secs) in enumerate(prep["parts"]):
            BRIEF_STATUS.update(section=n + 1)
            await play_local(base + Path(path).name, "Radiogiornale")
            if dlna_mode is None:
                await asyncio.sleep(2)
                dlna_mode = await radio.safe_get("netRemote.sys.mode")   # sorgente usata dalla radio per i file
                BRIEF_PRIOR["dlna"] = dlna_mode
            if not await wait_section(secs):
                return                                      # saltato: ci pensa /api/brief/stop
        ext = getattr(radio, "external", None)
        mine = (ext and ext.get("uuid") == "rr-brief") or \
            (ext is None and await radio.safe_get("netRemote.sys.mode") == dlna_mode)   # nessuno ha cambiato nel frattempo
        if mine:
            BRIEF_STATUS.update(playing=False)
            await return_to_radio()
        BRIEF_STATUS.update(ok=True)
    except Exception as e:
        BRIEF_STATUS.update(ok=False)
        BRIEF_STATUS["errors"].append(str(e)[:200])
        print(f"[brief] errore: {e!r}", flush=True)
    finally:
        BRIEF_CACHE.clear()                                  # ogni preparazione si usa una volta sola
        BRIEF_STATUS.update(running=False, playing=False, last_at=time.time())


async def skip_brief():
    """Interrompe il radiogiornale e torna alla radio."""
    BRIEF_CANCEL.set()
    ext = getattr(radio, "external", None)
    if not ((ext and ext.get("uuid") == "rr-brief") or BRIEF_STATUS.get("playing")):
        return "nessun radiogiornale in onda"
    return await return_to_radio()


async def return_to_radio():
    """Dopo il radiogiornale: la stazione 'Dopo' se impostata, altrimenti quello che suonava prima."""
    radio.external = None
    after = load_settings()["brief"].get("after")
    if after:
        await brief_after(after)
        return "stazione scelta"
    prior_ext = BRIEF_PRIOR.get("external")
    if prior_ext and prior_ext.get("uuid") != "rr-brief":
        await play_station(prior_ext)
        return prior_ext.get("name", "stream")
    mode = BRIEF_PRIOR.get("mode")
    keys = {m["key"] for m in await radio.modes()}
    last = load_settings()["last"]
    if mode is None or mode == BRIEF_PRIOR.get("dlna") or mode not in keys:
        mode = last.get("mode") if last.get("mode") in keys else None
    if mode is not None:
        await radio.set("netRemote.sys.mode", mode)          # di solito la radio riprende l'ultima stazione
        await asyncio.sleep(5)
        status = await radio.safe_get("netRemote.play.status", 0)
        preset = (last.get("preset") or {}).get(str(mode))
        if status != 2 and preset is not None:               # non è ripartita: ultimo preset usato su quella sorgente
            try:
                await radio.ensure_nav()
                await radio.set("netRemote.nav.action.selectPreset", int(preset))
                print(f"[brief] ritorno: sorgente {mode}, preset {preset}", flush=True)
                return "ultimo preset"
            except Exception as e:
                print(f"[brief] ritorno: preset {preset} non riuscito: {e}", flush=True)
        print(f"[brief] ritorno: sorgente {mode}, stato {status}", flush=True)
        return "sorgente precedente"
    try:
        await soap("Stop", "<InstanceID>0</InstanceID>")
    except Exception:
        pass
    return "fermato"


async def brief_after(after):
    if not after:
        return
    if after.get("type") == "fav":
        fav = next((f for f in load_favs() if f["uuid"] == after.get("uuid")), None)
        if fav:
            await play_station(fav)
    elif after.get("type") == "preset":
        await radio.set("netRemote.sys.mode", int(after["mode"]))
        await asyncio.sleep(2)
        await radio.ensure_nav()
        await radio.set("netRemote.nav.action.selectPreset", int(after["key"]))


BRIEF_DONE = {"date": None}


def _mark_brief_done(day):
    """Ricorda su disco il giorno dell'ultimo radiogiornale: un riavvio del servizio non deve farlo ripartire."""
    BRIEF_DONE["date"] = day
    try:
        s = load_settings()
        s["last"]["brief_done"] = day.isoformat()
        save_settings(s)
    except Exception:
        pass


async def brief_scheduler():
    from datetime import date
    done_for, prepared_for, last_power = None, None, None
    try:
        done_for = date.fromisoformat(load_settings()["last"].get("brief_done") or "")
        BRIEF_DONE["date"] = done_for
    except ValueError:
        pass
    while True:
        try:
            cfg = load_settings()["brief"]
            now = _now()
            cur = now.hour * 60 + now.minute
            today_ok = cfg.get("enabled") and now.weekday() in cfg.get("days", []) and done_for != now.date()
            if cfg.get("trigger") == "power_on":
                # preparazione anticipata, così all'accensione parte subito
                if today_ok and prepared_for != now.date() and _hm(cfg.get("prepare", "06:00")) <= cur < _hm(cfg.get("window_end", "12:00")) \
                        and not BRIEF_STATUS["running"]:
                    prepared_for = now.date()
                    try:
                        await prepare_brief(cfg)
                    except Exception as e:
                        print(f"[brief] preparazione: {e}", flush=True)
                power = await radio.safe_get("netRemote.sys.power", None)
                if power is not None:
                    if last_power == 0 and power == 1 and today_ok and cur < _hm(cfg.get("window_end", "12:00")) \
                            and not BRIEF_STATUS["running"]:
                        done_for = now.date()
                        _mark_brief_done(done_for)
                        print("[brief] prima accensione del giorno: avvio", flush=True)
                        asyncio.create_task(run_brief())
                    last_power = power
            else:
                start = _hm(cfg.get("time", "07:30"))
                if today_ok and start <= cur < start + 10:
                    done_for = now.date()
                    _mark_brief_done(done_for)
                    print("[brief] programmato: avvio", flush=True)
                    asyncio.create_task(run_brief())
        except Exception as e:
            print(f"[brief] scheduler: {e}", flush=True)
        await asyncio.sleep(8)


class BriefCfg(BaseModel):
    enabled: Optional[bool] = None
    time: Optional[str] = None
    days: Optional[list] = None
    voice: Optional[str] = None
    volume: Optional[int] = None
    after: Optional[dict] = None
    clear_after: Optional[bool] = None
    weather: Optional[bool] = None
    agenda: Optional[bool] = None
    agenda_mode: Optional[str] = None
    news: Optional[bool] = None
    fun: Optional[bool] = None
    place: Optional[str] = None
    ical: Optional[str] = None
    clear_ical: Optional[bool] = None
    feeds: Optional[list] = None
    headlines: Optional[str] = None
    max_news: Optional[int] = None
    listener: Optional[str] = None
    exclude: Optional[list] = None
    length: Optional[str] = None
    rate: Optional[int] = None
    sting: Optional[str] = None
    gap: Optional[float] = None
    trigger: Optional[str] = None
    window_end: Optional[str] = None
    prepare: Optional[str] = None


def _public_brief(b: dict) -> dict:
    out = {k: v for k, v in b.items() if k != "ical"}
    out.update(has_ical=bool(b.get("ical")), ical_hint=_secret_hint(b.get("ical", "")))
    return out


@app.get("/api/brief/config")
async def brief_config():
    return {"config": _public_brief(load_settings()["brief"]), "voices": await say_voices(), "ai": bool(ai_key())}


@app.post("/api/brief/config")
async def brief_config_set(body: BriefCfg):
    s = load_settings()
    b = s["brief"]
    upd = {k: v for k, v in (body.model_dump() if hasattr(body, "model_dump") else body.dict()).items() if v is not None}
    if upd.pop("clear_ical", False):
        b["ical"] = ""
    if upd.pop("clear_after", False):
        b["after"] = None
    for k in ("window_end", "prepare"):
        if k in upd and not re.match(r"^\d{1,2}:\d{2}$", upd[k]):
            return JSONResponse(status_code=400, content={"detail": "Orario non valido (HH:MM)"})
    if "trigger" in upd and upd["trigger"] not in ("power_on", "schedule"):
        upd.pop("trigger")
    if "time" in upd and not re.match(r"^\d{1,2}:\d{2}$", upd["time"]):
        return JSONResponse(status_code=400, content={"detail": "Orario non valido (HH:MM)"})
    if upd.get("ical") and not re.match(r"^(https?|webcal)://", upd["ical"].strip()):
        return JSONResponse(status_code=400, content={"detail": "L'indirizzo iCal deve iniziare con https://"})
    if "headlines" in upd and upd["headlines"] and not upd["headlines"].strip().startswith("http"):
        return JSONResponse(status_code=400, content={"detail": "La classifica deve essere un indirizzo RSS (https://…)"})
    if "exclude" in upd:
        upd["exclude"] = [x.strip() for x in upd["exclude"] if isinstance(x, str) and x.strip()][:20]
    if "length" in upd and upd["length"] not in ("short", "medium", "long"):
        upd.pop("length")
    if "sting" in upd and upd["sting"] not in ("swoosh", "bell", "none"):
        upd.pop("sting")
    if "rate" in upd:
        upd["rate"] = max(110, min(240, int(upd["rate"])))
    if "feeds" in upd:
        upd["feeds"] = [f.strip() for f in upd["feeds"] if isinstance(f, str) and f.strip().startswith("http")][:5]
    if upd.get("place") and upd["place"] != b.get("place"):
        try:
            ll = await geocode(upd["place"])
        except Exception:
            ll = None
        if not ll:
            return JSONResponse(status_code=400, content={"detail": f"Località non trovata: {upd['place']}"})
        b["lat"], b["lon"] = ll
    b.update(upd)
    save_settings(s)
    return {"ok": True, "config": _public_brief(b)}


@app.post("/api/brief/preview")
async def brief_preview():
    return await brief_text(load_settings()["brief"])


@app.post("/api/brief/play")
async def brief_play():
    if BRIEF_STATUS["running"]:
        return JSONResponse(status_code=409, content={"detail": "Radiogiornale già in corso"})
    asyncio.create_task(run_brief(manual=True))
    return {"ok": True}


class VoiceTest(BaseModel):
    voice: str
    rate: Optional[int] = None
    sting: Optional[str] = None


@app.post("/api/brief/voice-test")
async def brief_voice_test(body: VoiceTest):
    cfg = load_settings()["brief"]
    path, secs = await tts_wav(["Buongiorno, questa è la voce del tuo radiogiornale.", "E questo è lo stacco tra una notizia e l'altra."],
                               body.voice, f"voice-{int(time.time())}", body.rate or cfg.get("rate", 165),
                               body.sting or cfg.get("sting", "swoosh"), float(cfg.get("gap", 0.6)))
    return {"url": f"/static/brief/{path.name}", "seconds": round(secs, 1)}


def next_brief(cfg: dict):
    from datetime import timedelta
    if not cfg.get("enabled") or not cfg.get("days"):
        return None
    now = _now()
    if cfg.get("trigger") == "power_on":
        today = now.weekday() in cfg["days"] and BRIEF_DONE.get("date") != now.date() \
            and now.hour * 60 + now.minute < _hm(cfg.get("window_end", "12:00"))
        return ("alla prima accensione di oggi" if today else "alla prima accensione del prossimo giorno attivo") + \
            f" (entro le {cfg.get('window_end', '12:00')})" + (" · già pronto" if BRIEF_CACHE else "")
    hh, mm = map(int, cfg.get("time", "07:30").split(":"))
    for add in range(0, 8):
        d = now + timedelta(days=add)
        cand = d.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if d.weekday() in cfg["days"] and cand + timedelta(minutes=10) > now and not (add == 0 and BRIEF_DONE.get("date") == now.date()):
            return GIORNI[cand.weekday()] + " " + cand.strftime("%d/%m alle %H:%M")
    return None


@app.post("/api/brief/stop")
async def brief_stop():
    return {"ok": True, "done": await skip_brief()}


@app.get("/api/brief/status")
async def brief_status():
    return {**BRIEF_STATUS, "next": next_brief(load_settings()["brief"])}


# ---------------------------------------------------------- sito web: "sto ascoltando"
SITE_STATUS = {"last_push": None, "ok": None, "detail": "", "payload": None}
_site_last = {"payload": None, "at": 0.0}


def in_hours(cfg: dict, now=None) -> bool:
    now = now or _now()
    cur = now.hour * 60 + now.minute
    return now.weekday() in cfg.get("days", []) and _hm(cfg.get("start", "09:00")) <= cur < _hm(cfg.get("end", "19:00"))


async def now_playing_payload(cfg: dict) -> dict:
    if not in_hours(cfg):
        return {"on_air": False, "reason": "off_hours"}
    st = await state()
    ext = st.get("external") or {}
    playing = st["power"] and st["playStatus"] == 2 and not st["mute"] and not st.get("stopped")
    if not playing:
        return {"on_air": False, "reason": "paused"}
    mode = next((m for m in st["modes"] if m["key"] == st["mode"]), {})
    title = (ext.get("title") if ext else st.get("playText")) or ""
    if re.search(r"https?://|www\.", title):
        title = ""
    station = (ext.get("name") if ext else st.get("playName")) or ""
    if not ext and st.get("frequency") and mode.get("id") == "FM" and not re.search(r"[A-Za-z]", station):
        station = f"FM {st['frequency'] / 1000:.2f} MHz".replace(".", ",")
    logo = (ext.get("favicon") if ext else st.get("graphic")) or ""
    if not logo.startswith(("http://", "https://")):
        logo = ""
    if ext and str(ext.get("uuid", "")).startswith("rr-"):
        link = ""                     # contenuti locali (radiogiornale)
    elif ext:
        link = _web(ext.get("homepage") or "") or await station_link(station, ext.get("cc") or "")
    elif mode.get("id") == "IR":
        link = await station_link(station)
    elif mode.get("id") in ("DAB", "FM") and re.search(r"[A-Za-z]", station):
        link = await station_link(station, "IT")
    else:
        link = ""
    return {"on_air": True, "station": station[:120], "title": title[:200],
            "source": "Stream" if ext else (mode.get("label") or "")[:40], "logo": logo[:500],
            "link": link}


_LINKS: dict = {}          # nome stazione -> (homepage, quando)


def _web(url: str) -> str:
    url = (url or "").strip()
    return url[:300] if re.match(r"https?://[^\s/]+\.[^\s]+", url) else ""


def _domain(url: str) -> str:
    m = re.match(r"https?://(?:www\.)?([^/:]+)", url.lower())
    return m.group(1) if m else ""


async def station_link(name: str, cc: str = "") -> str:
    """Sito della stazione da Radio Browser, solo se il nome corrisponde esattamente e i
    risultati non sono ambigui (stesso dominio). La radio non espone l'indirizzo via FSAPI."""
    key = f"{name.strip().lower()}|{cc}"
    if not name.strip():
        return ""
    hit = _LINKS.get(key)
    if hit and time.time() - hit[1] < 86400:
        return hit[0]
    link = ""
    try:
        host = await rb_host()
        q = {"name": name.strip(), "nameExact": "true", "hidebroken": "true",
             "order": "clickcount", "reverse": "true", "limit": 20}
        if cc:
            q["countrycode"] = cc
        async with httpx.AsyncClient(timeout=8, headers={"User-Agent": UA}) as c:
            r = await c.get(f"https://{host}/json/stations/search", params=q)
            r.raise_for_status()
        want = re.sub(r"[^a-z0-9]", "", name.lower())
        pages = [_web(s.get("homepage")) for s in r.json()
                 if re.sub(r"[^a-z0-9]", "", (s.get("name") or "").lower()) == want]
        pages = [p for p in pages if p]
        if pages and len({_domain(p) for p in pages}) == 1:
            link = pages[0]
    except Exception:
        return ""                     # errore di rete: riprovo al prossimo giro, senza memorizzare
    _LINKS[key] = (link, time.time())
    return link


async def site_push(cfg: dict, payload: dict) -> dict:
    url = cfg["url"].rstrip("/") + "/wp-json/dfnp/v1/update"
    async with httpx.AsyncClient(timeout=10, headers={"User-Agent": UA}) as c:
        r = await c.post(url, json=payload, headers={"X-DFNP-Token": cfg["token"]})
    ok = r.status_code == 200
    detail = "" if ok else f"HTTP {r.status_code}: {r.text[:160]}"
    SITE_STATUS.update(last_push=time.time(), ok=ok, detail=detail, payload=payload)
    return {"ok": ok, "status": r.status_code, "detail": detail}


async def site_loop():
    while True:
        try:
            cfg = load_settings()["site"]
            if cfg.get("enabled") and cfg.get("url") and cfg.get("token"):
                payload = await now_playing_payload(cfg)
                stale = time.time() - _site_last["at"] > (300 if payload.get("on_air") else 1800)
                if payload != _site_last["payload"] or stale:
                    res = await site_push(cfg, payload)
                    if res["ok"]:
                        _site_last.update(payload=payload, at=time.time())
        except Exception as e:
            SITE_STATUS.update(ok=False, detail=str(e)[:200], last_push=time.time())
        await asyncio.sleep(30)


class SiteCfg(BaseModel):
    enabled: Optional[bool] = None
    url: Optional[str] = None
    token: Optional[str] = None
    days: Optional[list] = None
    start: Optional[str] = None
    end: Optional[str] = None


@app.get("/api/site/config")
async def site_config():
    c = load_settings()["site"]
    return {"config": {**{k: v for k, v in c.items() if k != "token"}, "has_token": bool(c.get("token")),
                       "token_hint": _secret_hint(c.get("token", ""))}, "status": SITE_STATUS, "in_hours": in_hours(c)}


@app.post("/api/site/config")
async def site_config_set(body: SiteCfg):
    s = load_settings()
    upd = {k: v for k, v in (body.model_dump() if hasattr(body, "model_dump") else body.dict()).items() if v is not None}
    if "url" in upd and not re.match(r"^https?://[^\s/]+", upd["url"].strip()):
        return JSONResponse(status_code=400, content={"detail": "Indirizzo del sito non valido"})
    for k in ("start", "end"):
        if k in upd and not re.match(r"^\d{1,2}:\d{2}$", upd[k]):
            return JSONResponse(status_code=400, content={"detail": "Orario non valido (HH:MM)"})
    if "token" in upd and not upd["token"].strip():
        upd.pop("token")
    s["site"].update({k: (v.strip() if isinstance(v, str) else v) for k, v in upd.items()})
    save_settings(s)
    _site_last.update(payload=None, at=0.0)          # forza un invio al prossimo giro
    return {"ok": True}


@app.post("/api/site/test")
async def site_test():
    cfg = load_settings()["site"]
    if not (cfg.get("url") and cfg.get("token")):
        return JSONResponse(status_code=400, content={"detail": "Imposta indirizzo del sito e token"})
    try:
        payload = await now_playing_payload(cfg)
        res = await site_push(cfg, payload)
    except Exception as e:
        return JSONResponse(status_code=502, content={"detail": f"Sito non raggiungibile: {str(e)[:160]}"})
    if not res["ok"]:
        return JSONResponse(status_code=502, content={"detail": res["detail"]})
    _site_last.update(payload=payload, at=time.time())
    return {"ok": True, "payload": payload}


@app.on_event("startup")
async def _start_loops():
    asyncio.create_task(brief_scheduler())
    asyncio.create_task(site_loop())
    asyncio.create_task(frontier_loop())


@app.get("/mini")
async def mini_page():
    return FileResponse(STATIC / "mini.html")


@app.get("/manifest.webmanifest")
async def pwa_manifest():
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js")
async def service_worker():   # servito dalla radice: lo scope del service worker è tutto il sito
    return FileResponse(STATIC / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})

app.mount("/static/brief", StaticFiles(directory=BRIEF_DIR), name="brief")   # WAV generati (in RR_DATA_DIR)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
