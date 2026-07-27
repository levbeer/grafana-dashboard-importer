# Grafana Dashboard Importer

A safe, dependency-free CLI for validating, transforming, and importing
dashboard JSON files into one or more Grafana/Webitel projects.

It is designed for repeatable DevOps delivery:

- deterministic per-project dashboard UIDs;
- global settings with per-project overrides;
- template-variable and datasource remapping;
- nested project/category folders;
- config validation, auth/datasource preflight, and full dry-run;
- interactive protection for local use and explicit `--yes` for CI;
- retries, timeouts, custom CA, org ID, and custom headers;
- transformed JSON export and machine-readable run reports.

Only the Python standard library is used. Python 3.10+ is required.

## Five-minute start

Run the sanitized example:

```bash
./grafana-import --validate
./grafana-import --dry-run --summary
```

Create local files:

```bash
cp json/grafana-projects.example.json json/grafana-projects.json
cp json/grafana-token-exports.example.sh json/grafana-token-exports.sh
```

Set the real dashboard directory, Grafana URL, project `domain_id`, target
datasource UID, and folder in `json/grafana-projects.json`. Keep tokens out of
JSON:

```json
{
  "api_token": "env:GRAFANA_TOKEN"
}
```

Export the referenced variable in the shell or in the ignored local token file.
Then use the safe deployment sequence:

```bash
./grafana-import --validate
./grafana-import --check-auth
./grafana-import --check-datasources
./grafana-import --dry-run --summary --report grafana-plan.json
./grafana-import --yes --report grafana-import.json
./grafana-import --verify-imported
```

Live imports ask for confirmation in an interactive terminal. CI and other
non-interactive runs must pass `--yes`.

## Common operations

```bash
# List projects
./grafana-import --list-projects

# Select one project and one category
./grafana-import --project "Demo Project" \
  --dashboard-glob 'Sample/*.json' --dry-run

# Apply one-off overrides without editing JSON
./grafana-import --project "Demo Project" \
  --domain-id 42 \
  --datasource-uid target-postgres \
  --variable operation_timezone=Europe/Kyiv \
  --tag release:2026-07 \
  --dry-run

# Export exactly what would be sent to Grafana
./grafana-import --dry-run --export-dir prepared-dashboards

# Use an explicit config
./grafana-import --config path/to/projects.json --validate
```

Run `./grafana-import --help` for every CLI parameter. The complete config
schema is in `json/grafana-projects.schema.json`.

## How transformation works

For every selected dashboard and project, the importer:

1. deep-copies the source and resets Grafana `id` and `version`;
2. generates a stable project-scoped UID, unless `preserve_uids` is enabled;
3. sets `domain_id` and any values from `variables`;
4. applies explicit datasource mappings and the default PostgreSQL datasource;
5. applies tags, title prefix/suffix, timezone, and refresh settings;
6. resolves or creates the configured folder hierarchy;
7. imports with the configured overwrite policy and save message.

Grafana's internal `grafana` datasource is never remapped. Both direct dashboard
exports and `{ "dashboard": ..., "meta": ... }` API export wrappers are
accepted.

## Repository layout

```text
examples/dashboards/                  sanitized sample
json/grafana-projects.example.json    safe example config
json/grafana-projects.schema.json     complete config schema
py/import_grafana_dashboards.py       importer
tests/                                standard-library unit tests
docs/DEVOPS.md                        deployment and CI runbook
grafana-import                        portable launcher
```

The following are local-only and ignored by git:

```text
Dashboards/
Basic Dashborad/
json/grafana-projects.json
json/grafana-token-exports.sh
```

## Verification

```bash
python3 -m unittest discover -s tests -v
./grafana-import --validate
./grafana-import --dry-run --summary
```

## Security before publishing

Never commit a real token, even to an example file. Prefer short-lived Grafana
service account tokens injected through protected CI variables or mounted
secret files. If a token appears in a tracked working file, revoke and replace
it even if the change was not committed.

Check repository scope before pushing:

```bash
git status --ignored --short
git check-ignore -v Dashboards 'Basic Dashborad' \
  json/grafana-projects.json json/grafana-token-exports.sh
git grep -n 'glsa_'
```

See [docs/DEVOPS.md](docs/DEVOPS.md) or the
[Ukrainian DevOps guide](docs/DEVOPS_UA.md) for setup, permissions,
idempotency, rollback, and the complete configuration reference.
