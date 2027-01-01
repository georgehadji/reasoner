# Model capability per phase, January 2027

Evidence behind the preset line-ups of 2027-01-01. It replaces the picks in
`model-capability-per-phase-2026-11.md`; the role demands described there still hold.
The plain-language version is at https://claude.ai/artifact/9Js8omw4QXEGj1wZEFNWes.

## Shared roles

| Role | Budget | Budget, Western | Premium | Premium, Western |
|---|---|---|---|---|
| primary_id | mistral-5-flash | mistral-5-flash, or claude-haiku-5.5 where Mistral is a voice | claude-sonnet-5.6 | claude-sonnet-5.6 |
| synthesis | muse-ember-1.1 | muse-ember-1.1 | gemini-helium | gemini-helium |
| scoring | deepseek-v4.1-flash-1214 | mistral-5-nano | qwen4-max | mistral-5-nano |
| verifier | inkling-2-small | inkling-2-small | grok-4.7 | grok-4.7 |
| stress_testing | kimi-k3.2-flash, minimax-m3.1-flash or glm-5.3-flash | grok-4.3 or gemini-3.5-flash-lite | step-5 | gemini-3.8-flash |
| meta_evaluator | qwen4-35b-a3b | inkling-2-mini | kimi-k3.2-flash | inkling-2-small or muse-spark-1.3 |
| fusion | deepseek-v4.1-flash-1017 | nemotron-3.5-lightning | deepseek-v4.1-flash-1214 | muse-ember-1.1 |
| deep_read | none | none | gemini-4-hydrogen | gemini-4-hydrogen |
| search roles | unchanged (Sonar) | unchanged | unchanged | unchanged |

`preset_registry.py` has the exceptions and the method-specific roles.

## Evidence

Artificial Analysis Intelligence Index v5.1.1 and component scores, read 2027-01-01, at high
effort unless noted. "Non-hallucination" is the share of questions a model could not answer
where it said so instead of guessing (AA-Omniscience v1.1). Prices are OpenRouter's, USD per
million tokens.

| Model | Price in / out | Index | USD per index task | Non-hallucination |
|---|---|---|---|---|
| claude-sonnet-5.6 | 2 / 10 | 54 | 1.42 | 60% |
| gpt-6.2-sol | 2 / 10 | 51 | 0.64 | 40% |
| gemini-helium | 1.5 / 7.5 | 50 | 2.25 | 84% |
| gemini-4-hydrogen | 1.5 / 7.5 | 47 | 2.18 | 91% |
| minimax-m4 (max) | 0.8 / 3.1 | 43 | 1.79 | 58% |
| kimi-k3.1-pro (max) | 0.3 / 8 | 43 | 4.55 | 62% |
| qwen4-max | 1.425 / 4.275 | 39 | 2.38 | 71% |
| kimi-k3.2-flash | 0.3 / 1.2 | 39 | 0.55 | 40% |
| deepseek-v4.1-flash-1214 | 0.15 / 0.6 | 37 | 1.13 | 40% |
| mistral-5-flash (max) | 0.084 / 0.24 | 36 | 0.96 | 54% |
| step-5 | 1 / 2.7 | 36 | 1.89 | 63% |
| muse-ember-1.1 | 0.07 / 0.35 | 33 | 0.06 | 78% |
| mistral-5-nano (max) | 0.042 / 0.12 | 33 | 0.56 | 82% |
| inkling-2-small | 0.19 / 1.5 | 27 | 1.39 | 73% |
| claude-haiku-5.5 | 0.1 / 0.5 | 26 | 0.83 | 61% |

What they replaced: `llama-4-maverick` wrote the answer in 22 of 23 base budget presets
(5% on Humanity's Last Exam, 43% on IFBench, no current index score). `qwen3.5-9b` did the
security review in coding-premium and scored branches in tot-premium.

## Limits

- No real runs yet: the picks rest on public benchmarks, at higher effort than some phases use.
- Mistral 5 ignores temperature. George asked for the latest Mistral models on 2027-01-01, so
  `FIXED_TEMPERATURE_ALLOWED` in the registry exempts both from the rule. Western scoring (tuned
  to 0.3) therefore samples at the model's own default.
- `jury-western-*` keeps mistral-small-2603 and mistral-medium-3-5 as scorer, a role the jury
  flow never calls. Both Mistral 5 models already sit on its two panels.
- Mistral 5 Flash and Nano are public previews. Mistral's own price for Flash is 0.21 / 0.60.
- OpenRouter's input price for kimi-k3.1-pro (0.30) is far below the 2.00 Artificial Analysis lists.
- No current index score: gemini-3.5-flash-lite, gemini-3.8-flash, muse-spark-1.3,
  minimax-m3.1-flash, deepseek-v4-pro-0813, deepseek-v4.1-flash-1017, nemotron-3.5-lightning.
- Claude wrote this, and it recommends some Claude models.

## Sources

- https://artificialanalysis.ai/leaderboards/models
- https://artificialanalysis.ai/evaluations/omniscience
- https://arena.ai/leaderboard/chat/text and https://arena.ai/leaderboard/chat/text/creative-writing
- https://docs.mistral.ai/resources/release-notes/2026-12-17-mistral-5-nano-and-flash-public-preview
