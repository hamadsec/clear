// The owner's time zone, from /v1/meta (clear.toml), for every date on screen (review M7).
// App provides it; until /v1/meta answers, dates show in UTC, never in the browser's zone.
import { createContext, useContext } from "react";

export const ZoneContext = createContext("UTC");

export function useZone(): string {
  return useContext(ZoneContext);
}

/** The zone if this browser can show dates in it, otherwise null (then UTC stays). */
export function usableZone(zone: unknown): string | null {
  if (typeof zone !== "string" || !zone) return null;
  try {
    new Intl.DateTimeFormat("en-GB", { timeZone: zone });
    return zone;
  } catch {
    return null;
  }
}
