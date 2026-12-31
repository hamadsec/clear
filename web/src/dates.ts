// FR-20.16: every date on screen is absolute, in the owner's own time zone.

/**
 * "31 Dec 2026, 14:05". Never "yesterday", never "in 3 days": `now` is taken so that no caller
 * is tempted to work out a relative phrase; the result never depends on it. A value that is
 * not a date is shown as it is (FR-20.3).
 */
export function absoluteDate(iso: string, _now: Date, locale = "en-GB"): string {
  // The engine writes microseconds; only milliseconds are portable to every browser's parser.
  const moment = new Date(iso.replace(/(\.\d{3})\d+/, "$1"));
  if (Number.isNaN(moment.getTime())) return iso;
  const parts = new Intl.DateTimeFormat(locale, {
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(moment);
  const get = (t: Intl.DateTimeFormatPartTypes) => parts.find((p) => p.type === t)?.value ?? "";
  return `${get("day")} ${get("month")} ${get("year")}, ${get("hour")}:${get("minute")}`;
}
