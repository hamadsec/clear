// FR-20.16: dates are absolute. Never "yesterday", never "in 3 days".
import { expect, test } from "vitest";
import { absoluteDate, localDay } from "./dates";

const NOW = new Date("2026-12-31T12:00:00Z");

test("absoluteDate never says yesterday or 'in 3 days'", () => {
  const cases = [
    "2026-12-31T11:59:00Z", // a minute ago
    "2026-12-30T12:00:00Z", // yesterday
    "2027-01-03T12:00:00Z", // in 3 days
    "2019-06-01T08:00:00.000000Z", // years ago, with microseconds
  ];
  for (const iso of cases) {
    const shown = absoluteDate(iso, NOW, "UTC");
    expect(shown).toMatch(/^\d{1,2} [A-Z][a-z]{2,3} \d{4}, \d{2}:\d{2}$/);
    expect(shown.toLowerCase()).not.toMatch(/yesterday|today|tomorrow|ago|in \d|now/);
  }
  expect(absoluteDate("2019-06-01T08:00:00.000000Z", NOW, "UTC")).toContain("2019");
  expect(absoluteDate("2026-12-31T11:59:00Z", NOW, "UTC")).toContain("2026");
});

test("absoluteDate shows a value it cannot read as it is (FR-20.3)", () => {
  expect(absoluteDate("not a date", NOW, "UTC")).toBe("not a date");
});

// M7: the zone is the one in clear.toml (from /v1/meta), whatever the browser's is.
test("absoluteDate uses the configured time zone, not the browser's", () => {
  const iso = "2027-01-01T23:30:00.123456Z";
  expect(absoluteDate(iso, NOW, "Europe/Helsinki")).toBe("2 Jan 2027, 01:30");
  expect(absoluteDate(iso, NOW, "America/New_York")).toBe("1 Jan 2027, 18:30");
  expect(absoluteDate(iso, NOW, "UTC")).toBe("1 Jan 2027, 23:30");
});

test("localDay: 23:30Z is the next day in Helsinki", () => {
  expect(localDay("2027-01-01T23:30:00Z", "Europe/Helsinki")).toBe("2027-01-02");
  expect(localDay("2027-01-01T23:30:00.123456Z", "UTC")).toBe("2027-01-01");
  expect(localDay("2027-01-01T03:00:00Z", "America/New_York")).toBe("2026-12-31");
  expect(localDay("not a date", "UTC")).toBe("not a date");
});
