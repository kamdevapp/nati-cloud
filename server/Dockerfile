FROM node:22-trixie-slim AS node

FROM python:3.13-slim-trixie

# ffmpeg: transkodowanie i pobieranie
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Node 22: silnik JS wymagany przez yt-dlp dla YouTube (w Debianie jest 20 – za stary dla yt-dlp)
COPY --from=node /usr/local/bin/node /usr/local/bin/node

# wireproxy (ISC): WireGuard w przestrzeni użytkownika – wyjście yt-dlp innym adresem IP
ARG WIREPROXY=1.1.3
RUN python - "$WIREPROXY" "$(dpkg --print-architecture)" <<'PY'
import hashlib, io, sys, tarfile, urllib.request
version, arch = sys.argv[1:]
name, digest = {
    "amd64": ("amd64", "e88c1d090740373fc606c1bafd81d9a5eadc642cce5667616e20e9d7a444f51c"),
    "arm64": ("arm64", "370e00bd2167960d1ecd1c3c1439715bbaa94a0a110a2040468670c9af6021b6"),
    "armhf": ("arm", "19bbc5571f8f7a00e35f6f0d653201f25de2ce1a25659e4a45fb9e00929c954c"),
}[arch]
url = f"https://github.com/windtf/wireproxy/releases/download/v{version}/wireproxy_linux_{name}.tar.gz"
data = urllib.request.urlopen(url, timeout=60).read()
assert hashlib.sha256(data).hexdigest() == digest, "wireproxy: zła suma kontrolna"
with tarfile.open(fileobj=io.BytesIO(data)) as tar:
    binary = tar.extractfile("wireproxy").read()
with open("/usr/local/bin/wireproxy", "wb") as f:
    f.write(binary)
PY
RUN chmod 755 /usr/local/bin/wireproxy && wireproxy --version && node --version

WORKDIR /srv/nati
COPY pyproject.toml ./
COPY app ./app
RUN pip install --no-cache-dir .

RUN useradd --create-home --uid 1000 nati && mkdir -p /data && chown nati /data
USER nati

ENV NATI_DATA_DIR=/data \
    NATI_MUSIC_DIRS=/music \
    PYTHONUNBUFFERED=1

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/info')"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
