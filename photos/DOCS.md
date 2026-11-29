# reterm Photos

Curated photo frame companion for Seeed reTerminal E1004 (Spectra 6 1200×1600) and E1001 (800×480) e-ink frames.

## Features

- **Curated iCloud Shared Albums (ADP-compatible):** Paste a public iCloud Shared Album URL (`https://www.icloud.com/sharedalbum/#B0z...`) or bare token. Uses Apple's Shared Streams webstream protocol with automatic `330` partition discovery, incremental asset downloads, video filtering (keeping Live Photo stills), EXIF metadata extraction, and local caching so the frame continues rotating if iCloud is unreachable.
- **Local folders & manual uploads:** Point to a local directory (e.g. `/media/photos`) or upload photos directly through the Web UI.
- **Orientation-aware framing:** Never rotates a photo 90° sideways onto a fixed wall frame. Supports `auto_diptych` (full-bleed cover for matching-orientation photos, 2-up gallery diptych for opposite-orientation pairs), `mat` (classic museum passe-partout border with optional caption/date), and `smart_crop` (saliency + manual focal point).
- **Measured Spectra 6 Oklab dithering:** Uses the measured E1004 color profile with linear-light black-point compensation, Oklab nearest-ink LUT, serpentine Floyd–Steinberg or Atkinson diffusion, and error clamping to avoid out-of-gamut runaway.
- **Rolling 5-page deck & `r6pack`:** Publishes `today`, `next-1`, `next-2`, `prev-1`, and `prev-2` to `reterm/<device_id>/cmd` and daily wake schedules to `reterm/<device_id>/schedule`. Negotiates `r6pack` (640 KB lossless 3px/byte) automatically when advertised in `reterm/<device_id>/state`, falling back to `raw` (960 KB).
- **Home Assistant MQTT Discovery & Ingress UI:** Exposes sensors, navigation/sync buttons, pause switch, mode selects, and a live MQTT preview image entity, plus an Ingress-compatible gallery Web UI.

## Running as a Home Assistant App

1. Add `https://github.com/elohmeier/reterm` as a custom App repository in Home Assistant.
2. Install **reterm Photos**.
3. Configure `device_id`, `icloud_album` (or `local_dir`), and `public_base_url` (reachable over plain `http://` by the frame on your LAN, e.g. `http://homeassistant.local:8099`).
4. MQTT credentials are discovered automatically from the Home Assistant Mosquitto service when `mqtt_host` is left empty.
5. Open the **reterm Photos** sidebar panel via Ingress.

## Running as a Standalone Rootless Container (Podman / Docker)

Build from the `photos/` directory:

```bash
podman build -f photos/Containerfile -t localhost/reterm-photos:latest photos/
```

Run with a read-only root filesystem and writable `/state` + `/tmp`:

```bash
podman run --rm -p 8099:8099 \
  --read-only \
  --tmpfs /tmp \
  -v /path/to/state:/state \
  -e RETERM_PHOTOS_DEVICE_ID=reterm-e1004-a1b2c3 \
  -e RETERM_PHOTOS_ICLOUD_ALBUM="https://www.icloud.com/sharedalbum/#B0z..." \
  -e RETERM_PHOTOS_MQTT_HOST=192.168.10.5 \
  -e RETERM_PHOTOS_MQTT_USERNAME=reterm \
  -e RETERM_PHOTOS_MQTT_PASSWORD=... \
  -e RETERM_PHOTOS_STAGING_MODE=ssh \
  -e RETERM_PHOTOS_SSH_TARGET=root@homehub.hf40.de \
  -e RETERM_PHOTOS_SSH_KEY=/run/secrets/reterm-photos-ssh-key \
  -e RETERM_PHOTOS_SSH_KNOWN_HOSTS=/config/known_hosts \
  -e RETERM_PHOTOS_PUBLIC_BASE_URL=http://192.168.20.5:8123/local/reterm/photos-<token> \
  localhost/reterm-photos:latest
```

Secrets can also be mounted as files under `/run/secrets/` (e.g. `/run/secrets/reterm-mqtt-password` or `/run/secrets/reterm-photos-mqtt-password`).
