export type Camera = {
  camera_id: string;
  name: string;
  type: string;
  adapter: string;
  poses: number[];
  azimuths: number[];
};

export type Fov = {
  fov_x_deg: number;
  fov_x_spread_deg: number;
  api_fov_x_deg: number | null;
  loops: number;
  loop_start: string;
  loop_end: string;
};

export type Panorama = {
  width: number;
  height: number;
  px_per_deg: number;
  top_deg: number;
  first_file: string;
};

export type Landmark = {
  label: string;
  heading_deg: number;
  elevation_deg: number;
  azimuth_deg?: number | null;
  lat?: number | null;
  lon?: number | null;
  distance_m?: number;
  error_deg?: number;
};

export type Orientation = {
  offset_deg: number;
  source: "terrain" | "landmarks" | "manual";
  landmarks: Landmark[];
  terrain: { offset_deg: number; tilt: [number, number, number]; margin: number; confident: boolean } | null;
};

export type Pose = { heading_deg: number | null; spread_deg?: number; message: string };

export type Position = { lat: number; lon: number; mast_m: number };

export type Capture = {
  run: string;
  files: string[];
  expected: number;
  complete: boolean;
  first_api_azimuth_deg: number | null;
  fov: Fov | null;
  panorama: Panorama | null;
  orientation: Orientation | null;
  poses: Record<string, Pose> | null;
};

export type Progress = {
  status: "running" | "done" | "failed";
  done: number;
  total: number;
  message: string;
};

export type Job = {
  running: boolean;
  cancelling: boolean;
  cameras: Record<string, Progress>;
  warnings: string[];
};

export type SiteState = { captures: Record<string, Capture>; position: Position | null; job: Job | null };

async function request<T>(site: string, path: string, body?: object, method = body ? "POST" : "GET"): Promise<T> {
  const response = await fetch(`/api/sites/${encodeURIComponent(site)}/${path}`, {
    method,
    headers: body && { "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
  }).catch(() => {
    throw new Error("The calibration server does not answer. Is server.py running?");
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = data?.detail;
    throw new Error(
      typeof detail === "string" ? detail
        : response.status === 422 ? "One of the values is not valid"
        : `Server error ${response.status}`,
    );
  }
  return data;
}

export const getCameras = (site: string) => request<Camera[]>(site, "cameras");
export const getState = (site: string) => request<SiteState>(site, "state");
export const startCapture = (site: string, cameraId?: string) =>
  request(site, "capture", { camera_id: cameraId ?? null });
export const measureFov = (site: string, cameraId: string) =>
  request(site, "fov", { camera_id: cameraId });
export const setPosition = (site: string, position: Position) => request(site, "position", position, "PUT");
export const getSkyline = (site: string) => request<number[]>(site, "skyline");
export const alignOnTerrain = (site: string, cameraId: string) =>
  request(site, "terrain", { camera_id: cameraId });
export const setOrientation = (site: string, cameraId: string, landmarks: Landmark[], offset?: number) =>
  request(site, "orientation", { camera_id: cameraId, landmarks, offset_deg: offset ?? null });
export const measurePoses = (site: string, cameraId: string) =>
  request(site, "poses", { camera_id: cameraId });
export const cancelCapture = (site: string) => request(site, "cancel", {});

export const imageUrl = (site: string, cameraId: string, capture: Capture, file: string) =>
  `/data/${site}/${capture.run}/${cameraId}/${file}`;
