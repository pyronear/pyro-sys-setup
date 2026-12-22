import { type FormEvent, type MouseEvent, type PointerEvent, useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  type Camera, type Capture, type Landmark, type Panorama, type Position,
  alignOnTerrain, getDirection, getPlace, getSkyline, imageUrl, measurePoses, reliefViewUrl, setOrientation,
} from "./api";
import { parseCoordinates } from "./PositionForm";
import { type Point, SiteMap, bearing } from "./SiteMap";

type Props = {
  site: string;
  camera: Camera;
  capture: Capture;
  panorama: Panorama;
  position: Position | null;
  onChanged: () => Promise<void>;
};

type Spot = { heading_deg: number; elevation_deg: number };

const mod = (angle: number) => ((angle % 360) + 360) % 360;
const signed = (angle: number) => mod(angle + 180) - 180;
const deg = (angle: number, digits = 1) => `${mod(Number(angle.toFixed(digits))).toFixed(digits)}°`;
const CARDINALS: Record<number, string> = { 0: "N", 90: "E", 180: "S", 270: "W" };
const OVERLAP = 60; // degrees of the panorama repeated at its end

/** Turn a direction by the tilt of the mast (degrees around east and north), as level() in orientation.py. */
const rotate = (heading: number, elevation: number, tiltX: number, tiltY: number) => {
  const RAD = Math.PI / 180;
  const [h, e, angle] = [heading * RAD, elevation * RAD, Math.hypot(tiltX, tiltY) * RAD];
  const v = [Math.sin(h) * Math.cos(e), Math.cos(h) * Math.cos(e), Math.sin(e)];
  if (!angle) return { heading, elevation };
  const [kx, ky] = [(tiltX * RAD) / angle, (tiltY * RAD) / angle];
  const [cos, sin, dot] = [Math.cos(angle), Math.sin(angle), kx * v[0] + ky * v[1]];
  const east = v[0] * cos + ky * v[2] * sin + kx * dot * (1 - cos);
  const north = v[1] * cos - kx * v[2] * sin + ky * dot * (1 - cos);
  const up = v[2] * cos + (kx * v[1] - ky * v[0]) * sin;
  return { heading: Math.atan2(east, north) / RAD, elevation: Math.asin(Math.max(-1, Math.min(1, up))) / RAD };
};

export function OrientationPanel({ site, camera, capture, panorama, position, onChanged }: Props) {
  const [zoom, setZoom] = useState(0.5);
  const [skyline, setSkyline] = useState<number[] | null>(null);
  const [skylineError, setSkylineError] = useState("");
  const [showSkyline, setShowSkyline] = useState(true);
  const [showRelief, setShowRelief] = useState(true);
  const [relief, setRelief] = useState<"loading" | "loaded" | "failed">("loading");
  const [picked, setPicked] = useState<Spot | null>(null); // the point being placed, on the photo
  const [guessed, setGuessed] = useState(false); // both ends of the point come from the current orientation
  const [note, setNote] = useState("");
  const [label, setLabel] = useState("");
  const [value, setValue] = useState(""); // its coordinates on the map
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
  const tilt = saved?.tilt ?? [0, 0, 0];
  const trueDirection = (spot: Spot) => {
    const p = rotate(spot.heading_deg, spot.elevation_deg - tilt[2], tilt[0], tilt[1]);
    return { azimuth: mod(p.heading + offset), elevation: p.elevation };
  };
  const azimuthOf = (heading_deg: number, elevation_deg: number) => trueDirection({ heading_deg, elevation_deg }).azimuth;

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
    drag.current = null;
    if (event.pointerType !== "mouse" || event.button) return; // touch already scrolls
    drag.current = { x: event.clientX, scroll: viewer.current!.scrollLeft, moved: false };
  };
  const moveDrag = (event: PointerEvent) => {
    const d = drag.current;
    if (!d || !event.buttons) return;
    if (Math.abs(event.clientX - d.x) > 4) d.moved = true;
    if (d.moved) viewer.current!.scrollLeft = d.scroll - (event.clientX - d.x);
  };

  /** Where a true direction is seen in the panorama. */
  const seenAt = (azimuth: number, elevation: number): Spot => {
    const p = rotate(azimuth - offset, elevation, -tilt[0], -tilt[1]);
    return { heading_deg: mod(p.heading), elevation_deg: p.elevation + tilt[2] };
  };

  const spotOf = (event: { clientX: number; clientY: number }, svg: Element): Spot => {
    const box = svg.getBoundingClientRect();
    return {
      heading_deg: mod((event.clientX - box.left) / scale),
      elevation_deg: panorama.top_deg - (event.clientY - box.top) / scale,
    };
  };

  const moveOnMap = (point: Point, byApp = false) => {
    setValue(`${point.lat.toFixed(6)}, ${point.lon.toFixed(6)}`);
    setGuessed(byApp);
  };

  /** Put the point of the map on what the relief view shows at this spot. */
  const placeOnMap = async (spot: Spot, byApp = false) => {
    const { azimuth, elevation } = trueDirection(spot);
    setNote("Looking for this place on the map…");
    try {
      const place = await getPlace(site, azimuth, elevation);
      if (place) moveOnMap(place, byApp);
      setNote(place ? "" : "No relief there: it is the sky, or closer than 60 m. Click the place on the map.");
    } catch (e) {
      setNote(`Click the place on the map. ${e instanceof Error ? e.message : e}`);
    }
  };

  const cancelPoint = () => {
    setPicked(null);
    setValue("");
    setLabel("");
    setNote("");
  };

  // The first click, anywhere, puts the point in the three views. The next ones move it in one view only.
  const clickPanorama = (event: MouseEvent<SVGSVGElement>, view: "photo" | "relief") => {
    if (drag.current?.moved || !position) return; // the end of a drag is not a click
    const spot = spotOf(event, event.currentTarget);
    if (picked && view === "photo") {
      setPicked(spot);
      setGuessed(false);
    } else if (picked) {
      placeOnMap(spot);
    } else {
      setPicked(spot);
      placeOnMap(spot, true);
    }
  };

  const clickMap = async (point: Point) => {
    if (picked) {
      setNote("");
      return moveOnMap(point);
    }
    setError("");
    try {
      const d = await getDirection(site, point);
      const spot = seenAt(d.azimuth_deg, d.elevation_deg);
      setPicked(spot);
      moveOnMap(point, true);
      setNote("");
      show(spot.heading_deg);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  };

  const typed = picked ? parseCoordinates(value) : null;
  const target = position && typed && bearing(position, typed);

  // The point of the map, in the relief view
  const [onRelief, setOnRelief] = useState<(Spot & { hidden: boolean }) | null>(null);
  useEffect(() => {
    setOnRelief(null);
    if (!typed) return;
    let current = true;
    getDirection(site, typed)
      .then((d) => current && setOnRelief({ ...seenAt(d.azimuth_deg, d.elevation_deg), hidden: d.hidden }))
      .catch((e) => current && setNote(e.message));
    return () => { current = false; };
  }, [typed?.lat, typed?.lon, offset, tilt.join()]);

  /** A cross that can be dragged. The key must not follow the position: a new element would lose the mouse. */
  const cross = (spot: Spot, name: string, move: (spot: Spot) => void, drop?: (spot: Spot) => void) =>
    xs(spot.heading_deg).map((x, i) => (
    <g key={i} className="handle" aria-label={name}
      onPointerDown={(e) => {
        e.stopPropagation();
        drag.current = { x: e.clientX, scroll: 0, moved: false };
        e.currentTarget.setPointerCapture(e.pointerId);
      }}
      onPointerMove={(e) => {
        if (e.currentTarget.hasPointerCapture(e.pointerId)) {
          e.stopPropagation();
          drag.current!.moved = true;
          move(spotOf(e, e.currentTarget.ownerSVGElement!));
        }
      }}
      onPointerUp={(e) => { if (drag.current?.moved) drop?.(spotOf(e, e.currentTarget.ownerSVGElement!)); }}>
      <circle cx={x} cy={y(spot.elevation_deg)} r={16} />
      <path className="picked" d={`M${x - 12},${y(spot.elevation_deg)}h24M${x},${y(spot.elevation_deg) - 12}v24`} />
    </g>
  ));

  const addLandmark = async (event: FormEvent) => {
    event.preventDefault();
    if (!typed) return setError("Click the place on the map, or type its coordinates like 48.8584, 2.2945");
    const mark: Landmark = { ...picked!, ...typed, label: label.trim() || `Landmark ${landmarks.length + 1}` };
    if (await act("landmark", () => setOrientation(site, id, [...landmarks, mark]))) cancelPoint();
  };

  const removeLandmark = (index: number) => {
    const left = landmarks.filter((_, i) => i !== index);
    const keepOffset = !left.length || saved?.source !== "landmarks";
    act("landmark", () => setOrientation(site, id, left, keepOffset ? offset : undefined));
  };

  const nudge = (by: number) => act("nudge", () => setOrientation(site, id, landmarks, mod(offset + by)));

  const horizon = () => {
    if (!skyline) return "";
    const [a, b, c] = tilt;
    const turn = skyline
      .map((elevation, i) => rotate(i / 10 - offset, elevation, -a, -b))
      .map((p) => ({ x: mod(p.heading), y: y(p.elevation + c).toFixed(1) }))
      .sort((p, q) => p.x - q.x);
    return [...turn, ...turn.filter((p) => p.x <= OVERLAP).map((p) => ({ ...p, x: p.x + 360 }))]
      .map((p) => `${(p.x * scale).toFixed(1)},${p.y}`)
      .join(" ");
  };

  const status = !saved
    ? capture.first_api_azimuth_deg === null ? "Not oriented" : "From the camera API, not checked"
    : saved.stale ? "Out of date: the position or the FOV has changed, align again"
    : saved.source === "landmarks" ? `Fitted on ${landmarks.length} landmark${landmarks.length > 1 ? "s" : ""}`
    : saved.source === "manual" ? "Adjusted by hand"
    : terrain?.confident ? `Aligned on the terrain, but ±${terrain.uncertainty_deg}° fits almost as well: check with a landmark` : "Doubtful terrain alignment, check it below";
  const doubtful = !saved || saved.stale || (saved.source === "terrain" && !terrain?.confident);
  const poses = capture.poses;
  const sight = picked && azimuthOf(picked.heading_deg, picked.elevation_deg);
  const url = `${imageUrl(site, id, capture, "panorama.jpg")}?v=${panorama.version}`;
  const reliefUrl = showRelief && saved && position
    ? reliefViewUrl(site, id, [panorama.version, position.lat, position.lon, position.mast_m, offset, ...tilt])
    : null;
  useEffect(() => setRelief("loading"), [reliefUrl]);

  // Drawn on the photo and on the relief view, which have the same grid
  const marks = (
    <>
      {showSkyline && skyline && <polyline className="horizon" points={horizon()} />}
      {Array.from({ length: 36 }, (_, i) => i * 10).flatMap((azimuth) =>
        xs(rotate(azimuth - offset, 0, -tilt[0], -tilt[1]).heading).map((x) => (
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
    </>
  );

  return (
    <section className="orientation">
      <div className="head">
        <div>
          <h4>Orientation: first image at {deg(azimuthOf(0, 0), 2)}</h4>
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
        <label>
          <input type="checkbox" checked={showRelief} disabled={!saved || !position}
            onChange={(e) => setShowRelief(e.target.checked)} /> Relief view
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
        <svg width={width} height={height} onClick={(e) => clickPanorama(e, "photo")}>
          {[0, 1].map((turn) => (
            <image key={turn} href={url} x={turn * 360 * scale} width={360 * scale} height={height}
              preserveAspectRatio="none" />
          ))}
          {marks}
          {picked && cross(picked, "Point on the photo", (spot) => { setPicked(spot); setGuessed(false); })}
        </svg>
        {reliefUrl && relief !== "failed" && (
          <svg width={width} height={height} onClick={(e) => clickPanorama(e, "relief")} className="relief">
            {[0, 1].map((turn) => (
              <image key={turn} href={reliefUrl} x={turn * 360 * scale} width={360 * scale} height={height}
                preserveAspectRatio="none" onLoad={() => setRelief("loaded")} onError={() => setRelief("failed")} />
            ))}
            {marks}
            {onRelief && cross(onRelief, "Point on the relief", (spot) => setOnRelief({ ...spot, hidden: false }), placeOnMap)}
          </svg>
        )}
      </div>
      {reliefUrl && relief !== "loaded" && (relief === "failed"
        ? <p className="failure" role="alert">The relief view could not be loaded. Is the internet connection up?</p>
        : <p className="hint" role="status">Computing the relief view, up to a minute the first time…</p>)}

      {picked ? (
        <form onSubmit={addLandmark}>
          <input value={label} onChange={(e) => setLabel(e.target.value)} placeholder="Name (optional)" aria-label="Landmark name" />
          <input className="wide" value={value} onChange={(e) => { setValue(e.target.value); setGuessed(false); }}
            placeholder="Coordinates, from the map" aria-label="Coordinates of the landmark" />
          <button className="primary" disabled={!!busy || !typed}>Add landmark</button>
          <button type="button" onClick={cancelPoint}>Cancel</button>
          <p className="hint" role="status">
            {note || (guessed
              ? "Placed by the app with the current orientation. Zoom in, then move the point in any view until all show the same object."
              : target && `The current orientation is ${Math.abs(signed(target.azimuth - sight!)).toFixed(2)}° away from this point, seen ${
                (target.distance / 1000).toFixed(1)} km away.`)}
            {!note && onRelief?.hidden && " The relief should hide this place: is it the right one?"}
          </p>
        </form>
      ) : (
        <p className="hint">
          {position
            ? "Click an object on the photo, the relief or the map: it appears in the three views, then you can move it in each one."
            : "Enter the position of the site to place landmarks."}
        </p>
      )}
      {position && (
        <SiteMap position={position} fov={capture.fov!.fov_x_deg} landmarks={landmarks} sight={sight}
          point={typed} onClick={clickMap}
          poses={saved ? Object.entries(poses ?? {}).flatMap(([name, p]) =>
            p.heading_deg === null ? [] : [{ name, azimuth: azimuthOf(p.heading_deg, p.elevation_deg ?? 0) }]) : []} />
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
              const azimuth = p.heading_deg === null ? null : azimuthOf(p.heading_deg, p.elevation_deg ?? 0);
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
