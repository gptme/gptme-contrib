import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { patchCoordinates } from "@mattbusel/throng-review/coordinates";

// Accept GitHub's per-file patch objects and a coverage.py JSON report from
// the same revision. Keep unknown files separate from known coverage gaps.
export function changedCoverage(files, report) {
  if (!Array.isArray(files) || !report?.files || typeof report.files !== "object"
      || Array.isArray(report.files)) {
    throw new Error("Expected a PR file list and a coverage.py JSON report");
  }
  const uncovered = [];
  const unavailable = [];
  for (const { filename, patch, additions } of files) {
    if (typeof filename !== "string" || !Number.isSafeInteger(additions) || additions < 0) {
      throw new Error("Invalid GitHub file metadata");
    }
    if (!filename.endsWith(".py") || additions === 0) continue;
    const added = new Set();
    if (typeof patch === "string") {
      for (const row of patchCoordinates(patch)) {
        if (row.type === "added") added.add(row.newLine);
      }
    }
    if (added.size !== additions) {
      unavailable.push({ path: filename, reason: "missing or partial patch" });
      continue;
    }
    const missing = report.files[filename]?.missing_lines;
    if (!Array.isArray(missing) || !missing.every(n => Number.isSafeInteger(n) && n > 0)) {
      unavailable.push({ path: filename, reason: "missing or invalid coverage" });
      continue;
    }
    const lines = missing.filter(n => added.has(n));
    if (lines.length) uncovered.push({ path: filename, lines });
  }
  return { uncovered, unavailable };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    if (process.argv.length !== 4) throw new Error("Usage: node coverage.mjs FILES.json COVERAGE.json");
    const read = path => JSON.parse(readFileSync(path, "utf8"));
    const pages = read(process.argv[2]);
    const result = changedCoverage(pages.flat(), read(process.argv[3]));
    console.log(JSON.stringify(result));
    if (result.unavailable.length) process.exitCode = 2;
  } catch (err) {
    console.error(err.message);
    process.exitCode = 2;
  }
}
