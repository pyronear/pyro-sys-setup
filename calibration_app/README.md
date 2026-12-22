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

## 2. Measure the horizontal FOV

"Measure FOV" on a captured PTZ camera, or:

```bash
uv run calibration_app/estimate_fov.py calibration_app/data/<site_ip>/<date>/<camera_ip>
```

The end of the sweep sees the start again. The FOV is the one for which the rotations measured
between the images, from the start to that same view, add up to exactly 360°. The commanded angles
are not used, and the lens distortion is fitted at the same time. The result goes to `fov.json`,
with the measured heading of every image. "±" is how much the matching pairs disagree, not a
guaranteed error.
