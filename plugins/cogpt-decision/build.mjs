import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import * as esbuild from "esbuild";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const outDir = path.join(__dirname, "dist");
fs.mkdirSync(outDir, { recursive: true });

const built = await esbuild.build({
  entryPoints: [path.join(__dirname, "src", "ui.js")],
  bundle: true,
  minify: true,
  format: "iife",
  write: false,
  target: ["es2020"],
});

const jsCode = built.outputFiles[0].text;

const html = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>cogpt 决策卡</title>
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 0;
    background: var(--color-background-primary, transparent);
    color: var(--color-text-primary, #1f2328);
    font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif);
    font-size: 13px;
    line-height: 1.45;
  }
  .loading { padding: 14px; color: var(--color-text-secondary, #6b7280); }
  .card {
    padding: 12px 14px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .header {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
  }
  .header-left { min-width: 0; flex: 1; }
  .title { font-size: 14px; font-weight: 600; color: var(--color-text-primary, #111827); }
  .summary { margin-top: 2px; font-size: 12px; color: var(--color-text-secondary, #6b7280); }
  .badge {
    display: inline-flex;
    align-items: center;
    padding: 3px 9px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }
  .badge-info {
    background: var(--color-background-info, rgba(59,130,246,0.14));
    color: var(--color-text-info, #2563eb);
  }
  .badge-warn {
    background: var(--color-background-warning, rgba(245,158,11,0.16));
    color: var(--color-text-warning, #b45309);
  }
  .badge-success {
    background: var(--color-background-success, rgba(16,185,129,0.16));
    color: var(--color-text-success, #047857);
  }
  .badge-neutral {
    background: var(--color-background-secondary, rgba(107,114,128,0.14));
    color: var(--color-text-secondary, #4b5563);
  }
  .countdown-bar {
    width: 100%;
    height: 4px;
    border-radius: 999px;
    background: var(--color-background-secondary, rgba(128,128,128,0.2));
    overflow: hidden;
  }
  .countdown-bar-fill {
    height: 100%;
    background: var(--color-text-info, #2563eb);
    transition: width 0.4s linear;
  }
  .countdown-bar-fill.paused {
    background: var(--color-text-warning, #d97706);
  }
  .banner {
    padding: 8px 10px;
    border-radius: 8px;
    font-size: 12px;
    font-weight: 500;
  }
  .banner-success {
    background: var(--color-background-success, rgba(16,185,129,0.14));
    color: var(--color-text-success, #047857);
  }
  .banner-warn {
    background: var(--color-background-warning, rgba(245,158,11,0.14));
    color: var(--color-text-warning, #b45309);
  }
  .banner-neutral {
    background: var(--color-background-secondary, rgba(107,114,128,0.14));
    color: var(--color-text-secondary, #4b5563);
  }
  .questions { display: flex; flex-direction: column; gap: 10px; }
  .q-block { display: flex; flex-direction: column; gap: 6px; }
  .q-title { font-weight: 600; font-size: 13px; color: var(--color-text-primary, #111827); }
  .multi-hint { font-weight: 400; font-size: 12px; color: var(--color-text-secondary, #6b7280); }
  .opt-list { display: flex; flex-direction: column; gap: 5px; }
  .opt {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 7px 10px;
    border-radius: 8px;
    border: 1px solid var(--color-border-primary, rgba(128,128,128,0.28));
    background: var(--color-background-secondary, rgba(128,128,128,0.06));
    cursor: pointer;
    transition: border-color 0.15s, background 0.15s;
  }
  .opt:hover:not(.opt-disabled) {
    border-color: var(--color-text-info, #2563eb);
  }
  .opt-checked {
    border-color: var(--color-text-info, #2563eb);
    background: var(--color-background-info, rgba(59,130,246,0.10));
  }
  .opt-disabled { opacity: 0.72; cursor: default; }
  .opt input { margin: 0; accent-color: var(--color-text-info, #2563eb); flex-shrink: 0; }
  .opt-text { flex: 1; min-width: 0; word-break: break-word; }
  .rec-tag {
    font-size: 11px;
    font-weight: 600;
    padding: 1px 6px;
    border-radius: 999px;
    background: var(--color-background-info, rgba(59,130,246,0.16));
    color: var(--color-text-info, #2563eb);
    flex-shrink: 0;
  }
  .note-row { display: flex; }
  .note-input {
    width: 100%;
    padding: 7px 10px;
    border-radius: 8px;
    border: 1px solid var(--color-border-primary, rgba(128,128,128,0.3));
    background: var(--color-background-primary, transparent);
    color: var(--color-text-primary, inherit);
    font: inherit;
    font-size: 12px;
  }
  .note-input:focus {
    outline: none;
    border-color: var(--color-text-info, #2563eb);
  }
  .actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
  }
  .btn {
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 7px 12px;
    font: inherit;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    transition: opacity 0.15s;
  }
  .btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .btn-primary {
    background: var(--color-text-info, #2563eb);
    color: #ffffff;
  }
  .btn-accent {
    background: var(--color-background-info, rgba(59,130,246,0.14));
    color: var(--color-text-info, #2563eb);
    border-color: var(--color-border-info, rgba(59,130,246,0.35));
  }
  .btn-ghost {
    background: transparent;
    color: var(--color-text-secondary, #6b7280);
    border-color: var(--color-border-primary, rgba(128,128,128,0.3));
  }
  .notice {
    font-size: 12px;
    color: var(--color-text-warning, #b45309);
  }
</style>
</head>
<body>
<div id="root"></div>
<script>${jsCode}</script>
</body>
</html>`;

fs.writeFileSync(path.join(outDir, "card.html"), html, "utf-8");
console.log(`Built dist/card.html (${html.length} bytes)`);
