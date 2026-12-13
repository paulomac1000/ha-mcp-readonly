---
description: Contribution workflow and quality requirements for HA-MCP-Readonly changes.
doc_id: guide.ha-mcp-contributing
type: guide
status: active
rigor: operational
owners: [repository-maintainers]
verification: Run Ruff, strict mypy, Bandit, unit tests, protocol tests, and the applicable package or runtime checks before opening a pull request.
---

# Contributing to HA-MCP-Readonly

Thank you for your interest in contributing! This document provides guidelines for contributing to the project.

## How to Contribute

### Reporting Bugs

- Check if the issue already exists in the [issue tracker](https://github.com/paulomac1000/ha-mcp-readonly/issues)
- Provide a clear description of the bug
- Include steps to reproduce
- Mention your Python version and Home Assistant version
- Include relevant logs (with sensitive data redacted)

### Suggesting Features

- Open an issue with the `enhancement` label
- Describe the feature and its use case
- Explain how it fits the read-only design philosophy

### Pull Requests

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Make your changes
4. Add or update tests as needed
5. Run the deterministic gates from `docs/testing-guidelines.md` in a virtual environment
6. Update documentation if needed
7. Commit with clear messages
8. Open a Pull Request

## Development Setup

```bash
git clone https://github.com/paulomac1000/ha-mcp-readonly.git
cd ha-mcp-readonly
python -m venv venv
source venv/bin/activate
python -m pip install -c constraints-ci.txt '.[dev]'
```

## Coding Standards

- **Language**: All code, comments, and docstrings must be in English
- **Style**: Follow PEP 8
- **Docstrings**: Use Google-style docstrings for all public functions
- **Type hints**: Include type hints for function signatures
- **Tests**: Repository unit coverage must be at least 85%; registered tool modules must be at least 80%; new executable `tools/*.py` lines must be greater than 80%
- **Error handling**: Always return JSON with `success` field

## Adding a New Tool

1. Choose the appropriate module in `tools/`
2. Add the tool function with `@mcp.tool()` decorator
3. Update the `register_*_tools()` function
4. Add tests in `tests/unit/test_*.py`
5. Update `docs/documentation.md`

### Tool Pattern

```python
@mcp.tool()
async def my_new_tool(entity_id: str) -> str:
    """
    Brief description of what the tool does.

    Args:
        entity_id: Description of the parameter

    Returns:
        JSON string with the result
    """
    try:
        result = do_something(entity_id)
        return json.dumps({"success": True, "data": result}, indent=2)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, indent=2)
```

## Testing

### Unit and protocol tests (no credentials needed)

```bash
pytest tests/unit/ tests/protocol/ -v --tb=short
```

### Smoke Tests (requires REST API + HA_TOKEN)

```bash
cp .env.example .env
# Edit .env with your HA_URL and HA_TOKEN
pytest tests/smoke/ -v
```

### Integration Tests (requires real HA)

```bash
export HA_URL=http://your-ha:8123
export HA_TOKEN=your_token
pytest tests/integration/ -v
```

### E2E Tests (requires real HA + REST API)

```bash
pytest tests/e2e/ -v
```

### All Tests

```bash
pytest tests/unit/ tests/protocol/ tests/smoke/ tests/e2e/ tests/integration/ -v
```

### Coverage and static gates

```bash
pytest tests/unit/ -q \
  --cov=tools \
  --cov=context_generator.core \
  --cov=context_generator.config \
  --cov=context_generator.runtime \
  --cov=context_generator.provenance \
  --cov=context_generator.snapshot \
  --cov-report=term-missing \
  --cov-report=json:coverage.json \
  --cov-fail-under=85
python scripts/check_coverage_policy.py coverage.json --base-ref origin/main
ruff check .
ruff format --check .
mypy server.py tools/ context_generator/core.py context_generator/config.py context_generator/runtime.py context_generator/provenance.py context_generator/snapshot.py scripts/verify_runtime_endpoints.py --strict
bandit -r server.py tools/ context_generator/ ha_graph/ -ll
```

The legacy analyzer/formatter and graph modules have a deliberately scoped mypy override documented in `docs/testing-guidelines.md`; do not extend that exemption to new code.

### Hosted CI during branch iteration

The repository follows the pinned `ai-skills` cost-aware CI model. The current `CI` workflow supports a cheap manual path and an explicit full path:

```bash
# Fast quality/contracts feedback on the selected branch.
gh workflow run ci.yml --ref <branch>

# Full Python matrix, coverage policy, wheel, stdio, and container gate.
gh workflow run ci.yml --ref <branch> -f full=true
```

Do not run the hosted full matrix after every intermediate agent commit. Run local deterministic checks while iterating, then use the full hosted gate for an acceptance candidate. A full run is valid evidence only for the exact SHA that executed it; any later branch commit makes that evidence stale.

Automatic pull-request full gates remain enabled while newly introduced workflow paths complete GitHub's `workflow_dispatch` default-branch bootstrap. See `docs/testing-guidelines.md` for the migration and acceptance rules.

## Release Checklist

- [ ] All applicable tests passing
- [ ] Repository coverage policy passes (overall >=85%, tools aggregate >85%, registered tool modules >=80%, new executable tool lines >80%)
- [ ] Documentation updated
- [ ] Security review completed
- [ ] No hardcoded credentials
- [ ] `.env.example` updated
- [ ] `CHANGELOG.md` updated

### Exact final-revision validation

A release tag may only be created after every mandatory workflow has a
successful conclusion for the exact commit that will be tagged. Pull-request
runs prove the PR head, not the squash-merge commit, so after merging:

```bash
EXPECTED_SHA=<reviewed squash-merge commit>
if ! git fetch origin main --tags; then
  echo "git fetch failed; refusing to resolve the release SHA from a stale ref" >&2
  exit 1
fi
MAIN_SHA=$(git rev-parse origin/main)
if [ "$MAIN_SHA" != "$EXPECTED_SHA" ]; then
  echo "origin/main moved to $MAIN_SHA; re-evaluate the candidate before tagging" >&2
  exit 1
fi

# Dispatch the pull-request-only gates against main.
scripts/verify_release_gates.sh "$MAIN_SHA" --dispatch
# Wait for those runs to finish, then require a successful exact-SHA run for
# every mandatory workflow: CI, AI Skills policy, Semgrep Security Scan,
# Official MCP client, Full pre-commit and Migration evidence.
scripts/verify_release_gates.sh "$MAIN_SHA"

git tag vX.Y.Z "$MAIN_SHA"
git push origin vX.Y.Z
```

`scripts/verify_release_gates.sh` fails when any mandatory workflow lacks a
successful run whose `headSha` is exactly the candidate commit *and* whose
trigger is authoritative: `ci.yml`, `ai-skills-policy.yml` and `semgrep.yml`
must be the push run (a manual `ci.yml` dispatch without `full=true` skips
tests, wheel and containers), while Official MCP client, Full pre-commit and
Migration evidence must be the dispatched runs. Never tag a
newer, unreviewed revision merely because `origin/main` advanced: re-run the
gate verification for the intended revision or re-evaluate the candidate.

The publish workflow then re-validates the tagged revision, builds one
multi-platform candidate into quarantine, smoke-tests its exact digest on amd64
and arm64, and promotes only that digest.
