# CybernetLW — Cybermap Live Wallpaper

A real-time, cyberpunk world-map wallpaper for **Noctalia**. Every TCP
connection made by your machine is drawn as a glowing arc with animated data
packets: cyan for inbound traffic, amber for outbound traffic, resolved to a
city entirely offline.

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
   the Python companion through `scripts/launch.sh` and restarts it whenever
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
  keeps working, shows `GEO: OFFLINE` and lists raw IPs in the feed.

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
bash scripts/install.sh
```

The installer:

1. checks the dependencies;
2. links `~/.local/share/noctalia/plugins/cybermap` to this repository (or
   updates the existing symlink);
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
bash scripts/fetch-geoip.sh
```

### Uninstalling

```bash
bash scripts/uninstall.sh          # disable, stop, remove the plugin symlink
bash scripts/uninstall.sh --purge  # also delete logs, data and the GeoIP database
```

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
python3 -B scripts/cybermap_stream.py \
  --plugin-dir . --data-dir /tmp/cybermap \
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
telemetry deltas and the demo generator, MMDB lookups, renderer behaviour and
the pixel-stream wire protocol. A real DB-IP database at
`/tmp/opencode/geo/dbip-city-lite.mmdb` (or `CYBERMAP_TEST_MMDB`) enables the
optional live lookup test.

### Project layout

```
plugin.toml            Noctalia manifest and settings definitions
service.luau           headless service: config, launch, watchdog, stop
layer.luau             click-through layer-shell pixel-stream surface
cybermap/              Python companion
  app.py               CLI entry point, preview and streaming loops
  network.py           ss / proc telemetry, NetworkSource, DemoSource
  render.py            cairo renderer (static base + animated layers + HUD)
  server.py            pixel-stream frame server (SOCK_SEQPACKET + memfd)
  geo.py, geoip.py     map projection, GeoJSON loading, MMDB resolver
  config.py, palettes.py, fonts.py
scripts/               launcher, GeoIP downloader, install/uninstall, entrypoint
assets/                bundled fonts (OFL) and Natural Earth GeoJSON
vendor/                maxminddb 3.3.0 (Apache 2.0)
translations/          English and Italian plugin strings
tests/                 unit and protocol tests
docs/                  README preview image
```

## Logs and troubleshooting

- Renderer log:
  `~/.local/state/noctalia/plugins/data/xkill/cybermap/cybermap.log`
- Pixel-stream socket:
  `~/.local/state/noctalia/plugins/data/xkill/cybermap/cybermap.sock`
- Noctalia log: `~/.cache/noctalia/noctalia.log`
- Plugin lint: `noctalia plugins lint .`
- Layer check: `umbriel layers` (or the equivalent for your compositor)
  should list `noctalia-plugin:xkill/cybermap:wallpaper` on the `bottom` layer.

Common issues:

- **The wallpaper does not appear** — make sure the plugin is enabled and the
  `wallpaper` layer is on `bottom`; if your compositor lacks `bottom` layers,
  change `layer = "background"` in `plugin.toml` (it will sit below other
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
- **`GEO: OFFLINE` is shown** — the GeoIP database is missing; run
  `scripts/fetch-geoip.sh`.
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
