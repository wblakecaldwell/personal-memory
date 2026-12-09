import fs from "node:fs";
import { defineConfig } from "@playwright/test";

const useLocalChrome =
  !process.env.CI &&
  process.platform === "darwin" &&
  fs.existsSync("/Applications/Google Chrome.app");

export default defineConfig({
  testDir: ".",
  testMatch: "*.spec.mjs",
  timeout: 45_000,
  expect: {
    timeout: 10_000,
  },
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : [["list"]],
  use: {
    headless: true,
    viewport: { width: 1360, height: 900 },
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    ...(useLocalChrome ? { channel: "chrome" } : {}),
  },
});
