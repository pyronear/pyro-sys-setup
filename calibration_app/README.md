# Camera calibration app

Finds the true azimuth of every patrol pose of a PTZ camera, from a new site where nothing is
calibrated yet. No sun, compass or known azimuth is needed: the app compares the skyline of the camera
with the relief around it.

![Orientation of a made-up camera: photo, relief view and map](docs/orientation.jpg)

*Made-up camera at a public viewpoint. Relief and aerial photo: © IGN.*

## What you need

- [uv](https://docs.astral.sh/uv/) and Node.js 20.19+ on your computer.
- Access to the site through the VPN, with the
  [pyro-engine](https://github.com/pyronear/pyro-engine) camera API running on port 8081. It needs the
  maintenance mode (pyronear/pyro-engine#510).
- A camera that works in the API. It needs no azimuth, and no patrol pose except for the last step.
- The position of the camera, within about 10 m, and its height above the ground.
- An internet connection, for the relief and the maps.

Only PTZ cameras can be calibrated: the method needs a full turn. Static cameras can be captured only.

## Start the app

Build the front once, and again after each update:

```bash
cd calibration_app/front && npm install && npm run build
```

Then, from the root of the repository, start the app and open <http://127.0.0.1:8000>:

```bash
uv run calibration_app/server.py
```

## Calibrate a new site

### 1. Capture

Enter the IP of the site and click **List cameras**, then capture all the cameras or a single one.
Each PTZ camera takes one image every 10° over 400°, in about 10 minutes.

> [!WARNING]
> **The site detects no fire during the capture**, even for a single camera. The app puts the site in
> maintenance, which stops the patrols and pauses the detection. Both come back at the end, including
> after an error, "Stop capture" or Ctrl-C on the server. If your computer is disconnected, the
> maintenance ends by itself within 15 minutes.

- A capture is refused when somebody is watching a live stream, or when the site is already in maintenance.
- Without any patrol pose, the turn starts from where the camera is: point it at the horizon first.
- A new capture never deletes the others.

### 2. Measure the field of view

Click **Measure FOV**. The app finds the field of view that makes the turn exactly 360°, and builds the
panorama. Check that the two images shown side by side are the same view.

A wall close to the camera distorts the measure, and some images match nothing. The app replaces these
steps of the turn by the mean of the others, and says how many. Above half of the turn, it warns that the
FOV is not reliable.

### 3. Orient the camera

1. Enter the position of the site (`latitude, longitude`) and the height of the camera, then save.
2. Click **Align on terrain**. The app looks for the direction and the tilt of the mast (up to 15°) that
   put the pink line, the horizon of the relief, on the skyline of the photo.
3. Compare the photo with the **relief view** under it: hills and villages must be one above the other.
   Roofs and trees may hide the pink line, but there should be no sky below it.

"Doubtful" means that another direction fits almost as well, or that too little of the relief is
visible. Do not use the result before checking it with landmarks.

### 4. Check with landmarks

Always do this, even when the alignment is not doubtful. Use two or three sharp objects (steeple, pylon,
water tower) beyond 3 km and in different directions: 10 m of error on a position is 0.6° at 1 km, but
0.1° at 5 km.

1. Click the object on the photo, the relief view or the map. The app puts the point in the three views,
   from the current orientation.
2. Move the point, in any view, until all of them show the same object. Zoom in on the map.
3. Read the difference with the current orientation: this is the error of the alignment. A point left
   where the app put it proves nothing.
4. Click **Add landmark**. Landmarks replace the direction found on the terrain, and keep its tilt when
   both agree within 3°.

### 5. Locate the patrol poses

**Locate poses** finds the azimuth of each patrol pose from the last image of the patrol, without moving
the camera. Do it again when the poses change. If the camera itself was moved, start again from step 1.

**Nothing is written to the camera API.** Copy the azimuths to the configuration of the site yourself.

## Limits

- The terrain alignment was tried on a single real camera, and has not been checked against surveyed
  landmarks yet. The thresholds of "doubtful" were set on that camera.
- The "±" of the alignment is the range of directions that fit almost as well. It is not a proven error.
- Flat country, haze, or a view blocked by trees or buildings may give no reliable alignment. One
  landmark then gives the direction, but not the tilt of the mast.
- In France the relief includes trees and buildings, from 5 m per pixel near the camera. Elsewhere it is
  bare ground at about 30 m, and there is no aerial photo in the relief view.

## Troubleshooting

| Message or problem | What to do |
|---|---|
| Cannot reach the camera API | Check the VPN and the IP of the site. |
| Nothing happens on "List cameras" | The IP is empty (the grey text is an example), or the page is older than the server: reload it. |
| Somebody is watching a live stream | Wait until the stream is closed. |
| This site has no maintenance mode | Update pyro-engine on the site. |
| A maintenance is already in progress | Somebody else is working on the site: ask them, or wait until it ends. |
| FOV not measured | Look at the images: fog, night, or a camera that did not turn. Capture again. |
| Too many steps replaced | Something close hides most of the view: do not use this FOV. |
| Doubtful terrain alignment | Check the position and the height, then use landmarks. |
| Out of date | The position, the FOV or the relief data changed: align again. |
| No recent patrol image | Wait for a full patrol, then locate the poses again. |
| Night image | Infrared images do not match the turn: locate the poses again by day. |
| Does not match the sweep, or another zoom | The camera moved or its zoom changed: capture again. |

## Calibrate the PTZ speeds

pyro-engine turns a camera by an angle from a table of speeds. This measures the real ones, on Reolink
cameras whose FOV is already measured. There is no button for it in the app:

```bash
uv run calibration_app/calibrate_speeds.py 10.0.0.12 --cam 192.168.1.11
```

**The site detects no fire meanwhile, about 20 minutes.** The rules are those of a capture: maintenance
mode, refused during a live stream, patrols restarted at the end.

Keep the computer awake and its lid open. If it is disconnected, the maintenance ends by itself within 15
minutes and pyro-engine restarts the patrols by day. The moves already made can still be measured.

The camera starts from the patrol pose with the most open view, found with the last patrol images. When
there are none, choose a pose yourself: `--pose 0`.

The camera turns right then left, and down then up, at each speed and for several durations. Each image is
located in the full turn, so a move can be longer than the width of an image. The result is a speed and a
bias, the angle the camera still turns after the stop, for each direction. The last column compares moves
that were not used in the fit with their prediction: a large difference means that the result is not good.

The tables of pyro-engine are shown next to the result, and are never changed. `--analyse <date>` measures
the images again without the camera.

## Data

Everything stays in `calibration_app/data`, which is ignored by git: it holds images and positions of
real sites, do not publish it.

| File, in `<site_ip>/<date>/<camera_ip>/` | Content |
|---|---|
| `deg_*.jpg`, `sweep.json` | Images of the turn. The angles are the commanded ones, the real ones drift. |
| `fov.json` | Field of view, distortion, and measured heading of each image |
| `panorama.jpg`, `panorama.json` | 360° panorama |
| `orientation.json` | Direction, tilt, landmarks, and quality of the terrain alignment |
| `poses.json` | Heading of each patrol pose, from the first image of the turn |

The speeds are in `<site_ip>/speeds/<date>/<camera_ip>/`: the images, `moves.json` and `speeds.json`.

The area around the site is sent to [IGN](https://geoservices.ign.fr/) in France, to the
[Terrain Tiles](https://registry.opendata.aws/terrain-tiles/) of AWS for the rest of the relief, and to
OpenStreetMap when its map is shown. The relief is downloaded once, in `calibration_app/data/terrain`.

## Development

```bash
uv run calibration_app/test_orientation.py  # checks on made-up data, no camera needed
cd calibration_app/front && npm run dev     # front with live reload, next to server.py
```

The capture and the FOV also work without the front. `--help` lists the options:

```bash
uv run calibration_app/fetch_images.py 10.0.0.12
uv run calibration_app/estimate_fov.py calibration_app/data/<site_ip>/<date>/<camera_ip>
```
