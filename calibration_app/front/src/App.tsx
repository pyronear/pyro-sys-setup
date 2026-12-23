import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";
import {
  type Camera, type SiteState,
  cancelCapture, getCameras, getState, startCapture,
} from "./api";
import { CameraCard } from "./CameraCard";
import { PositionForm } from "./PositionForm";

type Site = { ip: string; cameras: Camera[] };

const errorText = (e: unknown) => (e instanceof Error ? e.message : String(e));

export function App() {
  const [ip, setIp] = useState(() => localStorage.getItem("site_ip") ?? "");
  const [site, setSite] = useState<Site | null>(null);
  const [state, setState] = useState<SiteState | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const act = async (action: () => Promise<void>) => {
    setBusy(true);
    setError("");
    try {
      await action();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  const connect = (event: FormEvent) => {
    event.preventDefault();
    const target = ip.trim();
    act(async () => {
      setSite(null);
      setState(null);
      const [cameras, siteState] = await Promise.all([getCameras(target), getState(target)]);
      localStorage.setItem("site_ip", target);
      setState(siteState);
      setSite({ ip: target, cameras });
    });
  };

  const siteIp = site?.ip;
  const running = state?.job?.running ?? false;
  const shownSite = useRef(siteIp);
  shownSite.current = siteIp;
  const refresh = useCallback(async () => {
    if (!siteIp) return;
    const siteState = await getState(siteIp);
    if (shownSite.current === siteIp) setState(siteState); // another site may have been opened since
  }, [siteIp]);

  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => refresh().catch((e) => setError(errorText(e))), 1000);
    return () => clearInterval(timer);
  }, [running, refresh]);

  const capture = (cameraId?: string) =>
    act(async () => {
      await startCapture(siteIp!, cameraId);
      await refresh();
    });

  const captured = site?.cameras.filter((c) => state?.captures[c.camera_id]?.complete).length ?? 0;

  return (
    <>
      <header>
        <img src="/logo.png" alt="Pyronear" width={483} height={99} />
        <h1>Camera calibration</h1>
        <form onSubmit={connect}>
          <label htmlFor="ip">Site IP</label>
          <input
            id="ip" value={ip} onChange={(e) => setIp(e.target.value)}
            placeholder="10.0.0.12" required autoFocus disabled={running}
          />
          <button disabled={busy || running}>{busy && !site ? "Loading…" : "List cameras"}</button>
        </form>
      </header>
      <main>
        {error && <p className="notice error" role="alert">{error}</p>}
        {state?.job?.warnings.map((w) => <p className="notice warning" key={w}>{w}</p>)}

        {site && state && (
          <>
            <section className="toolbar">
              <div>
                <h2>{site.cameras.length} camera{site.cameras.length > 1 && "s"} on {site.ip}</h2>
                <p>
                  {captured} of {site.cameras.length} already captured.{" "}
                  {running
                    ? "The site detects no fire until the capture ends."
                    : "The site detects no fire during a capture, about 10 minutes."}
                </p>
              </div>
              {running ? (
                <button className="danger" disabled={busy || state.job?.cancelling}
                  onClick={() => act(async () => { await cancelCapture(site.ip); await refresh(); })}>
                  {state.job?.cancelling ? "Stopping…" : "Stop capture"}
                </button>
              ) : (
                <button className="primary" disabled={busy || !site.cameras.length} onClick={() => capture()}>
                  Capture all cameras
                </button>
              )}
            </section>
            <PositionForm key={site.ip} site={site.ip} position={state.position} onSaved={refresh} />
            <ul className="cameras">
              {site.cameras.map((camera) => (
                <CameraCard
                  key={camera.camera_id} site={site.ip} camera={camera}
                  capture={state.captures[camera.camera_id]}
                  position={state.position}
                  progress={state.job?.cameras[camera.camera_id]}
                  disabled={busy || running}
                  onCapture={() => capture(camera.camera_id)}
                  onChanged={refresh}
                />
              ))}
            </ul>
          </>
        )}
      </main>
    </>
  );
}
