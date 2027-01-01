# Contributing to Open Cloud Migration

Thanks for your interest. Bug reports, connector plugins, translations, docs and code are all welcome.

## Ground rules

- By contributing you agree your work is licensed under [Apache-2.0](LICENSE).
- Sign off every commit (`git commit -s`) to certify the [Developer Certificate of Origin](https://developercertificate.org/).
- Follow the [Code of Conduct](CODE_OF_CONDUCT.md).
- Report security issues privately as described in [SECURITY.md](SECURITY.md), never in a public issue.

## Getting started

Set up the toolchain as described in the [README](README.md#development). Then:

1. Open or pick an issue. For larger changes, discuss the design in the issue first.
2. Fork, create a branch (`feat/...`, `fix/...`, `docs/...`).
3. Make the change with tests. Property-based tests (Hypothesis, fast-check) are expected for engine and mapping logic.
4. Run the checks for every package you touched (lint, format, mypy, `lint-imports`, pytest; for the frontend `npm run lint`, `typecheck`, `test`).
5. Open a pull request using the template. CI must be green.

## Commit messages

Use [Conventional Commits](https://www.conventionalcommits.org/): `feat(connectors): add Egnyte delta`, `fix(engine): ...`, `docs: ...`.

## Writing a connector plugin

Connectors can ship as separate packages built on `ocm-connector-sdk`. See [sdk/README.md](sdk/README.md) and run the conformance suite (`python -m ocm_connector_sdk.conformance`) before publishing.

## Translations

UI strings live in `frontend/src/locales/<lang>/common.json`. Add a locale by copying `en/common.json`; the lint rule `i18next/no-literal-string` rejects hard-coded UI text.

## Database changes

Add an Alembic revision under `backend/src/ocm/migrations/versions/`, keep it reversible (`downgrade`), and update `backend/tests/test_db_schema.py`.
