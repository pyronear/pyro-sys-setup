import { type FormEvent, type MouseEvent, useEffect, useState } from "react";
import {
  type Camera, type Capture, type Landmark, type Panorama, type Position,
  alignOnTerrain, getSkyline, imageUrl, measurePoses, setOrientation,
} from "./api";
import { parseCoordinates } from "./PositionForm";

type Props = {
  site: string;
  camera: Camera;
  capture: Capture;
  panorama: Panorama;
  position: Position | null;
  onChanged: () => Promise<void>;
};

const mod = (angle: number) => ((angle % 360) + 360) % 360;
const signed = (angle: number) => mod(angle + 180) - 180;
const deg = (angle: number, digits = 1) => `${mod(Number(angle.toFixed(digits))).toFixed(digits)}°`;
const CARDINALS: Record<number, string> = { 0: "N", 90: "E", 180: "S", 270: "W" };
const OVERLAP = 60; // degrees of the panorama repeated at its end

export function OrientationPanel({ site, camera, capture, panorama, position, onChanged }: Props) {
  const [zoom, setZoom] = useState(0.5);
  const [skyline, setSkyline] = useState<number[] | null>(null);
  const [showSkyline, setShowSkyline] = useState(true);
  const [picked, setPicked] = useState<{ heading_deg: number; elevation_deg: number } | null>(null);
  const [label, setLabel] = useState("");
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");

  const id = camera.camera_id;
  const saved = capture.orientation;
  const offset = saved?.offset_deg ?? capture.first_api_azimuth_deg ?? 0;
  const landmarks = saved?.landmarks ?? [];
  const terrain = saved?.terrain;

  useEffect(() => {
    setSkyline(null);
    if (!position) return;
    let current = true;
    getSkyline(site)
      .then((s) => current && setSkyline(s))
      .catch((e) => current && setError(String(e.message)));
    return () => { current = false; };
  }, [site, position?.lat, position?.lon, position?.mast_m]);

  const act = async (name: string, action: () => Promise<unknown>) => {
    setBusy(name);
    setError("");
    try {
      await action();
      await onChanged();
      return true;
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      return false;
    } finally {
      setBusy("");
    }
  };

  const scale = panorama.px_per_deg * zoom;
  const width = (360 + OVERLAP) * scale;
  const height = panorama.height * zoom;
  const y = (elevation: number) => (panorama.top_deg - elevation) * scale;
  /** Every place where a heading is drawn: twice in the repeated part. */
  const xs = (heading: number) =>
    [mod(heading), mod(heading) + 360].filter((h) => h <= 360 + OVERLAP).map((h) => h * scale);

  const pick = (event: MouseEvent<SVGSVGElement>) => {
    const box = event.currentTarget.getBoundingClientRect();
    setPicked({
      heading_deg: mod((event.clientX - box.left) / scale),
      elevation_deg: panorama.top_deg - (event.clientY - box.top) / scale,
    });
  };

  const addLandmark = async (event: FormEvent) => {
    event.preventDefault();
    const coordinates = parseCoordinates(value);
    const azimuth = Number(value.trim().replace("°", ""));
    if (!coordinates && !(azimuth >= 0 && azimuth <= 360)) {
      return setError("Enter an azimuth like 123.4, or coordinates like 44.9467, 4.8333");
    }
    const mark: Landmark = {
      ...picked!, label: label.trim() || `Landmark ${landmarks.length + 1}`,
      ...(coordinates ?? { azimuth_deg: azimuth }),
    };
    if (await act("landmark", () => setOrientation(site, id, [...landmarks, mark]))) {
      setPicked(null);
      setLabel("");
      setValue("");
    }
  };

  const removeLandmark = (index: number) => {
    const left = landmarks.filter((_, i) => i !== index);
    const keepOffset = !left.length || saved?.source !== "landmarks";
    act("landmark", () => setOrientation(site, id, left, keepOffset ? offset : undefined));
  };

  const nudge = (by: number) => act("nudge", () => setOrientation(site, id, landmarks, mod(offset + by)));

  const horizon = () => {
    if (!skyline) return "";
    const [a, b, c] = terrain?.tilt ?? [0, 0, 0];
    const points = [];
    for (let h = 0; h <= 360 + OVERLAP; h += 0.2) {
      const rad = (h * Math.PI) / 180;
      const elevation = skyline[Math.round(mod(h + offset) * 10) % 3600];
      points.push(`${(h * scale).toFixed(1)},${y(elevation + a * Math.cos(rad) + b * Math.sin(rad) + c).toFixed(1)}`);
    }
    return points.join(" ");
  };

  const status = !saved
    ? capture.first_api_azimuth_deg === null ? "Not oriented" : "From the camera API, not checked"
    : saved.source === "landmarks" ? `Fitted on ${landmarks.length} landmark${landmarks.length > 1 ? "s" : ""}`
    : saved.source === "manual" ? "Adjusted by hand"
    : terrain?.confident ? "Aligned on the terrain" : "Doubtful terrain alignment, check it below";
  const doubtful = !saved || (saved.source === "terrain" && !terrain?.confident);
  const poses = capture.poses;
  const url = imageUrl(site, id, capture, "panorama.jpg");

  return (
    <section className="orientation">
      <div className="head">
        <div>
          <h4>Orientation: first image at {deg(offset, 2)}</h4>
          <p className={doubtful ? "doubt" : ""}>
            {status}
            {saved && terrain && saved.source !== "terrain" &&
              `, ${Math.abs(signed(offset - terrain.offset_deg)).toFixed(2)}° from the terrain alignment`}
          </p>
        </div>
        <button disabled={!!busy || !position} onClick={() => act("terrain", () => alignOnTerrain(site, id))}>
          {busy === "terrain" ? "Aligning…" : "Align on terrain"}
        </button>
      </div>

      <div className="tools">
        <span>Adjust</span>
        {[-1, -0.1, 0.1, 1].map((by) => (
          <button key={by} disabled={!!busy} onClick={() => nudge(by)}>{by > 0 ? "+" : "−"}{Math.abs(by)}°</button>
        ))}
        <button aria-pressed={zoom === 1} onClick={() => setZoom(zoom === 1 ? 0.5 : 1)}>
          {zoom === 1 ? "Zoom out" : "Zoom in"}
        </button>
        <label>
          <input type="checkbox" checked={showSkyline} disabled={!skyline}
            onChange={(e) => setShowSkyline(e.target.checked)} /> Terrain horizon
        </label>
      </div>

      <div className="viewer" tabIndex={0} role="group" aria-label={`Panorama of ${camera.name}, scroll sideways`}>
        <svg width={width} height={height} onClick={pick}>
          {[0, 1].map((turn) => (
            <image key={turn} href={url} x={turn * 360 * scale} width={360 * scale} height={height}
              preserveAspectRatio="none" />
          ))}
          {showSkyline && skyline && <polyline className="horizon" points={horizon()} />}
          {Array.from({ length: 36 }, (_, i) => i * 10).flatMap((azimuth) =>
            xs(azimuth - offset).map((x) => (
              <g key={`${azimuth} ${x}`} className="tick">
                <line x1={x} x2={x} y1={0} y2={8} />
                <text x={x} y={21}>{CARDINALS[azimuth] ?? azimuth}</text>
              </g>
            )),
          )}
          {poses && Object.entries(poses).flatMap(([pose, p]) =>
            p.heading_deg === null ? [] : xs(p.heading_deg).map((x) => (
              <g key={`${pose} ${x}`} className="pose">
                <line x1={x} x2={x} y1={28} y2={height} />
                <text x={x + 4} y={height - 6}>Pose {pose}</text>
              </g>
            )),
          )}
          {landmarks.flatMap((m, i) => xs(m.heading_deg).map((x) => (
            <g key={`${i} ${x}`} className="mark">
              <circle cx={x} cy={y(m.elevation_deg)} r={7} />
              <text x={x + 11} y={y(m.elevation_deg) + 4}>{m.label}</text>
            </g>
          )))}
          {picked && xs(picked.heading_deg).map((x) => (
            <path key={x} className="picked"
              d={`M${x - 12},${y(picked.elevation_deg)}h24M${x},${y(picked.elevation_deg) - 12}v24`} />
          ))}
        </svg>
      </div>

      {picked ? (
        <form onSubmit={addLandmark}>
          <input value={label} onChange={(e) => setLabel(e.target.value)} placeholder="Name" aria-label="Landmark name" />
          <input className="wide" value={value} onChange={(e) => setValue(e.target.value)} required autoFocus
            placeholder="Azimuth, or latitude, longitude" aria-label="Azimuth or coordinates of the landmark" />
          <button className="primary" disabled={!!busy}>Add landmark</button>
          <button type="button" onClick={() => setPicked(null)}>Cancel</button>
          <span className="hint">Seen at {deg(picked.heading_deg + offset, 2)} for now</span>
        </form>
      ) : (
        <p className="hint">Click a landmark in the panorama to orient the camera on it. One is enough, more show the error.</p>
      )}
      {error && <p className="failure" role="alert">{error}</p>}

      {landmarks.length > 0 && (
        <table>
          <thead><tr><th>Landmark</th><th>True azimuth</th><th>Distance</th><th>Error</th><th /></tr></thead>
          <tbody>
            {landmarks.map((m, i) => (
              <tr key={i}>
                <td>{m.label}</td>
                <td>{deg(m.azimuth_deg!, 2)}</td>
                <td>{m.distance_m ? `${(m.distance_m / 1000).toFixed(1)} km` : ""}</td>
                <td>{m.error_deg! > 0 && "+"}{m.error_deg!.toFixed(2)}°</td>
                <td><button disabled={!!busy} onClick={() => removeLandmark(i)}>Remove</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {landmarks.length > 0 && saved?.source !== "landmarks" && (
        <button className="start" disabled={!!busy} onClick={() => act("landmark", () => setOrientation(site, id, landmarks))}>
          Fit on the landmarks
        </button>
      )}

      <div className="head">
        <div>
          <h4>Patrol poses</h4>
          <p>Located with the last patrol images, without moving the camera.</p>
        </div>
        <button disabled={!!busy} onClick={() => act("poses", () => measurePoses(site, id))}>
          {busy === "poses" ? "Locating…" : poses ? "Locate again" : "Locate poses"}
        </button>
      </div>
      {poses && (
        <table>
          <thead><tr><th>Pose</th><th>Measured azimuth</th><th>In the camera API</th><th>Difference</th></tr></thead>
          <tbody>
            {Object.entries(poses).map(([pose, p]) => {
              const current = camera.azimuths[camera.poses.indexOf(Number(pose))];
              const azimuth = p.heading_deg === null ? null : p.heading_deg + offset;
              return (
                <tr key={pose}>
                  <td>{pose}</td>
                  <td>{azimuth === null ? p.message : <>{deg(azimuth)} {p.message}</>}</td>
                  <td>{current === undefined ? "Unknown" : deg(current)}</td>
                  <td>{azimuth !== null && current !== undefined && `${signed(azimuth - current).toFixed(1)}°`}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </section>
  );
}
