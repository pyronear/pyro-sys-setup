import { useState } from "react";
import { type Capture, imageUrl, measureFov } from "./api";

type Props = { site: string; cameraId: string; capture: Capture; onMeasured: () => Promise<void> };

const angle = (file: string) => `${parseFloat(file.replace("deg_", ""))}°`;

export function FovPanel({ site, cameraId, capture, onMeasured }: Props) {
  const [measuring, setMeasuring] = useState(false);
  const [error, setError] = useState("");
  const fov = capture.panorama && capture.fov?.replaced_steps ? capture.fov : null; // else from an older version

  const measure = async () => {
    setMeasuring(true);
    setError("");
    try {
      await measureFov(site, cameraId);
      await onMeasured();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setMeasuring(false);
    }
  };

  return (
    <section className="fov">
      <div className="head">
        <div>
          {fov ? (
            <>
              <h4>Horizontal FOV {fov.fov_x_deg.toFixed(2)}°</h4>
              <p>
                ± {fov.fov_x_uncertainty_deg.toFixed(2)}° across {fov.loops} matching pair{fov.loops > 1 && "s"}
                {fov.api_fov_x_deg !== null && `, ${fov.api_fov_x_deg}° in the camera API`}
              </p>
              {fov.replaced_steps.length > 0 && (
                <p className={fov.reliable ? undefined : "failure"} role={fov.reliable ? undefined : "alert"}>
                  {fov.replaced_steps.length} of {fov.steps} steps replaced by the mean step: something is close to
                  the camera there, or the images do not match.
                  {!fov.reliable && " This is too many, do not use this FOV."}
                </p>
              )}
            </>
          ) : (
            <>
              <h4>Horizontal FOV not measured</h4>
              <p>Takes about 30 seconds and does not use the camera.</p>
            </>
          )}
        </div>
        <button disabled={measuring} onClick={measure}>
          {measuring ? "Measuring…" : fov ? "Measure again" : "Measure FOV"}
        </button>
      </div>
      {error && <p className="failure" role="alert">{error}</p>}
      {fov && (
        <div className="loop">
          {[fov.loop_start, fov.loop_end].map((file, i) => {
            const url = imageUrl(site, cameraId, capture, file);
            return (
              <a href={url} target="_blank" rel="noreferrer" key={file}>
                <img src={url} alt="" loading="lazy" />
                <span>{angle(file)}{i === 1 && ", same view one full turn later"}</span>
              </a>
            );
          })}
        </div>
      )}
    </section>
  );
}
