# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pyro-camera-api-client @ git+https://github.com/pyronear/pyro-engine.git@develop#subdirectory=pyro_camera_api/client",
#     "requests",
#     "fastapi",
#     "uvicorn",
#     "numpy",
#     "opencv-python-headless",
#     "scipy",
# ]
# ///
"""
Local server of the calibration app: runs the captures and serves the React front.

    uv run calibration_app/server.py        # then open http://127.0.0.1:8000
"""

import json
import threading
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path

import cv2
import requests
import uvicorn
from fastapi import FastAPI, HTTPException, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, IPvAnyAddress

from estimate_fov import FovError, estimate
from fetch_images import DATA_DIR, Settings, SiteCapture, active_streams, connect, existing_captures, orientation_inputs
from orientation import align, bearing, build_panorama, direction_of, fit_landmarks, locate_poses, place_seen, relief_panorama, relief_view, skyline, wrap

MAX_DISTANCE = 60_000  # meters: the relief is not known further
MAX_TERRAIN_GAP = 3  # degrees: further from the terrain alignment, its tilt is not used
FRONT_DIR = Path(__file__).parent / "front" / "dist"


class Job:
    def __init__(self, capture: SiteCapture):
        self.capture = capture
        self.thread = threading.Thread(target=capture.run)


jobs: dict[str, Job] = {}  # last job of each site
jobs_lock = threading.Lock()
terrain_lock = threading.Lock()


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    # Give the sites their patrol back before leaving
    running = [job for job in jobs.values() if job.thread.is_alive()]
    for job in running:
        job.capture.cancel.set()
    for job in running:
        job.thread.join()


app = FastAPI(lifespan=lifespan)


class CaptureRequest(BaseModel):
    camera_id: str | None = None  # every camera when missing


class CameraRequest(BaseModel):
    camera_id: str


class Site(BaseModel):
    lat: float = Field(ge=-85, le=85)
    lon: float = Field(ge=-180, le=180)
    mast_m: float = Field(ge=0, le=300)


class Landmark(BaseModel):
    """Something seen in the panorama, with its azimuth or its coordinates."""

    label: str
    heading_deg: float
    elevation_deg: float
    azimuth_deg: float | None = None
    lat: float | None = None
    lon: float | None = None


class OrientationRequest(CameraRequest):
    landmarks: list[Landmark]
    offset_deg: float | None = None  # set by hand; fitted on the landmarks when missing


def capture_dir(site_ip: IPvAnyAddress, camera_id: str, needs: str = "sweep.json") -> Path:
    capture = existing_captures(str(site_ip)).get(camera_id)
    if not capture:
        raise HTTPException(404, "This camera has no capture")
    folder = DATA_DIR / str(site_ip) / capture["run"] / camera_id
    if not (folder / needs).exists():
        raise HTTPException(409, "Measure the FOV of this camera first")
    return folder


def read_json(path: Path) -> dict | None:
    return json.loads(path.read_text()) if path.exists() else None


def saved_landmarks(folder: Path) -> list[dict]:
    return (read_json(folder / "orientation.json") or {}).get("landmarks", [])


def save_orientation(folder: Path, offset, source: str, landmarks: list[dict], site_ip, terrain=None, inputs=None) -> None:
    """`inputs` are the ones `terrain` was computed from."""
    site = read_json(DATA_DIR / str(site_ip) / "site.json")
    inputs = inputs or orientation_inputs(folder)
    if not terrain:
        previous = read_json(folder / "orientation.json") or {}
        if terrain := previous.get("terrain"):
            inputs = previous.get("inputs")  # still out of date if it was
    tilt = terrain["tilt"] if terrain else (0, 0, 0)
    try:
        fit = fit_landmarks(landmarks, site, offset, tilt)
        if terrain and abs(wrap(fit[0] - terrain["offset_deg"])) > MAX_TERRAIN_GAP:
            tilt = (0, 0, 0)  # the terrain alignment is wrong, and so is its tilt
            fit = fit_landmarks(landmarks, site, offset, tilt)
        offset, landmarks = fit
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    data = {
        "offset_deg": offset,
        "source": source,
        "landmarks": landmarks,
        "tilt": tilt,
        "terrain": terrain,
        "inputs": inputs,
    }
    (folder / "orientation.json").write_text(json.dumps(data, indent=2))


@lru_cache(maxsize=16)
def compute_skyline(lat: float, lon: float, mast_m: float):
    return skyline(lat, lon, mast_m, DATA_DIR / "terrain")


@lru_cache(maxsize=4)
def compute_relief(lat: float, lon: float, mast_m: float):
    return relief_view(lat, lon, mast_m, DATA_DIR / "terrain")


def from_terrain(site_ip: IPvAnyAddress, compute):
    """Result of `compute` for the position of the site."""
    site = read_json(DATA_DIR / str(site_ip) / "site.json")
    if not site:
        raise HTTPException(409, "Enter the position of the site first")
    try:
        with terrain_lock:  # every camera asks for it at once, download the tiles only once
            return compute(site["lat"], site["lon"], site["mast_m"])
    except requests.RequestException as e:
        raise HTTPException(502, f"Could not download the terrain: {e}") from e


def get_cameras(site_ip: str) -> list[dict]:
    try:
        return connect(site_ip).get_camera_infos()["cameras"]
    except requests.RequestException as e:
        raise HTTPException(502, f"Cannot reach the camera API of {site_ip}. Is the VPN up?") from e


@app.get("/api/sites/{site_ip}/cameras")
def cameras(site_ip: IPvAnyAddress):
    return get_cameras(str(site_ip))


@app.get("/api/sites/{site_ip}/state")
def state(site_ip: IPvAnyAddress):
    """Captures on disk and progress of the last job. Never contacts the site."""
    job = jobs.get(str(site_ip))
    return {
        "captures": existing_captures(str(site_ip)),
        "position": read_json(DATA_DIR / str(site_ip) / "site.json"),
        "job": job and {
            "running": job.thread.is_alive(),
            "cancelling": job.capture.cancel.is_set(),
            "cameras": job.capture.progress,
            "warnings": job.capture.warnings,
        },
    }


@app.post("/api/sites/{site_ip}/capture", status_code=202)
def start_capture(site_ip: IPvAnyAddress, body: CaptureRequest):
    site = str(site_ip)
    selected = [c for c in get_cameras(site) if body.camera_id in (None, c["camera_id"])]
    if not selected:
        raise HTTPException(404, "No such camera")
    client = connect(site)
    with jobs_lock:
        if site in jobs and jobs[site].thread.is_alive():
            raise HTTPException(409, "A capture is already running on this site")
        try:
            streaming = active_streams(client)
        except requests.RequestException as e:
            raise HTTPException(502, f"Cannot reach the camera API of {site}") from e
        if streaming:
            raise HTTPException(409, f"Somebody is watching a live stream on {streaming[0]}, try again later")
        jobs[site] = Job(SiteCapture(client, site, selected, Settings()))
        jobs[site].thread.start()


@app.post("/api/sites/{site_ip}/cancel", status_code=202)
def cancel(site_ip: IPvAnyAddress):
    if job := jobs.get(str(site_ip)):
        job.capture.cancel.set()


@app.post("/api/sites/{site_ip}/fov")
def measure_fov(site_ip: IPvAnyAddress, body: CameraRequest):
    """Measure the FOV and build the panorama (about 30 s). Never contacts the site."""
    folder = capture_dir(site_ip, body.camera_id)
    before = orientation_inputs(folder)
    try:
        estimate(folder)
    except FovError as e:
        raise HTTPException(422, f"FOV not measured: {e}") from e
    build_panorama(folder)
    if orientation_inputs(folder) != before:
        (folder / "poses.json").unlink(missing_ok=True)  # located with the old FOV


@app.put("/api/sites/{site_ip}/position")
def set_position(site_ip: IPvAnyAddress, body: Site):
    folder = DATA_DIR / str(site_ip)
    folder.mkdir(exist_ok=True)
    (folder / "site.json").write_text(body.model_dump_json())


@app.get("/api/sites/{site_ip}/skyline")
def get_skyline(site_ip: IPvAnyAddress):
    """Elevation angle of the terrain horizon, from north, clockwise."""
    return [round(float(x), 3) for x in from_terrain(site_ip, compute_skyline)]


@app.get("/api/sites/{site_ip}/relief/{camera_id}")
def get_relief(site_ip: IPvAnyAddress, camera_id: str):
    """The relief and the aerial photo as the camera should see them, on the grid of its panorama."""
    folder = capture_dir(site_ip, camera_id, "panorama.json")
    orientation = read_json(folder / "orientation.json")
    if not orientation:
        raise HTTPException(409, "Orient this camera first")
    view, _ = from_terrain(site_ip, compute_relief)
    image = relief_panorama(folder, view, orientation["offset_deg"], orientation.get("tilt", (0, 0, 0)))
    return Response(cv2.imencode(".jpg", image)[1].tobytes(), media_type="image/jpeg")


@app.get("/api/sites/{site_ip}/place")
def get_place(site_ip: IPvAnyAddress, azimuth: float, elevation: float):
    """The place of the map in this direction, null in the sky or too close to the camera."""
    _, depth = from_terrain(site_ip, compute_relief)
    site = read_json(DATA_DIR / str(site_ip) / "site.json")
    return place_seen(site["lat"], site["lon"], depth, azimuth, elevation)


@app.get("/api/sites/{site_ip}/direction")
def get_direction(site_ip: IPvAnyAddress, lat: float, lon: float):
    """The direction of a place of the map."""
    _, depth = from_terrain(site_ip, compute_relief)
    site = read_json(DATA_DIR / str(site_ip) / "site.json")
    if bearing(site["lat"], site["lon"], lat, lon)[1] > MAX_DISTANCE:
        raise HTTPException(422, "This place is too far from the camera")
    try:
        return direction_of(site, depth, lat, lon, DATA_DIR / "terrain")
    except requests.RequestException as e:
        raise HTTPException(502, f"Could not download the terrain: {e}") from e


@app.post("/api/sites/{site_ip}/terrain")
def align_on_terrain(site_ip: IPvAnyAddress, body: CameraRequest):
    folder = capture_dir(site_ip, body.camera_id, "panorama.json")
    inputs = orientation_inputs(folder)  # before the computation: they may change during it
    sky = from_terrain(site_ip, compute_skyline)
    try:
        terrain = align(folder, sky)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    save_orientation(folder, terrain["offset_deg"], "terrain", saved_landmarks(folder), site_ip, terrain, inputs)


@app.post("/api/sites/{site_ip}/orientation")
def set_orientation(site_ip: IPvAnyAddress, body: OrientationRequest):
    folder = capture_dir(site_ip, body.camera_id, "panorama.json")
    landmarks = [m.model_dump() for m in body.landmarks]
    if body.offset_deg is None and not landmarks:
        raise HTTPException(422, "Give an offset or at least one landmark")
    source = "landmarks" if body.offset_deg is None else "manual"
    save_orientation(folder, body.offset_deg, source, landmarks, site_ip)


@app.post("/api/sites/{site_ip}/poses")
def measure_poses(site_ip: IPvAnyAddress, body: CameraRequest):
    """Locate the patrol poses with the last patrol images. The camera is not moved."""
    folder = capture_dir(site_ip, body.camera_id, "panorama.json")
    # The poses may have changed since the capture
    camera = next((c for c in get_cameras(str(site_ip)) if c["camera_id"] == body.camera_id), None)
    if not camera:
        raise HTTPException(404, "No such camera")
    try:
        locate_poses(folder, connect(str(site_ip)), camera)
    except requests.RequestException as e:
        raise HTTPException(502, f"Could not get the patrol images from {site_ip}: {e}") from e


DATA_DIR.mkdir(exist_ok=True)
app.mount("/data", StaticFiles(directory=DATA_DIR))
if FRONT_DIR.exists():
    app.mount("/", StaticFiles(directory=FRONT_DIR, html=True))
else:
    print("The front is not built: cd calibration_app/front && npm install && npm run build")

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="warning")
