#!/usr/bin/env node
// Gemini Bridge 零依赖双端扩展构建器：
// 从同一套 extension/src 源码产出：
//   dist/firefox/   与 dist/gemini-bridge-firefox.zip
//   dist/chromium/  与 dist/gemini-bridge-chromium.zip（适用于 Chrome / Edge / Brave）

import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const EXT_DIR = path.dirname(fileURLToPath(import.meta.url));
const ROOT_DIR = path.dirname(EXT_DIR);
const SRC_DIR = path.join(EXT_DIR, "src");
const DIST_DIR = path.join(ROOT_DIR, "dist");

// 正式扩展包仅打包运行时文件，排除本地预览页与演示假数据
const RUNTIME_FILES = [
  "api.js",
  "background.js",
  "bridge_overlay.js",
  "turn_progress.js",
  "island_motion.js",
  "client.js",
  "consent_detector.js",
  "content_boot.js",
  "i18n.js",
  "locales/en.js",
  "locales/zh-CN.js",
  "index.html",
  "panel.js",
  "renderers.js",
  "style.css",
  "icons/icon.svg",
  "icons/icon-16.png",
  "icons/icon-32.png",
  "icons/icon-48.png",
  "icons/icon-128.png",
];

const TARGETS = [
  { name: "firefox", manifest: "manifest.firefox.json" },
  { name: "chromium", manifest: "manifest.chromium.json" },
];

function ensureCleanDir(dir) {
  fs.rmSync(dir, { recursive: true, force: true });
  fs.mkdirSync(dir, { recursive: true });
}

function copyRuntimeFiles(targetDir) {
  for (const rel of RUNTIME_FILES) {
    const src = path.join(SRC_DIR, rel);
    const dst = path.join(targetDir, rel);
    if (!fs.existsSync(src)) {
      throw new Error(`Missing extension source file: ${src}`);
    }
    fs.mkdirSync(path.dirname(dst), { recursive: true });
    fs.copyFileSync(src, dst);
  }
}

function createZip(targetDir, zipPath) {
  fs.rmSync(zipPath, { force: true });
  try {
    execFileSync("zip", ["-rq", zipPath, "."], { cwd: targetDir, stdio: "ignore" });
    return;
  } catch {}
  const pyCode = `import os, sys, zipfile
src, out = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
    for root, _, files in os.walk(src):
        for f in sorted(files):
            full = os.path.join(root, f)
            zf.write(full, os.path.relpath(full, src))`;
  const defaults = process.platform === "win32"
    ? [["py", ["-3"]], ["python", []], ["python3", []]]
    : [["python3", []], ["python", []]];
  const candidates = process.env.PYTHON
    ? [[process.env.PYTHON, []], ...defaults.filter(([c]) => c !== process.env.PYTHON)]
    : defaults;
  let lastErr;
  for (const [cmd, prefix] of candidates) {
    try {
      execFileSync(cmd, [...prefix, "-c", pyCode, targetDir, zipPath], { stdio: "ignore" });
      return;
    } catch (err) {
      lastErr = err;
    }
  }
  throw lastErr;
}

const onlyArg = process.argv.find((a) => a.startsWith("--target="));
const wanted = onlyArg ? onlyArg.split("=")[1] : null;
const list = wanted ? TARGETS.filter((t) => t.name === wanted) : TARGETS;

if (list.length === 0) {
  console.error(`Unknown target: ${wanted}. Expected firefox or chromium.`);
  process.exit(1);
}

fs.mkdirSync(DIST_DIR, { recursive: true });

for (const target of list) {
  const outDir = path.join(DIST_DIR, target.name);
  ensureCleanDir(outDir);
  copyRuntimeFiles(outDir);
  const manifestSrc = path.join(EXT_DIR, target.manifest);
  const manifestDst = path.join(outDir, "manifest.json");
  fs.copyFileSync(manifestSrc, manifestDst);

  const zipPath = path.join(DIST_DIR, `gemini-bridge-${target.name}.zip`);
  createZip(outDir, zipPath);
  console.log(`[build] ${target.name} -> ${path.relative(ROOT_DIR, outDir)}/ (+ ${path.relative(ROOT_DIR, zipPath)})`);
}
