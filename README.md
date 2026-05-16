# Grafana Dashboard Bulk Importer

A small Python utility for importing exported Grafana dashboard JSON files into one or more Grafana projects. It is designed for repeatable migrations: each dashboard gets a stable per-project UID, selected template variables are rewritten, datasource UIDs are remapped, and dashboards can be placed into project/category folders.

The importer uses only the Python standard library. No `pip install` step is required.

## What Is Public

This repository is safe to publish as a portfolio project:

- `py/import_grafana_dashboards.py` contains the importer logic.
- `grafana-import` is a convenience launcher.
- `json/grafana-projects.example.json` shows the expected project config shape.
- `json/grafana-token-exports.example.sh` shows how to provide tokens via environment variables.
- `examples/dashboards/` contains a small sanitized sample dashboard.

Real dashboards, project names, URLs, domain IDs, datasource UIDs, and tokens should stay local. They are intentionally ignored by git.

## Folder Layout

```text
examples/
  dashboards/
    Sample/
      Service Overview.json
json/
  grafana-projects.example.json
  grafana-token-exports.example.sh
py/
  import_grafana_dashboards.py
grafana-import
```

Local-only files you can create:

```text
Dashboards/                         # real exported dashboards
json/grafana-projects.json           # real project config
json/grafana-token-exports.sh        # real Grafana service account tokens
```

## Quick Start

Run the public sample in dry-run mode:

```bash
./grafana-import --dry-run --summary
```

Create local config files for real imports:

```bash
cp json/grafana-projects.example.json json/grafana-projects.json
cp json/grafana-token-exports.example.sh json/grafana-token-exports.sh
```

Then edit the local files:

- Set `dashboards_dir` to your real dashboard export folder, for example `../Dashboards`.
- Set `grafana_url` to your Grafana base URL.
- Set `api_token` to an environment reference such as `env:GRAFANA_TOKEN`.
- Set `folder`, `domain_id`, and `datasource_uid` for each target project.
- Put real token values only in `json/grafana-token-exports.sh`.

## Commands

Show the planned import without calling Grafana:

```bash
./grafana-import --dry-run --summary
```

Check Grafana auth:

```bash
./grafana-import --check-auth
```

Import one project:

```bash
./grafana-import --project "Demo Project"
```

Import one dashboard category:

```bash
./grafana-import --project "Demo Project" --dashboard-glob 'Sample/*.json'
```

Use a custom config path:

```bash
./grafana-import --config path/to/projects.json --dry-run
```

## How It Works

For each dashboard and target project, the script:

- clears Grafana `id` and resets `version`;
- creates a stable unique dashboard `uid`;
- rewrites the `domain_id` template variable when present;
- applies any additional variables from global or project config;
- replaces non-internal datasource UIDs with the target datasource UID;
- imports dashboards into project/category folders;
- adds the local dashboard category as a tag.

The importer runs in strict mode: the first config, auth, API, or network error stops the run so partial failures are visible immediately.

## Privacy Checklist Before Publishing

Before pushing to a public repository, run:

```bash
git status --ignored --short
git check-ignore -v Dashboards json/grafana-projects.json json/grafana-token-exports.sh
```

Only the importer, examples, and documentation should be tracked. Real dashboards and real configs should appear as ignored files.
