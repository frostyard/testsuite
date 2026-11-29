// Dependabot version updates (frostyard core ADR-0089, ADR-0075, baseline row B13).
// The guard needs package-ecosystem as the first key of each entry.
import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";

function unquote(value = "") {
  return value.replace(/^(["'])(.*)\1$/, "$2");
}

function block(lines, header, indent) {
  const start = lines.indexOf(header) + 1;
  if (start === 0 || lines.filter((line) => line.startsWith(header)).length !== 1) return [];
  const body = [];
  for (let i = start; i < lines.length && lines[i].startsWith(indent); i++) {
    body.push(lines[i]);
  }
  return body;
}

function dependabotGaps(text) {
  const gaps = [];
  const entries = [];
  let entry;
  let items = 0;
  for (const raw of text.split(/\r?\n/)) {
    if (/^\s*(?:#|$)/.test(raw)) continue;
    if (/^  - /.test(raw)) items++;
    const line = raw.replace(/\s+#.*$/, "").trimEnd();
    if (/^  - package-ecosystem:/.test(line)) {
      entry = { ecosystem: unquote(line.slice("  - package-ecosystem:".length).trim()), lines: [] };
      entries.push(entry);
    } else if (!line.startsWith("    ")) {
      entry = undefined;
    } else {
      entry?.lines.push(line);
    }
    const forbidden = line.match(/^\s*(?:-\s+)?(["']?)(group-by|applies-to)\1\s*:/);
    if (forbidden) {
      gaps.push(`${entry?.ecosystem || "Dependabot"}: ${forbidden[2]} is not allowed`);
    }
  }

  if (items !== entries.length) {
    gaps.push(`Dependabot: every updates entry must start with package-ecosystem (found ${items} items, ${entries.length} entries)`);
  }
  if (entries.length === 0) gaps.push("Dependabot: no package-ecosystem entries");
  const seen = new Set();
  const duplicates = new Set();
  for (const { ecosystem, lines } of entries) {
    if (seen.has(ecosystem)) duplicates.add(ecosystem);
    seen.add(ecosystem);

    const schedule = block(lines, "    schedule:", "      ");
    const interval = schedule[0]?.match(/^      interval:\s*(.*)$/)?.[1];
    if (schedule.length !== 1 || unquote(interval) !== "monthly") {
      gaps.push(`${ecosystem}: schedule must contain only interval: monthly`);
    }

    const groups = block(lines, "    groups:", "      ");
    if (groups.length !== 2 || !/^      (?!-\s)\S.*:$/.test(groups[0]) ||
        !/^        patterns:\s*\[\s*(["'])\*\1\s*\]$/.test(groups[1])) {
      gaps.push(`${ecosystem}: groups must contain one group with only patterns: ["*"]`);
    }
  }
  for (const ecosystem of duplicates) gaps.push(`${ecosystem}: more than one entry`);
  return gaps;
}

const valid = `version: 2
updates:
  - package-ecosystem: "github-actions"
    directory: "/"
    schedule:
      interval: monthly
    # applies-to: security-updates is not set.
    groups:
      actions:
        patterns: ["*"]
  - package-ecosystem: 'pip' # Python dependencies.
    directory: "/"
    schedule:
      interval: 'monthly' # All version updates.
    groups:
      packages:
        patterns: ['*'] # Catch-all.
`;

const config = new URL("../.github/dependabot.yml", import.meta.url);

test("Dependabot config follows the monthly version-update rules", () => {
  assert.deepStrictEqual(dependabotGaps(readFileSync(config, "utf8")), []);
});

test("one monthly entry per ecosystem with one catch-all group passes", () => {
  assert.deepStrictEqual(dependabotGaps(valid), []);
});

test("entry with directory first fails the Dependabot rules", () => {
  const fixture = valid + `  - directory: "/y"
    package-ecosystem: npm
    schedule:
      interval: monthly
    groups:
      packages:
        patterns: ["*"]
`;
  assert.match(dependabotGaps(fixture).join("\n"), /must start with package-ecosystem/);
});

const pipEntry = valid.slice(valid.indexOf("  - package-ecosystem: 'pip'"));
for (const [name, fixture, gap] of [
  ["weekly interval", valid.replace("interval: monthly", "interval: weekly"), /github-actions: schedule/],
  ["quoted weekly interval", valid.replace("interval: monthly", 'interval: "weekly"'), /github-actions: schedule/],
  ["extra schedule key", valid.replace("interval: monthly", 'interval: monthly\n      day: "monday"'), /github-actions: schedule/],
  ["duplicate ecosystem", valid + pipEntry.replace('directory: "/"', 'directory: "/tools"'), /pip: more than one entry/],
  ["no entries", valid.split("\n  - package-ecosystem:")[0], /no package-ecosystem entries/],
  ["group-by key", valid.replace('patterns: ["*"]', 'patterns: ["*"]\n        group-by: dependency-name'), /github-actions: group-by/],
  ["applies-to key", valid.replace('patterns: ["*"]', 'patterns: ["*"]\n        applies-to: security-updates'), /github-actions: applies-to/],
  ["two groups", valid.replace('patterns: ["*"]', 'patterns: ["*"]\n      other:\n        patterns: ["*"]'), /github-actions: groups/],
  ["no schedule", valid.replace("    schedule:\n      interval: monthly\n", ""), /github-actions: schedule/],
  ["no interval", valid.replace("      interval: monthly\n", ""), /github-actions: schedule/],
  ["specific pattern", valid.replace('patterns: ["*"]', 'patterns: ["actions/*"]'), /github-actions: groups/],
  ["no groups", valid.replace('    groups:\n      actions:\n        patterns: ["*"]\n', ""), /github-actions: groups/],
]) {
  test(`${name} fails the Dependabot rules`, () => {
    assert.match(dependabotGaps(fixture).join("\n"), gap);
  });
}
