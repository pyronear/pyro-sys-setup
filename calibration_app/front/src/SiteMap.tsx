import L from "leaflet";
import "leaflet/dist/leaflet.css";
import { useEffect, useRef } from "react";
import type { Landmark, Position } from "./api";

export type Point = { lat: number; lon: number };
export type Pose = { name: string; azimuth: number };

type Props = {
  position: Position;
  poses: Pose[];
  fov: number;
  landmarks: Landmark[];
  /** Azimuth of the point clicked in the panorama. */
  sight: number | null;
  point: Point | null;
  onClick: (point: Point) => void;
};

const RAD = Math.PI / 180;
const A = 6378137;
const E2 = 0.00669438;
const POSE_RANGE = 2_500; // only to show the directions, the camera sees further
const SIGHT_RANGE = 40_000;

/** Azimuth from true north and distance in meters, as bearing() in orientation.py. */
export function bearing(from: Point, to: Point) {
  const mid = ((from.lat + to.lat) / 2) * RAD;
  const w = 1 - E2 * Math.sin(mid) ** 2;
  const dlon = (to.lon - from.lon) * RAD;
  const north = ((to.lat - from.lat) * RAD * A * (1 - E2)) / w ** 1.5;
  const east = (dlon * Math.cos(mid) * A) / Math.sqrt(w);
  const azimuth = (Math.atan2(east, north) - (dlon * Math.sin(mid)) / 2) / RAD;
  return { azimuth: (azimuth + 360) % 360, distance: Math.hypot(east, north) };
}

/** The point at this azimuth and distance, as in skyline() in orientation.py. */
export function destination({ lat, lon }: Point, azimuth: number, distance: number): [number, number] {
  const phi = lat * RAD;
  const w = 1 - E2 * Math.sin(phi) ** 2;
  const north = distance * Math.cos(azimuth * RAD);
  const east = distance * Math.sin(azimuth * RAD);
  return [
    lat + (north - (east ** 2 * Math.tan(phi)) / (2 * A)) / ((RAD * A * (1 - E2)) / w ** 1.5),
    lon + (east / ((RAD * A * Math.cos(phi)) / Math.sqrt(w))) * (1 + (north * Math.tan(phi)) / A),
  ];
}

/** A line of sight is not straight on a web map. */
const sightLine = (from: Point, azimuth: number, range: number) =>
  Array.from({ length: 41 }, (_, i) => destination(from, azimuth, (range * i) / 40));

const ign = (layer: string, format: string) =>
  L.tileLayer(
    "https://data.geopf.fr/wmts?SERVICE=WMTS&REQUEST=GetTile&VERSION=1.0.0&STYLE=normal&TILEMATRIXSET=PM" +
      `&LAYER=${layer}&FORMAT=${format}&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}`,
    { maxZoom: 19, attribution: "© IGN" },
  );

export function SiteMap({ position, poses, fov, landmarks, sight, point, onClick }: Props) {
  const box = useRef<HTMLDivElement>(null);
  const map = useRef<L.Map>(null);
  const drawing = useRef<L.LayerGroup>(null);
  const click = useRef(onClick);
  click.current = onClick;

  useEffect(() => {
    const m = L.map(box.current!).setView([position.lat, position.lon], 13);
    const osm = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19, attribution: "© OpenStreetMap contributors",
    });
    const photo = ign("ORTHOIMAGERY.ORTHOPHOTOS", "image/jpeg");
    const plan = ign("GEOGRAPHICALGRIDSYSTEMS.PLANIGNV2", "image/png");
    const france = position.lat > 41 && position.lat < 51.5 && position.lon > -5.5 && position.lon < 10;
    (france ? photo : osm).addTo(m);
    L.control.layers({ "Aerial photo (France)": photo, "IGN map (France)": plan, OpenStreetMap: osm }).addTo(m);
    L.control.scale({ imperial: false }).addTo(m);
    m.on("click", (e) => click.current({ lat: e.latlng.lat, lon: e.latlng.wrap().lng }));
    drawing.current = L.layerGroup().addTo(m);
    map.current = m;
    return () => { m.remove(); };
  }, [position.lat, position.lon]);

  useEffect(() => {
    const layer = drawing.current!;
    layer.clearLayers();
    const label = (at: [number, number], text: string) =>
      L.marker(at, { interactive: false, icon: L.divIcon({ className: "map-label", html: "", iconSize: undefined }) })
        .addTo(layer).getElement()!.append(text);

    for (const pose of poses) {
      const arc = Array.from({ length: 21 }, (_, i) =>
        destination(position, pose.azimuth - fov / 2 + (fov * i) / 20, POSE_RANGE));
      L.polygon([[position.lat, position.lon], ...arc], {
        color: "#ffd84d", weight: 1, fillOpacity: 0.12, interactive: false,
      }).addTo(layer);
      label(destination(position, pose.azimuth, POSE_RANGE * 0.85), `Pose ${pose.name}`);
    }
    for (const mark of landmarks) {
      if (mark.lat == null || mark.lon == null) continue;
      const at: [number, number] = [mark.lat, mark.lon];
      L.polyline(sightLine(position, mark.azimuth_deg!, mark.distance_m!), {
        color: "#4dd8ff", weight: 2, interactive: false,
      }).addTo(layer);
      L.circleMarker(at, { radius: 6, color: "#4dd8ff", weight: 3, fill: false, interactive: false }).addTo(layer);
      label(at, mark.label);
    }
    if (sight !== null) {
      L.polyline(sightLine(position, sight, SIGHT_RANGE), { color: "#ff5a3c", weight: 2, interactive: false }).addTo(layer);
    }
    if (point) {
      const marker = L.marker([point.lat, point.lon], {
        draggable: true, title: "Drag to move", icon: L.divIcon({ className: "map-point", iconSize: [28, 28] }),
      }).addTo(layer);
      marker.on("dragend", () => {
        const at = marker.getLatLng().wrap();
        click.current({ lat: at.lat, lon: at.lng });
      });
      if (!map.current!.getBounds().contains([point.lat, point.lon])) {
        map.current!.fitBounds([[position.lat, position.lon], [point.lat, point.lon]], { padding: [40, 40] });
      }
    }
    L.circleMarker([position.lat, position.lon], {
      radius: 6, color: "#fff", weight: 2, fillColor: "#054546", fillOpacity: 1, interactive: false,
    }).addTo(layer);
    // The panel renders at every scroll of the panorama: draw again only when something changed
  }, [JSON.stringify([position, poses, fov, landmarks, sight, point])]);

  return <div className="map" ref={box} role="group" aria-label="Map of the site" />;
}
