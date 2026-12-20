import assert from "node:assert/strict";
import { test } from "node:test";
import { changedCoverage } from "./coverage.mjs";

const file = {
  filename: "src/a.py",
  additions: 3,
  patch: "@@ -7,2 +7,3 @@\n unchanged\n-old\n+new\n+extra\n@@ -20 +21 @@\n-x\n+y",
};
const report = { files: { "src/a.py": { missing_lines: [2, 7, 8, 20, 21] } } };

test("reports uncovered additions using new line numbers across hunks", () => {
  assert.deepEqual(changedCoverage([file], report), {
    uncovered: [{ path: "src/a.py", lines: [8, 21] }],
    unavailable: [],
  });
});

test("ignores deleted files, non-Python changes and covered additions", () => {
  const files = [file, { filename: "old.py", additions: 0 }, { filename: "a.md", additions: 1 }];
  const covered = { files: { "src/a.py": { missing_lines: [] } } };
  assert.deepEqual(changedCoverage(files, covered), { uncovered: [], unavailable: [] });
});

test("marks absent and truncated patches as unknown", () => {
  for (const patch of [undefined, "@@ -0,0 +1,3 @@\n+first"]) {
    assert.deepEqual(changedCoverage([{ ...file, patch }], report), {
      uncovered: [],
      unavailable: [{ path: file.filename, reason: "missing or partial patch" }],
    });
  }
});

test("requires exact paths and valid coverage line numbers", () => {
  for (const files of [{ "a.py": { missing_lines: [8] } }, { "src/a.py": { missing_lines: ["8"] } }]) {
    assert.deepEqual(changedCoverage([file], { files }).unavailable, [
      { path: file.filename, reason: "missing or invalid coverage" },
    ]);
  }
});

test("rejects malformed input and invalid file metadata", () => {
  assert.throws(() => changedCoverage([], {}), /coverage.py/);
  assert.throws(() => changedCoverage([{}], report), /metadata/);
});
