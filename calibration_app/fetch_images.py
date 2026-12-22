# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pyro-camera-api-client @ git+https://github.com/pyronear/pyro-engine.git@develop#subdirectory=pyro_camera_api/client",
#     "requests",
# ]
# ///
"""
Fetch calibration images from every camera of a site, through the pyro camera API.

PTZ cameras turn right from their first patrol pose and take one image every 10° over
400° (41 images: the last 40° see the start of the sweep again). Static cameras take one image.

    uv run calibration_app/fetch_images.py 192.168.255.218

Images go to calibration_app/data/<site_ip>/<date>/<camera_ip>/deg_<angle>.jpg, with a
sweep.json next to them. <angle> is the commanded angle: PTZ moves are timed, so the real
one drifts a little and has to be measured from the images.

THE SITE DETECTS NOTHING DURING THE SWEEP. pyro-engine restarts a stopped patrol by itself
unless a stream is active, so a stream is kept open on the camera being swept. The API allows
one stream per site, hence one camera at a time. Presets are never written.
"""

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import requests
from pyro_camera_api_client.client import PyroCameraAPIClient

API_PORT = 8081
DATA_DIR = Path(__file__).parent / "data"
DIRECTION = "Right"


class SweepAborted(RuntimeError):
    """The camera position is no longer known, or somebody else needs the camera."""


def active_streams(client: PyroCameraAPIClient) -> list[str]:
    status = client.get_stream_status()
    return (status.get("active_pipelines") or []) + (status.get("active_ffmpeg") or [])


def hold_camera(client: PyroCameraAPIClient, cam_ip: str) -> None:
    """Check that nothing else drives the camera, and reopen our stream if it died."""
    others = [ip for ip in active_streams(client) if ip != cam_ip]
    if others:
        raise SweepAborted(f"a stream was started on {others[0]}")
    if client.get_patrol_status(cam_ip)["patrol_running"]:
        raise SweepAborted("the patrol restarted during the sweep")
    client.start_stream(cam_ip)  # no-op when it is already running


def move(client: PyroCameraAPIClient, cam_ip: str, degrees: float, speed: int) -> None:
    """Turn by `degrees`. Only a 409 is retried: on any other error the camera may have moved."""
    for attempt in range(5):
        try:
            result = client.move_by_degrees(cam_ip, DIRECTION, degrees, speed=speed)
            break
        except requests.HTTPError as e:
            if e.response.status_code != 409 or attempt == 4:
                raise
            time.sleep(3)
    if result.get("interrupted"):
        raise SweepAborted("a move was interrupted by a stop command")


def capture(client: PyroCameraAPIClient, cam_ip: str, path: Path, width: int | None) -> bool:
    for attempt in range(1, 4):
        try:
            path.write_bytes(client.capture_jpeg(cam_ip, anonymize=False, width=width))
            return True
        except requests.RequestException as e:
            print(f"    capture failed ({attempt}/3): {e}")
            time.sleep(2)
    return False


def sweep(client: PyroCameraAPIClient, cam: dict, out_dir: Path, args: argparse.Namespace) -> bool:
    """Sweep one PTZ camera, then give it back as it was. Return True if no image is missing."""
    cam_ip = cam["camera_id"]
    start_pose = cam["poses"][0] if cam.get("poses") else None
    was_patrolling = client.get_patrol_status(cam_ip)["patrol_running"]
    n_steps = round(args.total / args.step)
    images = []

    try:
        client.start_stream(cam_ip)
        if was_patrolling and client.stop_patrol(cam_ip)["status"] != "stopped":
            raise SweepAborted("the patrol did not stop")
        if start_pose is None:
            print("  no patrol pose: starting from the current position")
        else:
            client.goto_preset(cam_ip, start_pose)
        if not client.get_speed_tables(cam_ip)["pan_speeds"]:
            print(f"  WARNING: no pan speed table for {cam['adapter']}, steps will not be {args.step:g}°")

        for i in range(n_steps + 1):
            hold_camera(client, cam_ip)
            if i:
                move(client, cam_ip, args.step, args.speed)
            time.sleep(args.settle)

            angle = i * args.step
            path = out_dir / f"deg_{angle:05.1f}.jpg"
            ok = capture(client, cam_ip, path, args.width or None)
            # The API azimuth is measured on Hikvision/Linovision, dead-reckoned on Reolink.
            view = client.get_azimuth(cam_ip)
            images.append({
                "file": path.name if ok else None,
                "commanded_deg": angle,
                "api_azimuth_deg": view["azimuth_deg"],
                "api_azimuth_source": view["source"],
                "zoom": view["zoom"],
                "h_fov_deg": view["h_fov_deg"],
            })
            print(f"  [{i + 1}/{n_steps + 1}] {angle:g}° {'ok' if ok else 'MISSING'}")
    finally:
        save_metadata(out_dir, cam, args, images, complete=len(images) == n_steps + 1)
        release(client, cam_ip, start_pose, was_patrolling)

    return all(im["file"] for im in images)


def release(client: PyroCameraAPIClient, cam_ip: str, start_pose: int | None, was_patrolling: bool) -> None:
    """Stop the camera, close our stream and restore the patrol. Each step is tried whatever happens."""

    def close_stream():
        if cam_ip in active_streams(client):  # stop_stream would close anybody's stream
            client.stop_stream()

    steps = [("stop the camera", lambda: client.stop_camera(cam_ip)), ("close the stream", close_stream)]
    if start_pose is not None:
        steps.append(("return to the first pose", lambda: client.goto_preset(cam_ip, start_pose)))
    if was_patrolling:
        steps.append(("RESTART THE PATROL", lambda: client.start_patrol(cam_ip)))
    for name, action in steps:
        try:
            action()
        except Exception as e:
            print(f"  WARNING: could not {name}: {e}")


def save_metadata(out_dir: Path, cam: dict, args: argparse.Namespace, images: list[dict], complete: bool) -> None:
    data = {
        "site_ip": args.site_ip,
        "camera": cam,
        "direction": DIRECTION,
        "step_deg": args.step,
        "total_deg": args.total,
        "complete": complete,
        "images": images,
    }
    (out_dir / "sweep.json").write_text(json.dumps(data, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch calibration images from every camera of a site")
    parser.add_argument("site_ip", nargs="?", help="VPN IP of the site (asked when missing)")
    parser.add_argument("--cam", help="only this camera IP")
    parser.add_argument("--step", type=float, default=10, help="degrees between two images")
    parser.add_argument("--total", type=float, default=400, help="degrees covered by the sweep")
    parser.add_argument("--speed", type=int, default=1, help="pan speed level, 1 is the most accurate")
    parser.add_argument("--settle", type=float, default=2, help="seconds to wait after a move")
    parser.add_argument("--width", type=int, default=1280, help="image width, 0 for the native resolution")
    args = parser.parse_args()
    args.site_ip = args.site_ip or input("Site IP: ").strip()

    client = PyroCameraAPIClient(f"http://{args.site_ip}:{API_PORT}", timeout=30)
    try:
        cameras = client.get_camera_infos()["cameras"]
        streaming = active_streams(client)
    except requests.RequestException as e:
        print(f"Cannot reach the camera API of {args.site_ip} (is the VPN up?): {e}")
        return 1
    if args.cam:
        cameras = [c for c in cameras if c["camera_id"] == args.cam]
    if not cameras:
        print("No camera found")
        return 1
    if streaming:
        print(f"Somebody is watching a live stream on {streaming[0]}, try again later")
        return 1

    run_dir = DATA_DIR / args.site_ip / datetime.now().strftime("%Y%m%d_%H%M%S")
    print(f"{len(cameras)} camera(s), images in {run_dir}")
    failed = []
    for cam in cameras:
        cam_ip = cam["camera_id"]
        print(f"\n{cam['name']} ({cam_ip}, {cam['type']})")
        out_dir = run_dir / cam_ip
        out_dir.mkdir(parents=True)
        try:
            if cam["type"] == "ptz":
                ok = sweep(client, cam, out_dir, args)
            else:
                ok = capture(client, cam_ip, out_dir / "static.jpg", args.width or None)
        except (requests.RequestException, SweepAborted) as e:
            print(f"  FAILED: {e}")
            ok = False
        if not ok:
            failed.append(cam_ip)

    print(f"\nDone, incomplete: {', '.join(failed)}" if failed else "\nDone, all images fetched")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("\nInterrupted")
