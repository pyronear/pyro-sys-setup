# /// script
# requires-python = ">=3.11"
# dependencies = ["numpy", "opencv-python-headless", "scipy"]
# ///
"""
Measure the horizontal FOV of a PTZ camera from its sweep, by closing the full turn.

    uv run calibration_app/estimate_fov.py calibration_app/data/<site_ip>/<date>/<camera_ip>

1. Match each image with its next neighbours. For a given focal length, the matches give the
   rotation between two images, hence the heading of every image. The commanded angles are not used.
2. Find the images of the end of the sweep that see the start again: they close a full turn.
3. The right focal length is the one for which that turn measures 360°.
4. A wall close to the camera moves too much between two images, and a few images match nothing. The
   motor is regular, so these steps are replaced by the mean of the others.

A radial distortion term is fitted at the same time: it is the one that aligns the matches best.
The result is saved in fov.json, next to the images.
"""

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from scipy.optimize import brentq, minimize_scalar

NEIGHBOURS = 3  # each image is matched with the next 3
MIN_LOOP_DEG = 250  # commanded angle from which two images may see the same place again
FOV_RANGE = (35, 80)
MIN_INLIERS = 40
RANSAC_PX = 3.0
STATIC_PX = 1.5  # what moves less than this between two poses is on the lens (dirt, overlay)
MAX_POINTS = 400  # per pair
STEP_TOLERANCE_DEG = 0.3  # the steps of the motor vary by about 0.1°
MAX_REPLACED = 1 / 2  # of the steps: above, the median step may be a wrong one too
FOV_ACCURACY_DEG = 0.1  # at best: scatter of the FOV over seven cameras with the same lens


class FovError(RuntimeError):
    pass


@dataclass
class Pair:
    i: int
    j: int
    a: np.ndarray  # matched points in image i, pixels from the center
    b: np.ndarray  # same in image j


def detect(path: Path):
    image = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise FovError(f"cannot read {path.name}")
    keypoints, descriptors = cv2.SIFT_create(nfeatures=4000, contrastThreshold=0.015).detectAndCompute(image, None)
    points = np.float32([k.pt for k in keypoints]).reshape(-1, 2)
    if descriptors is None:
        descriptors = np.zeros((0, 128), np.float32)
    return image.shape[::-1], points, descriptors


def match(features, i: int, j: int):
    """Indices of the keypoints of i and j that look alike."""
    di, dj = features[i][2], features[j][2]
    if len(di) < 2 or len(dj) < 2:
        return np.zeros((0, 2), int)
    pairs = cv2.BFMatcher().knnMatch(di, dj, k=2)
    good = {}  # one match per point of j, the best one
    for m, n in pairs:
        if m.distance < 0.75 * n.distance and m.distance < good.get(m.trainIdx, (np.inf,))[0]:
            good[m.trainIdx] = (m.distance, m.queryIdx)
    return np.array([(q, t) for t, (_, q) in good.items()], int).reshape(-1, 2)


def verify(features, i: int, j: int, matches: np.ndarray) -> Pair | None:
    """Keep the matches that agree on one homography (what a pure rotation gives)."""
    if len(matches) < MIN_INLIERS:
        return None
    center = np.array(features[i][0]) / 2
    a, b = features[i][1][matches[:, 0]] - center, features[j][1][matches[:, 1]] - center
    H, mask = cv2.findHomography(a, b, cv2.RANSAC, RANSAC_PX, maxIters=5000, confidence=0.999)
    if H is None or mask.sum() < MIN_INLIERS:
        return None
    keep = np.flatnonzero(mask.ravel())
    if len(keep) > MAX_POINTS:
        keep = keep[np.linspace(0, len(keep) - 1, MAX_POINTS).astype(int)]
    return Pair(i, j, a[keep].astype(float), b[keep].astype(float))


def rays(points: np.ndarray, focal: float, k: float, half_width: float) -> np.ndarray:
    scale = 1 + k * (points**2).sum(1, keepdims=True) / half_width**2
    v = np.hstack([points * scale / focal, np.ones((len(points), 1))])
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def rotation(pair: Pair, focal: float, k: float, half_width: float):
    """Best rotation from image i to image j, as a rotation vector, and its residuals in pixels."""
    a, b = rays(pair.a, focal, k, half_width), rays(pair.b, focal, k, half_width)
    u, _, vt = np.linalg.svd(b.T @ a)
    R = u @ np.diag([1, 1, np.linalg.det(u @ vt)]) @ vt
    residuals = np.linalg.norm(a @ R.T - b, axis=1) * focal
    return cv2.Rodrigues(R)[0].ravel(), residuals


class Turn:
    """Headings of the images and size of the full turn, for a given lens."""

    def __init__(self, commanded: list[float], half_width: float, chain: list[Pair], loops: list[Pair]):
        self.n, self.half_width, self.chain, self.loops = len(commanded), half_width, chain, loops
        self.commanded = np.diff(commanded)
        # Steps between an image and the next that no match measures
        self.replaced = [c for c in range(self.n - 1) if not any(p.i <= c < p.j for p in chain)]
        if self.n - 1 - len(self.replaced) < 2:
            raise FovError("the images do not match each other")

    def solve(self, focal: float, k: float):
        # The rotation angle is the pan angle whatever the tilt of the camera
        fits = [rotation(p, focal, k, self.half_width) for p in self.chain]
        axis = np.sum([v for v, _ in fits], axis=0)
        axis /= np.linalg.norm(axis)
        A = np.zeros((len(self.chain) + 1 + len(self.replaced), self.n))
        y = np.zeros(len(A))
        A[-1, 0] = 1  # the first image is the origin
        # Turned for 1° commanded. Pairs further apart count less: they are fewer around a replaced step
        ratio = np.mean([np.degrees(v @ axis) / self.commanded[p.i:p.j].sum() for p, (v, _) in zip(self.chain, fits)])
        for row, c in enumerate(self.replaced, len(self.chain)):
            A[row, c], A[row, c + 1], y[row] = -1, 1, ratio * self.commanded[c]
        for row, (p, (v, _)) in enumerate(zip(self.chain, fits)):
            w = np.sqrt(len(p.a))
            A[row, p.i], A[row, p.j], y[row] = -w, w, w * np.degrees(v @ axis)
        headings = np.linalg.lstsq(A, y, rcond=None)[0]
        turns = np.array([
            headings[p.j] - headings[p.i] - np.degrees(rotation(p, focal, k, self.half_width)[0] @ axis)
            for p in self.loops
        ])
        return headings, turns, np.concatenate([r for _, r in fits]), axis

    def replace_steps(self, focal: float, k: float) -> bool:
        """Stop using the matches of the steps that differ from the others. True if there were any."""
        steps = np.diff(self.solve(focal, k)[0])
        measured = np.setdiff1d(np.arange(self.n - 1), self.replaced)
        error = steps - np.median((steps / self.commanded)[measured]) * self.commanded
        wrong = [int(c) for c in measured if abs(error[c]) > STEP_TOLERANCE_DEG]
        self.chain = [p for p in self.chain if not any(p.i <= c < p.j for c in wrong)]
        # A step may also lose its only pair
        self.replaced = [c for c in range(self.n - 1) if not any(p.i <= c < p.j for p in self.chain)]
        if self.n - 1 - len(self.replaced) < 2:
            raise FovError("the steps of the sweep are all different: the full turn cannot be measured")
        return bool(wrong)

    def focal(self, k: float, loop: int | None = None) -> float:
        """Focal length that makes the turn 360°: on one loop, or on the median of all."""

        def excess(focal):
            turns = self.solve(focal, k)[1]
            return (np.median(turns) if loop is None else turns[loop]) - 360

        wide, narrow = (self.half_width * (1 + k) / np.tan(np.radians(f / 2)) for f in reversed(FOV_RANGE))
        if excess(wide) * excess(narrow) > 0:
            raise FovError(f"no FOV between {FOV_RANGE[0]}° and {FOV_RANGE[1]}° gives a full turn of 360°")
        return brentq(excess, wide, narrow, xtol=1e-3)

    def distortion(self) -> float:
        """With the turn closed, the distortion that aligns the matches best."""

        def misalignment(k):
            try:
                focal = self.focal(k)
            except FovError:  # not the right lens, but another distortion may be
                return 2 * RANSAC_PX
            return np.minimum(self.solve(focal, k)[2], RANSAC_PX).mean()

        # On a grid first: only a narrow range may be possible
        grid = np.linspace(-0.2, 0.2, 17)
        costs = [misalignment(k) for k in grid]
        best = int(np.argmin(costs))
        if costs[best] > RANSAC_PX:
            raise FovError(f"no FOV between {FOV_RANGE[0]}° and {FOV_RANGE[1]}° gives a full turn of 360°")
        bounds = (grid[max(best - 1, 0)], grid[min(best + 1, len(grid) - 1)])
        return float(minimize_scalar(misalignment, bounds=bounds, method="bounded", options={"xatol": 1e-3}).x)

    def fov(self, focal: float, k: float) -> float:
        return float(np.degrees(2 * np.arctan(self.half_width * (1 + k) / focal)))


def estimate(capture_dir: Path) -> dict:
    """Measure the FOV of one capture and save it in fov.json."""
    sweep = json.loads((capture_dir / "sweep.json").read_text())
    shots = [im for im in sweep["images"] if im["file"]]
    if sweep["camera"]["type"] != "ptz" or len(shots) < 3:
        raise FovError("this needs the sweep of a PTZ camera")
    if len({im["zoom"] for im in shots}) > 1:
        raise FovError("the zoom changed during the sweep")
    commanded = [im["commanded_deg"] for im in shots]
    n = len(shots)

    with ThreadPoolExecutor() as pool:
        features = list(pool.map(lambda im: detect(capture_dir / im["file"]), shots))
        if len({f[0] for f in features}) > 1:
            raise FovError("the images do not all have the same size")

        # Neighbours. A point that stays in place while the camera turns is not in the scene.
        near = [(i, j) for i in range(n) for j in range(i + 1, min(n, i + 1 + NEIGHBOURS))]
        static = [set() for _ in range(n)]
        moving = []
        for (i, j), m in zip(near, pool.map(lambda ij: match(features, *ij), near)):
            still = np.linalg.norm(features[i][1][m[:, 0]] - features[j][1][m[:, 1]], axis=1) < STATIC_PX
            static[i].update(m[still, 0])
            static[j].update(m[still, 1])
            moving.append(m[~still])
        chain = [p for p in pool.map(lambda x: verify(features, *x[0], x[1]), zip(near, moving)) if p]

        far = [(i, j) for i in range(n) for j in range(i + 1, n) if commanded[j] - commanded[i] >= MIN_LOOP_DEG]

        def match_far(ij):
            i, j = ij
            m = match(features, i, j)
            ok = [q not in static[i] and t not in static[j] for q, t in m]
            return verify(features, i, j, m[np.array(ok, bool)])

        loops = [p for p in pool.map(match_far, far) if p]

    if not loops:
        raise FovError("no image of the end of the sweep matches the start: the full turn was not found")

    half_width = features[0][0][0] / 2
    turn = Turn(commanded, half_width, chain, loops)
    k = turn.distortion()
    while turn.replace_steps(turn.focal(k), k):
        k = turn.distortion()

    # A wrong match between two distant places gives a turn that disagrees with the others
    turns = turn.solve(turn.focal(k), k)[1]
    turn.loops = [p for p, t in zip(loops, turns) if abs(t - np.median(turns)) < 2]
    focal = turn.focal(k)
    headings, turns, residuals, axis = turn.solve(focal, k)
    each = [turn.fov(turn.focal(k, loop), k) for loop in range(len(turn.loops))]
    best = min(range(len(turn.loops)), key=lambda x: abs(headings[turn.loops[x].j] - headings[turn.loops[x].i] - 360))
    # What the replaced steps add: each one is wrong by the irregularity of the motor
    steps = np.diff(headings)
    measured = np.setdiff1d(np.arange(n - 1), turn.replaced)
    irregular = np.std((steps / turn.commanded)[measured]) * np.median(turn.commanded)
    lost = len(turn.replaced)
    fov = turn.fov(focal, k)
    from_steps = fov / 360 * irregular * np.sqrt(lost + lost**2 / len(measured))
    fitted = shots[0].get("h_fov_deg")

    result = {
        "fov_x_deg": round(fov, 2),
        "fov_x_uncertainty_deg": round(float(np.hypot(FOV_ACCURACY_DEG, np.ptp(each) / 2 + from_steps)), 2),
        "replaced_steps": [[shots[c]["file"], shots[c + 1]["file"]] for c in turn.replaced],
        "steps": n - 1,
        "reliable": lost <= MAX_REPLACED * (n - 1),
        "api_fov_x_deg": fitted,
        "focal_px": round(float(focal), 2),
        "pan_axis": [round(float(x), 6) for x in axis],  # in the camera (x right, y down, z forward)
        "distortion_k": round(k, 4),
        "image_width_px": int(2 * half_width),
        "residual_px": round(float(np.median(residuals)), 2),
        "loops": len(turn.loops),
        "rejected_loops": len(loops) - len(turn.loops),
        # The two images whose views are the closest, one full turn apart
        "loop_start": shots[turn.loops[best].i]["file"],
        "loop_end": shots[turn.loops[best].j]["file"],
        "loop_matches": len(turn.loops[best].a),
        # Measured pan of each image, clockwise from the first one
        "headings_deg": {
            im["file"]: round(float(h), 2) for im, h in zip(shots, headings)
        },
    }
    (capture_dir / "fov.json").write_text(json.dumps(result, indent=2))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure the horizontal FOV of a camera from its sweep")
    parser.add_argument("capture_dir", type=Path, nargs="+", help="folder(s) holding a sweep.json")
    failed = False
    for capture_dir in parser.parse_args().capture_dir:
        print(f"\n{capture_dir}")
        try:
            r = estimate(capture_dir)
        except (FovError, OSError) as e:
            print(f"  FAILED: {e}")
            failed = True
            continue
        last = list(r["headings_deg"].values())[-1]
        print(f"  full turn:  {r['loop_end']} sees {r['loop_start']} again ({r['loop_matches']} matches)")
        print(f"  FOV x:      {r['fov_x_deg']}° ± {r['fov_x_uncertainty_deg']}° over {r['loops']} pair(s), "
              f"the camera API says {r['api_fov_x_deg']}°")
        print(f"  steps:      {len(r['replaced_steps'])} of {r['steps']} replaced by the mean step"
              f"{'' if r['reliable'] else ', TOO MANY: NOT RELIABLE'}")
        print(f"  distortion: {r['distortion_k']}, median residual {r['residual_px']} px")
        print(f"  sweep:      {last}° measured")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
