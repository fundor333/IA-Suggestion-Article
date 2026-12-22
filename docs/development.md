# Development

## Setup

You need git and [uv](https://docs.astral.sh/uv/). uv installs the Python of `.python-version` (3.13) when it is
missing. The project supports Python 3.12 and 3.13.

```sh
make install    # dependencies (uv sync) and the pre-commit hooks
make check      # lint, type-check, tests
```

On an Apple Silicon Mac, use an arm64 Python. fastembed needs onnxruntime, which has no wheel for x86_64 macOS, so
installing with a Python that runs under Rosetta fails.

To run gazzetta from the checkout, keep three local files, all ignored by git:

- `config.toml`;
- `secrets.toml`, next to it, with the secrets;
- `.env`, with `GAZZETTA_CONFIG=config.toml`.

`make run`, `make dry-run`, `make doctor`, `make evaluate` and `make profile` pass `.env` to uv when it exists. Any
other command works the same way: `uv run --env-file=.env gazzetta sync`.

## Make targets

| Target | What it does |
|---|---|
| `help` | List the targets. |
| `install` | Install the dependencies and the git hooks. |
| `lint` | `ruff check` and `ruff format --check`. |
| `format` | Format the code and apply the safe fixes. |
| `typecheck` | `ty check`. |
| `test` | pytest with coverage. |
| `check` | `lint`, `typecheck` and `test`. |
| `precommit` | Every pre-commit hook on every file. |
| `run`, `dry-run`, `doctor`, `evaluate`, `profile` | The gazzetta commands, with `.env`. |
| `update` | Upgrade the locked dependencies and the hooks. |
| `build` | Build the wheel and the source distribution. |
| `docker-build` | Build the image, tagged with the version and `latest`. |
| `docs` | Preview the documentation site at <http://localhost:8000>, rebuilt on every change. |
| `docs-build` | Build the documentation site into `site/`, failing on warnings. |
| `patch`, `minor`, `major` | Bump the version with `uv version --bump`. |
| `changelog` | Regenerate `CHANGELOG.md` with git-cliff and amend it into the last commit. |

## Tests

`make test` runs the suite in a few seconds, without network access and without downloading a model:

- **HTTP** is mocked with respx. Realistic payloads live in `tests/fixtures/`: Google Reader pages and subscriptions,
  appletune, `search.json`, the Ghost RSS feed and sitemap, an article page.
- **Embeddings** come from `hashing-256`, a deterministic lexical stand-in for the real model.
- **Isolation.** Every test gets its own SQLite file in a temporary folder. `GAZZETTA_*` variables from your shell are
  cleared, so they cannot leak into the tests.
- **Synthetic history.** `populate_history` in `tests/conftest.py` builds weeks of FreshRSS history in which some
  topics are always saved. The backtest tests check two things on it: that the ranking finds those topics better than
  the baselines, and that no day sees its own answers.

A `DeprecationWarning` raised from gazzetta's own code fails the tests. To run a subset:

```sh
uv run pytest tests/test_ranking.py -k mmr
```

The tests never load the real embedding model. `uv run gazzetta doctor` downloads it and checks that it works.

## Code conventions

- Code, comments, docstrings and documentation are in English. The digests are localised in `i18n.py`.
- ruff lints and formats the code:
    - lines up to 119 characters;
    - Google-style docstrings;
    - a broad rule set, which includes the security checks (`S`) and `DTZ`. Every datetime is timezone-aware and
      stored in UTC.
- ty type-checks `src` and `tests`.
- Domain objects are dataclasses, and there is no ORM. Dependencies are passed in explicitly, so a test can replace
  HTTP, storage or the embedder.
- Never log a secret, nor a URL that may contain one.

## Commits, branches, CI

- Commit messages follow [conventional commits](https://www.conventionalcommits.org/): `feat:`, `fix:`, `docs:`,
  `perf:`, `refactor:`, `style:`, `test:`, `chore:`. git-cliff groups them in `CHANGELOG.md`, with the configuration in
  `pyproject.toml`.
- Branches follow git-flow:
    - work happens on `develop`, or on `feature/…` branches;
    - releases reach `main` through `release/x.y.z`.
- The pre-commit hooks run ruff, ty, the `uv.lock` check and generic file checks on every commit.
- CI (`.github/workflows/ci.yml`) runs on pushes to `main` and `develop` and on pull requests, with Python 3.12 and
  3.13. It runs `uv sync --locked`, ruff, ty, pytest and `uv build`.
- The docs workflow (`.github/workflows/docs.yml`) builds the documentation site on pull requests and pushes that
  touch it, and publishes it to GitHub Pages from `main`. See [Documentation](#documentation).

## Releases

1. `make patch`, `make minor` or `make major` bumps the version in `pyproject.toml`.
2. Commit, then run `make changelog`. git-cliff rebuilds `CHANGELOG.md` from the commit messages and amends it into
   that commit.

A version gets its own section in the changelog once it is tagged.

## Documentation

The documentation is Markdown in `docs/`, built into a website by [Zensical](https://zensical.org/) and published
on GitHub Pages at <https://fundor333.com/gazzetta/>. `zensical.toml` holds the site settings and the
navigation: add a new page there too. Zensical sits in its own `docs` dependency group, so `make install` and the
test CI leave it out.

```sh
make docs          # preview at http://localhost:8000, rebuilt on every change
make docs-build    # build into site/ (ignored by git), as the docs workflow does
```

**Publishing.** `.github/workflows/docs.yml` runs when a push or a pull request changes `docs/`, `zensical.toml`,
the dependencies or the workflow itself. It can also be started by hand from the *Actions* tab. Every run builds the
site with `--strict`. A run on the repository's default branch, `main`, also deploys it to GitHub Pages; runs on
`develop` and on pull requests only build it. The site therefore shows the documentation of the last release, and
a change made on `develop` goes online when it reaches `main`. Pages is set to deploy from GitHub Actions
(*Settings → Pages → Source*).

**Writing.** Zensical reads Markdown with Python-Markdown, which is stricter than GitHub:

- leave a blank line before a list, or it becomes part of the paragraph above;
- indent nested lists by four spaces;
- link to other pages with their file name (`[configuration](configuration.md#secrets)`), and to files outside
  `docs/` with their full GitHub URL on `main`, because the site only contains `docs/`.

`--strict` does not check links yet: after moving a heading, search for its anchor in `docs/`. When you change a
setting, update both `data/config.example.toml` and [configuration](configuration.md); for a new secret,
`data/secrets.example.toml` too.
