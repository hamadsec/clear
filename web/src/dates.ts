// FR-20.16: every date on screen is absolute, in the owner's own time zone: the one in
// clear.toml, which /v1/meta reports (review M7), never the browser's.

// The engine writes microseconds; only milliseconds are portable to every browser's parser.
function parse(iso: string): Date | null {
  const moment = new Date(iso.replace(/(\.\d{3})\d+/, "$1"));
  return Number.isNaN(moment.getTime()) ? null : moment;
}

function partsOf(moment: Date, timeZone: string, locale: string, options: Intl.DateTimeFormatOptions) {
  const parts = new Intl.DateTimeFormat(locale, { ...options, timeZone }).formatToParts(moment);
  return (t: Intl.DateTimeFormatPartTypes) => parts.find((p) => p.type === t)?.value ?? "";
}

/**
 * "31 Dec 2026, 14:05" in `timeZone`. Never "yesterday", never "in 3 days": `now` is taken so
 * that no caller is tempted to work out a relative phrase; the result never depends on it. A
 * value that is not a date is shown as it is (FR-20.3).
 */
export function absoluteDate(iso: string, _now: Date, timeZone: string, locale = "en-GB"): string {
  const moment = parse(iso);
  if (moment === null) return iso;
  const get = partsOf(moment, timeZone, locale, {
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
  return `${get("day")} ${get("month")} ${get("year")}, ${get("hour")}:${get("minute")}`;
}

/** The calendar day a moment falls on in `timeZone`, as "2027-01-02". */
export function localDay(iso: string, timeZone: string): string {
  const moment = parse(iso);
  if (moment === null) return iso;
  const get = partsOf(moment, timeZone, "en-CA", { year: "numeric", month: "2-digit", day: "2-digit" });
  return `${get("year")}-${get("month")}-${get("day")}`;
}
