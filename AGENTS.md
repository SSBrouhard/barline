# Working on Barline

Read [AGENT.md](AGENT.md) for the session contract. One lead owns the ledger and integration. Keep ledgers, contracts, check logs and adapter contexts outside every target checkout. Follow the user's current authority and the target repository's instructions.

Run `python3 -B -m unittest discover -s tests -v`. After editing `barline/guidance/`, also run `python3 -B evals/guidance_eval.py --mode audit`; the live A/B mode is opt-in, see [evals/README.md](evals/README.md). Packaging validation is documented in [docs/releasing.md](docs/releasing.md). Runtime requirements are Python 3.10+, Git and POSIX; build dependencies are separate. `tests/test_next_steps.py` follows every alternative of every hold in its listed state combinations and fails if Barline refuses a suggested command or the followed hold is left unchanged. Other combinations are not exhaustively verified; add a scenario when a hold or step changes.

Preserve historical ledgers and the original session guide at [examples/t3/AGENT.legacy.md](examples/t3/AGENT.legacy.md). Do not activate global hooks, publish, merge or change repository visibility without task authority. Never add an agent co-author trailer or use an em dash.
