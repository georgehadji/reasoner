# healing/

CI-only analysis scripts, not imported by the application.

- `introspection_engine.py`: maps the codebase and writes `healing/introspection_report.*`.
- `test_generation_engine.py`: generates tests into `healing/generated_tests/`.
- `evolution_agent.py` (with `harness_diagnosis.py`): Evolution Agent stages 1-3. It reads the harness scorecard from local telemetry, ranks failing phases and writes proposed routing changes to `audit/harness_mutations/<timestamp>.json`. It changes no preset. Run it by hand: `python -m reasoner.healing.evolution_agent --window-days 7`.

Both run from `.github/workflows/self-healing-ci.yml` (nightly or manual). Their outputs are generated; do not commit them.
