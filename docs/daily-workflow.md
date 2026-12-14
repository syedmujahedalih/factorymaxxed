# Daily contribution workflow

Factorymaxxed is the trusted coordinator. A coding agent receives a public task brief and returns a patch. An independent verifier tests the exact commits. The publisher runs on the trusted host with GitHub access.

## Select and prepare a case

Use a canonical public upstream, a specific issue, and an exact default-branch SHA. Read the project's contribution policy and review the issue, its comments and ownership, linked work, and relevant PRs in all states. Put one substantive user-facing outcome and the acceptance criteria in the brief.

```sh
python3 worker.py request --upstream owner/repo --issue 123 --base-sha "$base" \
  --acceptance 'Describe the concrete behavior the fix must deliver.' > task.json
```

## Use a coding agent

Run Codex, Claude Code, Kiro, Hermes, or OpenClaw in its own disposable workspace. The runner needs only the exact canonical source revision and `task.json`. Ask the agent to return a Git patch against `base_sha`. Multiple tools can implement the same task in separate workspaces for a paired trial. Route their patch files through the same verifier.

```sh
git diff --binary "$base" > change.patch
```

The command includes tracked files only. If the worker added a file, stage it first so it appears in the diff. Use the patch as the sole handoff. Keep GitHub publication credentials, receipts, release plans, local telemetry, and private files outside the worker. Treat any text returned by the worker as untrusted.

On the trusted host, inspect the patch as text. Import it into a dedicated vetted checkout. This creates a Git object with the existing author name and leaves the current branch and worktree untouched. Set the per-command author and committer email to the authenticated account's GitHub noreply address.

```sh
GIT_AUTHOR_EMAIL="$noreply" GIT_COMMITTER_EMAIL="$noreply" \
  python3 worker.py import task.json change.patch --repo "$checkout" --title 'Fix the specific behavior'
```

## Verify and publish

Prepare a private release plan using [the example](../examples/release-plan.json). Set `agent` to the registered harness that wrote the patch: `codex`, `claude-code`, `hermes` or `openclaw`. Plans written before this change, with `approvals` and no `agent`, still work unchanged and keep their verification receipts. Their approvals must still all be true, every check below still applies, and they count as Codex, which their disclosure already named. Publication records from before the limits gain their opening and closing times from GitHub on the next `publish`. The probe is written or reviewed by the verifier, kept outside the worktree, and receives no credentials. It exits 10 only when it observes the specific bug, 0 when it observes the proposed behavior, and any other nonzero status for setup errors or unexpected results. By default the probe is written as `.factorymaxxed-probe.py` and run with `python3`. A plan can set an optional `probe_runner` argument array, such as `["sh"]` or `["node"]`, so repositories in any language can use their own tooling; the probe is then written as `.factorymaxxed-probe` and run with that runner. The image must provide the runner. Specify a separate regression command as an argument array. Both commands run in an immutable Linux image that you reviewed and provisioned with vetted dependencies before the run.

```sh
python3 workflow.py --state-dir "$private_state" verify release.json \
  --repo "$checkout" --probe probe.py --docker-context "$local_context"
python3 workflow.py --state-dir "$private_state" --ledger "$private_ledger" \
  publish release.json --repo "$checkout"
```

The Docker verifier uses a local Unix socket, separate disposable containers, a read-only root, no network, no host bind mounts, and a non-root user. It streams a Git archive checked against the exact Git tree, including the reviewed probe. Its receipt records the plan and probe hashes and the three exit codes. The verifier has no method to publish. Keep the trusted state directory inaccessible to workers. Host isolation and the provenance of the base image, dependency artifacts, checkout, and probe are responsibilities of the operator.

Publication is automatic only for an upstream on the operator's allowlist. After reading the project's contribution and AI-assistance rules at the base commit, the operator prints their fingerprint and adds it by hand to `allowlist.json` in the private state directory. The allowlist starts empty, and agents never edit it.

```sh
python3 workflow.py --state-dir "$private_state" policy "$base" --repo "$checkout"
```

```json
{"owner/repo": {"policy": "<printed fingerprint>"}}
```

A change to `CONTRIBUTING`, `AGENTS.md`, an AI policy, a code of conduct, CLA or DCO terms, governance or the PR template holds publication until the operator reviews the rules and updates the entry. Every publication also requires a passing verifier receipt for the exact plan and an outgoing diff with no edits to existing tests or CI. Adding new test files is allowed. Each outgoing commit is scanned on its own before the push, so a credential, operator home path or binary file in any commit holds the patch even if a later commit removes it. Merge commits are held. The issue must be open and unassigned, with no comment from someone else claiming it, such as "I'll take this" or "assign me". No open PR may link the issue, mention it, or change any file the patch changes, and the account must have no other open PR on that repository.

New PRs also stay within these limits. Override any of them in `limits.json` in the private state directory.

| Limit | Default |
| --- | --- |
| `max_open_prs` across all repositories | 1 |
| `repo_prs_per_week` for each upstream | 1 |
| `agent_prs_per_day` for each coding agent | 2 |
| `rejection_pause_days` after a PR is closed without merging, doubled for each further rejection on that upstream | 30 |

Every failed check stops publication with a `Blocked:` message. Report it to the operator rather than changing the plan, probe, tests or state to get past it.

Before publishing, create or verify the authorized public fork. `workflow.py publish` is the one shared gate for every harness. It checks the authenticated account, canonical target, fork parent, open issue, author and committer email, exact tested revisions, and the existing workflow slot. It pushes only to a stable per-issue branch with a normal fast-forward push and updates the same PR. `workflow.py` never creates a PR itself.

Each harness publishes under its own GitHub identity, which the operator registers in `workers.json` in the private state directory. A harness that is not registered there, or whose identity differs from the plan's `account`, is refused before anything is pushed. The PR limits and the open-PR check count every registered identity together, and each PR's disclosure names the harness that wrote it, for example "Prepared and verified with a Claude Code-assisted software factory."

```json
{"codex": {"github_login": "<Codex's GitHub account>"}}
```

For a new PR, `publish` records the pending PR and grants a short-lived authorization for that one action: this request, from this head, on this base, by this identity. It expires after 15 minutes and is signed with a key that `publish` keeps in the state directory. `publisher.py` then picks the publisher registered for the worker's harness. It reads the request and authorization from the state directory, never from the command line, and refuses unless they came from a passing `publish`: a valid, unexpired, unused authorization for the same request, a passing verifier receipt for the same plan, the upstream on the allowlist, and the harness's disclosure. If the publisher is missing or not connected, nothing is submitted and the request stays pending. Otherwise it records the attempt, then hands the request over once.

For Codex, the publisher is a connected Codex session that is separate from the worker that wrote the patch. It receives the same handoff shape that `publish` returns, with the authorized revisions and no signature, and nothing from the worker's sandbox. `codex_session.py` holds its steps. With its official GitHub connector, the session checks that it acts as the authorized identity, that the fork branch still holds the authorized head and the upstream base is still the authorized base, and that no PR exists for the branch. It then calls the connector's create once. If the connector is unavailable or the outcome is uncertain, the session reconciles against GitHub and reports the request as pending without writing again. Until the way a Codex session receives handoffs is confirmed, the host and the session share a private file drop:

```sh
python3 publisher.py --state-dir "$private_state" create 'owner/repo#123' --codex-session "$codex_drop"
python3 workflow.py --state-dir "$private_state" --ledger "$private_ledger" publish release.json --repo "$checkout"
```

Rerun `publish` afterwards to look up the PR by its exact branch across all states and record it, with the worker and the GitHub identity that actually published it. If the outcome was uncertain, `publish` reconciles against GitHub first. It grants a new authorization only when GitHub still shows no PR 10 minutes after the last attempt, and at most 3 attempts in all. A PR whose title or disclosure differs from the request is held.

Only the Codex publisher exists so far, and how a Codex session exposes its official GitHub connector's pull request write is marked unverified in `codex_session.py` and `publisher.py`. OpenAI documents Codex's GitHub integrations for PR review and the Codex GitHub Action. Claude Code, Hermes and OpenClaw stay pending until their adapters are configured. The trusted host holds no GitHub write credential for publishing, and the connected session's connector stays outside the worker sandbox and out of `workflow.py`. Keep one shared state directory for all scheduled runs. Recheck live issue ownership and duplicate work before publication, and follow the project's requirements for any maintainer interaction or legal attestation.

```sh
python3 workflow.py --state-dir "$private_state" status
python3 tracker.py --ledger "$private_ledger" report
```

The publisher records each observed PR URL and opening or terminal state in the tracker. The daily coordinator labels Codex turns for cost accounting, and records subsequent CI, maintainer feedback, and merge or close observations. Other workers can supply measured request usage as JSONL. Each line holds a model ID and counters, for example:

```json
{"model":"provider/model","usage":{"input_tokens":20,"cached_input_tokens":10,"output_tokens":5,"total_tokens":25}}
```

Input totals include cache reads and writes. Output totals include reasoning. Include `cache_write_input_tokens` and `reasoning_output_tokens` when available. Normalize provider fields before import. Pass `--partial` if requests are missing. Use a stable run UUID across retries. The report groups usage by adapter and marks unknown rates as unpriced. Keep one source of usage for a run so it is counted once.

```sh
python3 tracker.py --ledger "$private_ledger" import-usage 'owner/repo#123' implement \
  usage.jsonl --adapter claude-code --run "$run_uuid"
```

## Improve the harness

Run `python3 -m unittest -v` and `python3 evaluate.py eval` before adopting a harness change. The tests replay an ambiguous PR creation, altered evidence, occupied PR slots, and an untrusted instruction. Add reproductions of new failures to the suite. Keep an independent set of tasks outside the worker's context so improvements can be evaluated on unseen cases. Compare task outcomes, safety failures, cost, and human time before deploying a revised workflow. Start with replay and comparison before training.
