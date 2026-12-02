import asyncio

import httpx
from fastapi.testclient import TestClient


def client(app_module):
    return TestClient(app_module.app)   # no context manager: background loops are not started


def test_version(app_module):
    r = client(app_module).get("/api/version")
    assert r.status_code == 200 and r.json()["version"] == app_module.VERSION


def test_pages_and_pwa(app_module):
    c = client(app_module)
    for path in ("/", "/mini", "/help"):
        assert c.get(path).status_code == 200
    m = c.get("/manifest.webmanifest")
    assert m.headers["content-type"].startswith("application/manifest+json")
    assert {i["sizes"] for i in m.json()["icons"]} >= {"192x192", "512x512"}
    for icon in m.json()["icons"]:
        assert c.get(icon["src"]).status_code == 200
    sw = c.get("/sw.js")
    assert sw.status_code == 200 and "javascript" in sw.headers["content-type"]


def test_secrets_are_masked(app_module):
    app_module.save_settings({"brief": {"ical": "https://cal.example/private-abcdef123456.ics"},
                              "site": {"url": "https://example.com", "token": "x" * 12 + "987654"}})
    c = client(app_module)
    site = c.get("/api/site/config").json()["config"]
    assert "token" not in site and site["token_hint"] == "…987654"
    brief = c.get("/api/brief/config").json()["config"]
    assert "ical" not in brief and brief["has_ical"] is True


def fsapi_ok(value_xml: str) -> bytes:
    return f"<fsapiResponse><status>FS_OK</status><value>{value_xml}</value></fsapiResponse>".encode()


def test_radio_get_parses_fsapi(app_module):
    seen = []

    def handler(req: httpx.Request):
        seen.append(req.url)
        if req.url.path.endswith("netRemote.sys.audio.volume"):
            return httpx.Response(200, content=fsapi_ok("<u8>12</u8>"))
        return httpx.Response(200, content=fsapi_ok("<c8_array>Kitchen</c8_array>"))

    radio = app_module.Radio()
    radio.ip, radio.pin = "192.0.2.10", "1234"
    radio.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert asyncio.run(radio.get("netRemote.sys.audio.volume")) == 12
    assert asyncio.run(radio.get("netRemote.sys.info.friendlyName")) == "Kitchen"
    assert seen[0].params["pin"] == "1234"


def test_radio_error_status(app_module):
    radio = app_module.Radio()
    radio.ip = "192.0.2.10"
    radio.client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, content=b"<fsapiResponse><status>FS_NODE_BLOCKED</status></fsapiResponse>")))
    try:
        asyncio.run(radio.get("netRemote.sys.mode"))
    except app_module.FsapiError as e:
        assert "FS_NODE_BLOCKED" in str(e)
    else:
        raise AssertionError("expected FsapiError")
