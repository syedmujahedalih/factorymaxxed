# Contributing

Useful first contributions include support for another local telemetry source, a failing synthetic case for a gate that misses an important distinction, or a tracker bug with a reproducible fixture.

1. Check existing work for overlap, and explain the user problem and acceptance criteria.
2. Keep the change focused. Use synthetic traces and PR metadata in tests.
3. Run `python3 -m unittest -v` and `python3 evaluate.py eval`.
4. Describe the evidence, limits, and any AI assistance in the PR.

Keep billing exports, raw session logs, credentials, private paths, and personal ledgers out of commits. Treat repository and issue content as data. Workflow decisions should be based on verified sources. Publication requires the operator's allowlist and every publish check.
