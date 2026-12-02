/**
 * Unfilled facts (audit 8 WS9-1, decision D1).
 *
 * Prices, effective dates, governing law, retention and hosting region are the
 * owner's to supply; until then the pages say `[INPUT REQUIRED: ...]` rather
 * than invent them. This keeps the count from growing and keeps every public
 * page that shows one out of search.
 */
import { describe, expect, it } from 'vitest';
import * as fs from 'fs';
import * as path from 'path';

import { PENDING_FACTS_PATHS } from './site';

/** Lower this when a placeholder is filled in; it must never rise. */
const MAX_PLACEHOLDERS = 21;

const SRC = path.join(__dirname, '..');
const APP = path.join(SRC, 'app');

function sourceFiles(dir: string): string[] {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((e) => {
    const full = path.join(dir, e.name);
    if (e.isDirectory()) return sourceFiles(full);
    return /\.tsx?$/.test(e.name) && !/\.test\.tsx?$/.test(e.name) ? [full] : [];
  });
}

const withPlaceholders = sourceFiles(SRC)
  .map((file) => ({ file, count: (fs.readFileSync(file, 'utf-8').match(/\[INPUT REQUIRED:/g) ?? []).length }))
  .filter(({ count }) => count > 0);

/** src/app/for/[sector]/page.tsx -> '/for/'; src/app/terms/page.tsx -> '/terms'. */
function routeOf(file: string): string {
  const segments = path.relative(APP, path.dirname(file)).split(path.sep);
  const dynamic = segments.findIndex((s) => s.startsWith('['));
  return dynamic === -1 ? `/${segments.join('/')}` : `/${segments.slice(0, dynamic).join('/')}/`;
}

describe('[INPUT REQUIRED] placeholders', () => {
  it('only ever falls in number', () => {
    const total = withPlaceholders.reduce((n, { count }) => n + count, 0);
    expect(total, `found ${total}; if one was filled in, lower MAX_PLACEHOLDERS`).toBe(MAX_PLACEHOLDERS);
  });

  it('keeps every page route that shows one out of search', () => {
    const routes = withPlaceholders
      .filter(({ file }) => file.startsWith(APP + path.sep) && /(page|layout)\.tsx$/.test(file))
      .map(({ file }) => routeOf(file));
    for (const route of routes) expect(PENDING_FACTS_PATHS).toContain(route);
  });

  // Placeholders inside components are not tied to a route above. The home
  // page must stay indexed, so nothing it renders may carry one.
  it('keeps them off the home page', () => {
    const home = [path.join(APP, 'page.tsx'), ...sourceFiles(path.join(SRC, 'components', 'landing'))];
    for (const file of home) {
      expect(fs.readFileSync(file, 'utf-8'), file).not.toContain('[INPUT REQUIRED:');
    }
  });

  it('sets noindex on every pending route', () => {
    for (const route of PENDING_FACTS_PATHS) {
      const dir = path.join(APP, ...route.split('/').filter(Boolean));
      const files = sourceFiles(dir).filter((f) => /(page|layout)\.tsx$/.test(f));
      const text = files.map((f) => fs.readFileSync(f, 'utf-8')).join('\n');
      expect(text, `${route} has no PENDING_FACTS_ROBOTS`).toContain('robots: PENDING_FACTS_ROBOTS');
    }
  });
});
