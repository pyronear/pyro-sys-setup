# Calibration app

## 1. Fetch the images

From a machine on the VPN, with [uv](https://docs.astral.sh/uv/) installed:

```bash
uv run calibration_app/fetch_images.py 192.168.255.218
```

Each PTZ camera takes one image every 10° over 400° (41 images), each static camera takes one.
Images and a `sweep.json` go to `calibration_app/data/<site_ip>/<date>/<camera_ip>/`.

- **The site detects nothing during the sweep.** Cameras are swept one after the other, and the
  patrol is restarted at the end, including after an error or Ctrl-C.
- The script refuses to start when somebody is watching a live stream, and gives up on the
  camera when somebody opens one.
- Angles in the file names are the commanded ones; the real ones drift a little.
- `--cam <ip>` for a single camera, `--total 20` for a quick try, `--help` for the rest.
