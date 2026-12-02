# QA report

Written for audit 8 WS9-8 from runs on 2026-12-02, branch `audit8-phase9-ui`.
Every number below comes from a command run that day; none is carried over
from an earlier report.

## Conditions

- `next dev` (Next.js 16.4.6) started by Playwright's `webServer`, as in CI.
  Not a production build: its SSRF guard blocks the localhost backend.
- No backend running, and no Supabase keys, so sign-in is disabled. Pages that
  fetch from the API render their empty or error state. CI runs the same way.
- Chromium from Playwright 1.65.1, desktop viewport. axe-core 4.14.0 through
  `@axe-core/playwright` 4.14.0.

## Accessibility (`e2e/a11y.spec.ts`)

Tags checked: `wcag2a`, `wcag2aa`, `wcag21a`, `wcag21aa`, `wcag22aa`.

| Route | axe violations | Visible focus on first Tab |
|-------|----------------|----------------------------|
| `/` | 0 | yes |
| `/chat` | 0 | yes |
| `/pricing` | 0 | yes |
| `/how-it-works` | 0 | yes |
| `/docs` | 0 | yes |
| `/capabilities` | 0 | yes |
| `/login` | 0 | yes |
| `/signup` | 0 | yes |

16 of 16 tests passed. The `quality.yml` step that runs this file, and the
palette test below, is blocking.

These 8 are the core routes: the landing page, the product, price, how it
works, the docs, and the way in. The legal and contact pages are left out on
purpose. They show `[INPUT REQUIRED]` placeholders and are `noindex` until the
owner supplies the facts (WS9-1).

## Command palette (`e2e/command-palette.spec.ts`)

On `/chat`, Ctrl+K opens the palette as a modal `<dialog>` with focus in the
search field. 25 presses of Tab never reached the page behind it. After the
last command, Chrome moves focus to its own toolbar, which the HTML spec
allows for a modal dialog. Escape closes it. 1 of 1 passed.

## Other gates

| Check | Result |
|-------|--------|
| `npx tsc --noEmit` | 0 errors |
| `npx vitest run` | 80 files, 486 tests, all passed |
| `npm run lint` | 0 errors, 25 warnings (none from this change) |

## Not covered

- Screen-reader output. Nobody ran NVDA or VoiceOver on these pages.
- Widths below the desktop viewport. The 320px check in the audit-8 baseline
  (T9) was not repeated.
- Signed-in pages (`/settings`, `/dashboard`). They need Supabase keys.
- Performance. Lighthouse CI stays advisory while it measures the dev bundle.
