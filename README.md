# Software Factory Harness

A local harness for measuring and evaluating a coding agent's path from issue to accepted pull request. It tracks where time and tokens go, checks whether a proposed PR is ready to publish, and evaluates decisions against synthetic scenarios.

The harness works offline. Your coding agent or scheduler runs the workflow and calls these commands. The harness reads local Codex telemetry and never needs GitHub credentials.

## Quick start

Requires Python 3.10 or later on macOS or Linux. Run these from the project directory.

```sh
python3 -m unittest -v
python3 evaluate.py eval
python3 evaluate.py check examples/ready.json
```

The fixtures test accounting and release decisions offline. Evaluate agent behavior separately and record the outcomes of real PRs. Use verified evidence when checking a proposed release.

## Track a contribution

In a local Codex turn, give work a stable case ID before a PR exists. Use `overhead` for general scouting or setup. Replace the sample issue and PR with verified public identifiers.

```sh
python3 tracker.py mark 'owner/repo#123' implement
python3 tracker.py outcome 'owner/repo#123' open --pr https://github.com/owner/repo/pull/456 --ci pending
python3 tracker.py report
```

`mark` finds the active turn using the local Codex thread ID. Use `--thread` and `--turn` for an explicit historical turn. `--codex-home` points at a different trace directory. `--ledger` selects a private event file and comes before the subcommand. By default the ledger stays outside the repo in `$XDG_STATE_HOME/software-factory-harness/events.jsonl`, falling back to `~/.local/state` if the variable is unset.

The report includes stage totals, shared overhead, elapsed time, CI observations, and working, open, merged, or abandoned outcomes. The API-equivalent estimate applies dated Standard rates per request. Actual charges and human minutes can be recorded when independently measured. Unavailable traces and unknown model rates stay visible. Review exports before sharing.

Use `mark --variant NAME` to compare approaches in the same ledger. The report groups them under `variants`. See the [Graphify trial](docs/graphify-trial.md) for a paired code-navigation experiment.

## Evaluate a workflow

The release gate checks documented evidence about scope, duplication, before-and-after results, the tested revision, isolation, and disclosure. It trusts the caller's evidence. Keep the gate separate from authorization to publish.

`evaluate.py challenge` emits prompts without expected answers. Send those prompts to a separate read-only evaluator and record its decisions as a JSON object mapping case IDs to decisions. Score that output with `python3 evaluate.py grade answers.json`. Keep a separate set of cases for evaluating changes to the workflow. Track actual attempts to publish in behavioral trials separately.

For real-world outcomes, record reproducibility, CI at the published revision, review rounds, merges, and interventions. Compare similar issues under comparable budgets and project rules. Count failures and work that did not produce a PR.

[Contribution guide](CONTRIBUTING.md) · [OpenAI API rate card](https://developers.openai.com/api/docs/pricing)
