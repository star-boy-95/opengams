# Contributing to OpenGAMS

Thank you for contributing to **OpenGAMS**! Please review our [Code of Conduct](CODE_OF_CONDUCT.md) and [Architecture Guide](docs/ARCHITECTURE.md) before opening a pull request.

## Development Setup

OpenGAMS has **zero mandatory dependencies** and requires Python 3.10+. See [Getting Started](docs/GETTING_STARTED.md) for usage details.

```bash
# Install editable package (core zero-dependency engine)
pip install -e .

# Optional: install extras for cross-backend, IPOPT, Excel, or packaging/lint testing
pip install -e ".[solvers]"   # highspy + scipy
pip install -e ".[ipopt]"     # opengams-ipopt (or cyipopt) + numpy
pip install -e ".[excel]"     # openpyxl
pip install -e ".[manage]"    # solvers, IPOPT and Excel (".[all]" adds pyscipopt and clarabel)
pip install -e ".[dev]"       # build, twine, ruff

# Run the unit, regression, and randomized verification suite
python3 -m unittest discover -s tests -v
```

Tests requiring external MANAGE-WB fixtures (`OPENGAMS_MANAGE_KIT_DIR`, `OPENGAMS_MANAGE_WB_DIR`) skip cleanly when those environment variables are unset.

The tests run in the engine that OpenGAMS would choose, which is Rust if `opengams-fast` is installed. Run them in both: once as above and once with `OPENGAMS_BACKEND=python`. Some tests look inside the Python engine and fail with Rust; `tests/python_engine.txt` lists them, each with its reason. A test that checks what a user can see must pass in both engines and does not belong in that list.

The tests also run the documentation: `tests/test_doc_examples.py` checks links and commands on all pages and runs the examples of the README, Getting Started and Tutorial 1; `tests/test_tutorials.py` runs the code of all tutorials. In a page that is run, put output that the reader should see into a `text` block after the example.

## Branching & Pull Request Workflow

1. Create a short-lived feature or fix branch from `main` (e.g., `feat/sos-variables`, `fix/simplex-pivoting`).
2. Keep pull requests focused, small, and accompanied by tests covering both happy paths and failure/edge cases.
3. Update [docs/FEATURE_SUPPORT.md](docs/FEATURE_SUPPORT.md) when adding, changing, or fixing GAMS language, solver, or ETL behavior.
4. Ensure all CI checks pass before requesting review.
5. Squash-merge approved pull requests into `main` using a clean Conventional Commit title.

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
- After tagging, update `BASELINE_SHA` and its version comment in [.github/workflows/benchmark.yml](.github/workflows/benchmark.yml) to the new release commit so the next benchmark checks for regressions against it.

## Mathematical Correctness & Security Standards

Any solver, AD, exporter, or runtime change must uphold:
- **Zero silent wrong answers**: Never return `OPTIMAL`, `LOCALLY_OPTIMAL`, or `SOLVED` unless bounds, original unscaled equations (using rational or interval arithmetic where applicable), integrality (for discrete models), and optimality/KKT/duality conditions are verified.
- **Explicit errors on unsupported constructs**: Reject unsupported model classes, directives, functions, options, or out-of-domain indices explicitly rather than silently dropping or approximating them.
- **Safe execution defaults**: Never bypass `--allow-exec` or Studio's `allow_file_io=False` / CSRF / `Host` / `Origin` checks.
- **Clean-room policy**: Implement strictly from public GAMS documentation and open-source specifications (such as `GAMS-dev/gdx`); never commit proprietary GAMS or GTAP fixture data.
- **Checks of solutions**: Before you merge a change to what counts as a solution (tolerances, slopes, bounds, dropped variables, a new proof), run the `cge` group of the [comparison harness](crates/STATUS.md#harness) in both engines. A maintainer with access also runs the four programs of MANAGE for Ghana in both engines. No model may lose a right verdict, and no new point may be confirmed away from the known solution. Say in the pull request what you ran. The unit tests alone have missed a change that rejected solved models of both kinds.
- **Randomized & round-trip verification**: Include deterministic regression tests and randomized checks where applicable.
