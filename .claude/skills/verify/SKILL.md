---
name: verify
description: "Check a change to Reasoner by running the real app on fake models and trying to break it. Use before saying a change to the backend, a preset, a phase, a prompt or the UI is done, and before a PR, but not for notes alone."
user-invocable: true
---

# Verify a Reasoner change

Tests passing is not the proof. Run the app, try to break what you changed, and report what you saw.
No step here needs a key, costs money or reaches the network: `mock_server.py` runs the real backend and answers the
model calls itself. Never start the real server (`reasoner` in `.claude/launch.json`) for this: it can spend money.

Python is the project's environment (`C:/Users/tesse/rv/Scripts/python.exe` here; `asgi.py` must import).

1. **Read the diff** (`git diff origin/main`) and write down what could break: who calls it, what a user would see.

2. **Sweep the API**, about 30 seconds. Name the presets your change touches; the default one always runs.

   ```
   python .claude/skills/verify/sweep.py [preset ...]
   ```

   It covers answers, follow-ups, repeats from the cache, models that fail, return nothing or return no JSON, bad
   input, leaving halfway and Stop. It exits 1 if a check fails and names the app's log.

3. **Try to break your own change.** The sweep does not know it. Add a check to `sweep.py` when it is worth keeping;
   otherwise run `mock_server.py` and send the requests yourself. Its docstring lists the scenarios.

4. **Look at the UI** when the change can be seen there. Start `reasoner-mock` (8004) and `ui-mock` (3013) from
   `.claude/launch.json`; a worktree needs `npm ci` in `ui-next` first. On `http://localhost:3013/chat`:
   - ask a question and read the answer and the browser console;
   - `POST http://localhost:8004/__mock` `{"mode": "down"}`, ask again: the page must say it failed;
   - `{"mode": "slow"}`, ask, press Esc: `calls` in `GET /__mock` must stop rising;
   - repeat what you changed at phone width.

   `next dev` may rewrite `ui-next/AGENTS.md`. Leave that out of your commit.

5. **Run the tests** for what you changed, then the suite of each side you touched:

   ```
   python -m pytest tests/ -n auto --dist loadscope -m "not slow and not integration"
   npm test        # in ui-next, with npm run lint
   ```

6. **Report.** Say what you ran and what it showed, and name what was not checked. If something failed, give the error.

What this cannot show: the quality of real answers, real providers' limits and formats, sign-in, credits and billing,
Postgres, Valkey and the free-trial cap (the mock switches that cap off, because it refuses every run without Valkey).
Say so when your change touches one of them. Asking real models costs money: ask the user first.
