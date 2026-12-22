"""
Give absolute azimuths to a sweep: panorama, alignment on the terrain, landmarks, patrol poses.

"Heading" is the pan angle from the first image of the sweep, "azimuth" is from true north, both
clockwise. azimuth = heading + offset, so a single offset orients the whole camera.
"""

import io
import json
import math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np
import requests
from scipy.optimize import minimize

from estimate_fov import FovError, detect, match, rays, rotation, verify

PX_PER_DEG = 20
TILE_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
TERRAIN_LEVELS = [(12, 15_000), (10, 60_000)]  # tile zoom, up to which distance (m)
SKY_STEP = 0.1  # degrees between two points of the theoretical skyline
CONFIDENT_MARGIN = 0.10  # the best alignment must beat any other place by this much


# ── geometry ─────────────────────────────────────────────────────────────────


def pan_frame(axis) -> np.ndarray:
    """Rotation from the camera to (right, down, forward) axes attached to the mast."""
    down = -np.asarray(axis, float)
    forward = np.array([0, 0, 1.0]) - down[2] * down
    forward /= np.linalg.norm(forward)
    return np.array([np.cross(down, forward), down, forward])


def bearing(lat: float, lon: float, to_lat: float, to_lon: float) -> tuple[float, float]:
    """Azimuth (true north) and distance in meters on the WGS84 ellipsoid, for tens of km."""
    mid = math.radians((lat + to_lat) / 2)
    w = 1 - 0.00669438 * math.sin(mid) ** 2
    dlon = math.radians(to_lon - lon)
    north = math.radians(to_lat - lat) * 6378137 * (1 - 0.00669438) / w**1.5
    east = dlon * math.cos(mid) * 6378137 / math.sqrt(w)
    convergence = dlon * math.sin(mid) / 2
    return math.degrees(math.atan2(east, north) - convergence) % 360, math.hypot(east, north)


def wrap(angle):
    """To [-180, 180)."""
    return (np.asarray(angle) + 180) % 360 - 180


# ── panorama ─────────────────────────────────────────────────────────────────


def build_panorama(capture_dir: Path) -> dict:
    """Project the sweep on a 360° panorama. The left edge is heading 0."""
    fov = json.loads((capture_dir / "fov.json").read_text())
    f, k, half_w = fov["focal_px"], fov["distortion_k"], fov["image_width_px"] / 2
    T = pan_frame(fov["pan_axis"])
    shots = [(name, h) for name, h in fov["headings_deg"].items() if h is not None]
    half_h = cv2.imread(str(capture_dir / shots[0][0])).shape[0] / 2

    edges = np.array([[x, y] for x in np.linspace(-half_w, half_w, 9) for y in (-half_h, half_h)])
    d = rays(edges, f, k, half_w) @ T.T
    elevations = -np.degrees(np.arcsin(d[:, 1]))
    span = math.ceil(np.degrees(np.abs(np.arctan2(d[:, 0], d[:, 2]))).max())
    top, bottom = math.ceil(elevations.max()), math.floor(elevations.min())

    # Every image is seen through the same window, only shifted by its heading
    lon, elev = np.meshgrid(np.arange(-span, span, 1 / PX_PER_DEG), np.arange(top, bottom, -1 / PX_PER_DEG))
    a, e = np.radians(lon), np.radians(elev)
    cam = np.stack([np.sin(a) * np.cos(e), -np.sin(e), np.cos(a) * np.cos(e)], -1) @ T
    front = cam[..., 2] > 0.1
    ideal = cam[..., :2] / np.where(front, cam[..., 2], 1)[..., None] * f
    seen = ideal.copy()
    for _ in range(15):
        seen = ideal / (1 + k * (seen**2).sum(-1, keepdims=True) / half_w**2)
    inside = front & (np.abs(seen[..., 0]) < half_w - 1) & (np.abs(seen[..., 1]) < half_h - 1)
    weight = np.where(inside, np.clip(1 - np.abs(seen[..., 0]) / half_w, 0.001, 1) ** 6, 0).astype(np.float32)
    map_x, map_y = (seen[..., 0] + half_w).astype(np.float32), (seen[..., 1] + half_h).astype(np.float32)

    width, height = 360 * PX_PER_DEG, lon.shape[0]
    canvas = np.zeros((height, width, 3), np.float32)
    total = np.zeros((height, width), np.float32)
    for name, heading in shots:
        warped = cv2.remap(cv2.imread(str(capture_dir / name)), map_x, map_y, cv2.INTER_LINEAR)
        columns = (round((heading - span) * PX_PER_DEG) + np.arange(lon.shape[1])) % width
        canvas[:, columns] += warped * weight[..., None]
        total[:, columns] += weight
    canvas /= np.maximum(total, 1e-9)[..., None]
    cv2.imwrite(str(capture_dir / "panorama.jpg"), canvas.astype(np.uint8), [cv2.IMWRITE_JPEG_QUALITY, 88])
    info = {"width": width, "height": height, "px_per_deg": PX_PER_DEG, "top_deg": top, "first_file": shots[0][0]}
    (capture_dir / "panorama.json").write_text(json.dumps(info))
    return info


# ── terrain ──────────────────────────────────────────────────────────────────


def terrain_height(lat, lon, zoom: int, cache: Path) -> np.ndarray:
    n = 256 * 2**zoom
    x = (np.asarray(lon) + 180) / 360 * n - 0.5
    y = (1 - np.arcsinh(np.tan(np.radians(lat))) / np.pi) / 2 * n - 0.5
    x0, y0 = int(x.min()) // 256, int(y.min()) // 256
    x1, y1 = (int(x.max()) + 1) // 256, (int(y.max()) + 1) // 256

    def tile(xy):
        path = cache / f"{zoom}_{xy[0]}_{xy[1]}.png"
        if not path.exists():
            r = requests.get(TILE_URL.format(z=zoom, x=xy[0], y=xy[1]), timeout=30)
            r.raise_for_status()
            cache.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(r.content)
            tmp.replace(path)  # an interrupted download must not leave half a tile
        b, g, r = cv2.split(cv2.imread(str(path)).astype(np.float32))
        return r * 256 + g + b / 256 - 32768

    # Only the tiles that are needed: the corners of the square are too far
    used = set(zip((x // 256).astype(int).ravel(), (y // 256).astype(int).ravel()))
    used |= {(a, b) for c, d in used for a in (c, c + 1) for b in (d, d + 1) if a <= x1 and b <= y1}
    mosaic = np.zeros(((y1 - y0 + 1) * 256, (x1 - x0 + 1) * 256), np.float32)
    with ThreadPoolExecutor(8) as pool:
        for (a, b), heights in zip(used, pool.map(tile, used)):
            mosaic[(b - y0) * 256:(b - y0 + 1) * 256, (a - x0) * 256:(a - x0 + 1) * 256] = heights
    return cv2.remap(mosaic, (x - x0 * 256).astype(np.float32), (y - y0 * 256).astype(np.float32), cv2.INTER_LINEAR)


def skyline(lat: float, lon: float, mast_m: float, cache: Path) -> np.ndarray:
    """Elevation angle of the terrain horizon, every SKY_STEP degrees of azimuth."""
    azimuths = np.radians(np.arange(0, 360, SKY_STEP))[:, None]
    phi = math.radians(lat)
    w = 1 - 0.00669438 * math.sin(phi) ** 2
    meters_lat = math.radians(1) * 6378137 * (1 - 0.00669438) / w**1.5
    meters_lon = math.radians(1) * 6378137 * math.cos(phi) / math.sqrt(w)
    eye = float(terrain_height([[lat]], [[lon]], TERRAIN_LEVELS[0][0], cache)[0, 0]) + mast_m
    best, start = np.full(len(azimuths), -90.0), 150.0
    for zoom, end in TERRAIN_LEVELS:
        d = np.geomspace(start, end, 500)[None]
        north, east = d * np.cos(azimuths), d * np.sin(azimuths)
        # Second order term: the meridians get closer, a straight line leaves its parallel
        lats = lat + (north - east**2 * math.tan(phi) / (2 * 6378137)) / meters_lat
        lons = lon + east / meters_lon * (1 + north * math.tan(phi) / 6378137)
        drop = d**2 / (2 * 6371000) * (1 - 0.13)  # curvature, less the usual refraction
        angle = np.degrees(np.arctan2(terrain_height(lats, lons, zoom, cache) - eye - drop, d))
        best, start = np.maximum(best, angle.max(1)), end
    return best


def align(capture_dir: Path, sky: np.ndarray) -> dict:
    """Find the offset that puts the terrain horizon on the sky/ground limit of the panorama."""
    info = json.loads((capture_dir / "panorama.json").read_text())
    pano = cv2.imread(str(capture_dir / "panorama.jpg"), cv2.IMREAD_GRAYSCALE)
    pano = cv2.resize(pano, (3600, info["height"] // 2), interpolation=cv2.INTER_AREA).astype(np.float32)
    rows = pano.shape[0]
    covered = pano > 0

    def box(image, up, down):
        """Mean of the rows between `up` and `down` below each pixel."""
        total = np.vstack([np.zeros((1, 3600)), np.cumsum(image, 0)])
        y = np.arange(rows)
        return (total[np.clip(y + down, 0, rows)] - total[np.clip(y + up, 0, rows)]) / (down - up)

    def unit(image):
        return np.clip(image / (np.percentile(np.abs(image), 95, axis=0) + 1e-6), 0, 1)

    # The horizon is a brightness step, with smooth sky above and textured ground below
    texture = np.abs(pano - cv2.GaussianBlur(pano, (0, 0), 3))
    texture = np.minimum(texture, 8)
    step = unit(np.abs(box(pano, -4, 0) - box(pano, 0, 4)))
    ground = unit(box(texture, 0, 12) - box(texture, -12, 0))
    evidence = np.where(covered & (box(covered, -8, 8) > 0.99), step + ground, 0).astype(np.float32)
    coarse = cv2.GaussianBlur(evidence, (0, 0), sigmaX=3, sigmaY=5)
    fine = cv2.GaussianBlur(evidence, (0, 0), sigmaX=1, sigmaY=1.5)

    def score(image, params, columns):
        offset, a, b, c = (np.asarray(p)[..., None] for p in params)
        heading = columns * 0.1
        rad = np.radians(heading)
        curve = np.interp(heading + offset, np.arange(-3600, 7201) * SKY_STEP, np.resize(sky, 10801))
        row = np.rint((info["top_deg"] - curve - a * np.cos(rad) - b * np.sin(rad) - c) * 10).astype(int)
        ok = (row >= 0) & (row < rows)
        return np.where(ok, image[np.clip(row, 0, rows - 1), columns], 0).mean(-1)

    # Everywhere first: any offset, mast up to 3° off the vertical, 2° of height error
    columns = np.arange(0, 3600, 10)
    offsets = np.arange(0, 360, 0.5)
    table = np.full(len(offsets), -1.0)
    start = np.zeros((len(offsets), 3))
    for a in range(-3, 4):
        for b in range(-3, 4):
            for c in range(-2, 3):
                s = score(coarse, (offsets, np.full(720, a), np.full(720, b), np.full(720, c)), columns)
                better = s > table
                table[better], start[better] = s[better], (a, b, c)

    # Then refine the best places, at least 5° apart
    places = []
    left = table.copy()
    columns = np.arange(0, 3600, 2)
    for _ in range(6):
        i = int(left.argmax())
        x = np.array([offsets[i], *start[i]])
        for image, size in ((coarse, 0.5), (fine, 0.15)):
            simplex = np.vstack([x, x + np.eye(4) * size])
            x = minimize(lambda p: -score(image, p, columns), x, method="Nelder-Mead",
                         options={"initial_simplex": simplex, "xatol": 0.005, "fatol": 1e-5}).x
        places.append((float(score(fine, x, columns)), x))
        left[np.abs(wrap(offsets - offsets[i])) < 5] = -1
    places.sort(key=lambda p: -p[0])
    best_score, best = places[0]
    second = next((s for s, x in places[1:] if abs(wrap(x[0] - best[0])) > 3), 0)
    margin = 1 - second / best_score if best_score > 0 else 0
    return {
        "offset_deg": round(float(best[0]) % 360, 2),
        "tilt": [round(float(t), 3) for t in best[1:]],
        "margin": round(margin, 3),
        "confident": bool(margin >= CONFIDENT_MARGIN),
    }


# ── landmarks ────────────────────────────────────────────────────────────────


def fit_landmarks(landmarks: list[dict], site: dict | None, offset: float | None = None) -> tuple[float, list[dict]]:
    """Offset (fitted on the landmarks unless given), and each landmark with its azimuth and its error."""
    fitted = []
    for mark in landmarks:
        mark = dict(mark)
        if mark.get("lat") is not None:
            if not site:
                raise ValueError("Enter the position of the site to use the coordinates of a landmark")
            mark["azimuth_deg"], mark["distance_m"] = bearing(site["lat"], site["lon"], mark["lat"], mark["lon"])
        if mark["azimuth_deg"] is None:
            raise ValueError("A landmark needs an azimuth or coordinates")
        fitted.append(mark)
    angles = np.radians([m["azimuth_deg"] - m["heading_deg"] for m in fitted])
    if offset is None:
        offset = math.degrees(math.atan2(np.sin(angles).sum(), np.cos(angles).sum()))
    offset %= 360
    for m in fitted:
        m["error_deg"] = round(float(wrap(m["heading_deg"] + offset - m["azimuth_deg"])), 2)
    return round(offset, 2), fitted


# ── patrol poses ─────────────────────────────────────────────────────────────


def locate_poses(capture_dir: Path, client) -> dict:
    """Heading of each patrol pose, from the last image the patrol took. The camera is not moved."""
    fov = json.loads((capture_dir / "fov.json").read_text())
    camera = json.loads((capture_dir / "sweep.json").read_text())["camera"]
    f, k, half_w = fov["focal_px"], fov["distortion_k"], fov["image_width_px"] / 2
    T = pan_frame(fov["pan_axis"])
    shots = [(name, h) for name, h in fov["headings_deg"].items() if h is not None]
    pose_dir = capture_dir / "poses"
    pose_dir.mkdir(exist_ok=True)
    result = {}
    with ThreadPoolExecutor() as pool:
        sweep = list(pool.map(lambda s: detect(capture_dir / s[0]), shots))
        for pose in camera["poses"]:
            image = client.get_latest_image(camera["camera_id"], pose)
            if image is None:
                result[str(pose)] = {"heading_deg": None, "message": "no recent patrol image"}
                continue
            size = (int(2 * half_w), round(image.height * 2 * half_w / image.width))
            buffer = io.BytesIO()
            image.resize(size).save(buffer, "JPEG", quality=95)
            path = pose_dir / f"pose_{pose}.jpg"
            path.write_bytes(buffer.getvalue())
            features = [*sweep, detect(path)]
            last = len(sweep)
            pairs = [p for p in pool.map(lambda i: verify(features, i, last, match(features, i, last)), range(last)) if p]
            if not pairs:
                result[str(pose)] = {"heading_deg": None, "message": "does not match the sweep"}
                continue
            pairs = sorted(pairs, key=lambda p: -len(p.a))[:5]
            found = []
            for p in pairs:
                R = cv2.Rodrigues(rotation(p, f, k, half_w)[0])[0]
                d = T @ R.T @ np.array([0, 0, 1.0])  # where the pose looks, seen from the sweep image
                found.append(shots[p.i][1] + math.degrees(math.atan2(d[0], d[2])))
            center = float(np.median(wrap(np.array(found) - found[0]))) + found[0]
            spread = float(np.median(np.abs(wrap(np.array(found) - center))))
            result[str(pose)] = {
                "heading_deg": round(center % 360, 2),
                "spread_deg": round(spread, 2),
                "message": "" if spread < 1 else "the matching images disagree",
            }
    (capture_dir / "poses.json").write_text(json.dumps(result, indent=2))
    return result


__all__ = ["FovError", "align", "build_panorama", "fit_landmarks", "locate_poses", "skyline"]
