# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pyro-camera-api-client @ git+https://github.com/pyronear/pyro-engine.git@develop#subdirectory=pyro_camera_api/client",
#     "requests",
#     "fastapi",
#     "uvicorn",
#     "pillow",
#     "numpy",
#     "opencv-python-headless",
#     "scipy",
# ]
# ///
"""Checks of the orientation on made-up data, no camera needed: uv run calibration_app/test_orientation.py"""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
import requests
from PIL import Image

import calibrate_speeds
import fetch_images
import server
from estimate_fov import FovError, Pair, Turn
from orientation import align, align_line, bearing, fit_landmarks, level, locate_poses, place_seen, sky_limit, wrap

OFFSET, TILT = 101.0, (-6.0, -8.0, 0.3)  # a camera on a roof
azimuths = np.radians(np.arange(0, 360, 0.1))
rng = np.random.default_rng(0)
sky = 5 + sum(rng.normal(0, 4 / k) * np.sin(k * azimuths + rng.uniform(0, 6)) for k in range(1, 25))


def seen_by_camera(sky):
    """Elevation of the horizon at each heading of the tilted camera."""
    elevations = np.arange(-30, 30, 0.05)[:, None]
    heading, elevation = level(np.arange(3600) * 0.1, np.broadcast_to(elevations, (1200, 3600)), TILT)
    above = elevation > np.interp((heading + OFFSET) % 360, np.arange(3600) * 0.1, sky, period=360)
    return elevations[above.argmax(0), 0]


limit = seen_by_camera(sky) + rng.normal(0, 0.1, 3600)
limit[300:1100] = np.maximum(limit[300:1100], 9)  # a roof
limit[2700:3300] = np.nan  # trees up to the top of the image
found = align_line(limit, sky)
print(found)
assert found["confident"]
assert abs(wrap(found["offset_deg"] - OFFSET)) < 0.2
assert np.abs(np.subtract(found["tilt"], TILT)).max() < 0.3

assert not align_line(limit, sky[::-1])["confident"], "another place"
assert not align_line(seen_by_camera(np.zeros(3600)), np.zeros(3600))["confident"], "flat country"

# Landmarks at several heights give the same offset only if the tilt is used
marks = [{"heading_deg": h, "elevation_deg": e, "azimuth_deg": float(level(h, e, TILT)[0] + OFFSET) % 360}
         for h, e in ((10, 8), (120, -9), (250, 3))]
offset, fitted = fit_landmarks(marks, None, tilt=TILT)
assert abs(offset - OFFSET) < 0.01 and all(abs(m["error_deg"]) < 0.01 for m in fitted)
assert max(abs(m["error_deg"]) for m in fit_landmarks(marks, None)[1]) > 0.3

# The same ridge seen twice, 2° apart: nothing can tell which one is right
ridge = np.where(np.abs(np.arange(3600) - 1800) < 60, 4 + np.sin(np.arange(3600) / 7), np.nan)
twins = np.zeros(3600)
for shift in (1000, 1020):
    twins = np.maximum(twins, np.nan_to_num(np.roll(ridge, shift), nan=0))
found = align_line(ridge, twins)
print("twin ridges", found)
assert not found["confident"] and found["uncertainty_deg"] >= 2

# Trees and roofs that happen to look like the terrain of another direction
fake = np.roll(sky, -1200)
found = align_line(np.where(fake > sky + 1, fake, np.nan), sky)
print("obstacles that look like the terrain", found)

# A direction gives a place of the map, or nothing in the sky and too close to the camera
depth = np.full((800, 3600), 5000.0)
depth[:400], depth[700:] = np.inf, 0
place = place_seen(45, 5, depth, 123.4, -10)
azimuth, distance = bearing(45, 5, place["lat"], place["lon"])
assert abs(azimuth - 123.4) < 0.01 and abs(distance - 5000) < 5
assert place_seen(45, 5, depth, 123.4, 10) is None and place_seen(45, 5, depth, 123.4, -35) is None

# The FOV is found up to the limits of the range, where most distortions are impossible
for fov_deg in (35.5, 55, 79):
    focal = 640 / np.tan(np.radians(fov_deg / 2))

    def seen_after(i, j, step=10.0):
        """Points of image i, and where they are in image j."""
        angle = np.radians((j - i) * step)
        a = np.stack([rng.uniform(-300, 640, 80), rng.uniform(-300, 300, 80)], 1)
        x, z = a[:, 0] / focal, 1.0
        x, z = x * np.cos(angle) - z * np.sin(angle), x * np.sin(angle) + z * np.cos(angle)
        return Pair(i, j, a, np.stack([x / z, a[:, 1] / focal / z], 1) * focal)

    turn = Turn(list(range(0, 410, 10)), 640, [seen_after(i, i + 1) for i in range(40)], [seen_after(i, i + 36) for i in range(5)])
    k = turn.distortion()
    assert abs(turn.fov(turn.focal(k), k) - fov_deg) < 0.1, fov_deg

# A close wall makes some steps look larger, and two images may not match: the FOV must not change
focal = 640 / np.tan(np.radians(26))
chain = [seen_after(i, i + 1, 11.5 if 10 <= i < 20 else 10.0) for i in range(40) if i != 30]
loops = [seen_after(i, i + 36) for i in range(5)]
turn = Turn(list(range(0, 410, 10)), 640, chain, loops)
k = turn.distortion()
assert abs(turn.fov(turn.focal(k), k) - 52) > 1, "the wall has no effect: this checks nothing"
while turn.replace_steps(turn.focal(k), k):
    k = turn.distortion()
assert turn.replaced == [*range(10, 20), 30]
assert abs(turn.fov(turn.focal(k), k) - 52) < 0.1
assert np.abs(np.diff(turn.solve(turn.focal(k), k)[0]) - 10).max() < 0.05

try:
    Turn([0, 10, 20], 640, [], [])
    raise AssertionError("no match at all must be refused")
except FovError:
    pass

# Removing a wrong step may also remove the only pairs that measure its neighbours
turn = Turn([0, 10, 20, 30], 640, [seen_after(0, 2, 10), seen_after(1, 2, 15), seen_after(1, 3, 10)], [])
try:
    turn.replace_steps(focal, 0)
    raise AssertionError("too few steps left must be refused")
except FovError:
    pass

# Only sky, or only ground, is not a horizon
assert not sky_limit(np.full((100, 400, 3), 200, np.uint8)).any()
assert not sky_limit(np.full((100, 400, 3), 30, np.uint8)).any()

with tempfile.TemporaryDirectory() as tmp:
    folder = Path(tmp) / "10.0.0.1" / "20260101_000000" / "cam"
    folder.mkdir(parents=True)

    # From the image of a panorama: textured ground under a bright sky, black borders
    top, height = 25, 800
    row = (top - limit) * 20
    rows = np.arange(height)[:, None]
    ground = rows > np.interp(np.arange(7200) / 2, np.arange(3600), np.nan_to_num(row, nan=0))
    texture = cv2.GaussianBlur(rng.normal(80, 60, (height, 7200)).astype(np.float32), (0, 0), 1.5)
    image = np.where(ground, np.clip(texture, 20, 140), 210).astype(np.uint8)
    image[:20] = image[-30:] = 0
    cv2.imwrite(str(folder / "panorama.jpg"), image)
    (folder / "panorama.json").write_text(json.dumps({"height": height, "top_deg": top}))
    found = align(folder, sky)
    print("from an image", found)
    assert found["confident"] and abs(wrap(found["offset_deg"] - OFFSET)) < 0.5

    # The saved tilt always goes with the saved offset, and a changed input makes both out of date
    site_file = folder.parent.parent / "site.json"
    site_file.write_text('{"lat": 45, "lon": 5, "mast_m": 5}')
    camera = {"id": "0", "camera_id": "cam", "type": "static", "poses": [], "azimuths": []}
    sweep = {"camera": camera, "total_deg": 0, "step_deg": 10, "images": [{"file": "a.jpg"}]}
    (folder / "sweep.json").write_text(json.dumps(sweep))
    terrain = {"offset_deg": OFFSET, "tilt": list(TILT), "confident": False}
    marks = [{k: m[k] for k in ("heading_deg", "elevation_deg", "azimuth_deg")} for m in marks]
    with patch.object(server, "DATA_DIR", Path(tmp)), patch.object(fetch_images, "DATA_DIR", Path(tmp)):
        def saved():
            return fetch_images.existing_captures("10.0.0.1")["cam"]["orientation"]

        server.save_orientation(folder, OFFSET, "terrain", [], "10.0.0.1", terrain)
        assert saved()["tilt"] == list(TILT) and not saved()["stale"]
        server.save_orientation(folder, None, "landmarks", marks, "10.0.0.1")
        assert saved()["tilt"] == list(TILT)
        far = [{**m, "azimuth_deg": (m["azimuth_deg"] + 90) % 360} for m in marks]
        server.save_orientation(folder, None, "landmarks", far, "10.0.0.1")
        assert saved()["tilt"] == [0, 0, 0]
        site_file.write_text('{"lat": 45.1, "lon": 5, "mast_m": 5}')
        assert saved()["stale"]
        server.save_orientation(folder, 100, "manual", [], "10.0.0.1")
        assert saved()["stale"], "a small adjustment does not make the terrain alignment valid again"
        server.save_orientation(folder, OFFSET, "terrain", [], "10.0.0.1", terrain)
        assert not saved()["stale"]

    # A patrol image with another zoom is refused, the same view is located
    scene = cv2.GaussianBlur(rng.integers(0, 255, (720, 1280, 3)).astype(np.float32), (0, 0), 3)
    scene = cv2.normalize(scene, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)
    cv2.imwrite(str(folder / "a.jpg"), scene)
    fov = {"focal_px": 1300, "distortion_k": 0, "image_width_px": 1280, "pan_axis": [0, -1, 0], "headings_deg": {"a.jpg": 0}}
    (folder / "fov.json").write_text(json.dumps(fov))
    zoomed = cv2.resize(scene[180:540, 320:960], (1280, 720), interpolation=cv2.INTER_CUBIC)

    class Client:
        def get_latest_image(self, _, pose):
            return Image.fromarray(cv2.cvtColor((scene, zoomed)[pose], cv2.COLOR_BGR2RGB))

    poses = locate_poses(folder, Client(), {"camera_id": "cam", "poses": [0, 1]})  # not those of the capture
    print(poses)
    assert abs(wrap(poses["0"]["heading_deg"])) < 0.05 and "single image" in poses["0"]["message"]
    assert poses["1"]["heading_deg"] is None and "zoom" in poses["1"]["message"]

    # At night nothing matches: the last headings are kept
    night = Image.fromarray(cv2.GaussianBlur(rng.integers(0, 60, (720, 1280)).astype(np.uint8), (0, 0), 3)).convert("RGB")
    dark = type("Dark", (), {"get_latest_image": lambda *_: night})()
    kept = locate_poses(folder, dark, {"camera_id": "cam", "poses": [0, 1]})
    assert kept["0"]["heading_deg"] == poses["0"]["heading_deg"] and "night" in kept["0"]["message"]
    assert kept["1"]["heading_deg"] is None and "night" in kept["1"]["message"]


class Site:
    """Camera API of a site with two patrolling cameras."""

    def __init__(self, maintenance=False, remaining_s=900, fail_at=None, has_maintenance=True):
        self.active, self.remaining_s, self.fail_at, self.has_maintenance = maintenance, remaining_s, fail_at, has_maintenance
        self.calls, self.images, self.streams = [], 0, []

    def get_maintenance(self):
        if not self.has_maintenance:
            response = requests.Response()
            response.status_code = 404
            raise requests.HTTPError(response=response)
        return {"active": self.active, "remaining_s": self.remaining_s}

    def start_maintenance(self, minutes):
        self.calls.append("start_maintenance")
        self.active, self.remaining_s = True, minutes * 60
        return {"active": True, "patrols": {"cam": "stopped", "other": "stopped"}}

    def stop_maintenance(self):
        self.calls.append("stop_maintenance")
        self.active = False

    def get_patrol_status(self, _):
        return {"patrol_running": not self.active}

    def start_patrol(self, _):
        assert not self.active, "the API refuses a patrol during a maintenance"
        self.calls.append("start_patrol")

    def capture_jpeg(self, *_, **__):
        self.images += 1
        self.remaining_s -= 300
        if self.images == self.fail_at:
            self.active = False
        return b""

    def get_stream_status(self):
        return {"active_pipelines": self.streams, "active_ffmpeg": []}

    def get_speed_tables(self, _):
        return {"pan_speeds": {"1": 1.5}}

    def get_azimuth(self, _):
        return {"azimuth_deg": 0, "source": "tracked", "zoom": 0, "h_fov_deg": 54.2}

    def goto_preset(self, *_):
        assert self.active, "the camera moved before the patrols were stopped"

    def move_by_degrees(self, *_, **__):
        assert self.active, "the camera moved before the patrols were stopped"
        return {}


def capture(site):
    camera = {"id": "0", "camera_id": "cam", "adapter": "reolink", "type": "ptz", "poses": [0]}
    with tempfile.TemporaryDirectory() as tmp, patch.object(fetch_images, "DATA_DIR", Path(tmp)):
        run = fetch_images.SiteCapture(site, "10.0.0.1", [camera], fetch_images.Settings(total=60, settle=0))
        return run.run(), run.progress["cam"]["message"]


# The maintenance is extended when it gets short, ended at the end, and the patrol comes back
site = Site()
assert capture(site) == (True, "")
assert site.calls.count("start_maintenance") > 1 and site.calls[-2:] == ["stop_maintenance", "start_patrol"]
# Somebody else's maintenance, or a site without this mode: nothing is touched
for site, reason in ((Site(maintenance=True), "already in progress"), (Site(has_maintenance=False), "update pyro-engine")):
    done, message = capture(site)
    assert not done and reason in message and not site.calls
# Ended by somebody else, or a stream opened during the capture: it stops, and gives the site back
site = Site(fail_at=3)
done, message = capture(site)
assert not done and site.images == 3 and "start_patrol" in site.calls, message
site = Site()
site.streams = ["other"]
done, message = capture(site)
assert not done and "live stream" in message and site.calls[-2:] == ["stop_maintenance", "start_patrol"]


class Motor(Site):
    """A site whose camera turns at known speeds. Its images hold its heading and elevation."""

    def __init__(self):
        super().__init__()
        self.at = [350.0, -2.0]

    def goto_preset(self, _, pose):
        assert self.active and pose == 2
        self.at = [350.0, -2.0]
        return {}

    def move_for_duration(self, _, direction, duration, speed):
        assert self.active
        angle = self.speed(direction, speed) * duration + 0.5 * speed
        self.at[direction in ("Up", "Down")] += angle if direction in ("Right", "Up") else -angle
        return {}

    @staticmethod
    def speed(direction, speed):
        return 1.5 * speed + (0.1 if direction == "Left" else 0)

    def capture_jpeg(self, *_, width, **__):
        assert width == 640, "not the size of the sweep"
        self.images += 1
        self.remaining_s -= 5
        heading, elevation = np.array(self.at) + rng.normal(0, 0.03, 2)
        if self.images == 12:
            heading += 20  # located at a wrong place
        return json.dumps([heading % 360, elevation]).encode()


def read_places(folder, files, sweep):
    assert sweep.name == "sweep"
    places = [tuple(json.loads((folder / f).read_text())) if f else None for f in files]
    return places[:20] + [None] + places[21:]  # one image matches nothing


with tempfile.TemporaryDirectory() as tmp, patch.object(fetch_images, "DATA_DIR", Path(tmp)), \
        patch.object(calibrate_speeds, "locate", read_places):
    site = Motor()
    camera = {"id": "0", "camera_id": "cam", "adapter": "reolink-823S2", "type": "ptz", "poses": [0, 2]}
    settings = fetch_images.Settings(settle=0)
    sweep = Path(tmp) / "sweep"
    sweep.mkdir()
    fov = {"image_width_px": 640, "headings_deg": {"a": 10, "b": 20}, "replaced_steps": [["a", "b"]]}
    (sweep / "fov.json").write_text(json.dumps(fov))
    run = calibrate_speeds.SpeedCapture(site, "10.0.0.1", [camera], settings, {"cam": 2}, {"cam": sweep})
    assert run.run(), run.progress
    assert site.calls[-2:] == ["stop_maintenance", "start_patrol"]
    result = calibrate_speeds.analyse(run.run_dir / "cam")
    calibrate_speeds.show(result)
    for direction, speeds in result["speeds"].items():
        for speed, measured in speeds.items():
            assert abs(measured["speed_deg_s"] - Motor.speed(direction, int(speed))) < 0.06, (direction, speed)
            assert abs(measured["bias_deg"] - 0.5 * int(speed)) < 0.1, (direction, speed)
            assert all(abs(c["angle_deg"] - c["predicted_deg"]) < 0.5 for c in measured["checks"])
    assert result["speeds"]["Right"]["1"]["outliers"] + result["speeds"]["Left"]["1"]["outliers"] == 2

    # The starting pose is the furthest from the wall
    poses = {"0": {"heading_deg": 0, "message": ""}, "1": {"heading_deg": 100, "message": ""},
             "2": {"heading_deg": None, "message": "night"}, "3": {"heading_deg": 190, "message": "last known value, now: night"}}
    assert calibrate_speeds.clearest_pose(sweep, poses) == 1
    assert calibrate_speeds.clearest_pose(sweep, {"3": poses["3"]}) is None, "nothing matches the sweep now"
# An image that only matches the images skipped by the first search is still located
with tempfile.TemporaryDirectory() as tmp, patch.object(calibrate_speeds, "detect", str), patch.object(
        calibrate_speeds, "views", lambda *a: [(60.0, -2.0)] if {1, 2} & set(a[4]) else None):
    (Path(tmp) / "fov.json").write_text(json.dumps({"headings_deg": {"0": 0, "1": 40, "2": 80, "3": 120}}))
    assert calibrate_speeds.locate(Path(tmp), ["x.jpg", None], Path(tmp)) == [(60.0, -2.0), None]
print("ok")
