<!-- Generated: 2026-12-02 | Files scanned: 527 | Token estimate: ~400 -->

# Frontend Structure — Reasoner (Next.js 16 / React 19 / TypeScript 5)

> Cut down in audit 8 (WS11-6): the hand-written per-file bodies had drifted (27 named files did not exist). This keeps only structure that `tests/unit/test_doc_paths.py` checks against the tree. For per-file detail load the folder map skill named below.

## Layout of `ui-next/src/`
| Folder | Holds |
|--------|-------|
| `app/` | App Router pages, `layout.tsx`, `providers.tsx`, `fonts.ts`, `globals.css`, proxy routes in `app/api/` |
| `components/` | Feature folders (chat, dashboard, landing, layout, phases, provenance, run-record, ui, widgets, and others) |
| `hooks/` | SSE and state hooks, for example `usePipelineStream.ts`, `useRunController.ts`, `useConversationHistory.ts` |
| `lib/` | API client, types (`types.ts`), IndexedDB, `capabilities.generated.ts` |
| `stores/` | Zustand global state (`app-store.ts`) |
| `styles/` | Design tokens (`tokens.css`) |

## Styling
Tailwind CSS v4 declares its theme CSS-natively in `ui-next/src/app/globals.css`. There is no `tailwind.config.ts`. Values come from `ui-next/src/styles/tokens.css`.

## More
Skill `map-ui-next`; design authority is `spec/art-direction.md`.
