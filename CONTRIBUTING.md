# Contributing to OpenGAMS

Thank you for contributing to **OpenGAMS**!

## Development Setup

OpenGAMS has **zero mandatory dependencies** and requires Python 3.10+.

```bash
# Run the complete unit, regression, and randomized verification suite
python3 -m unittest discover -s tests -v

# Optional: install external open-source solver adapters for cross-backend testing
pip install -e ".[solvers]"
```

## Branching & Pull Request Workflow

1. Create a short-lived feature or fix branch from `main` (e.g., `feat/sos-variables`, `fix/simplex-pivoting`).
2. Keep pull requests focused, small, and accompanied by tests covering both happy paths and failure/edge cases.
3. Ensure all CI checks pass before requesting review.
4. Squash-merge approved pull requests into `main` using a clean Conventional Commit title.

## Commit Message Convention

We follow [Conventional Commits 1.0.0](https://www.conventionalcommits.org/):

```text
<type>[optional scope]: <imperative description>
```

Common types:
- `feat`: New language feature, solver capability, API method, or Studio feature
- `fix`: Bug fix in parser, runtime, solvers, exporters, API, or Studio
- `perf`: Performance or numerical convergence improvement
- `refactor`: Internal restructuring with no behavior change
- `test`: Adding or strengthening unit, regression, or randomized verification tests
- `docs`: Documentation and model library examples
- `chore`: CI, build, release automation, and repository maintenance

## Versioning & Releases

OpenGAMS follows [Semantic Versioning 2.0.0](https://semver.org/):
- Update `__version__` in `opengams/_version.py`; `pyproject.toml` reads it from there.
- Document user-facing changes under `[Unreleased]` in `CHANGELOG.md` and promote them to a dated section on release.
- Tag releases as annotated tags `vX.Y.Z` on `main` and publish GitHub Release notes.

## Mathematical Correctness Standards

Any solver, AD, or exporter change must uphold:
- **Zero silent wrong answers**: Never return `OPTIMAL` or `LOCALLY_OPTIMAL` unless bounds, original equation residuals (absolute and normalized), integrality (for MIP), and optimality/KKT conditions are verified.
- **Explicit errors on unsupported constructs**: Reject unsupported model classes, directives, functions, or out-of-domain indices explicitly rather than silently dropping or approximating them.
- **Randomized & round-trip verification**: Include deterministic regression tests and randomized checks where applicable.
