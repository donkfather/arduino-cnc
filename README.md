# arduino-cnc — Architectural Model Lift

Motorized architectural model: 3 stepper-lifted building levels, controlled from
a phone (and later hardwired buttons). Arduino Uno R3 + CNC Shield (24V) running
GRBL 1.1h; levels map to GRBL's X/Y/Z axes.

## Architecture

```
phone (web UI) ──WiFi──▶ bridge ──serial 115200──▶ Uno R3 (GRBL 1.1h) ──▶ CNC shield ──▶ 3 steppers
```

- **Firmware** (`grbl/`, build in `build/`): stock GRBL 1.1h compiled from source
  with arduino-cli. The firmware stays a dumb motion controller — all level/preset
  logic lives in the bridge.
- **Bridge** (`bridge/`): FastAPI app translating buttons into G-code. One
  motor per building: a single lift rod progressively picks up the stacked
  level slabs, so levels are *positions* on the building's axis, not separate
  axes — "open level N" is one move, and deeper levels need more travel.
  Each building has a roof element plus level slabs; per element, `open_mm`
  is the viewing position and `engage_mm` the travel at which it starts
  lifting (null = stays down, e.g. the bottom level; `roof_engage_mm` for the
  roof; `stage_mm` only seeds defaults). All editable in the settings modal.
  Building 1 = Z axis today; more buildings claim X/Y. The web UI shows a live SVG cross-section
  mirroring the staged pickup from reported positions, with tappable levels
  and a per-building level selector.
  Phase 1 it runs in Docker on the Mac; Phase 2 the same role moves
  to an ESP32 wired to the Uno's serial pins, plus physical buttons on its GPIOs.
- **Serial proxy** (`scripts/serial-proxy.sh`): Docker on macOS can't reach USB
  devices, so socat exposes the port on TCP :9600; the container connects to
  `socket://host.docker.internal:9600`.

Positions use GRBL work coordinates (`$10=0`, set by the bridge): "Zero here"
(`G10 L20 P1`) defines a level's closed position; presets survive power-off once
homing switches are added (until then, re-zero after power-on from Setup).

## Running Phase 1

```bash
./scripts/serial-proxy.sh &          # host side, owns the USB port
cd bridge && docker compose up -d    # web UI on http://<mac-ip>:8080
```

## Firmware build & flash

The GRBL source tree is not committed — clone it first if `grbl/` is missing:

```bash
git clone --depth 1 https://github.com/gnea/grbl.git grbl
arduino-cli compile --fqbn arduino:avr:uno --libraries grbl grbl/grbl/examples/grblUpload --output-dir build
avrdude -c arduino -p m328p -P /dev/cu.usbmodem101 -b 115200 -U flash:w:build/grblUpload.ino.hex:i
```

Stop the serial proxy before flashing (both need the port).

## Files

- `grbl_v1.1h.20190825.hex` — official prebuilt GRBL (known-good fallback)
- `uno-r3_flash_backup_2026-08-25.hex` — Uno R3's factory firmware backup
- `flash_backup_2026-08-25.hex` — backup of the first (counterfeit) Uno clone,
  which has a defective bootloader and cannot be flashed over USB
- `z_test.py` — pyserial smoke test: banner + Z jog (port must be free)

## Phase 2 (pending hardware)

- ESP32 devkit: takes over the bridge role (WiFi AP or home network, same UI),
  reads hardwired panel buttons on GPIOs, talks to the Uno via TX/RX.
- 3 microswitches: homing so presets are repeatable after power-off.
