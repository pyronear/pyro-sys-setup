import { type FormEvent, useState } from "react";
import { type Position, setPosition } from "./api";

type Props = { site: string; position: Position | null; onSaved: () => Promise<void> };

/** "48.8584, 2.2945", as copied from a map. Decimal points are required: "48,85" is not a position. */
export function parseCoordinates(text: string) {
  const match = text.trim().match(/^(-?\d+\.\d+)[,;\s]+(-?\d+\.\d+)$/);
  return match && { lat: Number(match[1]), lon: Number(match[2]) };
}

export function PositionForm({ site, position, onSaved }: Props) {
  const [coordinates, setCoordinates] = useState(position ? `${position.lat}, ${position.lon}` : "");
  const [mast, setMast] = useState(String(position?.mast_m ?? 15));
  const [message, setMessage] = useState("");

  const save = async (event: FormEvent) => {
    event.preventDefault();
    const parsed = parseCoordinates(coordinates);
    if (!parsed) return setMessage("Enter latitude, longitude, like 48.8584, 2.2945");
    try {
      await setPosition(site, { ...parsed, mast_m: Number(mast) });
      await onSaved();
      setMessage("Saved");
    } catch (e) {
      setMessage(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <form className="position" onSubmit={save}>
      <label>Site position
        <input value={coordinates} placeholder="48.8584, 2.2945" required
          onChange={(e) => { setCoordinates(e.target.value); setMessage(""); }} />
      </label>
      <label>Camera height above ground (m)
        <input className="short" type="number" min="0" max="300" step="any" required value={mast}
          onChange={(e) => { setMast(e.target.value); setMessage(""); }} />
      </label>
      <button>Save position</button>
      <span role="status">{message || (!position && "Needed to align on the terrain")}</span>
    </form>
  );
}
