# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pyro-camera-api-client @ git+https://github.com/pyronear/pyro-engine.git@develop#subdirectory=pyro_camera_api/client",
#     "requests",
# ]
# ///
"""
Fetch calibration images from the cameras of a site, through the pyro camera API.

PTZ cameras turn right from their first patrol pose and take one image every 10° over
400° (41 images: the last 40° see the start of the sweep again). Static cameras take one image.
All cameras work in parallel.

    uv run calibration_app/fetch_images.py 10.0.0.12

Images go to calibration_app/data/<site_ip>/<date>/<camera_ip>/deg_<angle>.jpg, with a
sweep.json next to them. <angle> is the commanded angle: PTZ moves are timed, so the real
one drifts a little and has to be measured from the images.

THE SITE DETECTS NOTHING DURING THE CAPTURE. The camera API is put in maintenance, which stops the
patrols and pauses pyro-engine. The maintenance is short and extended while the capture works, so it
ends by itself if this computer is disconnected. Presets are never written.
"""

import argparse
import json
import sys
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import requests
from pyro_camera_api_client.client import PyroCameraAPIClient

API_PORT = 8081
DATA_DIR = Path(__file__).parent / "data"
DIRECTION = "Right"
MAINTENANCE_MIN = 15  # how long the site stays blind if this program dies


@dataclass
class Settings:
    step: float = 10  # degrees between two images
    total: float = 400  # degrees covered by the sweep
    speed: int = 1  # pan speed level, 1 is the most accurate
    settle: float = 2  # seconds to wait after a move
    width: int = 1280  # image width, 0 for the native resolution


class CaptureAborted(RuntimeError):
    """Cancelled, camera position no longer known, or somebody else needs the camera."""


def connect(site_ip: str) -> PyroCameraAPIClient:
    return PyroCameraAPIClient(f"http://{site_ip}:{API_PORT}", timeout=30)


def active_streams(client: PyroCameraAPIClient) -> list[str]:
    status = client.get_stream_status()
    return (status.get("active_pipelines") or []) + (status.get("active_ffmpeg") or [])


def orientation_inputs(capture_dir: Path) -> dict:
    """What an orientation depends on. It is out of date when they change."""
    site, fov = capture_dir.parent.parent / "site.json", capture_dir / "fov.json"
    return {
        "relief": "ign",  # to change with the terrain data
        "site": json.loads(site.read_text()) if site.exists() else None,
        "fov": zlib.crc32(fov.read_bytes()) if fov.exists() else None,
    }


def existing_captures(site_ip: str) -> dict[str, dict]:
    """Best capture of each camera: the last complete one, else the last one with images."""
    best: dict[str, dict] = {}
    for meta in sorted((DATA_DIR / site_ip).glob("*/*/sweep.json"), reverse=True):
        sweep = json.loads(meta.read_text())
        files = [im["file"] for im in sweep["images"] if im["file"]]
        # A quick try (--total 20) is not a capture: a PTZ needs a full turn
        total = max(sweep["total_deg"], 360) if sweep["camera"]["type"] == "ptz" else 0
        expected = round(total / sweep["step_deg"]) + 1
        run, cam_ip = meta.parts[-3:-1]
        capture = {"run": run, "files": files, "expected": expected, "complete": len(files) == expected}
        capture["first_api_azimuth_deg"] = sweep["images"][0].get("api_azimuth_deg") if sweep["images"] else None
        for name in ("fov", "panorama", "orientation", "poses"):  # written by the next steps
            result = meta.with_name(f"{name}.json")
            capture[name] = json.loads(result.read_text()) if result.exists() else None
        if capture["panorama"]:
            capture["panorama"]["version"] = meta.with_name("panorama.json").stat().st_mtime_ns // 1_000_000
        if capture["orientation"]:
            capture["orientation"]["stale"] = capture["orientation"].get("inputs") != orientation_inputs(meta.parent)
        if files and (cam_ip not in best or (capture["complete"] and not best[cam_ip]["complete"])):
            best[cam_ip] = capture
    return best


class SiteCapture:
    """One capture on some cameras of a site. `progress` can be read while `run` is working."""

    def __init__(self, client: PyroCameraAPIClient, site_ip: str, cameras: list[dict], settings: Settings):
        self.client = client
        self.site_ip = site_ip
        self.cameras = cameras
        self.settings = settings
        self.run_dir = DATA_DIR / site_ip / datetime.now().strftime("%Y%m%d_%H%M%S")
        self.cancel = threading.Event()
        self.warnings: list[str] = []
        self.progress = {
            c["camera_id"]: {"status": "running", "done": 0, "total": self._n_images(c), "message": ""}
            for c in cameras
        }
        ptz = [c["camera_id"] for c in cameras if c["type"] == "ptz"]
        self._ptz = ptz
        self._in_maintenance = False
        self._maintenance_lock = threading.Lock()

    def _n_images(self, cam: dict) -> int:
        return round(self.settings.total / self.settings.step) + 1 if cam["type"] == "ptz" else 1

    def run(self) -> bool:
        """Capture every camera, then give the site back as it was. Return True if no image is missing."""
        patrolling: list[str] = []
        try:
            patrolling = [ip for ip in self._ptz if self.client.get_patrol_status(ip)["patrol_running"]]
            if self._ptz:
                self._start_maintenance()
            with ThreadPoolExecutor(len(self.cameras)) as pool:
                try:
                    list(pool.map(self._capture_camera, self.cameras))
                except BaseException:  # Ctrl-C: the pool waits for its threads, so tell them to stop
                    self.cancel.set()
                    raise
        except (requests.RequestException, CaptureAborted) as e:
            for state in self.progress.values():
                if state["status"] == "running":
                    state.update(status="failed", message=str(e))
        finally:
            self._release(patrolling)
        return all(s["status"] == "done" for s in self.progress.values())

    def _start_maintenance(self) -> None:
        """Stop every patrol and pause the detection, without ever taking over somebody else's maintenance."""
        try:
            active = self.client.get_maintenance()["active"]
        except requests.HTTPError as e:
            if e.response.status_code != 404:
                raise
            raise CaptureAborted("this site has no maintenance mode, update pyro-engine first") from e
        if active:
            raise CaptureAborted("a maintenance is already in progress on this site")
        self._in_maintenance = True  # even without an answer, it may have started
        patrols = self.client.start_maintenance(MAINTENANCE_MIN)["patrols"]
        if busy := [ip for ip, state in patrols.items() if state != "stopped"]:
            raise CaptureAborted(f"the patrol of {busy[0]} did not stop, try again")

    def _extend_maintenance(self) -> None:
        with self._maintenance_lock:
            state = self.client.get_maintenance()
            if not state["active"]:
                raise CaptureAborted("the maintenance was ended by somebody else")
            if state["remaining_s"] < MAINTENANCE_MIN * 60 / 2:
                self.client.start_maintenance(MAINTENANCE_MIN)

    def _check(self, cam_ip: str) -> None:
        """Check that nothing else drives the camera."""
        if self.cancel.is_set():
            raise CaptureAborted("cancelled")
        if self.client.get_patrol_status(cam_ip)["patrol_running"]:
            raise CaptureAborted("the patrol restarted during the sweep, try again")
        if streaming := active_streams(self.client):
            raise CaptureAborted(f"somebody is watching a live stream on {streaming[0]}")
        self._extend_maintenance()

    def _capture_camera(self, cam: dict) -> None:
        cam_ip = cam["camera_id"]
        state = self.progress[cam_ip]
        out_dir = self.run_dir / cam_ip
        try:
            out_dir.mkdir(parents=True)
            if cam["type"] == "ptz":
                missing = self._sweep(cam, out_dir)
            else:
                missing = 0 if self._take_image(cam_ip, out_dir / "static.jpg") else 1
                state["done"] = 1
                self._save_metadata(out_dir, cam, [{"file": None if missing else "static.jpg"}])
            if missing:
                state.update(status="failed", message=f"{missing} image(s) missing")
            else:
                state["status"] = "done"
        except Exception as e:  # one camera must not take the others down
            state.update(status="failed", message=str(e))
        print(f"{cam_ip}: {state['status']} {state['message']}")

    def _sweep(self, cam: dict, out_dir: Path) -> int:
        """Sweep one PTZ camera and return the number of missing images."""
        cam_ip, s = cam["camera_id"], self.settings
        if cam.get("poses"):
            self.client.goto_preset(cam_ip, cam["poses"][0])
        else:
            self.warnings.append(f"{cam_ip} has no patrol pose, its sweep started from where it was")
        if not self.client.get_speed_tables(cam_ip)["pan_speeds"]:
            self.warnings.append(f"no pan speed table for {cam_ip} ({cam['adapter']}), steps are not really {s.step:g}°")

        images: list[dict] = []
        total = self._n_images(cam)
        for i in range(total):
            self._check(cam_ip)
            if i:
                self._move(self.client.move_by_degrees, cam_ip, DIRECTION, s.step, speed=s.speed)
            self.cancel.wait(s.settle)

            angle = i * s.step
            path = out_dir / f"deg_{angle:05.1f}.jpg"
            ok = self._take_image(cam_ip, path)
            # The API azimuth is measured on Hikvision/Linovision, dead-reckoned on Reolink.
            view = self.client.get_azimuth(cam_ip)
            images.append({
                "file": path.name if ok else None,
                "commanded_deg": angle,
                "api_azimuth_deg": view["azimuth_deg"],
                "api_azimuth_source": view["source"],
                "zoom": view["zoom"],
                "h_fov_deg": view["h_fov_deg"],
            })
            self._save_metadata(out_dir, cam, images)
            self.progress[cam_ip]["done"] = i + 1
            print(f"{cam_ip}: [{i + 1}/{total}] {angle:g}° {'ok' if ok else 'MISSING'}")
        self._check(cam_ip)  # the last images are only good if the patrol is still stopped
        return sum(im["file"] is None for im in images)

    def _move(self, action, *args, **options) -> None:
        """Move the camera. Only a 409 is retried: on any other error the camera may have moved."""
        for attempt in range(5):
            try:
                result = action(*args, **options)
                break
            except requests.HTTPError as e:
                if e.response.status_code != 409 or attempt == 4:
                    raise
                time.sleep(3)
        if result.get("interrupted"):
            raise CaptureAborted("a move was interrupted by a stop command")

    def _take_image(self, cam_ip: str, path: Path, width: int = 0) -> bool:
        width = width or self.settings.width
        for attempt in range(1, 4):
            try:
                path.write_bytes(self.client.capture_jpeg(cam_ip, anonymize=False, width=width or None))
                return True
            except requests.RequestException as e:
                print(f"{cam_ip}: capture failed ({attempt}/3): {e}")
                self.cancel.wait(2)
        return False

    def _save_metadata(self, out_dir: Path, cam: dict, images: list[dict]) -> None:
        data = {
            "site_ip": self.site_ip,
            "camera": cam,
            "direction": DIRECTION,
            "step_deg": self.settings.step,
            "total_deg": self.settings.total if cam["type"] == "ptz" else 0,
            "images": images,
        }
        tmp = out_dir / "sweep.json.tmp"
        tmp.write_text(json.dumps(data, indent=2))
        tmp.replace(out_dir / "sweep.json")  # the web app may be reading it

    def _release(self, patrolling: list[str]) -> None:
        """End our maintenance and restore the patrols. Each step is tried whatever happens."""

        def attempt(name, action, *args):
            try:
                action(*args)
            except Exception as e:
                self.warnings.append(f"could not {name}: {e}")

        if not self._in_maintenance:
            return  # nothing was touched
        attempt(f"end the maintenance, it ends by itself within {MAINTENANCE_MIN} min", self.client.stop_maintenance)
        for cam in self.cameras:
            cam_ip = cam["camera_id"]
            if cam_ip in patrolling:  # the patrol starts by going to the first pose
                attempt(f"RESTART THE PATROL of {cam_ip}", self.client.start_patrol, cam_ip)
            elif cam_ip in self._ptz and cam.get("poses"):
                attempt(f"send {cam_ip} back to its first pose", self.client.goto_preset, cam_ip, cam["poses"][0])


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch calibration images from the cameras of a site")
    parser.add_argument("site_ip", nargs="?", help="VPN IP of the site (asked when missing)")
    parser.add_argument("--cam", help="only this camera IP")
    parser.add_argument("--step", type=float, default=Settings.step, help="degrees between two images")
    parser.add_argument("--total", type=float, default=Settings.total, help="degrees covered by the sweep")
    parser.add_argument("--speed", type=int, default=Settings.speed, help="pan speed level, 1 is the most accurate")
    parser.add_argument("--settle", type=float, default=Settings.settle, help="seconds to wait after a move")
    parser.add_argument("--width", type=int, default=Settings.width, help="image width, 0 for the native resolution")
    args = parser.parse_args()
    site_ip = args.site_ip or input("Site IP: ").strip()

    client = connect(site_ip)
    try:
        cameras = client.get_camera_infos()["cameras"]
        streaming = active_streams(client)
    except requests.RequestException as e:
        print(f"Cannot reach the camera API of {site_ip} (is the VPN up?): {e}")
        return 1
    if args.cam:
        cameras = [c for c in cameras if c["camera_id"] == args.cam]
    if not cameras:
        print("No camera found")
        return 1
    if streaming:
        print(f"Somebody is watching a live stream on {streaming[0]}, try again later")
        return 1

    settings = Settings(args.step, args.total, args.speed, args.settle, args.width)
    capture = SiteCapture(client, site_ip, cameras, settings)
    print(f"{len(cameras)} camera(s), images in {capture.run_dir}")
    try:
        ok = capture.run()
    finally:
        for warning in capture.warnings:
            print(f"WARNING: {warning}")
    print("Done, all images fetched" if ok else "Done, some cameras are incomplete")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("\nInterrupted")
