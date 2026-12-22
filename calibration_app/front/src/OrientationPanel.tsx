import { type FormEvent, type MouseEvent, type PointerEvent, useEffect, useLayoutEffect, useRef, useState } from "react";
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
  const [skylineError, setSkylineError] = useState("");
  const [showSkyline, setShowSkyline] = useState(true);
  const [picked, setPicked] = useState<{ heading_deg: number; elevation_deg: number } | null>(null);
  const [label, setLabel] = useState("");
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const viewer = useRef<HTMLDivElement>(null);
  const drag = useRef<{ x: number; scroll: number; moved: boolean } | null>(null);
  const [view, setView] = useState({ left: 0, span: 90 }); // visible part, in heading degrees

  const id = camera.camera_id;
  const saved = capture.orientation;
  const offset = saved?.offset_deg ?? capture.first_api_azimuth_deg ?? 0;
  const landmarks = saved?.landmarks ?? [];
  const terrain = saved?.terrain;

  useEffect(() => {
    setSkyline(null);
    setSkylineError("");
    if (!position) return;
    let current = true;
    getSkyline(site)
      .then((s) => current && setSkyline(s))
      .catch((e) => current && setSkylineError(`Terrain horizon not loaded: ${e.message}`));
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

  const readView = () => {
    const box = viewer.current!;
    setView({ left: box.scrollLeft / scale, span: box.clientWidth / scale });
  };

  /** Center the panorama on a heading. */
  const show = (heading: number, behavior: ScrollBehavior = "smooth") => {
    const box = viewer.current!;
    const half = box.clientWidth / 2;
    const candidates = xs(heading);
    const x = candidates.find((c) => c >= half) ?? candidates[candidates.length - 1];
    box.scrollTo({ left: x - half, behavior });
  };

  // Keep looking at the same place when zooming
  const center = useRef(0);
  center.current = view.left + view.span / 2;
  useLayoutEffect(() => {
    const box = viewer.current!;
    if (center.current > view.span / 2) box.scrollLeft = center.current * scale - box.clientWidth / 2;
    readView();
    const observer = new ResizeObserver(readView);
    observer.observe(box);
    return () => observer.disconnect();
  }, [scale]);

  const startDrag = (event: PointerEvent) => {
    if (event.pointerType !== "mouse" || event.button) return; // touch already scrolls
    drag.current = { x: event.clientX, scroll: viewer.current!.scrollLeft, moved: false };
  };
  const moveDrag = (event: PointerEvent) => {
    const d = drag.current;
    if (!d || !event.buttons) return;
    if (Math.abs(event.clientX - d.x) > 4) d.moved = true;
    if (d.moved) viewer.current!.scrollLeft = d.scroll - (event.clientX - d.x);
  };

  const pick = (event: MouseEvent<SVGSVGElement>) => {
    if (drag.current?.moved) return; // the end of a drag is not a click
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

      <svg className="overview" viewBox={`0 0 360 ${panorama.height / panorama.px_per_deg}`}
        role="img" aria-label="Full turn, click to look there"
        onClick={(e) => {
          const box = e.currentTarget.getBoundingClientRect();
          show(((e.clientX - box.left) / box.width) * 360);
        }}>
        <image href={url} width={360} height={panorama.height / panorama.px_per_deg} preserveAspectRatio="none" />
        {poses && Object.entries(poses).map(([pose, p]) => p.heading_deg !== null && (
          <g key={pose}>
            <line x1={p.heading_deg} x2={p.heading_deg} y1={0} y2="100%" />
            <text x={p.heading_deg + 1} y={6}>{pose}</text>
          </g>
        ))}
        {[view.left, view.left - 360].map((left) => (
          <rect key={left} x={left} width={view.span} y={0} height="100%" />
        ))}
      </svg>
      <div className="viewer" ref={viewer} onScroll={readView} onPointerDown={startDrag} onPointerMove={moveDrag}
        tabIndex={0} role="group" aria-label={`Panorama of ${camera.name}, scroll sideways`}>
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
        <p className="hint">Drag to look around. Click a landmark to orient the camera on it. One is enough, more show the error.</p>
      )}
      {skylineError && <p className="failure" role="alert">{skylineError}</p>}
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
                  <td>
                    {pose}{" "}
                    {p.heading_deg !== null && <button onClick={() => show(p.heading_deg!)}>Show</button>}
                  </td>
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
