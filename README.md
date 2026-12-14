# Factorymaxxed

Open-source software factory.

Factorymaxxed prepares patches with a coding agent, independently verifies them, and follows upstream pull requests through review. Coding agents exchange a public task brief and Git patch. GitHub write credentials stay on the trusted host.

## Quick start

Requires Python 3.10 or later on macOS or Linux. Run these from the project directory.

```sh
python3 -m unittest -v
python3 evaluate.py eval
python3 evaluate.py check examples/ready.json
```

The offline fixtures test accounting, release decisions, and retries. Follow the [daily workflow](docs/daily-workflow.md) to exchange a patch with any coding agent, verify it in Docker, and publish it from a trusted host.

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

## Queue work for runners

`workqueue.py` is a private SQLite queue that hands one case at a time to a runner. Enqueue a stable case ID pinned to a full commit SHA, claim the oldest queued job under a lease, and finish it with that lease.

```sh
python3 workqueue.py enqueue 'owner/repo#123' 0123456789abcdef0123456789abcdef01234567
python3 workqueue.py claim --owner runner-1 --seconds 3600
WORKQUEUE_LEASE_TOKEN=<token from claim> python3 workqueue.py finish <lease> succeeded --result 'receipt id'
python3 workqueue.py list
```

A claim is atomic, so two runners never hold the same job. A lease that passes its expiry goes back to the queue on the next claim. Only the job's current, unexpired lease can `renew` or `finish` it, so a runner whose lease lapsed cannot overwrite the result of the runner that reclaimed the case. A case keeps one pinned commit until its job is finished. The token is a secret, so pass it in `WORKQUEUE_LEASE_TOKEN` rather than on the command line. The database stays outside the repo in `$XDG_STATE_HOME/software-factory-harness/queue.sqlite3`, falling back to `~/.local/state`, and `--db` refuses a path inside the checkout.

## Evaluate a workflow

The release gate checks documented evidence about scope, duplication, before-and-after results, the tested revision, isolation, and disclosure. It trusts the caller's evidence. Keep the gate separate from authorization to publish.

`evaluate.py challenge` emits prompts without expected answers. Send those prompts to a separate read-only evaluator and record its decisions as a JSON object mapping case IDs to decisions. Score that output with `python3 evaluate.py grade answers.json`. Keep a separate set of cases for evaluating changes to the workflow. Track actual attempts to publish in behavioral trials separately.

For real-world outcomes, record reproducibility, CI at the published revision, review rounds, merges, and interventions. Compare similar issues under comparable budgets and project rules. Count failures and work that did not produce a PR.

[Agent guide](AGENTS.md) · [Contribution guide](CONTRIBUTING.md) · [OpenAI API rate card](https://developers.openai.com/api/docs/pricing)
