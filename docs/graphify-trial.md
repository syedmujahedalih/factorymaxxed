# Graphify trial

Does a code graph help the factory find the right files and tests with fewer tokens? Test repository navigation before giving the graph a role in implementation or publication.

Graphify has a hosted Codex plugin for repositories indexed in a Graphify account. For this trial, use the upstream local CLI (`graphifyy` on PyPI) with code-only indexing in a disposable environment without credentials. Supply a clean snapshot of a vetted public repository at a fixed revision. Keep prompt logs, billing exports, and private project data outside the indexed directory.

With the vetted CLI already available on the isolated runner, run from the public source snapshot:

```sh
GRAPHIFY_BACKEND=none graphify extract . --code-only
GRAPHIFY_BACKEND=none GRAPHIFY_QUERY_LOG_DISABLE=1 graphify query "Which paths call the function under test?"
```

Keep the installed version and indexed commit in the trial record. Treat graph results as hints and confirm the cited paths against source at that revision. A graph remains valid for the revision it indexed.

## Paired comparison

1. Write several navigation questions and scoreable answers before running either arm. Include a caller, an affected test, and a question the checked-out source cannot answer. Use a repo large enough that time spent finding context matters.
2. Run each question in fresh read-only sessions at the same revision with the same model and budget. The baseline uses ordinary search and file reads. The Graphify arm can use the graph alongside those tools. Alternate which arm runs first.
3. Label each turn against the same case ID and use `experiment` for Graphify preparation. Measure indexing wall time separately if it runs outside the labeled agent turn.
4. Score correctness and verified file references before comparing token usage and elapsed time. Show setup cost and whether it is recovered over repeated queries. Record missing, stale, or misleading graph results.

```sh
python3 tracker.py mark 'owner/repo#123' scout --variant baseline
python3 tracker.py mark 'owner/repo#123' scout --variant graphify
python3 tracker.py report
```

Run each `mark` in its own labeled Codex turn. The report attributes usage by variant. Agent evaluation and output review are still separate from the graph-assisted search.

[Graphify CLI](https://github.com/Graphify-Labs/graphify) · [Hosted Codex plugin](https://docs.graphify.com/integrations/codex)
