// FR-20.16: dates are absolute. Never "yesterday", never "in 3 days".
import { expect, test } from "vitest";
import { absoluteDate } from "./dates";

const NOW = new Date("2026-12-31T12:00:00Z");

test("absoluteDate never says yesterday or 'in 3 days'", () => {
  const cases = [
    "2026-12-31T11:59:00Z", // a minute ago
    "2026-12-30T12:00:00Z", // yesterday
    "2027-01-03T12:00:00Z", // in 3 days
    "2019-06-01T08:00:00.000000Z", // years ago, with microseconds
  ];
  for (const iso of cases) {
    const shown = absoluteDate(iso, NOW);
    expect(shown).toMatch(/^\d{1,2} [A-Z][a-z]{2,3} \d{4}, \d{2}:\d{2}$/);
    expect(shown.toLowerCase()).not.toMatch(/yesterday|today|tomorrow|ago|in \d|now/);
  }
  expect(absoluteDate("2019-06-01T08:00:00.000000Z", NOW)).toContain("2019");
  expect(absoluteDate("2026-12-31T11:59:00Z", NOW)).toContain("2026");
});

test("absoluteDate shows a value it cannot read as it is (FR-20.3)", () => {
  expect(absoluteDate("not a date", NOW)).toBe("not a date");
});
