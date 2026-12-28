# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pyro-camera-api-client @ git+https://github.com/pyronear/pyro-engine.git@develop#subdirectory=pyro_camera_api/client",
#     "requests",
#     "numpy",
#     "opencv-python-headless",
#     "scipy",
# ]
# ///
"""
Measure how fast the PTZ cameras of a site turn, at each speed and in each direction.

    uv run calibration_app/calibrate_speeds.py 10.0.0.12 --cam 192.168.1.11

The camera needs a capture with a measured FOV (see the README). It turns right then left, and down
then up, for several durations. Each image is located in the sweep, which gives the real angle of each
move, even when the images before and after have nothing in common. Then, for each speed and direction:

    angle = speed * duration + bias        (the bias is what the camera still turns after the stop)

Some moves are not used in this fit: they check that it predicts the right angle.
The result goes to calibration_app/data/<site_ip>/speeds/<date>/<camera_ip>/speeds.json.

THE SITE DETECTS NOTHING MEANWHILE, about 20 to 30 minutes: same maintenance as fetch_images.py.
The speed tables of pyro-engine are not changed.
"""

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import requests
from scipy.optimize import least_squares

import fetch_images
from estimate_fov import detect
from fetch_images import Settings, SiteCapture, active_streams, connect, existing_captures
from orientation import locate_poses, middle, views, wrap

DURATIONS = {"pan": (0.3, 1, 2.5, 6), "tilt": (0.3, 0.7, 1.2, 2)}  # s. Tilted further, the sweep is out of view
CHECKS = {"pan": ((1, 4), (3, 4), (5, 4), (5, 11)), "tilt": ((1, 1.6), (3, 1.6))}  # (speed, s), about 90° at most
SPEEDS = {"pan": (1, 2, 3, 4, 5), "tilt": (1, 2, 3)}
DIRECTIONS = {"pan": ("Right", "Left"), "tilt": ("Down", "Up")}  # there and back
REPEAT = 2
OUTLIER_DEG = 0.3
MAX_SPREAD_DEG = 0.5  # between the headings given by several images of the sweep


def plan() -> list[dict]:
    """Every move, in order. A move without direction goes back to the starting pose."""
    moves = []
    for axis, speeds in SPEEDS.items():
        for speed in speeds:
            moves.append({"direction": None})  # right and left do not cancel exactly
            tests = [(d, False) for d in DURATIONS[axis] for _ in range(REPEAT)]
            tests += [(d, True) for s, d in CHECKS[axis] if s == speed]
            moves += [
                {"axis": axis, "direction": direction, "speed": speed, "duration_s": d, "check": check}
                for d, check in tests for direction in DIRECTIONS[axis]
            ]
    return moves


def clearest_pose(capture_dir: Path, poses: dict) -> int | None:
    """The located pose which is the furthest from what is close to the camera."""
    fov = json.loads((capture_dir / "fov.json").read_text())
    close = [fov["headings_deg"][name] for step in fov["replaced_steps"] for name in step]
    # Not the last known headings: the camera must match the sweep now
    located = {int(p): v["heading_deg"] for p, v in poses.items()
               if v["heading_deg"] is not None and not v["message"].startswith("last known")}
    if not located:
        return None
    return max(located, key=lambda p: min((abs(wrap(located[p] - h)) for h in close), default=180))


class SpeedCapture(SiteCapture):
    """Move the cameras and take an image after each move. `starts` is the starting pose of each one, `sweeps` the
    folder of its full turn."""

    def __init__(self, client, site_ip: str, cameras: list[dict], settings: Settings,
                 starts: dict[str, int], sweeps: dict[str, Path]):
        super().__init__(client, site_ip, cameras, settings)
        self.starts, self.sweeps = starts, sweeps
        self.run_dir = fetch_images.DATA_DIR / site_ip / "speeds" / self.run_dir.name

    def _n_images(self, cam: dict) -> int:
        return len(plan())

    def _sweep(self, cam: dict, out_dir: Path) -> int:
        cam_ip = cam["camera_id"]
        sweep = self.sweeps[cam_ip]
        width = json.loads((sweep / "fov.json").read_text())["image_width_px"]  # to compare the images
        data = {"camera": cam, "sweep": str(sweep.relative_to(fetch_images.DATA_DIR)),
                "tables": self.client.get_speed_tables(cam_ip), "moves": []}
        moves = plan()
        for i, move in enumerate(moves):
            self._check(cam_ip)
            if move["direction"]:
                self._move(self.client.move_for_duration, cam_ip, move["direction"], move["duration_s"], speed=move["speed"])
            else:
                self._move(self.client.goto_preset, cam_ip, self.starts[cam_ip])
            self.cancel.wait(self.settings.settle)
            path = out_dir / f"{i:03}.jpg"
            data["moves"].append({**move, "file": path.name if self._take_image(cam_ip, path, width) else None})
            tmp = out_dir / "moves.json.tmp"  # an interrupted write must not lose the moves already made
            tmp.write_text(json.dumps(data, indent=2))
            tmp.replace(out_dir / "moves.json")
            self.progress[cam_ip]["done"] = i + 1
            print(f"{cam_ip}: [{i + 1}/{len(moves)}] {move['direction'] or 'start'}")
        self._check(cam_ip)
        return sum(m["file"] is None for m in data["moves"])


def locate(folder: Path, files: list[str | None], capture_dir: Path) -> list[tuple[float, float] | None]:
    """Heading and elevation of each image, None when the sweep does not give them."""
    fov = json.loads((capture_dir / "fov.json").read_text())
    names, headings = zip(*fov["headings_deg"].items())
    with ThreadPoolExecutor() as pool:
        sweep = list(pool.map(lambda name: detect(capture_dir / name), names))

        def one(file):
            if not file:
                return None
            image = detect(folder / file)
            # One image of the sweep out of 3 is usually enough to know where to look
            rough = (views(sweep, headings, image, fov, range(0, len(names), 3), pool)
                     or views(sweep, headings, image, fov, [i for i in range(len(names)) if i % 3], pool))
            if not rough:
                return None
            near = [i for i, h in enumerate(headings) if abs(wrap(h - middle(rough)[0])) < 20]
            found = views(sweep, headings, image, fov, near, pool) or rough
            heading, elevation, spread = middle(found)
            return (heading, elevation) if spread < MAX_SPREAD_DEG else None

        return [one(file) for file in files]


def fit(moves: list[dict]) -> dict | None:
    """Speed and bias of the moves of one speed and direction. None without 3 durations."""
    used = [m for m in moves if not m["check"] and m["angle_deg"] is not None]
    if len({m["duration_s"] for m in used}) < 3:
        return None
    t, angle = (np.array([m[key] for m in used]) for key in ("duration_s", "angle_deg"))
    # A wrong angle must not pull the line
    line = least_squares(lambda x: x[0] * t + x[1] - angle, np.polyfit(t, angle, 1), loss="soft_l1", f_scale=0.1).x
    errors = line[0] * t + line[1] - angle
    good = np.abs(errors) <= OUTLIER_DEG
    return {
        "speed_deg_s": round(float(line[0]), 4),
        "bias_deg": round(float(line[1]), 4),
        "error_deg": round(float(np.sqrt(np.mean(errors[good] ** 2))), 2) if good.any() else None,
        "moves": len(used),
        "outliers": int((~good).sum()),
        "checks": [
            {"duration_s": m["duration_s"], "angle_deg": round(m["angle_deg"], 2),
             "predicted_deg": round(float(line[0] * m["duration_s"] + line[1]), 2)}
            for m in moves if m["check"] and m["angle_deg"] is not None
        ],
    }


def analyse(folder: Path) -> dict:
    """Measure the moves of a camera and save its speeds in speeds.json."""
    data = json.loads((folder / "moves.json").read_text())
    moves = data["moves"]
    places = locate(folder, [m["file"] for m in moves], fetch_images.DATA_DIR / data["sweep"])
    for i, move in enumerate(moves):
        if not move["direction"]:
            continue
        before, after = places[i - 1], places[i]
        move["angle_deg"] = None
        if before and after:
            pan, tilt = float(wrap(after[0] - before[0])), after[1] - before[1]
            move["angle_deg"] = {"Right": pan, "Left": -pan, "Up": tilt, "Down": -tilt}[move["direction"]]
    result = {**data, "speeds": {}}
    for axis, directions in DIRECTIONS.items():
        for direction in directions:
            result["speeds"][direction] = {
                str(speed): fit([m for m in moves if m["direction"] == direction and m["speed"] == speed])
                for speed in SPEEDS[axis]
            }
    (folder / "speeds.json").write_text(json.dumps(result, indent=2))
    return result


def show(result: dict) -> None:
    tables = result["tables"]
    print(f"\n{result['camera']['camera_id']} ({result['camera']['adapter']})")
    print("direction speed    °/s   bias  error | pyro-engine °/s  bias | checks: measured (predicted)")
    for axis, directions in DIRECTIONS.items():
        for direction in directions:
            for speed, r in result["speeds"][direction].items():
                old = [(tables.get(f"{axis}_{name}") or {}).get(speed) for name in ("speeds", "bias")]
                old = "  ".join("   ?  " if x is None else f"{x:6.3f}" for x in old)
                if r is None:
                    print(f"{direction:9} {speed:>5}  not measured: too few images match the sweep")
                    continue
                checks = ", ".join(f"{c['angle_deg']}° ({c['predicted_deg']}°)" for c in r["checks"])
                lost = f"  {r['outliers']} of {r['moves']} moves disagree" if r["outliers"] else ""
                print(f"{direction:9} {speed:>5} {r['speed_deg_s']:6.3f} {r['bias_deg']:6.3f} {r['error_deg'] if r['error_deg'] is not None else '?':>6} |"
                      f"          {old} | {checks}{lost}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure the pan and tilt speeds of the cameras of a site")
    parser.add_argument("site_ip", help="VPN IP of the site")
    parser.add_argument("--cam", help="only this camera IP")
    parser.add_argument("--pose", type=int, help="start from this patrol pose, without looking at the last patrol "
                        "images (with --cam)")
    parser.add_argument("--analyse", metavar="DATE", help="measure again the images of this folder of speeds/, "
                        "without the camera")
    args = parser.parse_args()
    if args.pose is not None and not args.cam:
        parser.error("--pose needs --cam")

    if args.analyse:
        run_dir = fetch_images.DATA_DIR / args.site_ip / "speeds" / args.analyse
        cam_ips = [p.parent.name for p in sorted(run_dir.glob("*/moves.json")) if args.cam in (None, p.parent.name)]
        ok = bool(cam_ips)
    else:
        client = connect(args.site_ip)
        try:
            cameras = [c for c in client.get_camera_infos()["cameras"] if args.cam in (None, c["camera_id"])]
            streaming = active_streams(client)
        except requests.RequestException as e:
            print(f"Cannot reach the camera API of {args.site_ip} (is the VPN up?): {e}")
            return 1
        cameras = [c for c in cameras if c["type"] == "ptz" and c["adapter"].startswith("reolink") and c["poses"]]
        if not cameras:
            print("No Reolink PTZ camera with patrol poses found")
            return 1
        if streaming:
            print(f"Somebody is watching a live stream on {streaming[0]}, try again later")
            return 1
        captures = existing_captures(args.site_ip)
        starts, sweeps = {}, {}
        for cam in cameras:
            cam_ip = cam["camera_id"]
            capture = captures.get(cam_ip)
            if not capture or not (capture["fov"] or {}).get("reliable"):
                print(f"{cam_ip}: capture the camera and measure its FOV first")
                return 1
            folder = sweeps[cam_ip] = fetch_images.DATA_DIR / args.site_ip / capture["run"] / cam_ip
            if args.pose is not None and args.pose not in cam["poses"]:
                print(f"{cam_ip}: no patrol pose {args.pose}, there are {cam['poses']}")
                return 1
            starts[cam_ip] = args.pose
            if args.pose is None:
                starts[cam_ip] = clearest_pose(folder, locate_poses(folder, client, cam))
            if starts[cam_ip] is None:
                print(f"{cam_ip}: no patrol image matches the sweep (night, fog, or the camera moved), try again later "
                      "or choose a pose with --pose")
                return 1
        run = SpeedCapture(client, args.site_ip, cameras, Settings(), starts, sweeps)
        run_dir, cam_ips = run.run_dir, [c["camera_id"] for c in cameras]
        print(f"{len(cameras)} camera(s), {len(plan())} images each, in {run_dir}")
        try:
            ok = run.run()
        finally:
            for warning in run.warnings:
                print(f"WARNING: {warning}")

    for cam_ip in cam_ips:
        if (run_dir / cam_ip / "moves.json").exists():
            show(analyse(run_dir / cam_ip))
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("\nInterrupted")
