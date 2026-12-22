# Calibration app

## 1. Capture the images

From a machine on the VPN, with [uv](https://docs.astral.sh/uv/) and Node.js 20.19+ installed.
Build the front once, and again after each update:

```bash
cd calibration_app/front && npm install && npm run build
```

Then, from the root of the repository, start the app and open <http://127.0.0.1:8000>:

```bash
uv run calibration_app/server.py
```

Enter the IP of the site to list its cameras, then capture all of them in parallel or a single
one. Each camera shows whether it already has a capture; a new one never deletes the others.

Each PTZ camera takes one image every 10° over 400° (41 images), each static camera takes one.
Images and a `sweep.json` go to `calibration_app/data/<site_ip>/<date>/<camera_ip>/`.

- **The site detects nothing during the capture**, even for a single camera. The patrols are
  restarted at the end, including after an error, "Stop capture" or Ctrl-C on the server.
- A capture is refused when somebody is watching a live stream, and stops when somebody opens one
  on another camera.
- Angles in the file names are the commanded ones; the real ones drift a little.

Without the front, `uv run calibration_app/fetch_images.py <site_ip>` does the same thing.
`--cam <ip>` selects a single camera, `--total 20` is for a quick try, `--help` lists the rest.

To work on the front, keep `server.py` running and start `npm run dev` in `front/`.

## 2. Measure the horizontal FOV and build the panorama

"Measure FOV" on a captured PTZ camera, or:

```bash
uv run calibration_app/estimate_fov.py calibration_app/data/<site_ip>/<date>/<camera_ip>
```

The end of the sweep sees the start again. The FOV is the one for which the rotations measured
between the images, from the start to that same view, add up to exactly 360°. The commanded angles
are not used, and the lens distortion is fitted at the same time. The result goes to `fov.json`,
with the measured heading of every image. "±" is how much the matching pairs disagree, not a
guaranteed error.

## 3. Orient the camera (true north)

One offset orients the whole panorama, so poses without any landmark are oriented too.

1. Enter the position of the site (`latitude, longitude`) and the height of the camera.
2. **Align on terrain** computes the horizon of the relief and looks for the place where it fits the
   panorama. "Doubtful" means that another place fits almost as well: flat country, haze, trees.
3. Check that the pink line follows the ridges, and adjust by hand if needed.
4. Click one or more landmarks and give their azimuth or their coordinates. They replace the terrain
   alignment, and the app shows how far apart both are. Prefer landmarks beyond 3 km: 10 m of
   error on a position is 0.6° at 1 km, 0.1° at 5 km.
5. **Locate poses** finds the azimuth of each patrol pose from the last image of the patrol, without
   moving the camera. Nothing is written to the camera API.

The relief comes from the public Terrain Tiles of AWS, downloaded once around the site and kept in
`calibration_app/data/terrain`. Results are in `orientation.json` and `poses.json`.
