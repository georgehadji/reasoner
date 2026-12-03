import { readdirSync, readFileSync } from 'node:fs';
import { join, relative } from 'node:path';
import { describe, expect, it } from 'vitest';

// Every length in component code comes from tokens.css (CLAUDE.md "Hard rules",
// audit 8 WS9-13). This catches the plain Tailwind form, e.g. `w-[272px]` or
// `min-w-[34rem]`; use `w-[var(--token)]` instead.
const RAW_LENGTH = /\b[a-z][a-z0-9:-]*-\[-?\d*\.?\d+(?:px|rem)\]/g;

// file (relative to src/) -> raw values it may keep, with the reason.
const ALLOWED: Record<string, string[]> = {
  // Superscript nudges: optical kerning against the preceding glyph, not layout.
  'components/run-record/ScoreMatrix.tsx': ['ml-[2px]'],
  'components/run-record/Segments.tsx': ['ml-[1px]'],
};

const SRC = join(__dirname, '..');

function sourceFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((e) => {
    const p = join(dir, e.name);
    if (e.isDirectory()) return sourceFiles(p);
    return /\.tsx?$/.test(e.name) && !/\.test\.tsx?$/.test(e.name) ? [p] : [];
  });
}

describe('no raw px/rem arbitrary values in ui-next/src', () => {
  it('finds none outside the allowlist', () => {
    const offenders: string[] = [];
    for (const file of sourceFiles(SRC)) {
      const rel = relative(SRC, file).split('\\').join('/');
      const allowed = ALLOWED[rel] ?? [];
      for (const m of readFileSync(file, 'utf8').matchAll(RAW_LENGTH)) {
        if (!allowed.includes(m[0])) offenders.push(`${rel}: ${m[0]}`);
      }
    }
    expect(offenders).toEqual([]);
  });
});
