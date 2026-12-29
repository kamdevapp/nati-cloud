"""Wyjście yt-dlp przez proxy / WireGuard i wspólna ochrona przed blokadą YouTube."""

import asyncio
import os
import stat
import sys
from pathlib import Path

import pytest

from app.services import egress as eg
from app.services.egress import Egress, EgressError, parse_proxy, parse_wireguard, public_proxy
from app.services.ytdlp import YtDlp, YtDlpError

KEY = "A" * 43 + "="
CONF = f"""[Interface]
# komentarz
PrivateKey = {KEY}
Address = 10.2.0.2/32, fd00::2/128
DNS = 10.2.0.1
PostUp = rm -rf /

[Peer]
PublicKey = {KEY}
AllowedIPs = 0.0.0.0/0, ::/0
Endpoint = 192.0.2.1:51820
"""


@pytest.fixture
def wireproxy(tmp_path) -> str:
    """Udawany wireproxy: otwiera port z konfiguracji i czeka."""
    f = tmp_path / "wireproxy"
    f.write_text(f"""#!{sys.executable}
import re, socket, sys, time
port = int(re.search(r"BindAddress = 127.0.0.1:(\\d+)", open(sys.argv[-1]).read())[1])
s = socket.create_server(("127.0.0.1", port))
time.sleep(60)
""")
    f.chmod(0o755)
    return str(f)


def test_parse_proxy():
    assert parse_proxy("socks5://host:1080") == "socks5h://host:1080"  # nazwy rozwiązuje proxy
    assert parse_proxy(" http://ala:t@jne@10.0.0.1:3128/ ") == "http://ala:t%40jne@10.0.0.1:3128"
    assert public_proxy("http://ala:tajne@h:1") == "http://h:1"
    for bad in ("", "host:1080", "ftp://h:1", "socks5://h", "http://h:99999", "http://h:1/x", "http://a b:1"):
        with pytest.raises(EgressError):
            parse_proxy(bad)


def test_parse_wireguard_keeps_only_known_fields():
    conf, endpoint = parse_wireguard(CONF)
    assert endpoint == "192.0.2.1:51820"
    assert "PostUp" not in conf and "komentarz" not in conf and f"PrivateKey = {KEY}" in conf
    assert "DNS = 1.1.1.1" in parse_wireguard(CONF.replace("DNS = 10.2.0.1\n", ""))[0]
    for bad in ("", "hello", CONF.replace(KEY, "zły", 1), CONF + "\n[Peer]\n", CONF + "\n[Socks5]\nBindAddress = 0.0.0.0:1\n",
                CONF.replace(":51820", "")):
        with pytest.raises(EgressError):
            parse_wireguard(bad)


@pytest.mark.skipif(sys.platform == "win32", reason="wireproxy jest tylko w chmurze na Dockera; atrapa to skrypt z #!")
def test_wireguard_process_and_restart(tmp_path, wireproxy):
    async def run():
        e = Egress(tmp_path / "egress", wireproxy)
        assert await e.url() is None
        await e.set_wireguard(CONF)
        first = await e.url()
        assert first.startswith("socks5h://127.0.0.1:") and await e.url() == first
        e._proc.kill()
        await e._proc.wait()
        assert (await e.url()).startswith("socks5h://127.0.0.1:")  # padł – wstaje sam
        for f in (tmp_path / "egress").iterdir():
            assert stat.S_IMODE(f.stat().st_mode) == 0o600, f
        proc = e._proc
        await e.stop()
        assert proc.returncode is not None
        assert Egress(tmp_path / "egress", wireproxy).mode == "wireguard"  # zapamiętane
        await e.clear()
        assert not list((tmp_path / "egress").iterdir())
    asyncio.run(run())


def test_never_falls_back_to_home_address(tmp_path, monkeypatch):
    monkeypatch.setattr(eg, "START_TIMEOUT", 0.5)
    started = []

    async def spy(*a, **k):
        started.append(a)
        raise AssertionError("yt-dlp nie może ruszyć bez tunelu")

    async def run():
        # Program, który od razu kończy się błędem (Python dostaje ścieżkę zamiast kodu) – też na Windowsie.
        e = Egress(tmp_path / "egress", sys.executable)
        await e.set_wireguard(CONF)
        y = YtDlp(tmp_path / "tools")
        y.egress = e
        with pytest.raises(YtDlpError) as err:
            await y.check("abc")
        assert err.value.code == "egress.unreachable" and not err.value.blocked
        # Uszkodzony plik ustawień – też błąd, a nie ciche wyjście bezpośrednio.
        (tmp_path / "egress" / "egress.json").write_text("{")
        with pytest.raises(EgressError):
            await Egress(tmp_path / "egress").url()
    asyncio.run(run())


def test_ytdlp_gets_proxy_in_environment_only(tmp_path, monkeypatch):
    seen = {}

    class Proc:
        returncode = 1

        def __init__(self, err):
            self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
            self.stdout.feed_eof()
            self.stderr.feed_data(err)
            self.stderr.feed_eof()

        async def wait(self):
            return 1

    async def run():
        async def fake(*args, env, **_):
            seen.update(args=args, env=env)
            return Proc(err)

        monkeypatch.setenv("NO_PROXY", "youtube.com")
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
        y = YtDlp(tmp_path / "tools")
        y.egress = Egress(tmp_path / "egress")
        await y.egress.set_mode("proxy", "socks5://ala:sekret@h:1080")
        for err, code in ((b"ERROR: Unable to connect to proxy", "egress.unreachable"),
                          (b"ERROR: [youtube] x: Sign in to confirm you're not a bot", "ytdlp.blocked"),
                          (b"ERROR: Geo. You might want to use a VPN or a proxy server (with --proxy)", "ytdlp.error")):
            with pytest.raises(YtDlpError) as e:
                await y.check("abc")
            assert e.value.code == code
        assert seen["env"]["https_proxy"] == "socks5h://ala:sekret@h:1080" and "NO_PROXY" not in seen["env"]
        assert not any("sekret" in str(a) for a in seen["args"])
        with pytest.raises(YtDlpError):
            await y.version()  # bez internetu – bez proxy
        assert "https_proxy" not in seen["env"] or seen["env"]["https_proxy"] == os.environ.get("https_proxy")
    asyncio.run(run())


def test_api_hides_secrets_and_is_admin_only(app_client, admin, wireproxy):
    y = app_client.app.state.downloads.ytdlp
    y.egress.binary = wireproxy
    y.on_blocked("abcdefghijk")
    assert app_client.get("/api/online/egress").status_code == 401
    res = app_client.put("/api/online/egress", json={"mode": "proxy", "proxy": "http://ala:sekret@h:3128"}, headers=admin)
    assert res.status_code == 200 and res.json()["proxy"] == "http://h:3128" and "sekret" not in res.text
    assert not y.blocked  # nowe wyjście – blokada dotyczyła starego adresu
    res = app_client.put("/api/online/egress/wireguard", files={"file": ("x.conf", CONF.encode())}, headers=admin)
    assert res.json() == {"mode": "wireguard", "proxy": "http://h:3128", "has_wireguard": True,
                          "endpoint": "192.0.2.1:51820", "wireguard_available": True}
    assert KEY not in app_client.get("/api/online/egress", headers=admin).text
    # Przełączanie bez ponownego podawania adresu i pliku.
    for mode in ("proxy", "wireguard", "direct"):
        assert app_client.put("/api/online/egress", json={"mode": mode}, headers=admin).json()["mode"] == mode
    bad = app_client.put("/api/online/egress/wireguard", files={"file": ("x.conf", b"hello")}, headers=admin)
    assert bad.status_code == 422 and bad.json()["code"] == "egress.bad_wireguard"
    assert app_client.delete("/api/online/egress", headers=admin).json()["has_wireguard"] is False
    y.egress.binary = None
    bad = app_client.put("/api/online/egress/wireguard", files={"file": ("x.conf", CONF.encode())}, headers=admin)
    assert bad.json()["code"] == "egress.no_wireproxy"


def test_egress_needs_admin_role(app_client, admin):
    app_client.post("/api/users", json={"username": "ola", "password": "tajne123"}, headers=admin)
    token = app_client.post("/api/auth/login", json={"username": "ola", "password": "tajne123"}).json()["access_token"]
    ola = {"Authorization": f"Bearer {token}"}
    assert app_client.get("/api/online/egress", headers=ola).status_code == 403
    assert app_client.post("/api/online/egress/check", headers=ola).status_code == 403


def test_check_reports_block_and_resumes(app_client, admin, monkeypatch):
    from app.api import online
    y = app_client.app.state.downloads.ytdlp
    checked = []

    async def ip(proxy):
        return "198.51.100.7" if proxy else "203.0.113.5"

    async def check(video_id):
        checked.append(video_id)
        if len(checked) == 1:
            raise YtDlpError("ytdlp.blocked", blocked=True)

    monkeypatch.setattr(online, "_public_ip", ip)
    monkeypatch.setattr(y, "check", check)
    app_client.put("/api/online/egress", json={"mode": "proxy", "proxy": "http://h:3128"}, headers=admin)
    y.on_blocked("abcdefghijk")
    first = app_client.post("/api/online/egress/check", headers=admin).json()
    assert first["youtube"] == "blocked" and first["ip"] != first["home_ip"] and y.blocked
    second = app_client.post("/api/online/egress/check", headers=admin).json()
    assert second["youtube"] == "ok" and not y.blocked
    assert checked == ["abcdefghijk"] * 2  # sprawdza utwór, który był zablokowany


# ---------------------------------------------------------------- blokada wspólna dla odsłuchu i pobierania

class BlockedYtDlp(YtDlp):
    def __init__(self):
        super().__init__(Path("/nonexistent"))
        self.calls = []

    async def fetch_audio(self, url, workdir, on_info, fmt=None, cookies=False):
        self.calls.append((url, cookies))
        if not cookies and "soundcloud" not in url:
            raise YtDlpError("ytdlp.blocked", blocked=True)
        workdir.mkdir(parents=True, exist_ok=True)
        (workdir / "audio.webm").write_bytes(b"x" * 100)
        on_info("webm", 100)


def test_preview_stops_asking_after_block(app_client, admin):
    y = BlockedYtDlp()
    app_client.app.state.preview.ytdlp = app_client.app.state.downloads.ytdlp = y
    for vid in ("aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"):
        res = app_client.get(f"/api/online/preview/{vid}", headers=admin)
        assert res.status_code == 502 and res.json()["code"] == "ytdlp.blocked"
    assert len(y.calls) == 1  # YouTube zapytany tylko raz
    assert app_client.get("/api/online/status", headers=admin).json()["blocked_until"]
    # Inne serwisy grają dalej.
    ok = app_client.get("/api/online/preview-url", params={"url": "https://soundcloud.com/a/b"}, headers=admin)
    assert ok.status_code == 200
    app_client.post("/api/online/downloads/resume", headers=admin)
    app_client.get("/api/online/preview/ccccccccccc", headers=admin)
    assert len(y.calls) == 3


def test_preview_uses_cookies(app_client, admin, tmp_path):
    y = BlockedYtDlp()
    y.cookies_file = tmp_path / "c.txt"
    y.cookies_file.write_text("x")
    app_client.app.state.preview.ytdlp = app_client.app.state.downloads.ytdlp = y
    assert app_client.get("/api/online/preview/aaaaaaaaaaa", headers=admin).content == b"x" * 100
    assert [c for _, c in y.calls] == [False, True] and not y.blocked
