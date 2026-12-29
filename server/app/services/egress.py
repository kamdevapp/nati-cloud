"""Wyjście yt-dlp na świat: bezpośrednio, przez proxy albo przez WireGuard.

YouTube potrafi zablokować domowy adres IP. Wtedy sam yt-dlp (odsłuch i pobieranie) może wychodzić
innym adresem – reszta serwera zostaje na zwykłym łączu. WireGuard działa w przestrzeni użytkownika
(program wireproxy udostępnia tunel jako SOCKS5 na 127.0.0.1), więc nie wymaga roota ani uprawnień sieciowych.

Gdy wybrane wyjście nie działa, pobieranie kończy się błędem – nigdy nie wraca po cichu na domowy adres."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from ..errors import CodedError

log = logging.getLogger(__name__)

MODES = ("direct", "proxy", "wireguard")
_SCHEMES = {"http": "http", "https": "https", "socks5": "socks5h", "socks5h": "socks5h"}
START_TIMEOUT = 8.0

# Tylko te pola trafiają do konfiguracji tunelu – reszta pliku (np. PostUp z poleceniami albo sekcje
# wireproxy otwierające porty) jest pomijana.
_INTERFACE = {k.lower(): k for k in ("PrivateKey", "Address", "DNS", "MTU")}
_PEER = {k.lower(): k for k in ("PublicKey", "PresharedKey", "AllowedIPs", "Endpoint", "PersistentKeepalive")}
_KEY = re.compile(r"^[A-Za-z0-9+/]{43}=$")


class EgressError(CodedError):
    pass


def parse_proxy(value: str) -> str:
    """Sprawdza adres proxy. socks5 → socks5h: nazwy serwerów też rozwiązuje proxy, nie domowe łącze."""
    try:
        u = urlsplit(value.strip())
        port = u.port
    except ValueError:
        raise EgressError("egress.bad_proxy") from None
    scheme = _SCHEMES.get(u.scheme.lower())
    if (scheme is None or not u.hostname or not port or u.path not in ("", "/") or u.query or u.fragment
            or re.search(r"\s", value.strip())):
        raise EgressError("egress.bad_proxy")
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    auth = ""
    if u.username:
        auth = quote(unquote(u.username), safe="") + ":" + quote(unquote(u.password or ""), safe="") + "@"
    return f"{scheme}://{auth}{host}:{port}"


def public_proxy(url: str | None) -> str | None:
    """Adres proxy bez loginu i hasła – tylko taki widzi aplikacja."""
    if not url:
        return None
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc.rpartition('@')[2]}"


def parse_wireguard(text: str) -> tuple[str, str]:
    """Czysta konfiguracja (tylko znane pola) i adres serwera z pliku .conf."""
    section, out, seen = None, {"interface": [], "peer": []}, {}
    for raw in text.lstrip("\ufeff").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("["):
            section = line.strip("[]").strip().lower()
            if section in seen.get("sections", []) or section not in out:
                raise EgressError("egress.bad_wireguard")  # kilka serwerów w pliku albo obca sekcja
            seen.setdefault("sections", []).append(section)
            continue
        key, sep, value = (p.strip() for p in line.partition("="))
        name = (_INTERFACE if section == "interface" else _PEER if section == "peer" else {}).get(key.lower())
        if sep and name and value:
            seen[name] = value
            out[section].append(f"{name} = {value}")
    try:
        if not (_KEY.match(seen["PrivateKey"]) and _KEY.match(seen["PublicKey"])):
            raise ValueError
        for a in seen["Address"].split(","):
            ipaddress.ip_interface(a.strip())
        host, _, port = seen["Endpoint"].rpartition(":")
        if not host or not 0 < int(port) < 65536:
            raise ValueError
    except (KeyError, ValueError):
        raise EgressError("egress.bad_wireguard") from None
    if "DNS" not in seen:  # bez DNS wireproxy pytałby domowego łącza
        out["interface"].append("DNS = 1.1.1.1")
    conf = "\n".join(["[Interface]", *out["interface"], "", "[Peer]", *out["peer"], ""])
    return conf, seen["Endpoint"]


def _write_secret(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Egress:
    def __init__(self, folder: Path, binary: str | None = None):
        self.folder = folder
        self.binary = binary or shutil.which("wireproxy")
        self.mode = "direct"
        self.proxy: str | None = None
        self.endpoint: str | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._port = 0
        self._lock = asyncio.Lock()
        self._load()

    # ---------------------------------------------------------------- ustawienia

    @property
    def _file(self) -> Path:
        return self.folder / "egress.json"

    @property
    def _wg_file(self) -> Path:
        return self.folder / "wireguard.conf"

    @property
    def has_wireguard(self) -> bool:
        return self._wg_file.is_file()

    def _load(self) -> None:
        try:
            data = json.loads(self._file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            # Nie wiadomo, co było ustawione – lepiej błąd niż ciche wyjście domowym adresem.
            log.error("Nieczytelne ustawienia wyjścia yt-dlp: %s", type(e).__name__)
            self.mode = "proxy"
            return
        self.mode = data.get("mode") if data.get("mode") in MODES else "direct"
        self.proxy = data.get("proxy")
        self.endpoint = data.get("endpoint")

    def _save(self) -> None:
        _write_secret(self._file, json.dumps({"mode": self.mode, "proxy": self.proxy, "endpoint": self.endpoint}))

    async def set_mode(self, mode: str, proxy: str | None = None) -> None:
        """[proxy] == None – zostaje zapisany wcześniej adres."""
        new = parse_proxy(proxy) if proxy else self.proxy
        if mode == "proxy" and not new:
            raise EgressError("egress.bad_proxy")
        if mode == "wireguard":
            self._need_wireguard()
        async with self._lock:
            self.mode, self.proxy = mode, new
            self._save()
            await self._stop()

    async def set_wireguard(self, text: str) -> None:
        conf, endpoint = parse_wireguard(text)
        if self.binary is None:
            raise EgressError("egress.no_wireproxy")
        async with self._lock:
            _write_secret(self._wg_file, conf)
            self.mode, self.endpoint = "wireguard", endpoint
            self._save()
            await self._stop()

    async def clear(self) -> None:
        """Połączenie bezpośrednie; adres proxy i klucze znikają z dysku."""
        async with self._lock:
            await self._stop()
            self.mode, self.proxy, self.endpoint = "direct", None, None
            for f in (self._file, self._wg_file, self.folder / "wireproxy.conf"):
                f.unlink(missing_ok=True)

    def as_dict(self) -> dict:
        return {"mode": self.mode, "proxy": public_proxy(self.proxy), "has_wireguard": self.has_wireguard,
                "endpoint": self.endpoint, "wireguard_available": self.binary is not None}

    def _need_wireguard(self) -> None:
        if self.binary is None:
            raise EgressError("egress.no_wireproxy")
        if not self.has_wireguard:
            raise EgressError("egress.bad_wireguard")

    # ---------------------------------------------------------------- działanie

    async def url(self) -> str | None:
        """Adres proxy dla yt-dlp (None – bezpośrednio). WireGuard jest uruchamiany przy pierwszym użyciu."""
        if self.mode == "direct":
            return None
        if self.mode == "proxy":
            if not self.proxy:
                raise EgressError("egress.unreachable", status=502)
            return self.proxy
        async with self._lock:
            if self._proc is None or self._proc.returncode is not None:
                await self._start()
            return f"socks5h://127.0.0.1:{self._port}"

    async def _start(self) -> None:
        self._need_wireguard()
        self._port = _free_port()
        conf = self.folder / "wireproxy.conf"
        _write_secret(conf, f"{self._wg_file.read_text(encoding='utf-8')}\n[Socks5]\n"
                            f"BindAddress = 127.0.0.1:{self._port}\n")
        self._proc = await asyncio.create_subprocess_exec(
            self.binary, "-s", "-c", str(conf),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        end = asyncio.get_running_loop().time() + START_TIMEOUT
        while asyncio.get_running_loop().time() < end and self._proc.returncode is None:
            try:
                _, w = await asyncio.open_connection("127.0.0.1", self._port)
                w.close()
                log.info("Tunel WireGuard dla yt-dlp uruchomiony")
                return
            except OSError:
                await asyncio.sleep(0.1)
        await self._stop()
        raise EgressError("egress.unreachable", status=502)

    async def _stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.returncode is not None:
            return
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 3)
        except TimeoutError:
            proc.kill()
            await proc.wait()

    async def stop(self) -> None:
        async with self._lock:
            await self._stop()
