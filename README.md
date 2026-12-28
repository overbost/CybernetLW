# CybernetLW — Cybermap Live Wallpaper

A real-time, cyberpunk world-map wallpaper for **Noctalia** — also available
as an authenticated **web view / Docker image** for CasaOS or any browser.
Every TCP connection made by your machine is drawn as a glowing arc with
animated data packets: cyan for inbound traffic, amber for outbound traffic,
resolved to a city entirely offline.

Jump to the [Docker / CasaOS web mode](#docker--casaos-web-mode) for the
browser edition (image archives, host-network Compose/CasaOS YAML, port
configuration and offline GeoIP setup).

![Cybermap live wallpaper — demo mode preview](docs/preview.jpg)

*Demo mode preview at 1920×1080 with the default `netrunner` palette.*

## What it does

CybernetLW is a native Noctalia plugin made of two parts: a headless service
that runs a Python telemetry and rendering companion, and a click-through
layer-shell surface that displays its frames full screen behind your windows,
bar and dock.

- **Live connection map** — arcs and packets grow from your home node to every
  public peer your PC talks to, with ripples on arrival. Inbound traffic uses
  the signal colour (`#00f0ff`), outbound uses the amber accent (`#fcee0a`).
- **Signal feed** — a paced ticker of recent transfers with time, direction,
  size, process name and resolved city (or raw IP when GeoIP is unavailable).
- **HUD** — live RX/TX rates with mini sparklines, session totals, active
  peer/socket counters, a 60-second dual throughput graph, clock, date and
  uplink status.
- **World map** — Natural Earth 110m coastlines and borders, graticule, a
  sweeping scan beam, radar around the home node, subtle CRT scanlines,
  vignette and grain.
- **Day / night terminator** — the map is shaded live from the current solar
  position: the sunlit side gets a warm wash, the night side darkens behind a
  glowing terminator, the sun and moon mark the subsolar and anti-solar
  points, and the HUD shows whether your home node is currently in daylight
  or night.
- **Three palettes and motion levels** — `netrunner`, `synthwave` and `ghost`;
  `calm`, `normal` or `hyper` motion.
- **Demo mode** — deterministic, dense synthetic global traffic (~5 events/s
  with bursts, simulated rates up to ~20 MB/s) for previews and screenshots.
- **Browser / Docker mode** — the same renderer and telemetry served over an
  authenticated HTTP page with adaptive MJPEG streaming that re-renders at the
  exact browser viewport size (desktop, portrait phone, ultrawide), packaged
  as a CasaOS-ready Docker image.
- **Private by design** — no root, no packet capture, no online lookups, no
  telemetry. Everything stays on your machine.

## How it works

```
Noctalia
 ├─ [[service]] stream   → service.luau → scripts/launch.sh → cybermap_stream.py
 │      writes config.json, supervises the renderer (watchdog), stops it on disable
 └─ [[layer]] wallpaper  → layer.luau   → ui.pixelStream over a Unix socket
```

1. The **service** reads the plugin settings, writes `config.json`, launches
   the Python companion through `noctalia/scripts/launch.sh` and restarts it whenever
   the settings change.
2. The **layer** is a full-screen layer-shell surface on the `bottom` layer
   (`click_through = true`, `keyboard = "none"`, `exclusive_zone = -1`). It
   sits above static wallpapers — including Noctalia's built-in wallpaper or
   `mpvpaper` — and below normal windows, the bar and the dock, so desktop
   clicks pass straight through.
3. The **renderer** paints each frame with cairo into an ARGB32 surface whose
   red and blue channels are swapped at colour-set time, so the raw memory
   buffer is already RGBA. Frames are streamed to Noctalia using its
   `ui.pixelStream` protocol: an `AF_UNIX` + `SOCK_SEQPACKET` socket with mode
   `0600`, `SO_PEERCRED` UID checks, `HELLO`/`REQUEST` handshake, a sealed
   `memfd` shared buffer and `FRAME` notifications. When no client is
   connected the renderer skips drawing entirely.

### Where the data comes from

- **Per-socket counters** — `ss -tinpH state established` reports
  `bytes_sent` and `bytes_received` for every established TCP socket, along
  with the owning process. Differences between consecutive polls (default
  every 0.75 s) become `in`/`out` events with size, peer IP and process name.
- **Fallback** — if `ss` is unavailable, aggregate interface counters from
  `/proc/net/dev` still drive the RX/TX rates and totals.
- **Filtering** — loopback, RFC1918 private, link-local, CGNAT, multicast and
  unspecified peers are ignored: only public remote endpoints produce arcs and
  feed entries.
- **Offline geolocation** — public IPs are resolved locally with the free
  DB-IP City Lite database (MMDB, read through the vendored `maxminddb`
  package, with an in-memory cache). If the database is missing the wallpaper
  keeps working, shows `GEO: OFFLINE` and lists raw IPs in the feed. The Docker
  and CasaOS Compose files set `CYBERMAP_FETCH_GEOIP=1` to download the
  database automatically on first start (see
  [GeoIP in Docker / CasaOS](#geoip-in-docker--casaos)).

## Requirements

- Noctalia with plugin API 50 (tested on Noctalia 5.7.0), a Wayland
  compositor supporting layer-shell `bottom` layers, click-through and
  `exclusive_zone = -1`.
- Python 3.10+ with:
  - **pycairo** (`python3-cairo` / `python3-cairo` / `python-cairo`)
  - **numpy**
  - **Pillow**
- `ss` from `iproute2`, `curl` (to download the GeoIP database), `flock` from
  `util-linux` (optional, serialises launches).
- The `maxminddb` reader is vendored in `vendor/`; fonts (Chakra Petch and
  Share Tech Mono) are bundled in `assets/fonts/` with their OFL licences.

Debian/Ubuntu example:

```bash
sudo apt install python3-cairo python3-numpy python3-pil iproute2 curl
```

## Installation

```bash
git clone https://github.com/overbost/CybernetLW.git
cd CybernetLW
bash noctalia/scripts/install.sh
```

The installer:

1. checks the dependencies;
2. links `~/.local/share/noctalia/plugins/cybermap` to the `noctalia/` plugin
   tree (or updates the existing symlink);
3. downloads the **DB-IP City Lite** database (~125 MB uncompressed) into
   `~/.local/state/noctalia/plugins/data/xkill/cybermap/geoip/dbip-city-lite.mmdb`
   (skip with `--no-geoip`);
4. runs `noctalia plugins lint` and enables the plugin with
   `noctalia msg plugins enable xkill/cybermap` (skip with `--no-enable`).

The plugin then appears under *Noctalia → Settings → Plugins → Cybermap Live
Wallpaper*. No root privileges or compositor configuration changes are needed.

### Updating the GeoIP database

DB-IP publishes a fresh archive every month. Remove the old file, re-run the
script and restart the renderer (any settings change, or disable/re-enable the
plugin):

```bash
rm -f ~/.local/state/noctalia/plugins/data/xkill/cybermap/geoip/dbip-city-lite.mmdb
bash noctalia/scripts/fetch-geoip.sh
```

### Uninstalling

```bash
bash noctalia/scripts/uninstall.sh          # disable, stop, remove the plugin symlink
bash noctalia/scripts/uninstall.sh --purge  # also delete logs, data and the GeoIP database
```

## Docker / CasaOS web mode

The repository ships two independent release lines:

| Release | Tag pattern | Artifacts |
|---------|-------------|-----------|
| Noctalia plugin | `noctalia-vX.Y.Z` | GitHub Release with `cybermap-noctalia-X.Y.Z.zip` (from `noctalia/`) |
| Docker / CasaOS | `docker-vX.Y.Z` | Multi-arch (amd64 + arm64) image `ghcr.io/overbost/cybernetlw:X.Y.Z` and `:latest`, GitHub Release with `docker-compose.yml` and Portainer-importable image archives `cybernetlw-docker-amd64-X.Y.Z.tar.gz` / `cybernetlw-docker-arm64-X.Y.Z.tar.gz` (from `docker/`) |

Release-specific files are kept in separate directories: **`noctalia/`** is
the Noctalia plugin tree (manifest, service, layer, translations, install and
launcher scripts) and **`docker/`** is the Docker/CasaOS tree (Dockerfile,
compose with `x-casaos`, entrypoint, web launcher, `.env.example`, icon). The
`cybermap/` Python package, `assets/`, `vendor/` and `tests/` are shared.

The web mode reuses the same renderer, palettes, day/night terminator, demo
mode, signal feed and HUD as the Noctalia wallpaper. It adds:

- HTTP Basic Auth on `/`, `/stream.mjpg`, `/snapshot.jpg` (only `/healthz` is
  public, for Docker health checks).
- A responsive full-viewport page that measures the browser window (up to a
  capped DPR), debounces resizes and reconnects the MJPEG stream at the new
  aspect ratio. The server renders natively at that size with portrait/square
  stacked HUD layouts and an ultrawide map, clamped by `MAX_WIDTH` and
  `MAX_PIXELS`; identical sizes share one renderer and idle streams are freed.
- Configurable telemetry: the Compose files use `network_mode: host` with
  `CYBERMAP_DEMO_MODE=0` so the container sees all connections of the server
  host (`DEMO_MODE=1` enables synthetic demo traffic instead).
- Configurable listen port in host-network mode via `CYBERMAP_WEB_PORT`
  (change it when `8080` is already in use on the host).
- Offline GeoIP in the container: `CYBERMAP_FETCH_GEOIP=1` (default in the
  bundled Compose/CasaOS files) downloads DB-IP City Lite into the persistent
  `/data` volume on first start, so live connections resolve to city names.

### CasaOS

CasaOS importa **file Compose `.yml`/`.yaml`**, non Dockerfile. Il file pronto
da importare è [`docker/casaos/cybermap.yml`](docker/casaos/cybermap.yml):

1. Carica l'immagine locale (Portainer → *Images → Import* con l'archivio
   `cybernetlw-docker-amd64-0.2.0.tar.gz` o `arm64`, oppure
   `docker load -i ...`), che crea i tag
   `ghcr.io/overbost/cybernetlw:latest` e `:0.2.0`.
2. Apri *CasaOS → App Store → + (Install a custom app) → Import* e carica
   `docker/casaos/cybermap.yml`.
3. Il file usa `network_mode: host` per vedere tutto il traffico del server
   (`CYBERMAP_DEMO_MODE: "0"`): **non** contiene `ports:`, perché in host mode
   la porta si configura con `CYBERMAP_WEB_PORT`. Il default è `8080`; se è
   già occupata sulla macchina cambia `CYBERMAP_WEB_PORT` (es. `"18080"`) e
   allinea `port_map` in `x-casaos` allo stesso valore. L'immagine supporta già
   `CYBERMAP_WEB_PORT` e l'healthcheck segue quel valore.
4. Prima di installare cambia `CYBERMAP_PASSWORD` (default `changeme`) e,
   se vuoi, `HOME_LABEL`, `HOME_LAT`, `HOME_LON`, `TZ`, `PUID`, `PGID`.
   `CYBERMAP_FETCH_GEOIP` è già `"1"`: al primo avvio scarica il database
   GeoIP in `/data/geoip` (persistente nel volume `cybermap-data`); dettagli
   nella sezione [GeoIP in Docker / CasaOS](#geoip-in-docker--casaos).
5. Installa e apri `http://<IP-del-server>:<CYBERMAP_WEB_PORT>`. Al primo avvio
   con `FETCH_GEOIP=1` attendi qualche secondo in più per il download del
   database GeoIP (controlla `docker logs cybermap`).

`docker/casaos/Dockerfile` è la variante CasaOS **completamente autonoma**
(nessun file esterno: l'entrypoint è incorporato nel Dockerfile) ed è quella
usata dagli archivi immagine della release:

- supporta `PUID`, `PGID` e `TZ`; prepara `/data` e corregge i permessi per i
  bind mount tipo `/DATA/AppData/cybermap/data:/data`, poi esegue il server
  come utente non-root `cybermap`;
- include `tzdata`, healthcheck sulla porta configurata e tutte le variabili
  del compose.

Per costruire l'immagine dalla radice del repository (il tag `:latest` è quello
usato da `docker/casaos/cybermap.yml`):

```bash
docker build -f docker/casaos/Dockerfile -t ghcr.io/overbost/cybernetlw:latest .
```

In alternativa, con bind mount tipico CasaOS e `network_mode: host`:

```bash
docker run -d --name cybermap --restart unless-stopped \
  --network host \
  -e PUID=1000 -e PGID=1000 -e TZ=Europe/Rome \
  -e CYBERMAP_WEB_PORT=18080 \
  -e CYBERMAP_USER=admin -e CYBERMAP_PASSWORD='change-this-password' \
  -e CYBERMAP_DEMO_MODE=0 \
  -e CYBERMAP_FETCH_GEOIP=1 \
  -v /DATA/AppData/cybermap/data:/data \
  ghcr.io/overbost/cybernetlw:latest
```

### Docker Compose / Docker CLI

```bash
cp docker/.env.example docker/.env
# edit CYBERMAP_USER, CYBERMAP_PASSWORD and CYBERMAP_WEB_PORT in docker/.env
docker compose -f docker/docker-compose.yml up -d
```

`docker/docker-compose.yml` also uses `network_mode: host` so the map sees all
host connections; the port is `CYBERMAP_WEB_PORT` (default `8080`). Set
`DEMO_MODE=1` in `docker/.env` for synthetic demo traffic.

Or without compose:

```bash
docker run -d --name cybermap --restart unless-stopped \
  --network host \
  -e CYBERMAP_WEB_PORT=18080 \
  -e CYBERMAP_USER=admin \
  -e CYBERMAP_PASSWORD='change-this-password' \
  -e CYBERMAP_DEMO_MODE=0 \
  -e CYBERMAP_FETCH_GEOIP=1 \
  -e CYBERMAP_HOME_LABEL='FRANKFURT // DE' \
  -e CYBERMAP_HOME_LAT=50.1109 -e CYBERMAP_HOME_LON=8.6821 \
  -v cybermap-data:/data \
  ghcr.io/overbost/cybernetlw:latest
```

Open `http://<host>:<CYBERMAP_WEB_PORT>/` (default `8080`) and log in with
the configured credentials. The container runs the server as a non-root user;
`/data` is a persistent volume for the offline GeoIP database (`FETCH_GEOIP=1`
is the default in `docker/.env.example` and downloads it on first start) and
other runtime state. A credentials file can be mounted and referenced with
`CYBERMAP_PASSWORD_FILE` instead of putting the password in the environment.

To run the web server locally from a checkout (no Docker):

```bash
CYBERMAP_AUTH=on CYBERMAP_USER=admin CYBERMAP_PASSWORD='change-this-password' \
CYBERMAP_DEMO_MODE=1 CYBERMAP_FPS=15 \
python3 -B docker/scripts/cybermap_web.py --plugin-dir . --data-dir /tmp/cybermap --port 8080
```

The listening port is configurable with `--port N` or `CYBERMAP_WEB_PORT=N`
(default `8080`); if the port is already in use the server logs a clear
configuration error and exits with code 2 instead of a traceback. In Docker /
CasaOS host-network mode there is no `ports:` mapping: change
`CYBERMAP_WEB_PORT` in the YAML or `docker/.env` (for example `18080`) and
align `x-casaos.port_map`; the container healthcheck follows
`CYBERMAP_WEB_PORT` automatically.

### GeoIP in Docker / CasaOS

With `CYBERMAP_DEMO_MODE=0` the live map resolves public peer IPs to cities
using the local DB-IP City Lite database at
`/data/geoip/dbip-city-lite.mmdb` inside the container. Without that file the
server logs:

```text
geoip: database not found (...); showing raw IPs only
```

and the HUD/feed show raw IPs (`GEO: OFFLINE`).

**Automatic (default in the bundled files):** `docker/docker-compose.yml`
(`FETCH_GEOIP=1`) and `docker/casaos/cybermap.yml`
(`CYBERMAP_FETCH_GEOIP: "1"`) download the database on first start through the
entrypoint, store it in the persistent `/data` volume
(`cybermap-data` / `/DATA/AppData/cybermap/data`) and reuse it on later starts
without network access. The first start takes a bit longer while the archive
is downloaded; if the download fails the server still starts with raw IPs and
retries on the next restart.

Check which database was loaded:

```bash
docker logs cybermap 2>&1 | grep -i geoip
# expected: geoip: using /data/geoip/dbip-city-lite.mmdb
```

If you started the container without `CYBERMAP_FETCH_GEOIP=1`, either set it
and recreate the container, or download the database into the running
container and restart it:

```bash
# Docker Compose (adjust -f to docker/casaos/cybermap.yml for CasaOS stack)
docker compose -f docker/docker-compose.yml exec cybermap \
  /app/scripts/fetch-geoip.sh /data/geoip
docker compose -f docker/docker-compose.yml restart cybermap

# plain docker run container
docker exec cybermap /app/scripts/fetch-geoip.sh /data/geoip
docker restart cybermap
```

For bare `docker run` add `-e CYBERMAP_FETCH_GEOIP=1` and keep a persistent
volume mounted at `/data`; with a CasaOS bind mount like
`/DATA/AppData/cybermap/data:/data`, `PUID`/`PGID` and the container entrypoint
ensure the downloaded file is owned by the unprivileged `cybermap` user.

To update the monthly DB-IP release, remove the old file and restart with
`CYBERMAP_FETCH_GEOIP=1` (or run the `fetch-geoip.sh` command above again):

```bash
docker exec cybermap rm -f /data/geoip/dbip-city-lite.mmdb
docker restart cybermap
```

You can also provide your own MaxMind/DB-IP MMDB: place it at
`/data/geoip/dbip-city-lite.mmdb` or `/data/geoip/GeoLite2-City.mmdb`, or
point `CYBERMAP_GEOIP_DB` to a mounted file. GeoIP lookups are performed
entirely offline; only the one-time database download uses the network.

### Portainer (offline image import)

Each Docker release provides pre-built image archives:

- `cybernetlw-docker-amd64-<version>.tar.gz` — for x86_64 hosts (most
  Portainer / CasaOS mini PCs);
- `cybernetlw-docker-arm64-<version>.tar.gz` — for arm64 hosts (Raspberry Pi,
  ARM boards).

In Portainer go to **Images → Import**, upload the archive and wait for the
import to finish. The archive contains both tags
`ghcr.io/overbost/cybernetlw:<version>` and `ghcr.io/overbost/cybernetlw:latest`,
so the stack in `docker/docker-compose.yml` uses the imported image without
pulling from a registry. Then create a new Stack in Portainer using the
`docker-compose.yml` attached to the release (or from `docker/`) and set
`CYBERMAP_USER`, `CYBERMAP_PASSWORD`, `CYBERMAP_WEB_PORT` (if `8080` is busy)
and optionally `HOME_LABEL`, `HOME_LAT`, `HOME_LON`. Both the release archives
and the compose files use host-network mode with live host telemetry.

From the CLI the same archive can be loaded with:

```bash
gunzip -c cybernetlw-docker-amd64-0.2.0.tar.gz | docker load
```

To build/refresh the archive locally (requires Docker Buildx; arm64 also needs
binfmt/QEMU emulation):

```bash
bash scripts/package-docker-image.sh --platform linux/amd64
bash scripts/package-docker-image.sh --platform linux/arm64
```

### Web server environment variables

| Variable | Default | Description |
|----------|---------|-------------|
| `CYBERMAP_WEB_HOST` / `CYBERMAP_WEB_PORT` | `0.0.0.0` / `8080` | Bind address and listen port (host-network port on the host). |
| `CYBERMAP_AUTH` | `on` | `on` enforces HTTP Basic Auth; `off` disables it (trusted LAN only). |
| `CYBERMAP_USER` | `admin` | Login username (no `:` allowed). |
| `CYBERMAP_PASSWORD` | `changeme` (Dockerfile), unset locally | Login password. Required when auth is on; server refuses to start without it. `CYBERMAP_PASSWORD_FILE` is also supported. |
| `CYBERMAP_DEMO_MODE` | `0` (Compose host mode) / image `1` | `1` synthetic demo traffic, `0` live host network sockets. |
| `CYBERMAP_WIDTH`, `CYBERMAP_HEIGHT`, `CYBERMAP_FPS` | `1920`, `1080`, `15` in Docker | Default stream size and frame rate. |
| `CYBERMAP_PALETTE`, `CYBERMAP_MOTION` | `netrunner`, `normal` | Same values as the plugin settings. |
| `CYBERMAP_SHOW_FEED`, `CYBERMAP_SHOW_GRID`, `CYBERMAP_SHOW_DAY_NIGHT`, `CYBERMAP_SCANLINES` | `1` | HUD/map toggles (`1`/`0`). |
| `CYBERMAP_HOME_LABEL`, `CYBERMAP_HOME_LAT`, `CYBERMAP_HOME_LON` | `FRANKFURT // DE`, `50.1109`, `8.6821` | Home node location. |
| `CYBERMAP_JPEG_QUALITY` | `75` | MJPEG / snapshot quality (20–95). |
| `CYBERMAP_MAX_WIDTH`, `CYBERMAP_MAX_PIXELS` | `1920`, `2073600` | Render-size clamp for browser requests. |
| `CYBERMAP_MAX_STREAMS`, `CYBERMAP_IDLE_SECONDS` | `4`, `8` | Distinct live stream sizes kept and idle timeout. |
| `CYBERMAP_FETCH_GEOIP` | `1` in Compose/CasaOS files, `0` in the raw image | `1` downloads DB-IP City Lite into `/data/geoip` at startup when missing (cached in the `/data` volume); `0` disables the automatic download. |

Endpoints: `/` (page), `/stream.mjpg?w=&h=` (adaptive MJPEG), `/snapshot.jpg?w=&h=`
(single JPEG), `/healthz` (public JSON health probe).

## Settings

All options live in *Noctalia → Settings → Plugins → Cybermap Live Wallpaper*.
Changes are written to `config.json` and the renderer restarts automatically.

| Key          | Type   | Default          | Description |
|--------------|--------|------------------|-------------|
| `fps`        | int    | `30` (15–60)     | Wallpaper frame rate. 30 fps is smooth and light on CPU; lower it to save battery. |
| `palette`    | select | `netrunner`      | `netrunner` (cyan/amber on black), `synthwave` (magenta/violet), `ghost` (phosphor green). |
| `motion`     | select | `normal`         | Speed of data packets and ambient animation: `calm`, `normal`, `hyper`. |
| `demo_mode`  | bool   | `false`          | Dense, deterministic synthetic traffic (~5 events/s with bursts, up to ~20 MB/s) instead of real sockets. |
| `show_feed`  | bool   | `true`           | Show the *Signal Feed* panel in the bottom-left corner. |
| `show_grid`  | bool   | `true`           | Draw the latitude/longitude graticule and edge ticks. |
| `show_day_night` | bool | `true`         | Shade the night side of the map with the live solar terminator, sun/moon markers and a HOME day/night status pill. |
| `scanlines`  | bool   | `true`           | Subtle CRT scanlines, vignette and film grain. |
| `home_label` | string | `FRANKFURT // DE`| Name shown next to the home node on the map. |
| `home_lat`   | double | `50.1109`        | Latitude of the home node in decimal degrees (advanced). |
| `home_lon`   | double | `8.6821`         | Longitude of the home node in decimal degrees (advanced). |

## Preview and development

Render a preview PNG without Noctalia (demo mode fast-forwards simulated
time):

```bash
python3 -B noctalia/scripts/cybermap_stream.py \
  --plugin-dir noctalia --data-dir /tmp/cybermap \
  --demo --preview /tmp/cybermap.png --preview-seconds 14
```

`--live` forces real telemetry; `--palette`, `--motion`, `--fps`, `--width`,
`--height`, `--geoip-db` and `--socket` override the configuration for
standalone runs and tests.

Run the test suite (no root, no display server, no network needed):

```bash
python3 -B -m unittest discover -s tests
```

The tests cover config/geometry/formatting, `ss` and `/proc/net/dev` parsing,
telemetry deltas and the demo generator, MMDB lookups, renderer behaviour
(including portrait/square/ultrawide responsive layouts), the pixel-stream
wire protocol, and the web server (auth, clamping, snapshots and MJPEG
streaming). A real DB-IP database at
`/tmp/opencode/geo/dbip-city-lite.mmdb` (or `CYBERMAP_TEST_MMDB`) enables the
optional live lookup test.

### Project layout

```
noctalia/              Noctalia plugin release tree (self-contained plugin root)
  plugin.toml          manifest and settings definitions
  service.luau         headless service: config, launch, watchdog, stop
  layer.luau           click-through layer-shell pixel-stream surface
  translations/        English and Italian plugin strings
  scripts/             launch, stop, install, uninstall, fetch-geoip, renderer launcher
  cybermap/ assets/ vendor/ -> symlinks to the shared core for local installs
docker/                Docker / CasaOS release tree
  Dockerfile           Debian bookworm-slim web image (non-root, healthcheck)
  casaos/Dockerfile    standalone CasaOS image (inline entrypoint, PUID/PGID/TZ)
  casaos/cybermap.yml  CasaOS-importable Compose YAML (host network, x-casaos)
  docker-compose.yml   Docker Compose file (host network, x-casaos metadata)
  docker-entrypoint.sh optional GeoIP download + exec
  .env.example         documented compose variables
  icon.png             CasaOS app icon
  scripts/             cybermap_web.py launcher, fetch-geoip.sh
cybermap/              shared Python companion
  app.py               CLI entry point, preview and streaming loops
  network.py           ss / proc telemetry, NetworkSource, DemoSource
  render.py            cairo renderer (static base + animated layers + HUD)
  server.py            pixel-stream frame server (SOCK_SEQPACKET + memfd)
  web.py               authenticated HTTP/MJPEG server for browser/Docker mode
  geo.py, geoip.py     map projection, GeoJSON loading, MMDB resolver
  config.py, palettes.py, fonts.py
assets/                bundled fonts (OFL) and Natural Earth GeoJSON
vendor/                maxminddb 3.3.0 (Apache 2.0)
tests/                 unit, protocol and web server tests
scripts/               release packaging helpers (package-noctalia.sh,
                       package-docker-image.sh)
docs/                  README preview image
```

## Logs and troubleshooting

- Renderer log:
  `~/.local/state/noctalia/plugins/data/xkill/cybermap/cybermap.log`
- Pixel-stream socket:
  `~/.local/state/noctalia/plugins/data/xkill/cybermap/cybermap.sock`
- Noctalia log: `~/.cache/noctalia/noctalia.log`
- Plugin lint: `noctalia plugins lint noctalia`
- Layer check: `umbriel layers` (or the equivalent for your compositor)
  should list `noctalia-plugin:xkill/cybermap:wallpaper` on the `bottom` layer.

Common issues:

- **The wallpaper does not appear** — make sure the plugin is enabled and the
  `wallpaper` layer is on `bottom`; if your compositor lacks `bottom` layers,
  change `layer = "background"` in `noctalia/plugin.toml` (it will sit below other
  animated backgrounds).
- **The desktop stays black after disabling the plugin** — Cybermap does not
  hide or disable Noctalia's own wallpaper: when the plugin is disabled its
  layer is simply removed and whatever is underneath shows through. If the
  desktop stays dark, another video-wallpaper plugin/script (for example one
  driving `mpvpaper`) likely called `noctalia.setWallpaperEnabled(connector,
  false)` and did not restore it on stop or reload. Check `umbriel layers` for
  a `background noctalia-wallpaper` surface, re-enable the wallpaper (for
  example with `noctalia msg wallpaper-set HDMI-A-1 <path>`), and make sure
  that plugin calls `noctalia.setWallpaperEnabled(connector, true)` when it
  stops, reloads or exits.
- **`GEO: OFFLINE` / `geoip: database not found` is shown** — the GeoIP
  database is missing. For the Noctalia plugin run
  `noctalia/scripts/fetch-geoip.sh`. For Docker/CasaOS set
  `CYBERMAP_FETCH_GEOIP=1` / `CYBERMAP_FETCH_GEOIP: "1"` (already enabled in
  `docker/docker-compose.yml` and `docker/casaos/cybermap.yml`) and restart, or
  run `docker exec cybermap /app/scripts/fetch-geoip.sh /data/geoip` and
  restart the container; see [GeoIP in Docker / CasaOS](#geoip-in-docker--casaos).
- **No arcs in live mode** — arcs need active TCP connections to public IPs;
  LAN/loopback-only traffic is ignored on purpose. Enable `demo_mode` to
  verify the visuals.
- **Renderer fails to start** — read `cybermap.log`; usually a Python
  dependency (`cairo`, `numpy`, `PIL`) is missing.

## Privacy

- No packet capture and no elevated privileges: only socket counters and
  metadata already exposed by the kernel are read.
- No data leaves the machine: geolocation uses a local database file and the
  renderer makes no network requests while running.
- Logs and feed data live locally under your state directory.

## Releases

- **Noctalia plugin** — tagged `noctalia-vX.Y.Z` (for example
  `noctalia-v0.2.0`); `scripts/package-noctalia.sh` builds the flat
  `cybermap-noctalia-X.Y.Z.zip` from `noctalia/` plus the shared core, attached
  to the GitHub Release. Install with `bash noctalia/scripts/install.sh`.
- **Docker / CasaOS** — tagged `docker-vX.Y.Z` (for example
  `docker-v0.2.0`); `scripts/package-docker-image.sh` builds the image from
  `docker/casaos/Dockerfile` (override with `--dockerfile`) and saves
  Portainer archives, while the CI workflow
  validates the tag against `cybermap.__version__`, builds and pushes the
  multi-arch image (`linux/amd64`, `linux/arm64`) to `ghcr.io/overbost/cybernetlw`
  with both `X.Y.Z` and `latest` tags, and attaches `docker/docker-compose.yml`
  plus the image archives to the GitHub Release. Pushes to `main` also refresh
  the `:edge` image tag.

The version lives in `cybermap/__init__.py` and `noctalia/plugin.toml`; bump both and
create the two tags to publish both release lines. CI workflows can publish
both artifacts automatically once the repository token has the `workflow`
scope (`gh auth refresh -h github.com -s workflow`); the Noctalia archive can
always be built locally with `bash scripts/package-noctalia.sh`.

## Credits and licences

- Plugin code: MIT (see `LICENSE`).
- Geographic data: [Natural Earth](https://www.naturalearthdata.com/) 1:110m
  (public domain).
- IP geolocation: **IP Geolocation by DB-IP** (<https://db-ip.com>),
  *DB-IP City Lite*, licensed under
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
- Fonts: *Chakra Petch* (Cadson Demak) and *Share Tech Mono* (Carrois
  Corporate), SIL Open Font License 1.1 — full texts in
  `assets/fonts/*-OFL.txt`.
- `maxminddb` (MaxMind, Apache 2.0) is vendored in `vendor/`.
