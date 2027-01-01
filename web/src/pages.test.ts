/// <reference types="vite/client" />
// The stand-in pages' markup rules the Phase 5 browser check found (Task 6): a link standing on
// its own line is a 44 px target, and Later's past-day refusal is the page's own sentence.
import { expect, test } from "vitest";

const files = import.meta.glob(["./*.tsx", "./styles.css"], { query: "?raw", import: "default", eager: true });
const src = (name: string) => String(files[name]);

test("links on a line of their own are 44 px targets (FR-20)", () => {
  const css = src("./styles.css");
  expect(css).toMatch(/\.line-link\s*\{[^}]*min-height:\s*44px/);
  const lines: [string, string][] = [
    ["./WorkThrough.tsx", "Skip for now"],
    ["./WorkThrough.tsx", "Back to Today"],
    ["./WorkThrough.tsx", "Open the item: "],
    ["./ItemView.tsx", "Go through them one at a time"],
  ];
  for (const [file, words] of lines) {
    const at = src(file).indexOf(words);
    expect(at, words).toBeGreaterThan(0);
    const tag = src(file).lastIndexOf("<a", at);
    expect(src(file).slice(tag, at), `${file}: ${words}`).toContain('className="line-link"');
  }
});

test("Later's form leaves refusals to the page, so a past day gets the plain sentence", () => {
  expect(src("./WorkThrough.tsx")).toMatch(/<form onSubmit=\{confirm\} className="panel" noValidate>/);
});
