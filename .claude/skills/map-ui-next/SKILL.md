---
name: map-ui-next
description: "Folder map of ui-next/ — the Next.js 16 frontend: App Router pages, /api proxy routes to FastAPI, chat and phase components, hooks (SSE stream, WebSocket, IndexedDB), lib (config, markdown, security, docs content), and the Zustand store. Use when changing any UI, proxy route, or client-side data flow."
folders:
  - ui-next/src
---

# ui-next — Folder Map

**Purpose:** Next.js 16 App Router frontend (React 19, TypeScript 5, Tailwind v4, Zustand v5, SWR, IndexedDB). Two halves: the marketing/docs site (static, SEO-tuned, server components) and the chat product (`/chat`, streaming SSE from the FastAPI backend through Next API proxy routes).

## app/ — pages

| File | What it does |
|------|--------------|
| `layout.tsx` | Root layout; `metadataBase`, fonts, providers. |
| `page.tsx` | Home — re-exports `components/landing/LandingPage`. |
| `providers.tsx` | Client providers (theme, auth, SWR). |
| `fonts.ts` | Self-hosted fonts (League Spartan 700 display, Figtree 400/600 text, Inconsolata mono) + `fontVariables`. |
| `error.tsx`, `global-error.tsx`, `not-found.tsx` | Error boundaries and the real-404 handler. |
| `chat/page.tsx` (54KB) | **The product.** Chat surface: run lifecycle, phase accumulation, follow-ups, attachments. Largest file in the app. |
| `chat/page.patterns.test.ts` | Regression guard on phase-push patterns in that page. |
| `chat/page.runs.test.tsx` | What the page sends and saves for new, follow-up and resumed runs; Enter and attachments during a run. |
| `chat/page.history.test.tsx` | Runs the real page, sidebar and `db.ts` over an in-memory IndexedDB: open, delete and page through stored conversations. |
| `dashboard/page.tsx` | Signed-in dashboard. |
| `settings/page.tsx`, `settings/api-keys/page.tsx` (+ layout) | User settings and API-key management (noindex). |
| `settings/page.test.tsx` | Account deletion: signs out only when every store was erased, and says so when the erase was partial. |
| `login`, `signup`, `forgot-password`, `reset-password` | Auth screens sharing one field-chrome convention. |
| `capabilities/page.tsx` | Re-exports `components/landing/CapabilitiesPage` with its metadata — the mechanism argument (§1–§9) that used to run down the home page. |
| `developers/page.tsx` | Re-exports `components/landing/DevelopersPage`, plus the `WebAPI` / `HowTo` / breadcrumb JSON-LD that makes the MCP setup quotable by an answer engine. |
| `pricing`, `about`, `contact`, `faq`, `help`, `security`, `privacy`, `terms`, `cookies`, `subprocessors`, `changelog`, `status`, `how-it-works` | Marketing and legal pages, most with a `layout.tsx` supplying metadata (client pages cannot export it). |
| `docs/page.tsx`, `docs/[slug]/page.tsx`, `docs/layout.tsx` | Documentation index and dynamic doc pages; content from `lib/docs.ts`. |
| `landing/page.tsx` | Permanent redirect to `/` (was a duplicate URL splitting ranking signals). |
| `robots.ts`, `sitemap.ts` | `robots.txt` and `sitemap.xml`. |
| `llms.txt/route.ts`, `llms-full.txt/route.ts` | Machine-readable site index and full docs corpus for AI answer engines. |
| `status/StatusClient.tsx` | Client half of the status page. |

## app/api/ — proxy routes to the FastAPI backend

Each route forwards to the backend with CSRF and auth handling. Every entry in `lib/config.ts` `API.*` needs a matching route file or the call 404s.

| Route | Backend target |
|-------|----------------|
| `run/`, `run-followup/`, `stop/` | Pipeline start (SSE), follow-up, cancel. |
| `agent/run/`, `agent/run/sync/` | Bearer-key agent endpoints. |
| `gate/`, `estimate/`, `presets/`, `models/`, `health/` | Routing decision, cost estimate, catalogue, health. |
| `search/`, `upload/`, `generate-image/` | Search, file upload, image generation. |
| `csrf/` | CSRF token issue. |
| `websocket/ticket/` | Short-lived WebSocket ticket. |
| `credits/`, `credits/ledger/`, `quota/` | Balance, ledger, quota. |
| `billing/checkout`, `billing/portal`, `billing/subscription`, `billing/webhook`, `billing/paypal/webhook` | Stripe and PayPal. |
| `account/api-keys/`, `account/api-keys/[id]/`, `account/delete/` | Key CRUD (UUID-validated) and account deletion. |
| `neuro/recall`, `neuro/learn`, `neuro/health`, `neuro/sessions` | Memory engine. |
| `provenance/capabilities`, `inspect`, `scrub`, `rewrite` | Watermark inspect/scrub; rewrite returns 501 until Layer B is bound. |
| `feedback/`, `error-report/` | Feedback and client error reporting. |
| `weather/`, `stocks/`, `calculate/` | Legacy widgets. |

## components/

| Group | Files |
|-------|-------|
| `chat/` | `ChatFeed.tsx` (33KB, message + phase list; exports `ContinueButton`, + `ContinueButton.test.tsx`, `ChatFeed.empty-reply.test.tsx`, `ChatFeed.answer-first.test.tsx`, `ChatFeed.retry.test.tsx`; Copy answer / Copy full run / Download .md live in its `MessageActions`), `ChatMessage.tsx`, `MarkdownRenderer.tsx` (+ patterns test), `StreamingMarkdown.tsx` (finalized content only, not live SSE), `CodeBlock.tsx` (lazy Prism chunk), `ErrorMessage.tsx` (+ `ErrorMessage.test.tsx`; plain wording for backend failures, raw text in Copy details), `MethodChoicePrompt.tsx` (+ test), `FactsPrompt.tsx` (+ test; asks the gate's missing-fact questions for a high-stakes run, skippable, sends `facts`), `RunProgress.tsx` (the one live card a run grows while it streams, + `RunProgress.test.tsx`), `ManifestationVisuals.tsx`, `ChatErrorBoundary.tsx`. |
| `phases/` | `PhaseRenderer.tsx` (24KB, the per-phase dispatcher; `row` = level-1 process row, `asAnswer` = answer card), `AnswerFirstRun.tsx` (finished run: answer or article document first, phases behind "How this was reached"), `PhaseCard.tsx` (shared chrome, `formatModelLabel`, `formatDurationMs`), `ClassificationCard`, `CritiqueCard`, `SynthesisCard`, `SynthesisRenderer`, `SourceCard`, `ResearchProgress`, `ReliabilityBanner.tsx` (high-stakes caution/refer banner plus the `ScopeLine`, driven by `reliability` and `scope` on the synthesis result; empty for ordinary runs). |
| `layout/` | `Sidebar.tsx` (24KB, one row per conversation named by its first question; + `Sidebar.test.tsx`), `Composer.tsx` (21KB, `checking` shows the method wait, `prompt` takes the examples' place; + `Composer.test.tsx`), `SiteHeader`, `SiteFooter`, `CommandPalette`, `NeuroPanel`, `ShortcutModal`, `UpgradeModal`, `UserMenu`, `UsageBadge`. |
| `auth/` | `AuthShell.tsx` (the frame of the sign-in pages), `PasswordInput.tsx` (password field with show/hide; + `PasswordInput.test.tsx`). |
| `landing/` | `LandingPage.tsx` (the claim, the rail, and the image/article exhibits), `CapabilitiesPage.tsx` (the nine mechanism sections, served at `/capabilities`), `DevelopersPage.tsx` (the programmatic surface in seven sections, served at `/developers` — MCP, HTTP, and CLI as three doors onto one pipeline; every tool name and endpoint in it must be checked against `src/reasoner/api/`), their shared chrome now lives in `site/ArgumentSection.tsx` (`ArgumentSection`/`ArgumentBody`/`More` and the class constants — edit it once or the two pages stop reading as one document), and `Testimonial.tsx` (renders nothing while empty, by design). |
| `run-record/` | The landing page's real-run exhibit: `RunRecord.tsx` (25KB), `RunIndex`, `ScoreMatrix`, `ApparatusToggle`, `Segments`. |
| `docs/` | `DocMarkdown.tsx`, `DocsSidebar.tsx` — server components so every doc URL is a real anchor. |
| `provenance/` | `EgressSettings`, `ProvenanceBadge`, `ProvenanceReport`. |
| `widgets/` | `WidgetRenderer` plus `WeatherWidget`, `StockWidget`, `CalculationWidget`. |
| `ui/` | `Button`, `Badge`, `Spinner`, `Tooltip`, `ProfessionalRenderer`, `index.ts` barrel. |
| `brand/`, `seo/`, `not-found/` | `Logo` / `LogoMark`, `JsonLd`, `NotFoundView`. |

## hooks/

| File | What it does |
|------|--------------|
| `usePipelineStream.ts` | **The SSE run hook** — starts a run, a follow-up or a resume on the caller's abort signal, reads frames, exposes `PipelineError`. |
| `useRunController.ts` | **Owns the active run's ticket** (abort signal, `client_run_id`, conversation id). `begin()` refuses a second run, `stop()` aborts and posts `/api/stop?run_id=`. Every run, follow-up and resume in `chat/page.tsx` goes through it. |
| `useWebSocketPipeline.ts` | WebSocket live updates with connection status and reconnect. |
| `useConversationHistory.ts` | IndexedDB-backed conversation list. |
| `useCredits.ts`, `useQuota.ts`, `useSubscription.ts` | Billing and usage reads via SWR. |
| `usePresets.ts`, `useServerStatus.ts`, `useProvenanceCapabilities.ts` | Catalogue and status reads. |
| `useKeyboardShortcuts.ts` | Chat shortcuts. |
| `useScrollAnchor.ts` (+ `useScrollAnchor.test.tsx`) | Where the chat scrolls: to a sent message, along with a streaming run, and back to the question when the run ends. |
| `useIsDark.ts`, `usePrefersReducedMotion.ts` | Hydration-safe media/theme flags; never branch on raw `matchMedia` during render. |
| `useFeatureFlags.ts` | `isEnabled`, `setEnabled`, `resetFlags`. |
| `*.test.ts` | jsdom tests for history, quota, flags, server status, WebSocket, and reduced motion (`usePrefersReducedMotion.test.ts`). |

## lib/

| File | What it does |
|------|--------------|
| `config.ts` (6KB) | `API` endpoint map, `METHOD_DESCRIPTIONS`, `EXAMPLE_PROMPTS`, `DEFAULTS`; re-exports `METHOD_PHASES`. |
| `method-phases.generated.ts` | `METHOD_PHASES`: each method's phase plan for the run card. Generated by `scripts/gen_method_phases.py` from the flows' `get_phases`; never edit by hand. `tests/unit/test_method_phases_generated.py` fails on drift. |
| `api-client.ts` | Browser fetch wrapper (`apiFetch`, `fetchGateDecision`, cache clear). |
| `api-client.delete.test.ts` | `deleteAccount` shows the backend's message, nested under `detail` or as a plain string. |
| `api-proxy.ts` | `proxyJson` — shared server-side helper for the `/api` routes. |
| `server-config.ts` | Backend base URL, WebSocket host/port allowlist. |
| `sse-reader.ts` | `readSSEStream` over a `ReadableStream`. |
| `sse-reader.test.ts` | Vitest cases for `readSSEStream` chunking and framing. |
| `methods.ts` (+ `methods.test.ts`) | `METHOD_OPTIONS`: the composer's explicit method menu. Each slug is a preset-family prefix; the run sends `<slug>[-western]-<tier>`. `tests/unit/test_ui_method_presets.py` fails if a slug lacks a preset. |
| `http-error.ts` (+ test) | `describeHttpError` — one readable line for a backend error body; a 429 gets its retry time. |
| `local-host.ts` (+ test) | `isLocalHost`, `useIsLocalHost` — hides sign-in and upgrade prompts when served from this machine. |
| `markdown.ts` (51KB) | `buildMarkdownFromPhase(s)` — renders backend phase payloads into markdown; paired with an 11KB edge-case test. |
| `answer.ts` (+ test) | Answer-first helpers: `findAnswer` (synthesis or final article), `summarizePhase` / `summarizeRun` (one-line summaries from payload counts), `answerMarkdown` (Copy answer / download), `slugify` + `extractHeadings` (shared with `MarkdownRenderer` heading ids). |
| `types.ts` | Shared types: `MethodId`, `PhaseEvent`, `Attachment`, provenance types. |
| `db.ts` | IndexedDB conversation store. |
| `conversation-history.ts` | Conversation-to-message mapping, the saved record of a run, and whether the next message is a follow-up (`isFollowup`). |
| `security-server.ts` (18KB) | Server-side validation, CSRF sign/verify, `VALIDATION_LIMITS`. |
| `security-client.ts`, `security-constants.ts`, `security-csp.ts` | Client CSRF fetch, cookie/header names, CSP builder. |
| `auth.ts`, `supabase.ts` | Session helpers and Supabase client. |
| `docs.ts` (53KB) | The documentation corpus: `DOCS`, `DOC_SECTIONS`, `DOC_SLUGS`, `getDoc`. |
| `faq.ts`, `changelog.ts`, `method-hints.tsx` | Static content registries. |
| `demo-record.ts`, `image-showcase.ts` | The real captured run and image run the landing page counts its figures from. |
| `route-suggestions.ts` | 404 route recovery: `NAVIGABLE_ROUTES`, `FEATURED_ROUTES`. |
| `site.ts`, `schema.ts` | Canonical site identity, absolute URLs, schema.org builders. |
| `provenance.ts` | Extracts the provenance report from a synthesis SSE payload. |
| `capabilities.generated.ts` | **Auto-generated** by `scripts/update_mindmap_meta.py` on each commit — never hand-edit. |
| `error-reporting.ts`, `utils.ts` | Sentry plus backend error reporting; `cn`, `esc`, clipboard. |
| `claims.test.ts` | Guards public pages against unbacked trust/compliance claims. |
| `placeholders.test.ts` | Ratchets the `[INPUT REQUIRED: ...]` count (never rises), keeps them off the home page, and checks every page that shows one is in `PENDING_FACTS_PATHS` with `noindex`. |
| `upstream-fetch.test.ts` | `upstreamFetch` gives up on a backend that never answers and `proxyErrorResponse` maps that to 504. |

## stores/, proxy, test

| File | What it does |
|------|--------------|
| `stores/app-store.ts` | Zustand global state with persistence and migration (`useAppStore`, `ComposerAttachment`, `Tier`). |
| `proxy.ts` | Middleware-level proxy (`proxy`, `config` matcher); CSRF gating for POST routes. |
| `test/setup.ts`, `test/utils.tsx` | Vitest setup, `renderWithProviders`, mock factories. |
| `styles/no-raw-lengths.test.ts` | Fails on a raw `px`/`rem` arbitrary value such as `w-[272px]` in component code; lengths come from `tokens.css`. Exceptions sit in its `ALLOWED` list. |
| `app/api/**/route.test.ts` | Vitest cases for proxy routes: `agent/run`, `agent/run/sync`, `pipelines/[pipelineId]/resume-stream`, `run`, `run-followup`; `billing/webhook` (timeout reads 504, failure 502); `generate-image` (a client that left gets 499 and no error log). |

## Key entry points & gotchas

- **Tailwind v4 is CSS-native.** Config lives in `globals.css` via `@import "tailwindcss"`. Do not create `tailwind.config.ts`.
- **Run the dev server locally** (`npm run dev`). A production build blocks the localhost backend via the SSRF guard, and stale builds 404 new routes.
- Every `API.*` constant in `lib/config.ts` needs a matching `src/app/api/*/route.ts`, or the call 404s. POST routes are CSRF-gated through `proxy.ts`.
- `capabilities.generated.ts` is rewritten by a post-commit hook — edit the generator, not the file.
- Client pages cannot export `metadata`; add a sibling `layout.tsx`, the pattern used across marketing pages.
- `StreamingMarkdown` is for finalized content only; live SSE text goes through the chat feed's streaming path.
- The SSE payload shape comes from `application/services/serializers.py` on the backend — changes there land in `lib/markdown.ts` and `components/phases/PhaseRenderer.tsx`.
