# Method product decisions (audit of 2026-12-11)

The audit of what each reasoning method does found seven gaps that are not bugs
but choices: the method does something different from what its name promises,
and fixing it changes cost, security or the product surface. Each item lists the options and a recommendation.

## Decisions (2026-12-11, branch `feat/method-product-decisions`)

1. Cross-Language: **A**, removed. A new request naming it gets a 422 that
   says why; saved runs still load and resume as multi-perspective.
2. Subagent: **A**, removed, with the decomposition, critique and search flags.
3. Image-Gen: **A**, refused on the reasoning endpoint with a pointer to
   `POST /api/generate-image`, which still takes `image-gen-budget|premium`.
4. PoT: **A**, `.env.example` turns the container sandbox on; compose and the
   code default stay off, so an older `.env` keeps booting. On Oracle its two
   services need `--profile sandbox` (arm64 images unchecked). Subprocess mode
   refuses to run while the host holds secret-looking variables, unless
   `EXEC_SUBPROCESS_UNSAFE_EXPOSE_SECRETS`.
5. Coding: **B**, described as generation only.
6. Research: **B**, described as the default plan-and-search loop; Prism stays
   behind `PRISM_RESEARCHER_ENABLED`.
7. Jury batch critique: **A**, deleted with the `panel_critic` role.

Auto-routing never picks the first three methods: the HyperGate taxonomy
(`hypergate/sub_agents/method_classifier.py`, letters A to V) does not include
them. A user reaches them only by choosing a `cross-language-*`, `subagent-*` or
`image-gen-*` preset in the UI (`ui-next/src/lib/methods.ts`).

## 1. Cross-Language is not a method

- **What happens:** the translate-in pivot runs for every method when the input
  is not English, `LANGUAGE_PIVOT_ENABLED` is on (the default) and the method is
  not in `NATIVE_LANGUAGE_METHODS` (`application/pipeline.py:324-333`). The
  `cross-language-*` presets differ only in model routing and in requiring
  `DEEPL_API_KEY` (`domain/preset_registry.py`). The factory runs them as
  `MultiPerspectiveFlow`.
- **Options:**
  - A. Remove the method and its presets; the pivot already serves every method.
    Existing saved runs keep their method name, so the serializer must still
    accept it.
  - B. Keep the name as a preset family ("multi-perspective with DeepL
    translation") and say so in the UI and docs.
  - C. Make the pivot opt-in through this method only (turn the global pivot
    off). This changes behaviour for every non-English user.
- **Recommendation:** A. It removes a method that does nothing of its own.

## 2. Subagent is not a method

- **What happens:** the sub-agents are global env flags (`USE_SUBAGENT_*` in
  `core/settings.py:96-102`), all off by default and never tied to the method.
  Only the enhancement and synthesis flags are read. No critique, decomposition
  or search sub-agent exists, so the `subagent_critique_*` and
  `subagent_decomposition` roles the presets route are never called. The factory
  runs the method as `MultiPerspectiveFlow`.
- **Options:**
  - A. Remove the method and presets, and drop the three flags that have no
    implementation (decomposition, critique, search).
  - B. Turn the existing sub-agents (enhancement, synthesis) on for this method
    only, and remove the unimplemented roles from its presets.
  - C. Build the missing sub-agents. This is a feature project, not a fix.
- **Recommendation:** B if the enhancement and synthesis sub-agents are judged
  worth their cost; otherwise A.

## 3. Image-Gen as a reasoning method

- **What happens:** images come from `POST /api/generate-image`
  (`api/routes/images.py`). The `image-gen-*` presets are also accepted by the
  reasoning endpoint, which runs text multi-perspective reasoning and makes no
  image (factory maps `image_gen` to `MultiPerspectiveFlow`). The preset's
  `routing.image_generate` entry is never read.
- **Options:**
  - A. Reject `image-gen-*` presets on the reasoning endpoint with a clear error
    pointing to the image endpoint, and remove `image_gen` from the factory.
  - B. Route a reasoning request with an image-gen preset to the image endpoint.
- **Recommendation:** A. Two entry points for one feature is the bug.

## 4. PoT runs no code by default

- **What happens:** `EXEC_SANDBOX_ENABLED=false` by default
  (`core/settings.py:504`), so the no-op executor is used, execution "fails",
  interpretation is skipped and PoT adds no computed answer. When enabled,
  production allows only the container sandbox. Outside production
  `EXEC_SANDBOX_MODE=subprocess` runs model-written Python on the host with an
  AST deny-list, an import allow-list, a timeout and (POSIX only) a memory cap;
  nothing blocks the network.
- **Options:**
  - A. Enable the container sandbox in production and staging, so PoT works as
    advertised. Needs the sandbox worker deployed and its token set.
  - B. Keep it off and hide PoT (remove letter P from auto-routing and its
    presets from the UI) until the sandbox is deployed.
  - C. Keep it off but let PoT fall back to model-simulated execution, clearly
    labelled as not executed.
- **Recommendation:** A where the worker can be deployed; otherwise B. Whatever
  is chosen, block network access in subprocess mode or forbid that mode on any
  machine holding secrets.

## 5. Coding never runs its code or tests

- **What happens:** Coding generates files and test code but runs neither. The
  old "contract" execution path was dead and was removed (PR #324).
- **Options:**
  - A. Run the generated tests in the same container sandbox as PoT (depends on
    item 4), and report pass/fail per file in the output.
  - B. Keep generation-only and say so in the method description.
- **Recommendation:** B now, A once the sandbox is deployed.

## 6. Research's Prism loop is off by default

- **What happens:** `PRISM_RESEARCHER_ENABLED=false` (`core/settings.py:134`),
  so Research runs the older loop: plan calls plus web searches, results not
  vetted. The documented method is "web-grounded iterative RAG (Prism loop)".
- **Options:**
  - A. Turn Prism on by default after a cost and quality comparison on a fixed
    question set (it makes up to 6 plan/act iterations).
  - B. Keep the legacy loop as default and correct the description.
- **Recommendation:** A, gated on the comparison; until then B.

## 7. Jury's batch critique cannot be switched on

- **What happens:** `batch_critique_jury` (one critic call for all candidates)
  is reachable only from the `/context` route. The runner calls each phase as
  `fn(state, services)` with no keyword arguments, no preset sets the flag, and
  the reasoning request has no field for it.
- **Options:**
  - A. Delete the flag and the batch path.
  - B. Add a budget Jury preset that sets it, and read it in `JuryFlow` from the
    preset rather than a keyword argument.
- **Recommendation:** A unless a cheaper Jury tier is wanted; then B.
