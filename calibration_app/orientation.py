"""
Give absolute azimuths to a sweep: panorama, alignment on the terrain, landmarks, patrol poses.

"Heading" is the pan angle from the first image of the sweep, "azimuth" is from true north, both
clockwise. On a vertical mast azimuth = heading + offset. A leaning mast needs its tilt too: see level().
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
IGN_URL = "https://data.geopf.fr/wms-r"
IGN_LAYER = "ELEVATION.ELEVATIONGRIDCOVERAGE.HIGHRES"  # the ground; with .MNS, trees and buildings too
IGN_RINGS = [(2_500, 5), (10_000, 20), (40_000, 80)]  # half side of the square, size of a pixel (m)
TERRAIN_LEVELS = [(12, 15_000), (10, 60_000)]  # tile zoom, up to which distance (m)
MAX_RESIDUAL_PX = 3  # between a patrol image and the sweep, once rotated
SKY_STEP = 0.1  # degrees between two points of the theoretical skyline
VIEW_TOP = 40  # degrees above and below the horizontal in the relief view
CONFIDENT_MARGIN = 0.25  # the best alignment must beat any other place by this much
CONFIDENT_SCORE = 0.40  # 1 = the sky/ground limit is the terrain horizon everywhere, trees and roofs lower it
MAX_UNCERTAINTY = 2.0  # degrees: offsets that fit within 5% of the best one, once the tilt is adjusted
MIN_SECTORS = 3  # sectors of 45° in which the relief itself must be recognized
MAX_TILT = 15  # degrees: a camera fixed on a roof can lean by 10°


# ── geometry ─────────────────────────────────────────────────────────────────


def pan_frame(axis) -> np.ndarray:
    """Rotation from the camera to (right, down, forward) axes attached to the mast."""
    down = -np.asarray(axis, float)
    forward = np.array([0, 0, 1.0]) - down[2] * down
    forward /= np.linalg.norm(forward)
    return np.array([np.cross(down, forward), down, forward])


def level(heading, elevation, tilt) -> tuple[np.ndarray, np.ndarray]:
    """Heading and elevation a vertical mast would give. azimuth = levelled heading + offset."""
    a, e = np.radians(heading), np.radians(np.asarray(elevation) - tilt[2])
    v = np.stack([np.sin(a) * np.cos(e), np.cos(a) * np.cos(e), np.sin(e)], -1)
    v = v @ cv2.Rodrigues(np.radians([tilt[0], tilt[1], 0.0]))[0].T
    return np.degrees(np.arctan2(v[..., 0], v[..., 1])), np.degrees(np.arcsin(np.clip(v[..., 2], -1, 1)))


def bearing(lat: float, lon: float, to_lat: float, to_lon: float) -> tuple[float, float]:
    """Azimuth (true north) and distance in meters on the WGS84 ellipsoid, for tens of km."""
    mid = math.radians((lat + to_lat) / 2)
    w = 1 - 0.00669438 * math.sin(mid) ** 2
    dlon = math.radians(to_lon - lon)
    north = math.radians(to_lat - lat) * 6378137 * (1 - 0.00669438) / w**1.5
    east = dlon * math.cos(mid) * 6378137 / math.sqrt(w)
    convergence = dlon * math.sin(mid) / 2
    return math.degrees(math.atan2(east, north) - convergence) % 360, math.hypot(east, north)


def destination(lat: float, lon: float, azimuth, distance) -> tuple[np.ndarray, np.ndarray]:
    """The point at this azimuth (degrees) and distance (m), for tens of km."""
    phi = math.radians(lat)
    w = 1 - 0.00669438 * math.sin(phi) ** 2
    meters_lat = math.radians(1) * 6378137 * (1 - 0.00669438) / w**1.5
    meters_lon = math.radians(1) * 6378137 * math.cos(phi) / math.sqrt(w)
    north, east = distance * np.cos(np.radians(azimuth)), distance * np.sin(np.radians(azimuth))
    # Second order term: the meridians get closer, a straight line leaves its parallel
    lats = lat + (north - east**2 * math.tan(phi) / (2 * 6378137)) / meters_lat
    return lats, lon + east / meters_lon * (1 + north * math.tan(phi) / 6378137)


def square(lat: float, half: float) -> tuple[float, float]:
    """Half sides, in degrees of latitude and longitude, of a square of `half` meters."""
    dlat = math.degrees(half / 6371000)
    return dlat, dlat / math.cos(math.radians(lat))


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


def in_france(lat: float, lon: float) -> bool:
    """Roughly: IGN has no data beyond the border, and the holes are filled with the other terrain."""
    return 41 < lat < 51.5 and -5.5 < lon < 10


def ign_height(site: tuple[float, float], lats, lons, half: float, pixel: float, layer: str, cache: Path) -> np.ndarray:
    """Heights around the site, NaN where IGN has none."""
    lat, lon = site
    dlat, dlon = square(lat, half)
    size = round(2 * half / pixel)
    path = cache / f"ign{layer}_{lat:.6f}_{lon:.6f}_{half}.npy"
    if not path.exists():
        r = requests.get(IGN_URL, timeout=60, params={
            "SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetMap", "STYLES": "", "LAYERS": IGN_LAYER + layer,
            "CRS": "EPSG:4326", "FORMAT": "image/x-bil;bits=32", "WIDTH": size, "HEIGHT": size,
            "BBOX": f"{lat - dlat},{lon - dlon},{lat + dlat},{lon + dlon}",
        })
        r.raise_for_status()
        if len(r.content) != 4 * size * size:  # WMS errors come with a 200
            raise requests.RequestException(f"unexpected answer from IGN: {r.text[:200]}")
        cache.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("wb") as file:
            np.save(file, np.frombuffer(r.content, "<f4").reshape(size, size))
        tmp.replace(path)
    grid = np.load(path)
    grid = np.where((grid > -500) & (grid < 5000), grid, np.nan).astype(np.float32)
    x = (np.asarray(lons) - lon + dlon) / (2 * dlon) * size - 0.5
    y = (lat + dlat - np.asarray(lats)) / (2 * dlat) * size - 0.5
    return cv2.remap(grid, x.astype(np.float32), y.astype(np.float32), cv2.INTER_LINEAR, borderValue=np.nan)


def eye_height(lat: float, lon: float, mast_m: float, cache: Path) -> float:
    ground = ign_height((lat, lon), [[lat]], [[lon]], 200, 5, "", cache)[0, 0] if in_france(lat, lon) else np.nan
    if np.isnan(ground):
        ground = terrain_height([[lat]], [[lon]], TERRAIN_LEVELS[0][0], cache)[0, 0]
    return float(ground) + mast_m


def surface_height(site: tuple[float, float], lats, lons, zoom: int, ring, cache: Path) -> np.ndarray:
    """From IGN in this ring, if any, else from the tiles."""
    heights = ign_height(site, lats, lons, *ring, ".MNS", cache) if ring else np.full(np.shape(lats), np.nan)
    if np.isnan(heights).any():
        heights = np.where(np.isnan(heights), terrain_height(lats, lons, zoom, cache), heights)
    return heights


def elevation_angle(height, eye: float, distance):
    drop = distance**2 / (2 * 6371000) * (1 - 0.13)  # curvature, less the usual refraction
    return np.degrees(np.arctan2(height - eye - drop, distance))


def terrain_rays(lat: float, lon: float, mast_m: float, cache: Path, start: float):
    """Elevation angle of the terrain seen from the camera, every SKY_STEP degrees of azimuth.

    Yields (distances, angles) from the camera to the horizon, angles having one row per azimuth."""
    azimuths = np.arange(0, 360, SKY_STEP)[:, None]
    eye = eye_height(lat, lon, mast_m, cache)
    levels = []  # tile zoom, IGN ring if any, distances
    for half, pixel in IGN_RINGS if in_france(lat, lon) else []:
        levels.append((TERRAIN_LEVELS[0][0] if half < 15_000 else TERRAIN_LEVELS[1][0], (half, pixel),
                       np.arange(start, 0.95 * half, pixel)))
        start = 0.95 * half
    for zoom, end in TERRAIN_LEVELS:
        if end > start:
            levels.append((zoom, None, np.geomspace(start, end, 500)))
            start = end

    for zoom, ring, d in levels:
        lats, lons = destination(lat, lon, azimuths, d[None])
        yield d, elevation_angle(surface_height((lat, lon), lats, lons, zoom, ring, cache), eye, d)


def skyline(lat: float, lon: float, mast_m: float, cache: Path) -> np.ndarray:
    """Elevation angle of the terrain horizon, every SKY_STEP degrees of azimuth."""
    # Closer than 150 m, the error on the position matters too much
    return np.max([angles.max(1) for _, angles in terrain_rays(lat, lon, mast_m, cache, 150.0)], axis=0)


# ── relief view ──────────────────────────────────────────────────────────────


def aerial_photo(lat: float, lon: float, half: float, cache: Path) -> np.ndarray:
    path = cache / f"photo_{lat:.6f}_{lon:.6f}_{half}.jpg"
    if not path.exists():
        dlat, dlon = square(lat, half)
        r = requests.get(IGN_URL, timeout=60, params={
            "SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetMap", "STYLES": "",
            "LAYERS": "ORTHOIMAGERY.ORTHOPHOTOS", "CRS": "EPSG:4326", "FORMAT": "image/jpeg",
            "WIDTH": 2048, "HEIGHT": 2048, "BBOX": f"{lat - dlat},{lon - dlon},{lat + dlat},{lon + dlon}",
        })
        r.raise_for_status()
        if not r.headers.get("content-type", "").startswith("image/"):
            raise requests.RequestException(f"unexpected answer from IGN: {r.text[:200]}")
        cache.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(r.content)
        tmp.replace(path)
    return cv2.imread(str(path))


def relief_view(lat: float, lon: float, mast_m: float, cache: Path) -> tuple[np.ndarray, np.ndarray]:
    """What a vertical camera should see: 10 pixels per degree, from north, from VIEW_TOP to -VIEW_TOP.

    Returns the image, and the distance of each pixel: infinite in the sky, 0 too close to the camera."""
    rays = list(terrain_rays(lat, lon, mast_m, cache, 60.0))
    distances = np.concatenate([d for d, _ in rays])
    highest = np.maximum.accumulate(np.concatenate([a for _, a in rays], 1), axis=1)
    elevations = VIEW_TOP - np.arange(20 * VIEW_TOP) / 10

    # In each direction, a pixel shows the first terrain that reaches its elevation
    depth = np.stack([np.interp(elevations, h, distances, left=0, right=np.inf) for h in unique_rise(highest)], 1)
    sky, seen = np.isinf(depth), np.isfinite(depth) & (depth > 0)
    lats, lons = destination(lat, lon, np.arange(3600)[None] * SKY_STEP, np.where(seen, depth, 1))

    color = np.full((*depth.shape, 3), 110, np.float32)
    if in_france(lat, lon):
        for half, _ in reversed(IGN_RINGS):
            photo = aerial_photo(lat, lon, half, cache)
            dlat, dlon = square(lat, half)
            x = (lons - lon + dlon) / (2 * dlon) * photo.shape[1] - 0.5
            y = (lat + dlat - lats) / (2 * dlat) * photo.shape[0] - 0.5
            near = depth < 0.95 * half
            color[near] = cv2.remap(photo, x.astype(np.float32), y.astype(np.float32), cv2.INTER_LINEAR)[near]
    haze = np.exp(-np.where(seen, depth, 0) / 25_000)[..., None]
    color = color * haze + np.array([225, 215, 205]) * (1 - haze)

    # Draw the ridges: a pixel just below something much further
    above = np.vstack([depth[:1], depth[:-1]])
    color[seen & (above > 1.25 * depth)] *= 0.35
    color[sky] = (240, 225, 205)
    color[~sky & ~seen] = 0  # too close to the camera
    return color.astype(np.uint8), depth


def place_seen(lat: float, lon: float, depth: np.ndarray, azimuth: float, elevation: float) -> dict | None:
    """The place of the map seen in this direction, None in the sky or too close to the camera."""
    row = round((VIEW_TOP - elevation) * 10)
    distance = depth[row, round(azimuth * 10) % 3600] if 0 <= row < len(depth) else 0
    if not 0 < distance < np.inf:
        return None
    to_lat, to_lon = destination(lat, lon, azimuth, distance)
    return {"lat": round(float(to_lat), 6), "lon": round(float(to_lon), 6)}


def direction_of(site: dict, depth: np.ndarray, to_lat: float, to_lon: float, cache: Path) -> dict:
    """Where a place of the map should be seen, and whether the relief hides it."""
    lat, lon = site["lat"], site["lon"]
    azimuth, distance = bearing(lat, lon, to_lat, to_lon)
    rings = IGN_RINGS if in_france(lat, lon) else []
    ring = next((r for r in rings if distance < 0.95 * r[0]), None)
    zoom = next((z for z, end in TERRAIN_LEVELS if distance < end), TERRAIN_LEVELS[-1][0])
    height = surface_height((lat, lon), np.array([[to_lat]]), np.array([[to_lon]]), zoom, ring, cache)[0, 0]
    elevation = float(elevation_angle(height, eye_height(lat, lon, site["mast_m"], cache), max(distance, 1)))
    # The relief around this pixel: a place on a ridge is just at the limit of what is behind
    row, column = round((VIEW_TOP - elevation) * 10), round(azimuth * 10)
    around = depth[max(row - 1, 0):row + 4, np.arange(column - 1, column + 2) % 3600]
    hidden = around.size == 0 or not (np.isfinite(around) & (around > 0.8 * distance)).any()
    return {"azimuth_deg": round(azimuth, 3), "elevation_deg": round(elevation, 3), "hidden": bool(hidden)}


def unique_rise(highest: np.ndarray) -> np.ndarray:
    """Strictly increasing rows, as np.interp needs."""
    return highest + np.arange(highest.shape[1]) * 1e-7


def relief_panorama(capture_dir: Path, view: np.ndarray, offset: float, tilt) -> np.ndarray:
    """The relief view as this camera sees it, on the same grid as its panorama (half the resolution)."""
    info = json.loads((capture_dir / "panorama.json").read_text())
    heading = np.arange(3600) * 0.1
    elevation = info["top_deg"] - np.arange(info["height"] // 2) * 0.1
    levelled, true_elevation = level(*np.meshgrid(heading, elevation), tilt)
    x = ((levelled + offset) % 360 * 10).astype(np.float32)
    y = ((VIEW_TOP - true_elevation) * 10).astype(np.float32)
    turn = np.hstack([view, view[:, :1]])  # to interpolate across north
    return cv2.remap(turn, x, y, cv2.INTER_LINEAR)


# ── alignment ────────────────────────────────────────────────────────────────


def sky_limit(pano: np.ndarray) -> np.ndarray:
    """Row of the sky/ground limit in each column of a 360° panorama, 0 where there is none."""
    image = cv2.GaussianBlur(pano.astype(np.float32), (0, 0), 1)
    gray = image.mean(-1)
    rows, width = gray.shape
    gradient = np.hypot(cv2.Sobel(gray, cv2.CV_32F, 1, 0), cv2.Sobel(gray, cv2.CV_32F, 0, 1)) / 8
    # The ground is textured, or redder than blue, or dark
    ground = cv2.blur(np.minimum(gradient / 4, 1), (5, 5))
    ground += np.clip((image[..., 2] - image[..., 0]) / 20, 0, 1) + np.clip((95 - gray) / 35, 0, 1)
    cost = np.vstack([np.zeros((1, width)), np.cumsum(np.minimum(ground, 1.5) - 0.45, 0)])

    # Best continuous line (dynamic programming), over three turns so that both ends meet
    cost = np.hstack([cost] * 3)
    jumps = np.arange(-8, 9)
    best, came_from = cost[:, 0], np.zeros(cost.shape, int)
    for x in range(1, 3 * width):
        padded = np.pad(best, 8, constant_values=1e9)
        options = np.stack([padded[8 + k:9 + k + rows] + 0.35 * abs(k) for k in jumps])
        choice = options.argmin(0)
        came_from[:, x] = np.arange(rows + 1) + jumps[choice]
        best = cost[:, x] + options[choice, np.arange(rows + 1)]
    line, row = np.zeros(3 * width, int), int(best.argmin())
    for x in range(3 * width - 1, -1, -1):
        line[x], row = row, came_from[row, x]
    line = line[width:2 * width]

    # The texture is blurred, so the line is a bit high: move it to the darkening just below
    near = np.clip(line + np.arange(-1, 7)[:, None], 1, rows - 2)
    columns = np.arange(width)
    snapped = near[(gray[near - 1, columns] - gray[near + 1, columns]).argmax(0), columns]
    return np.where((line <= 2) | (line >= rows - 3), 0, snapped)  # only ground, or only sky


def align(capture_dir: Path, sky: np.ndarray) -> dict:
    """Find the offset and the tilt that put the terrain horizon on the sky/ground limit of the panorama."""
    info = json.loads((capture_dir / "panorama.json").read_text())
    pano = cv2.imread(str(capture_dir / "panorama.jpg"))
    pano = cv2.resize(pano, (3600, info["height"] // 2), interpolation=cv2.INTER_AREA)
    covered = pano.max(-1) > 8
    top = int(covered.argmax(0)[covered.any(0)].max()) + 2  # the upper border is not straight
    hidden = covered[::-1].argmax(0)[covered.any(0)]
    bottom = len(pano) - int(np.percentile(hidden, 95)) - 2
    line = sky_limit(pano[top:bottom])
    return align_line(np.where(line > 0, info["top_deg"] - (line + top) / 10, np.nan), sky)


def align_line(limit: np.ndarray, sky: np.ndarray) -> dict:
    """`limit` is the elevation of the sky/ground limit every 0.1° of heading, NaN where no sky is seen."""
    seen = np.flatnonzero(np.isfinite(limit))
    if len(seen) < 100:
        raise ValueError("No sky was found in the panorama")
    turn = np.append(sky, sky[0])

    def height_over_terrain(offset, tilt, columns):
        heading, elevation = level(columns * 0.1, limit[columns], tilt)
        return elevation - np.interp((heading + np.asarray(offset)[..., None]) % 360, np.arange(3601) * SKY_STEP, turn)

    def score(offset, tilt, columns, size):
        gap = height_over_terrain(offset, tilt, columns)
        # A tree or a roof may hide the terrain (gap > 0), but the sky is never seen through it (gap < 0)
        return (np.exp(-((gap / size) ** 2) / 2) - np.clip(-gap / size - 2, 0, 4) / 4).mean(-1)

    # Everywhere first: any offset, any tilt up to MAX_TILT
    offsets = np.arange(0, 360, 1.0)
    table, start = np.full(360, -9.0), np.zeros((360, 3))
    for a in np.arange(-MAX_TILT, MAX_TILT + 1, 1.5):
        for b in np.arange(-MAX_TILT, MAX_TILT + 1, 1.5):
            if math.hypot(a, b) <= MAX_TILT:
                s = score(offsets, (a, b, 0), seen[::15], 1.0)
                better = s > table
                table[better], start[better] = s[better], (a, b, 0)

    # Then refine the best places, at least 10° apart. The last parameter is not an angle of the mast:
    # it absorbs the errors on elevations (trees on the ridges, height of the eye, pitch of the lens)
    def loss(x, columns, size):
        outside = max(0, math.hypot(x[1], x[2]) - MAX_TILT) + max(0, abs(x[3]) - 1.5)
        return outside - score(x[0], x[1:], columns, size)

    places = []
    for _ in range(8):
        i = int(table.argmax())
        x = np.array([offsets[i], *start[i]])
        for size in (0.8, 0.4, 0.25):
            simplex = np.vstack([x, x + np.eye(4) * size])
            x = minimize(loss, x, args=(seen[::4], size), method="Nelder-Mead",
                         options={"initial_simplex": simplex, "xatol": 0.005, "fatol": 1e-5}).x
        places.append((-float(loss(x, seen, 0.25)), x))
        table[np.abs(wrap(offsets - offsets[i])) < 10] = -9
    places.sort(key=lambda p: -p[0])
    best_score, best = places[0]
    second = max([s for s, x in places[1:] if abs(wrap(x[0] - best[0])) > 3], default=0)
    margin = 1 - max(second, 0) / best_score if best_score > 0 else 0

    # Around the best place, a wrong offset can be hidden by another tilt: adjust it again for each offset
    uncertainty = 0.5  # the step of the search
    for side in (-1, 1):
        tilt = best[1:]
        for shift in np.arange(1, 10, 0.5):
            offset = best[0] + side * shift
            tilt = minimize(lambda t: loss([offset, *t], seen[::4], 0.25), tilt, method="Nelder-Mead",
                            options={"initial_simplex": np.vstack([tilt, tilt + np.eye(3) * 0.3]),
                                     "xatol": 0.01, "fatol": 1e-4}).x
            if -loss([offset, *tilt], seen, 0.25) >= 0.95 * best_score:
                uncertainty = max(uncertainty, float(shift))

    on_terrain = seen[np.abs(height_over_terrain(best[0], best[1:], seen)) < 0.5]
    sectors = int((np.bincount(on_terrain // 450, minlength=8) >= 100).sum())
    return {
        "offset_deg": round(float(best[0]) % 360, 2),
        "tilt": [round(float(t), 3) for t in best[1:]],
        "score": round(best_score, 3),
        "margin": round(margin, 3),
        "uncertainty_deg": uncertainty,
        "sectors": sectors,
        "confident": bool(
            margin >= CONFIDENT_MARGIN and best_score >= CONFIDENT_SCORE
            and uncertainty <= MAX_UNCERTAINTY and sectors >= MIN_SECTORS
        ),
    }


# ── landmarks ────────────────────────────────────────────────────────────────


def fit_landmarks(
    landmarks: list[dict], site: dict | None, offset: float | None = None, tilt=(0, 0, 0)
) -> tuple[float, list[dict]]:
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
    headings = [float(level(m["heading_deg"], m["elevation_deg"], tilt)[0]) for m in fitted]
    angles = np.radians([m["azimuth_deg"] - h for m, h in zip(fitted, headings)])
    if offset is None:
        offset = math.degrees(math.atan2(np.sin(angles).sum(), np.cos(angles).sum()))
    offset %= 360
    for m, heading in zip(fitted, headings):
        m["error_deg"] = round(float(wrap(heading + offset - m["azimuth_deg"])), 2)
    return round(offset, 2), fitted


# ── patrol poses ─────────────────────────────────────────────────────────────


def views(features: list, headings: list[float], image, fov: dict, candidates, pool) -> list[tuple] | None:
    """Heading and elevation of an image according to the images of the sweep it matches best.

    `features` are those of the sweep, `image` the one of the image. None: it matches nothing.
    Empty: it matches, but no rotation explains it."""
    f, k, half_w = fov["focal_px"], fov["distortion_k"], fov["image_width_px"] / 2
    T = pan_frame(fov["pan_axis"])
    both = [*features, image]
    last = len(features)
    pairs = [p for p in pool.map(lambda i: verify(both, i, last, match(both, i, last)), candidates) if p]
    if not pairs:
        return None
    # With another zoom the points still match, but no rotation explains them
    pairs = [(p, *rotation(p, f, k, half_w)) for p in pairs]
    pairs = [(p, vector) for p, vector, residuals in pairs if np.median(residuals) < MAX_RESIDUAL_PX]
    found = []
    for p, vector in sorted(pairs, key=lambda p: -len(p[0].a))[:5]:
        d = T @ cv2.Rodrigues(vector)[0].T @ np.array([0, 0, 1.0])  # where the image looks, seen from the sweep
        found.append((headings[p.i] + math.degrees(math.atan2(d[0], d[2])), -math.degrees(math.asin(d[1]))))
    return found


def middle(found: list[tuple]) -> tuple[float, float, float]:
    """Median heading, median elevation, and how much the headings disagree."""
    headings, elevations = np.array(found).T
    center = float(np.median(wrap(headings - headings[0]))) + headings[0]
    return center % 360, float(np.median(elevations)), float(np.median(np.abs(wrap(headings - center))))


def locate_poses(capture_dir: Path, client, camera: dict) -> dict:
    """Heading of each current patrol pose of the camera, from the last image the patrol took.

    The camera is not moved. A pose that cannot be located now, at night for example, keeps its last heading."""
    fov = json.loads((capture_dir / "fov.json").read_text())
    half_w = fov["image_width_px"] / 2
    shots = [(name, h) for name, h in fov["headings_deg"].items() if h is not None]
    pose_dir = capture_dir / "poses"
    pose_dir.mkdir(exist_ok=True)
    previous = capture_dir / "poses.json"
    previous = json.loads(previous.read_text()) if previous.exists() else {}
    result = {}

    def not_located(pose, reason: str) -> None:
        last = previous.get(str(pose), {})
        if last.get("heading_deg") is None:
            result[str(pose)] = {"heading_deg": None, "message": reason}
        else:
            result[str(pose)] = {**last, "message": f"last known value, now: {reason}"}

    with ThreadPoolExecutor() as pool:
        sweep = list(pool.map(lambda s: detect(capture_dir / s[0]), shots))
        for pose in camera["poses"] or []:
            image = client.get_latest_image(camera["camera_id"], pose)
            if image is None:
                not_located(pose, "no recent patrol image")
                continue
            size = (int(2 * half_w), round(image.height * 2 * half_w / image.width))
            buffer = io.BytesIO()
            image.resize(size).save(buffer, "JPEG", quality=95)
            path = pose_dir / f"pose_{pose}.jpg"
            path.write_bytes(buffer.getvalue())
            found = views(sweep, [h for _, h in shots], detect(path), fov, range(len(shots)), pool)
            if found is None:
                night = np.ptp(cv2.imread(str(path)), axis=-1).mean() < 1  # infrared images have no colour
                not_located(pose, "night image, try again by day" if night else "does not match the sweep")
                continue
            if not found:
                not_located(pose, "matches the sweep, but with another zoom")
                continue
            center, elevation, spread = middle(found)
            result[str(pose)] = {
                "heading_deg": round(center, 2),
                "elevation_deg": round(elevation, 2),
                "spread_deg": round(spread, 2),
                "message": "the matching images disagree" if spread >= 1
                else "seen in a single image of the sweep, check it" if len(found) == 1 else "",
            }
    (capture_dir / "poses.json").write_text(json.dumps(result, indent=2))
    return result


__all__ = ["FovError", "align", "build_panorama", "fit_landmarks", "locate_poses", "skyline"]
