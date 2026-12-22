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

import threading
from contextlib import asynccontextmanager
from pathlib import Path

import requests
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, IPvAnyAddress

from estimate_fov import FovError, estimate
from fetch_images import DATA_DIR, Settings, SiteCapture, active_streams, connect, existing_captures

FRONT_DIR = Path(__file__).parent / "front" / "dist"


class Job:
    def __init__(self, capture: SiteCapture):
        self.capture = capture
        self.thread = threading.Thread(target=capture.run)


jobs: dict[str, Job] = {}  # last job of each site
jobs_lock = threading.Lock()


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


class FovRequest(BaseModel):
    camera_id: str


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
def measure_fov(site_ip: IPvAnyAddress, body: FovRequest):
    """Measure the FOV from the capture on disk (about 30 s). Never contacts the site."""
    capture = existing_captures(str(site_ip)).get(body.camera_id)
    if not capture:
        raise HTTPException(404, "This camera has no capture")
    try:
        return estimate(DATA_DIR / str(site_ip) / capture["run"] / body.camera_id)
    except FovError as e:
        raise HTTPException(422, f"FOV not measured: {e}") from e


DATA_DIR.mkdir(exist_ok=True)
app.mount("/data", StaticFiles(directory=DATA_DIR))
if FRONT_DIR.exists():
    app.mount("/", StaticFiles(directory=FRONT_DIR, html=True))
else:
    print("The front is not built: cd calibration_app/front && npm install && npm run build")

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="warning")
