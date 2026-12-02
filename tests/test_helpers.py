import array
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_freq_parsing(app_module):
    assert app_module.freq_khz("92.55MHz") == 92550
    assert app_module.freq_khz("104,5 MHz") == 104500
    assert app_module.freq_khz("Radio Deejay") is None


def test_resample_keeps_duration(app_module):
    src = array.array("h", [0, 1000, -1000, 500] * 2205).tobytes()   # 0.4 s @ 22050 Hz
    out = app_module.resample_pcm16(src, 22050, 24000)
    assert abs(len(out) / 2 / 24000 - len(src) / 2 / 22050) < 0.001
    assert app_module.resample_pcm16(src, 24000, 24000) == src


def test_chunks_respect_word_limit(app_module):
    text = " ".join(f"Frase numero {i}." for i in range(100))
    chunks = app_module._chunks(text, max_words=40)
    assert len(chunks) > 1
    assert all(len(c.split()) <= 43 for c in chunks)
    assert " ".join(chunks).split() == text.split()


def test_split_segments(app_module):
    segs = app_module.split_segments("**Buongiorno** [STACCO] Notizie [stacco]  ")
    assert segs == ["Buongiorno", "Notizie"]


def test_stings_are_pcm16(app_module):
    sr = app_module.SR
    for kind in ("bell", "swoosh"):
        pcm = app_module.sting_pcm(kind)
        assert len(pcm) % 2 == 0 and 0.5 * sr * 2 < len(pcm) < 1.0 * sr * 2
    assert app_module.sting_pcm("none") == b""


def test_config_file_overrides_env(app_module, data_dir):
    assert app_module.load_config()["ip"] == "192.0.2.10"
    app_module.save_config(ip="192.0.2.20", pin="4321")
    cfg = app_module.load_config()
    assert (cfg["ip"], cfg["pin"]) == ("192.0.2.20", "4321")
    assert json.loads((data_dir / "config.json").read_text())["ip"] == "192.0.2.20"


def test_settings_defaults_are_neutral(app_module):
    s = app_module.load_settings()
    assert s["site"]["url"] == "" and s["site"]["token"] == ""
    assert s["brief"]["listener"] == "" and s["brief"]["ical"] == ""


def test_versions_are_aligned(app_module):
    v = app_module.VERSION
    manifest = json.loads((ROOT / "chrome-extension/manifest.json").read_text())
    assert manifest["version"] == v
    help_html = (ROOT / "static/help.html").read_text()
    assert re.search(rf'id="ver">v{re.escape(v)} ', help_html)
    assert f'id="appVer">v{v}<' in (ROOT / "static/index.html").read_text()
