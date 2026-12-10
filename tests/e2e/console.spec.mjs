import { test, expect } from "@playwright/test";
import { spawn, execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "../..");
const SCRIPTS_DIR = path.join(REPO_ROOT, "scripts");
const PYTHON_BIN = process.env.PYTHON_BIN || "python3";

/**
 * Start an isolated ephemeral memory_web.py fixture server and resolve once READY.
 */
async function startFixtureServer() {
  const proc = spawn(PYTHON_BIN, [path.join(__dirname, "e2e_server.py")], {
    cwd: REPO_ROOT,
    stdio: ["ignore", "pipe", "pipe"],
    env: { ...process.env, PYTHONUNBUFFERED: "1" },
  });

  const info = await new Promise((resolve, reject) => {
    let stdoutBuf = "";
    let stderrBuf = "";
    const timer = setTimeout(() => {
      proc.kill("SIGKILL");
      reject(new Error(`e2e_server.py timed out. stderr=${stderrBuf}`));
    }, 20_000);

    proc.stderr.on("data", (chunk) => {
      stderrBuf += chunk.toString("utf-8");
    });
    proc.stdout.on("data", (chunk) => {
      stdoutBuf += chunk.toString("utf-8");
      for (const line of stdoutBuf.split("\n")) {
        if (line.startsWith("READY ")) {
          clearTimeout(timer);
          resolve(JSON.parse(line.slice("READY ".length)));
          return;
        }
      }
    });
    proc.on("exit", (code) => {
      clearTimeout(timer);
      reject(new Error(`e2e_server.py exited early (${code}). stderr=${stderrBuf}`));
    });
  });

  const stop = async () => {
    if (proc.exitCode !== null) return;
    proc.kill("SIGTERM");
    await new Promise((res) => {
      proc.once("exit", res);
      setTimeout(() => {
        if (proc.exitCode === null) proc.kill("SIGKILL");
        res();
      }, 4_000);
    });
  };

  return { info, stop };
}

/**
 * Call the real stdio JSON-RPC 2.0 MCP server (scripts/memory_mcp.py) against
 * the ephemeral fixture vault and return parsed tool JSON output.
 */
function callMcpTool(fixtureInfo, toolName, args = {}) {
  const payload =
    [
      JSON.stringify({ jsonrpc: "2.0", id: 1, method: "initialize" }),
      JSON.stringify({
        jsonrpc: "2.0",
        id: 2,
        method: "tools/call",
        params: { name: toolName, arguments: args },
      }),
    ].join("\n") + "\n";

  const out = execFileSync(PYTHON_BIN, [path.join(SCRIPTS_DIR, "memory_mcp.py")], {
    input: payload,
    encoding: "utf-8",
    env: {
      ...process.env,
      MEMORY_CONFIG_FILE: fixtureInfo.cfg,
      MEMORY_VAULT: fixtureInfo.vault,
      MEMORY_STATE: fixtureInfo.state,
      LOOP_SEARCH_ROOTS: `${fixtureInfo.projects}${path.delimiter}${fixtureInfo.vault}`,
    },
  });

  const lines = out
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean)
    .map((l) => JSON.parse(l));
  const callResp = lines.find((r) => r.id === 2);
  if (!callResp || callResp.error) {
    throw new Error(`MCP tool ${toolName} failed: ${JSON.stringify(callResp)}`);
  }
  return JSON.parse(callResp.result.content[0].text);
}

/**
 * Run the real SessionStart hook script (scripts/loops_session_hook.py) via stdin/stdout.
 */
function runSessionHook(fixtureInfo, hookInput) {
  const out = execFileSync(PYTHON_BIN, [path.join(SCRIPTS_DIR, "loops_session_hook.py")], {
    input: JSON.stringify(hookInput),
    encoding: "utf-8",
    env: {
      ...process.env,
      MEMORY_CONFIG_FILE: fixtureInfo.cfg,
      MEMORY_VAULT: fixtureInfo.vault,
      MEMORY_STATE: fixtureInfo.state,
    },
  });
  return JSON.parse(out.trim());
}

function runGit(repo, args) {
  execFileSync("git", ["-c", "core.hooksPath=/dev/null", "-C", repo, ...args], {
    env: {
      ...process.env,
      GIT_AUTHOR_NAME: "E2E Tester",
      GIT_AUTHOR_EMAIL: "e2e@example.invalid",
      GIT_COMMITTER_NAME: "E2E Tester",
      GIT_COMMITTER_EMAIL: "e2e@example.invalid",
    },
    stdio: "pipe",
  });
}

test.describe("personal-memory Web Console + Open-Loop Evaluator + MCP E2E", () => {
  let srv;

  test.beforeAll(async () => {
    srv = await startFixtureServer();
  });

  test.afterAll(async () => {
    if (srv) await srv.stop();
  });

  test("Tab [1] CONSOLE: overview KPIs, hybrid search, theme toggle, backfill, and KPI jump to [2] LOOPS", async ({ page }) => {
    const consoleErrors = [];
    page.on("pageerror", (e) => consoleErrors.push(e.message));

    await page.goto(srv.info.url);

    // Header, KPIs, Guardrails, Topic Allocation
    await expect(page.locator(".box-title").first()).toContainText("PERSONAL-MEMORY // btop");
    await expect(page.locator("#kpi-strip")).toContainText("ACTIVE_ATOMS");
    await expect(page.locator("#kpi-strip")).toContainText("OPEN_LOOPS");
    await expect(page.locator("#guard-status")).toHaveText("ALL PASS");
    await expect(page.locator("#topic-alloc")).toContainText("projects");

    // Live hybrid search + topic filter
    await page.fill("#search-q", "beacon-cli WAL");
    await page.press("#search-q", "Enter");
    await expect(page.locator("#search-tbody")).toContainText("beacon-cli");
    await expect(page.locator("#search-meta")).toContainText("rows");

    await page.selectOption("#search-topic", "projects");
    await expect(page.locator("#search-tbody")).toContainText("projects");
    await page.selectOption("#search-topic", "all");

    // Theme toggle via button and keyboard shortcut `t`
    await page.click('button:has-text("[t] THEME")');
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    await page.keyboard.press("t");
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");

    // Backfill action + toast
    await page.click('button:has-text("[r] BACKFILL")');
    await expect(page.locator("#toast")).toContainText("Backfill done");

    // Compact Open-Loops summary bar + clickable KPI tile jumps to [2] LOOPS
    await expect(page.locator("#loops-summary-strip")).toContainText("OPEN");
    await page.click("#kpi-open-loops");
    await expect(page.locator("#view-loops")).toBeVisible();
    await expect(page.locator("#t-loops")).toHaveClass(/active/);

    expect(consoleErrors).toEqual([]);
  });

  test("Tab [2] LOOPS: deterministic auto-close (delete/create/rename/git push), Undo probe guard, MCP suggestions, keyboard triage, and AI review launch", async ({ page }) => {
    const consoleErrors = [];
    page.on("pageerror", (e) => consoleErrors.push(e.message));

    await page.goto(`${srv.info.url}/?tab=loops`);
    await expect(page.locator("#view-loops")).toBeVisible();

    // Baseline safety: before mutations, 0 loops were auto-closed
    await expect(page.locator("#loops-sched-metrics")).toContainText("0 verified");

    // Perform real deterministic mutations on disk + git push to bare origin
    fs.unlinkSync(srv.info.obsolete_file);
    fs.writeFileSync(srv.info.create_file, "# Quarterly Report\n", "utf-8");
    fs.renameSync(srv.info.rename_old, srv.info.rename_new);
    fs.writeFileSync(path.join(srv.info.repo, "metrics.rs"), "// prometheus exporter\n", "utf-8");
    runGit(srv.info.repo, ["add", "metrics.rs"]);
    runGit(srv.info.repo, ["commit", "-m", "feat: add metrics"]);
    runGit(srv.info.repo, ["push", "origin", "main"]);

    // Click ▶ RUN SWEEP in the browser UI
    await page.click("#btn-run-sweep");
    await expect(page.locator("#toast")).toContainText("4 auto-closed");
    await expect(page.locator("#loops-sched-metrics")).toContainText("4 verified");
    await expect(page.locator("#loops-velocity-panel")).toContainText("Auto: 4");

    // Filter to AUTO-CLOSED and verify probe execution trace + APPLIED DIFF
    await page.click('[data-loop-filter="auto_closed"]');
    await expect(page.locator("#loops-queue .loop-q-row")).toHaveCount(4);
    await expect(page.locator("#loops-inspector")).toContainText("AUTO CLOSED");
    await expect(page.locator("#loops-inspector")).toContainText("[PASS]");
    await expect(page.locator("#loops-inspector")).toContainText("APPLIED DIFF // memory/open-loops.md");

    // Undo one auto-closed loop via keyboard shortcut `u` -> reverts to OPEN & disables misfiring probe
    await page.keyboard.press("u");
    await expect(page.locator("#toast")).toContainText("auto-close probe disabled");
    await expect(page.locator("#loops-sched-metrics")).toContainText("3 verified");

    // Re-running sweep MUST NOT re-auto-close the undone loop
    await page.click("#btn-run-sweep");
    await expect(page.locator("#toast")).toContainText("0 auto-closed");
    await expect(page.locator("#loops-sched-metrics")).toContainText("3 verified");

    // Now simulate an AI session using the real MCP server (memory_mcp.py) to propose Suggested Closures
    const mcpList = callMcpTool(srv.info, "loops_list", { status: "open" });
    const wgLoop = mcpList.items.find((i) => i.text.includes("WireGuard"));
    const sdLoop = mcpList.items.find((i) => i.text.includes("sourdough-log"));
    expect(wgLoop).toBeTruthy();
    expect(sdLoop).toBeTruthy();

    callMcpTool(srv.info, "loops_suggest_close", {
      loop_id: wgLoop.loop_id,
      confidence: 0.86,
      rationale: "Mentioned rotating wg0 peers in chat, confirm Unbound DNS failover.",
      proof_tag: "CHAT_SIGNAL",
    });
    callMcpTool(srv.info, "loops_suggest_close", {
      loop_id: sdLoop.loop_id,
      confidence: 0.78,
      rationale: "Spelt loaf crumb notes discussed, confirm logged in sourdough-log.",
      proof_tag: "CHAT_SIGNAL",
    });

    // Verify vault-scoped SessionStart hook injects heads-up for vault, and {} for public repos
    const pubHook = runSessionHook(srv.info, { cwd: srv.info.repo, workspacePaths: [srv.info.repo] });
    expect(pubHook).toEqual({});
    const vaultHook = runSessionHook(srv.info, { cwd: srv.info.vault, workspacePaths: [srv.info.vault] });
    expect(vaultHook.injectSteps?.[0]?.systemMessage?.systemMessage).toContain("OPEN_LOOP_HEADS_UP");
    expect(vaultHook.injectSteps?.[0]?.systemMessage?.systemMessage).toContain("/review-open-loops");

    // Reload browser -> live tab badge `[2] LOOPS (2?)` and `? CONFIRM (2)` queue appear
    await page.reload();
    await expect(page.locator("#t-loops")).toHaveText("[2] LOOPS (2?)");
    await page.click('[data-loop-filter="needs_confirm"]');
    await expect(page.locator("#loops-queue .loop-q-row")).toHaveCount(2);
    await expect(page.locator("#loops-inspector")).toContainText("PROPOSED DIFF // memory/open-loops.md");

    // Select sourdough loop and confirm close via keyboard shortcut `y`
    await page.click(`[data-loop-id="${sdLoop.loop_id}"]`);
    await page.keyboard.press("y");
    await expect(page.locator("#toast")).toContainText("Confirmed closed & logged");
    await expect(page.locator("#t-loops")).toHaveText("[2] LOOPS (1?)");

    // Verify memory/open-loops.md and memory/log.md updated on disk
    const openLoopsMd = fs.readFileSync(path.join(srv.info.vault, "memory", "open-loops.md"), "utf-8");
    expect(openLoopsMd).toContain("- [x] Log 80% hydration spelt-blend loaf crumb results in `sourdough-log`");
    const logMd = fs.readFileSync(path.join(srv.info.vault, "memory", "log.md"), "utf-8");
    expect(logMd).toContain("Closed open loop: Log 80% hydration spelt-blend loaf crumb results");

    // Test [s] SNOOZE 3d shortcut on WireGuard loop -> moves to SNOOZED
    await page.click(`[data-loop-id="${wgLoop.loop_id}"]`);
    await page.keyboard.press("s");
    await expect(page.locator("#toast")).toContainText("Snoozed suggestion for 3 days");
    await page.click('[data-loop-filter="open"]');
    await expect(page.locator(`[data-loop-id="${wgLoop.loop_id}"]`)).toContainText("SNOOZED");

    // Re-suggest WireGuard via MCP and test [n] KEEP OPEN dismissal button
    callMcpTool(srv.info, "loops_suggest_close", {
      loop_id: wgLoop.loop_id,
      confidence: 0.87,
      rationale: "Re-surfaced WireGuard signal for keep-open test.",
      proof_tag: "CHAT_SIGNAL",
    });
    await page.reload();
    await page.click('[data-loop-filter="needs_confirm"]');
    await page.click(`[data-loop-id="${wgLoop.loop_id}"]`);
    await page.click("#act-keep-open");
    await expect(page.locator("#toast")).toContainText("Kept open");
    await expect(page.locator("#t-loops")).toHaveText("[2] LOOPS");

    // Use MCP `loops_split` on the WireGuard loop (partial completion!) and verify live UI updates
    callMcpTool(srv.info, "loops_split", {
      loop_id: wgLoop.loop_id,
      completed_part: "Rotate WireGuard peer keys on `homelab-net`",
      remaining_part: "Verify Unbound split-DNS failover on `homelab-net`",
    });

    await page.reload();
    await expect(page.locator("#t-loops")).toHaveText("[2] LOOPS");
    await page.click('[data-loop-filter="open"]');
    await expect(page.locator("#loops-queue")).toContainText("Verify Unbound split-DNS failover");

    // Click ✦ START AI REVIEW (clipboard fallback in test mode)
    await page.click("#btn-ai-review");
    await expect(page.locator("#toast")).toContainText("/review-open-loops");

    expect(consoleErrors).toEqual([]);
  });

  test("Tabs [3] VECTOR SPACE, [4] VAULT, [5] PIPELINE, [6] LOGS & SQL, and keyboard shortcuts", async ({ page }) => {
    const consoleErrors = [];
    page.on("pageerror", (e) => consoleErrors.push(e.message));

    await page.goto(srv.info.url);

    // [3] VECTOR SPACE via keyboard shortcut `3`
    await page.keyboard.press("3");
    await expect(page.locator("#view-vectors")).toBeVisible();
    await expect(page.locator(".wrap")).toHaveClass(/wide-vectors/);
    await expect(page.locator("#vec-meta")).toContainText("nodes");
    const canvasBox = await page.locator("#vec-canvas").boundingBox();
    expect(canvasBox && canvasBox.width > 400 && canvasBox.height >= 400).toBeTruthy();

    await page.fill("#vec-query", "SQLite WAL");
    await page.click('button:has-text("PLOT")');
    await expect(page.locator("#vec-legend")).toContainText("SQLite WAL");
    await expect(page.locator("#vec-inspector")).toContainText("NEAREST NEIGHBORS");

    // Clicking a neighbor card peeks it (pulsing on canvas) WITHOUT moving the selected anchor
    const initialAnchor = (await page.locator("#vec-sel-id").textContent()).trim();
    const firstNb = page.locator("#vec-nb-list .vec-nb-card").first();
    const firstNbId = await firstNb.getAttribute("data-nb-id");
    expect(firstNbId).toBeTruthy();
    await firstNb.click();
    await expect(page.locator("#vec-sel-id")).toHaveText(initialAnchor);
    await expect(firstNb).toHaveClass(/peeking/);
    await expect(firstNb).toContainText("PEEKING");
    await expect(page.locator("#vec-legend")).toContainText(`peeking #${firstNbId}`);

    // Clicking JUMP -> in the neighbor card header promotes it to the selected anchor and enables BACK
    await firstNb.locator(".vec-jump-btn").click();
    await expect(page.locator("#vec-anchor-box")).toContainText(`SELECTED #${firstNbId}`);
    await expect(page.locator("#vec-back-btn")).toBeVisible();
    await page.click("#vec-back-btn");
    await expect(page.locator("#vec-anchor-box")).toContainText(`SELECTED ${initialAnchor}`);

    // Keyboard peek (`j`) + clear (`Escape`)
    await page.keyboard.press("j");
    await expect(page.locator("#vec-nb-list .vec-nb-card.peeking")).toHaveCount(1);
    await page.keyboard.press("Escape");
    await expect(page.locator("#vec-nb-list .vec-nb-card.peeking")).toHaveCount(0);

    // [4] VAULT via keyboard shortcut `4` (READ and RAW modes)
    await page.keyboard.press("4");
    await expect(page.locator("#view-vault")).toBeVisible();
    await expect(page.locator("#vault-files")).toContainText("memory/open-loops.md");
    await page.click('#vault-files button:has-text("memory/open-loops.md")');
    await expect(page.locator("#vault-content")).toContainText("Open Loops");
    await page.click("#vm-raw");
    await expect(page.locator("#vault-content pre")).toContainText("# Open Loops");
    await page.click("#vm-read");

    // [5] PIPELINE via keyboard shortcut `5`
    await page.keyboard.press("5");
    await expect(page.locator("#view-pipeline")).toBeVisible();
    await expect(page.locator("#pipeline-stages")).toContainText("Tier 1");
    await expect(page.locator("#activity-chart")).toBeVisible();
    await expect(page.locator("#raw-api-json")).toContainText("active_memories");

    // [6] LOGS & SQL via keyboard shortcut `6`
    await page.keyboard.press("6");
    await expect(page.locator("#view-logs")).toBeVisible();
    await expect(page.locator("#sql-tbody")).toContainText("beacon-cli");
    await page.selectOption("#sql-archived", "1");
    await expect(page.locator("#sql-tbody")).toContainText("Archived legacy sync note");
    await expect(page.locator("#logs-body")).toContainText("consolidator.log");

    // `/` shortcut jumps back to [1] CONSOLE and focuses search input
    await page.keyboard.press("/");
    await expect(page.locator("#view-console")).toBeVisible();
    await expect(page.locator("#search-q")).toBeFocused();

    expect(consoleErrors).toEqual([]);
  });

  test("Tab persistence across page reload (URL + localStorage) and full-height [6] LOGS & SQL", async ({ page }) => {
    const consoleErrors = [];
    page.on("pageerror", (e) => consoleErrors.push(e.message));

    await page.setViewportSize({ width: 1360, height: 900 });
    await page.goto(srv.info.url);

    // Every non-console tab persists across page.reload() via ?tab= and localStorage
    for (const tab of ["loops", "vectors", "vault", "pipeline", "logs"]) {
      await page.click(`#t-${tab}`);
      await expect(page.locator(`#view-${tab}`)).toBeVisible();
      expect(new URL(page.url()).searchParams.get("tab")).toBe(tab);

      await page.reload();
      await expect(page.locator(`#view-${tab}`)).toBeVisible();
      await expect(page.locator(`#t-${tab}`)).toHaveClass(/active/);
    }

    // Navigating to bare "/" restores last active tab ("logs") from localStorage
    await page.goto(srv.info.url);
    await expect(page.locator("#view-logs")).toBeVisible();
    await expect(page.locator("#t-logs")).toHaveClass(/active/);

    // Verify [6] LOGS & SQL fills the viewport vertically instead of a short 300px box
    await expect(page.locator(".wrap")).toHaveClass(/wide-logs/);
    const logsViewBox = await page.locator("#view-logs").boundingBox();
    const sqlScrollBox = await page.locator("#sql-scroll").boundingBox();
    const logsFilesBox = await page.locator("#logs-files-pane").boundingBox();
    expect(logsViewBox && logsViewBox.height >= 700).toBeTruthy();
    expect(sqlScrollBox && sqlScrollBox.height >= 360).toBeTruthy();
    expect(logsFilesBox && logsFilesBox.height >= 200).toBeTruthy();

    // SQL FULL mode expands SQL table to fill nearly the entire Logs & SQL workspace and persists across reload
    await page.click("#lm-sql");
    await expect(page.locator("#logs-files-pane")).toBeHidden();
    const sqlFullBox = await page.locator("#sql-scroll").boundingBox();
    expect(sqlFullBox && sqlFullBox.height >= 650).toBeTruthy();

    await page.reload();
    await expect(page.locator("#view-logs")).toBeVisible();
    await expect(page.locator("#logs-files-pane")).toBeHidden();

    // LOGS FULL mode expands State Logs pane to fill the full height
    await page.click("#lm-logs");
    await expect(page.locator("#logs-sql-pane")).toBeHidden();
    const logsFullBox = await page.locator("#logs-files-pane").boundingBox();
    expect(logsFullBox && logsFullBox.height >= 700).toBeTruthy();

    // Restore SPLIT mode
    await page.click("#lm-logs-restore");
    await expect(page.locator("#logs-sql-pane")).toBeVisible();
    await expect(page.locator("#logs-files-pane")).toBeVisible();

    // Switching back to [1] CONSOLE clears ?tab= and stays on Console after reload
    await page.click("#t-console");
    await expect(page.locator("#view-console")).toBeVisible();
    expect(new URL(page.url()).searchParams.get("tab")).toBeNull();
    await page.reload();
    await expect(page.locator("#view-console")).toBeVisible();
    await expect(page.locator("#t-console")).toHaveClass(/active/);

    expect(consoleErrors).toEqual([]);
  });

  test("Tab [7] SETTINGS: 9 themes, 4 layouts, live preview/revert across tabs, and system-sticky save", async ({ page }) => {
    const consoleErrors = [];
    page.on("pageerror", (e) => consoleErrors.push(e.message));

    await page.goto(`${srv.info.url}/?tab=settings`);
    await expect(page.locator("#view-settings")).toBeVisible();
    await expect(page.locator("#theme-gallery .theme-card")).toHaveCount(9);
    await expect(page.locator("#layout-gallery .theme-card")).toHaveCount(4);

    // Preview Arctic Midnight Glass + Sidebar layout, poke around Console, then REVERT
    await page.click('[data-theme-card="arctic"] button:has-text("PREVIEW")');
    await page.click('[data-layout-card="sidebar"] button:has-text("PREVIEW")');
    await expect(page.locator("#preview-banner")).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "arctic");
    await expect(page.locator("html")).toHaveAttribute("data-layout", "sidebar");

    await page.click("#t-console");
    await expect(page.locator("#view-console")).toBeVisible();
    await expect(page.locator("#preview-banner")).toBeVisible();
    await page.click("#preview-cancel-btn");
    await expect(page.locator("#preview-banner")).toBeHidden();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await expect(page.locator("html")).toHaveAttribute("data-layout", "topbar");

    // Preview Smoked Charcoal Glass + Wide Top Bar, then COMMIT & SAVE and verify persistence after reload
    await page.click("#t-settings");
    await page.click('[data-theme-card="charcoal"] button:has-text("PREVIEW")');
    await page.click('[data-layout-card="wide-topbar"] button:has-text("PREVIEW")');
    await page.click("#preview-commit-btn");
    await expect(page.locator("#preview-banner")).toBeHidden();

    await page.reload();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "charcoal");
    await expect(page.locator("html")).toHaveAttribute("data-layout", "wide-topbar");

    // Reset back to dark + topbar so subsequent tests start cleanly
    await page.click('[data-theme-card="dark"] button:has-text("APPLY & SAVE")');
    await page.click('[data-layout-card="topbar"] button:has-text("APPLY & SAVE")');
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await expect(page.locator("html")).toHaveAttribute("data-layout", "topbar");

    expect(consoleErrors).toEqual([]);
  });

  test("Browser history (Back/Forward) works across Console rows, search, Vector Space, Loops, Vault, and Logs & SQL", async ({ page }) => {
    const consoleErrors = [];
    page.on("pageerror", (e) => consoleErrors.push(e.message));

    await page.goto(srv.info.url);
    await expect(page.locator("#view-console")).toBeVisible();
    await expect(page.locator("#search-tbody tr").first()).toBeVisible();

    // 1. Console search -> click a search/log row -> Vector Space -> Back restores search -> Back restores default Console
    await page.fill("#search-q", "beacon-cli WAL");
    await page.press("#search-q", "Enter");
    await expect(page.locator("#search-tbody")).toContainText("beacon-cli");
    expect(new URL(page.url()).searchParams.get("q")).toBe("beacon-cli WAL");

    const firstRow = page.locator("#search-tbody tr").first();
    const clickedIdText = (await firstRow.locator("td").first().textContent()).trim();
    const clickedAtomId = clickedIdText.replace(/^#/, "");
    await firstRow.click();

    await expect(page.locator("#view-vectors")).toBeVisible();
    await expect(page.locator("#vec-anchor-box")).toContainText(`SELECTED #${clickedAtomId}`);
    expect(new URL(page.url()).searchParams.get("tab")).toBe("vectors");
    expect(new URL(page.url()).searchParams.get("atom")).toBe(clickedAtomId);

    // Single browser Back takes us directly back to Console with the search query preserved
    await page.goBack();
    await expect(page.locator("#view-console")).toBeVisible();
    await expect(page.locator("#search-q")).toHaveValue("beacon-cli WAL");
    await expect(page.locator("#search-tbody")).toContainText("beacon-cli");
    expect(new URL(page.url()).searchParams.get("tab")).toBeNull();
    expect(new URL(page.url()).searchParams.get("q")).toBe("beacon-cli WAL");

    // Second browser Back restores the initial empty search on Console
    await page.goBack();
    await expect(page.locator("#view-console")).toBeVisible();
    await expect(page.locator("#search-q")).toHaveValue("");
    expect(new URL(page.url()).searchParams.get("q")).toBeNull();

    // Forward twice returns to search then Vector Space atom
    await page.goForward();
    await expect(page.locator("#search-q")).toHaveValue("beacon-cli WAL");
    await page.goForward();
    await expect(page.locator("#view-vectors")).toBeVisible();
    await expect(page.locator("#vec-anchor-box")).toContainText(`SELECTED #${clickedAtomId}`);

    // 2. Vector Space JUMP -> neighbor, plot query, and unified #vec-back-btn / browser Back & Forward
    const firstNb = page.locator("#vec-nb-list .vec-nb-card").first();
    const nbId = await firstNb.getAttribute("data-nb-id");
    expect(nbId).toBeTruthy();
    await firstNb.locator(".vec-jump-btn").click();
    await expect(page.locator("#vec-anchor-box")).toContainText(`SELECTED #${nbId}`);
    await expect(page.locator("#vec-back-btn")).toBeVisible();
    expect(new URL(page.url()).searchParams.get("atom")).toBe(nbId);

    // Browser Back returns to previous anchor and hides #vec-back-btn
    await page.goBack();
    await expect(page.locator("#vec-anchor-box")).toContainText(`SELECTED #${clickedAtomId}`);
    await expect(page.locator("#vec-back-btn")).toBeHidden();

    // Browser Forward returns to jumped neighbor; clicking in-app #vec-back-btn syncs with browser history
    await page.goForward();
    await expect(page.locator("#vec-anchor-box")).toContainText(`SELECTED #${nbId}`);
    await page.click("#vec-back-btn");
    await expect(page.locator("#vec-anchor-box")).toContainText(`SELECTED #${clickedAtomId}`);
    await page.goForward();
    await expect(page.locator("#vec-anchor-box")).toContainText(`SELECTED #${nbId}`);
    await page.goBack();
    await expect(page.locator("#vec-anchor-box")).toContainText(`SELECTED #${clickedAtomId}`);

    // Plotting a Vector Space query pushes history; Back clears it
    await page.fill("#vec-query", "SQLite WAL");
    await page.click('button:has-text("PLOT")');
    await expect(page.locator("#vec-legend")).toContainText("SQLite WAL");
    expect(new URL(page.url()).searchParams.get("q")).toBe("SQLite WAL");

    await page.goBack();
    await expect(page.locator("#vec-query")).toHaveValue("");
    await expect(page.locator("#vec-legend")).not.toContainText("SQLite WAL");

    // Back one more time returns to Console
    await page.goBack();
    await expect(page.locator("#view-console")).toBeVisible();

    // 3. Loops tab: KPI jump -> filter -> select specific loop -> Back unwinds each step cleanly
    await page.click("#kpi-open-loops");
    await expect(page.locator("#view-loops")).toBeVisible();
    expect(new URL(page.url()).searchParams.get("tab")).toBe("loops");

    await page.click('[data-loop-filter="open"]');
    expect(new URL(page.url()).searchParams.get("filter")).toBe("open");
    await expect(page.locator('[data-loop-filter="open"]')).toHaveClass(/active/);

    const secondLoop = page.locator("#loops-queue .loop-q-row").nth(1);
    const secondLoopId = await secondLoop.getAttribute("data-loop-id");
    expect(secondLoopId).toBeTruthy();
    await secondLoop.click();
    expect(new URL(page.url()).searchParams.get("loop")).toBe(secondLoopId);
    await expect(secondLoop).toHaveClass(/selected/);

    await page.goBack();
    expect(new URL(page.url()).searchParams.get("loop")).toBeNull();
    expect(new URL(page.url()).searchParams.get("filter")).toBe("open");

    await page.goBack();
    expect(new URL(page.url()).searchParams.get("filter")).toBeNull();
    await expect(page.locator('[data-loop-filter="all"]')).toHaveClass(/active/);

    await page.goBack();
    await expect(page.locator("#view-console")).toBeVisible();

    // 4. Vault tab: opening files pushes history, READ/RAW updates URL in place without adding extra Back stops
    await page.click("#t-vault");
    await expect(page.locator("#view-vault")).toBeVisible();
    await expect(page.locator("#vault-files button.active")).toBeVisible();
    const firstVaultFile = new URL(page.url()).searchParams.get("file");
    expect(firstVaultFile).toBeTruthy();

    await page.click('#vault-files button:has-text("memory/open-loops.md")');
    await expect(page.locator("#vault-content")).toContainText("Open Loops");
    expect(new URL(page.url()).searchParams.get("file")).toBe("memory/open-loops.md");

    await page.click("#vm-raw");
    await expect(page.locator("#vault-content pre")).toContainText("# Open Loops");
    expect(new URL(page.url()).searchParams.get("mode")).toBe("raw");

    await page.click('#vault-files button:has-text("memory/log.md")');
    await expect(page.locator("#vault-title")).toContainText("memory/log.md");
    expect(new URL(page.url()).searchParams.get("file")).toBe("memory/log.md");

    // Back -> memory/open-loops.md (still RAW)
    await page.goBack();
    await expect(page.locator("#vault-title")).toContainText("memory/open-loops.md");
    await expect(page.locator("#vault-content pre")).toContainText("# Open Loops");

    // Back -> initial vault file (READ)
    await page.goBack();
    await expect(page.locator("#vault-title")).toContainText(firstVaultFile);
    await expect(page.locator("#vm-read")).toHaveClass(/active/);

    // Back -> Console in a single click (no extra entry from auto-opening the default vault file)
    await page.goBack();
    await expect(page.locator("#view-console")).toBeVisible();

    // 5. Logs & SQL tab: active vs archived dataset pushes history
    await page.click("#t-logs");
    await expect(page.locator("#view-logs")).toBeVisible();
    await expect(page.locator("#sql-tbody")).toContainText("beacon-cli");

    await page.selectOption("#sql-archived", "1");
    await expect(page.locator("#sql-tbody")).toContainText("Archived legacy sync note");
    expect(new URL(page.url()).searchParams.get("archived")).toBe("1");

    await page.goBack();
    await expect(page.locator("#sql-archived")).toHaveValue("0");
    await expect(page.locator("#sql-tbody")).toContainText("beacon-cli");

    await page.goForward();
    await expect(page.locator("#sql-archived")).toHaveValue("1");
    await expect(page.locator("#sql-tbody")).toContainText("Archived legacy sync note");

    // 6. Direct deep-links (Vault file+mode and legacy Vector Space ?node=1)
    await page.goto(`${srv.info.url}/?tab=vault&file=memory%2Fopen-loops.md&mode=raw`);
    await expect(page.locator("#view-vault")).toBeVisible();
    await expect(page.locator("#vault-title")).toContainText("memory/open-loops.md");
    await expect(page.locator("#vault-content pre")).toContainText("# Open Loops");

    await page.goto(`${srv.info.url}/?tab=vectors&node=1`);
    await expect(page.locator("#view-vectors")).toBeVisible();
    await expect(page.locator("#vec-anchor-box")).toContainText("SELECTED #");
    expect(new URL(page.url()).searchParams.get("atom")).toBeTruthy();

    expect(consoleErrors).toEqual([]);
  });
});
