import { expect, test } from "vitest";
import { usableZone } from "./zone";

test("usableZone keeps a zone the browser knows and refuses anything else", () => {
  expect(usableZone("Europe/Helsinki")).toBe("Europe/Helsinki");
  expect(usableZone("Not/A_Zone")).toBeNull();
  expect(usableZone("")).toBeNull();
  expect(usableZone(undefined)).toBeNull();
});
