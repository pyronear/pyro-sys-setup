import { FovPanel } from "./FovPanel";
import { OrientationPanel } from "./OrientationPanel";
import { type Camera, type Capture, type Position, type Progress, imageUrl } from "./api";

type Props = {
  site: string;
  camera: Camera;
  capture?: Capture;
  position: Position | null;
  progress?: Progress;
  disabled: boolean;
  onCapture: () => void;
  onChanged: () => Promise<void>;
};

/** "20261222_150645" -> "22 Dec 2026, 15:06" */
function runDate(run: string) {
  const [, y, m, d, h, min] = run.match(/(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)/)!;
  return new Date(+y, +m - 1, +d, +h, +min).toLocaleString("en-GB", { dateStyle: "medium", timeStyle: "short" });
}

function Badge({ capture, running }: { capture?: Capture; running: boolean }) {
  if (running) return <span className="badge running">Capturing</span>;
  if (!capture) return <span className="badge none">No capture</span>;
  if (!capture.complete) return <span className="badge partial">Incomplete capture</span>;
  return <span className="badge ok">✓ Captured</span>;
}

export function CameraCard({ site, camera, capture, position, progress, disabled, onCapture, onChanged }: Props) {
  const running = progress?.status === "running";
  return (
    <li className="camera">
      <div className="head">
        <div>
          <h3>{camera.name}</h3>
          <p>{camera.camera_id} · {camera.type} · {camera.adapter}</p>
        </div>
        <Badge capture={capture} running={running} />
        <button disabled={disabled} onClick={onCapture}>{capture ? "Capture again" : "Capture"}</button>
      </div>

      {running && (
        <div className="progress">
          <progress value={progress.done} max={progress.total} aria-label={`Capture of ${camera.name}`} />
          <span>{progress.done} / {progress.total}</span>
        </div>
      )}
      {progress?.status === "failed" && <p className="failure">Last capture failed: {progress.message}</p>}

      {capture && !running && (
        <details>
          <summary>
            {capture.files.length} of {capture.expected} image{capture.expected > 1 && "s"}, {runDate(capture.run)}
          </summary>
          <div className="strip">
            {capture.files.map((file) => {
              const url = imageUrl(site, camera.camera_id, capture, file);
              const angle = file.match(/^deg_([\d.]+)\.jpg$/);
              return (
                <a href={url} target="_blank" rel="noreferrer" key={url}>
                  <img src={url} alt="" loading="lazy" />
                  <span>{angle ? `${+angle[1]}°` : "Static"}</span>
                </a>
              );
            })}
          </div>
        </details>
      )}
      {capture?.complete && !running && camera.type === "ptz" && (
        <FovPanel key={capture.run} site={site} cameraId={camera.camera_id} capture={capture} onMeasured={onChanged} />
      )}
      {capture?.panorama && !running && (
        <OrientationPanel
          key={`${capture.run} orientation`} site={site} camera={camera} capture={capture}
          panorama={capture.panorama} position={position} onChanged={onChanged}
        />
      )}
    </li>
  );
}
