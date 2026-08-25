"""Model-lift bridge: serves the phone UI and translates button presses to GRBL G-code.

One motor per building: a single lift rod progressively picks up the stacked
level slabs, so "open level N" is just one motor position — deeper levels need
more travel, and the mechanism itself carries every slab above. Levels are
therefore presets (positions) on the building's axis, not separate axes.

Phase 1 runs in a container on the Mac; the serial port is reached through a
socat TCP proxy on the host (see scripts/serial-proxy.sh). The same logic moves
to an ESP32 in Phase 2.
"""

import json
import os
import re
import threading
import time
from pathlib import Path

import serial
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

SERIAL_URL = os.environ.get("SERIAL_URL", "socket://host.docker.internal:9600")
PRESETS_FILE = Path(os.environ.get("PRESETS_FILE", Path(__file__).parent / "presets.json"))
STATIC_DIR = Path(__file__).parent / "static"

STATUS_RE = re.compile(r"<(\w+)\|([MW])Pos:([-\d.]+),([-\d.]+),([-\d.]+)")
WCO_RE = re.compile(r"WCO:([-\d.]+),([-\d.]+),([-\d.]+)")


class Grbl:
    """Thread-safe serial session to GRBL. One command in flight at a time."""

    def __init__(self, url):
        self.url = url
        self.ser = None
        self.lock = threading.Lock()
        self.last_status = {"state": "Disconnected", "mpos": {"X": 0.0, "Y": 0.0, "Z": 0.0}}
        self.wco = {"X": 0.0, "Y": 0.0, "Z": 0.0}

    def _connect(self):
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = serial.serial_for_url(self.url, timeout=2)
        time.sleep(0.3)
        self.ser.reset_input_buffer()
        # Report work coordinates in status so zero/preset heights survive
        # without homing switches; setting persists in EEPROM.
        self.ser.write(b"$10=0\n")
        deadline = time.time() + 2
        while time.time() < deadline:
            if self._readline() == "ok":
                break

    def _readline(self):
        line = self.ser.readline().decode(errors="replace").strip()
        m = STATUS_RE.match(line)
        if m:
            w = WCO_RE.search(line)
            if w:
                self.wco = {"X": float(w.group(1)), "Y": float(w.group(2)), "Z": float(w.group(3))}
            pos = {"X": float(m.group(3)), "Y": float(m.group(4)), "Z": float(m.group(5))}
            if m.group(2) == "M":  # convert machine to work coordinates
                pos = {a: pos[a] - self.wco[a] for a in pos}
            self.last_status = {"state": m.group(1), "mpos": pos}
        return line

    def command(self, line):
        """Send one G-code/system line, wait for ok/error."""
        with self.lock:
            try:
                if not self.ser:
                    self._connect()
                self.ser.write((line + "\n").encode())
                deadline = time.time() + 10
                while time.time() < deadline:
                    resp = self._readline()
                    if resp == "ok":
                        return
                    if resp.startswith("error") or resp.startswith("ALARM"):
                        raise HTTPException(502, f"GRBL rejected '{line}': {resp}")
                raise HTTPException(504, f"GRBL timeout on '{line}'")
            except (serial.SerialException, OSError) as e:
                self.ser = None
                raise HTTPException(503, f"Serial link down: {e}")

    def panic(self):
        """Emergency stop: feed-hold then soft-reset. Real-time bytes bypass
        the command lock so the stop lands even mid-move; the reset flushes
        every queued motion."""
        try:
            if not self.ser:
                self._connect()
            self.ser.write(b"!")
            time.sleep(0.4)  # controlled deceleration
            self.ser.write(b"\x18")
        except (serial.SerialException, OSError) as e:
            self.ser = None
            raise HTTPException(503, f"Serial link down: {e}")

    def status(self):
        with self.lock:
            try:
                if not self.ser:
                    self._connect()
                self.ser.write(b"?")
                deadline = time.time() + 2
                while time.time() < deadline:
                    line = self._readline()
                    if line.startswith("<"):
                        break
            except (serial.SerialException, OSError):
                self.ser = None
                self.last_status = {"state": "Disconnected", "mpos": {"X": 0.0, "Y": 0.0, "Z": 0.0}}
            return self.last_status


grbl = Grbl(SERIAL_URL)
app = FastAPI(title="model-lift-bridge")


def load_presets():
    return json.loads(PRESETS_FILE.read_text())


def save_presets(data):
    PRESETS_FILE.write_text(json.dumps(data, indent=2) + "\n")


def find_building(presets, building_id):
    for b in presets["buildings"]:
        if b["id"] == building_id:
            return b
    raise HTTPException(404, f"No building {building_id}")


def find_level(presets, level_id):
    """Return (building, level)."""
    for b in presets["buildings"]:
        for lv in b["levels"]:
            if lv["id"] == level_id:
                return b, lv
    raise HTTPException(404, f"No level {level_id}")


def move_to(building, position):
    grbl.command(f"G90 G1 {building['axis']}{position} F{building['feed']}")


class Jog(BaseModel):
    delta: float


class BuildingIn(BaseModel):
    name: str | None = None
    axis: str | None = None
    feed: float | None = None
    stage_mm: float | None = None
    num_levels: int | None = None
    roof_engage_mm: float | None = None


class LevelIn(BaseModel):
    open_mm: float | None = None
    engage_mm: float | None = None  # None (when explicitly sent) = element never lifts


AXES = ("X", "Y", "Z")
REVEAL_MM = 5  # default: a level sits this far up at its own viewing position


def default_levels(building_id, n, stage_mm):
    """Bottom→top. open_mm = motor position that views the level; engage_mm =
    travel at which its slab starts lifting (None: bottom level never lifts)."""
    levels = []
    for i in range(n):
        depth = n - i  # 1 = top level
        open_mm = stage_mm * depth + REVEAL_MM
        levels.append({
            "id": building_id * 100 + i + 1,
            "name": f"Level {i + 1}",
            "open_mm": open_mm,
            "engage_mm": None if i == 0 else open_mm - REVEAL_MM,
        })
    return levels


def validate_axis(presets, axis, own_id=None):
    if axis not in AXES:
        raise HTTPException(422, f"Axis must be one of {AXES}")
    for b in presets["buildings"]:
        if b["axis"] == axis and b["id"] != own_id:
            raise HTTPException(409, f"Axis {axis} already used by {b['name']}")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/status")
def api_status():
    presets = load_presets()
    st = grbl.status()
    buildings = []
    for b in presets["buildings"]:
        pos = st["mpos"][b["axis"]]
        levels = [
            {**lv, "is_open": pos >= lv["open_mm"] - 0.1}
            for lv in b["levels"]
        ]
        buildings.append({
            "id": b["id"], "name": b["name"], "axis": b["axis"], "feed": b["feed"],
            "stage_mm": b.get("stage_mm", 25), "roof_engage_mm": b.get("roof_engage_mm", 0),
            "pos": pos, "levels": levels,
        })
    return {"state": st["state"], "buildings": buildings}


@app.post("/api/level/{level_id}/open")
def level_open(level_id: int):
    """Move the building's lift to this level's viewing position."""
    b, lv = find_level(load_presets(), level_id)
    move_to(b, lv["open_mm"])
    return {"ok": True}


@app.post("/api/building/{building_id}/close")
def building_close(building_id: int):
    move_to(find_building(load_presets(), building_id), 0)
    return {"ok": True}


@app.post("/api/all/open")
def all_open():
    for b in load_presets()["buildings"]:
        move_to(b, max(lv["open_mm"] for lv in b["levels"]))
    return {"ok": True}


@app.post("/api/all/close")
def all_close():
    for b in load_presets()["buildings"]:
        move_to(b, 0)
    return {"ok": True}


@app.post("/api/building/{building_id}/jog")
def building_jog(building_id: int, jog: Jog):
    b = find_building(load_presets(), building_id)
    grbl.command(f"$J=G91 {b['axis']}{jog.delta} F{b['feed']}")
    return {"ok": True}


@app.post("/api/building/{building_id}/zero")
def building_zero(building_id: int):
    """Define the building's current lift position as closed (0)."""
    b = find_building(load_presets(), building_id)
    grbl.command(f"G10 L20 P1 {b['axis']}0")
    return {"ok": True}


@app.put("/api/level/{level_id}")
def level_update(level_id: int, spec: LevelIn):
    """Edit a level's viewing position and lift engagement point."""
    presets = load_presets()
    _, lv = find_level(presets, level_id)
    if spec.open_mm is not None:
        lv["open_mm"] = spec.open_mm
    if "engage_mm" in spec.model_fields_set:
        lv["engage_mm"] = spec.engage_mm
    save_presets(presets)
    return lv


@app.post("/api/level/{level_id}/save_open")
def save_open(level_id: int):
    """Store the building's current lift position as this level's preset."""
    presets = load_presets()
    b, lv = find_level(presets, level_id)
    st = grbl.status()
    lv["open_mm"] = round(st["mpos"][b["axis"]], 3)
    save_presets(presets)
    return {"ok": True, "open_mm": lv["open_mm"]}


@app.post("/api/buildings")
def building_create(spec: BuildingIn):
    presets = load_presets()
    axis = spec.axis or next((a for a in AXES if all(b["axis"] != a for b in presets["buildings"])), None)
    if not axis:
        raise HTTPException(409, "All 3 axes are in use")
    validate_axis(presets, axis)
    bid = max((b["id"] for b in presets["buildings"]), default=0) + 1
    stage = spec.stage_mm or 25
    b = {
        "id": bid,
        "name": spec.name or f"Building {bid}",
        "axis": axis,
        "feed": spec.feed or 300,
        "stage_mm": stage,
        "levels": default_levels(bid, spec.num_levels or 3, stage),
    }
    presets["buildings"].append(b)
    save_presets(presets)
    return b


@app.put("/api/building/{building_id}")
def building_update(building_id: int, spec: BuildingIn):
    presets = load_presets()
    b = find_building(presets, building_id)
    if spec.axis and spec.axis != b["axis"]:
        validate_axis(presets, spec.axis, own_id=building_id)
        b["axis"] = spec.axis
    if spec.name:
        b["name"] = spec.name
    if spec.feed:
        b["feed"] = spec.feed
    if spec.stage_mm:
        b["stage_mm"] = spec.stage_mm
    if "roof_engage_mm" in spec.model_fields_set:
        b["roof_engage_mm"] = spec.roof_engage_mm or 0
    if spec.num_levels and spec.num_levels != len(b["levels"]):
        if not 1 <= spec.num_levels <= 6:
            raise HTTPException(422, "Levels must be 1-6")
        b["levels"] = default_levels(building_id, spec.num_levels, b.get("stage_mm", 25))
    save_presets(presets)
    return b


@app.delete("/api/building/{building_id}")
def building_delete(building_id: int):
    presets = load_presets()
    find_building(presets, building_id)
    if len(presets["buildings"]) == 1:
        raise HTTPException(409, "Cannot delete the last building")
    presets["buildings"] = [b for b in presets["buildings"] if b["id"] != building_id]
    save_presets(presets)
    return {"ok": True}


@app.post("/api/stop")
def stop():
    grbl.panic()
    return {"ok": True}


@app.post("/api/unlock")
def unlock():
    grbl.command("$X")
    return {"ok": True}


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
