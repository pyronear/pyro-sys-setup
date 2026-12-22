export type Camera = { camera_id: string; name: string; type: string; adapter: string };

export type Fov = {
  fov_x_deg: number;
  fov_x_spread_deg: number;
  api_fov_x_deg: number | null;
  loops: number;
  loop_start: string;
  loop_end: string;
};

export type Capture = {
  run: string;
  files: string[];
  expected: number;
  complete: boolean;
  fov: Fov | null;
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

export type SiteState = { captures: Record<string, Capture>; job: Job | null };

async function request<T>(site: string, path: string, body?: object): Promise<T> {
  const response = await fetch(`/api/sites/${encodeURIComponent(site)}/${path}`, {
    method: body ? "POST" : "GET",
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
        : response.status === 422 ? "This is not a valid IP address"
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
  request<Fov>(site, "fov", { camera_id: cameraId });
export const cancelCapture = (site: string) => request(site, "cancel", {});

export const imageUrl = (site: string, cameraId: string, capture: Capture, file: string) =>
  `/data/${site}/${capture.run}/${cameraId}/${file}`;
