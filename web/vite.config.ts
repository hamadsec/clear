import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [react()],
  build: {
    // Caddy sends `Content-Security-Policy: default-src 'self'`: nothing inline, nothing outside.
    modulePreload: { polyfill: false },
    assetsInlineLimit: 0,
  },
  test: {
    environment: "node",
    // CSS as written, so a test can read styles.css (the 44 px rule in pages.test.ts).
    css: true,
  },
});
