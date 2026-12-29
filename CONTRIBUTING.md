# Contributing to `gimp-mcp-fast`

## Principles
- Keep runtime dependencies at **zero** (Python 3.10+ stdlib only).
- Never introduce arbitrary `eval`/`exec` endpoints in the bridge or plugin.
- Keep `plugin/bridge_core.py` free of `gi.repository` imports so core routing, batching, and caching remain 100% unit-testable without launching GIMP.

## Local Checks
```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## Commit Style
Use bracketed labels:
- `[enhancement]`, `[bug]`, `[security]`, `[perf]`, `[refactor]`, `[test]`, `[documentation]`, `[core]`, `[chore]`.

## Release Checklist
1. Verify all unit tests pass across Python 3.10–3.14.
2. Run live headless integration test against GIMP 3.2 (`GIMP_MCP_TEST_LIVE=1`).
3. Bump `__version__` in `src/gimp_mcp_fast/__init__.py` and `pyproject.toml`.
4. Build and verify package distributions (`python3 -m build` / `twine check dist/*`).
5. Tag and publish to PyPI.
