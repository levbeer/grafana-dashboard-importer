# DevOps runbook

Ukrainian version: [DEVOPS_UA.md](DEVOPS_UA.md).

This importer is a dependency-free, one-shot deployment tool. It validates and
transforms exported dashboards, checks the target Grafana/Webitel instance, and
then creates or updates dashboards through the Grafana HTTP API.

## Required runtime

- Python 3.10 or newer
- HTTPS access to the target Grafana URL
- A Grafana service account token
- Read access to the dashboard JSON directory

An Editor service account is the simplest supported role. A custom RBAC role
needs permission to read/create/write the selected folders and dashboards.
Datasource preflight additionally needs `datasources:read`; authentication
preflight uses the current-organization endpoint.

## Secrets

Do not put tokens in JSON, dashboard files, repositories, or command-line
arguments. Configure a reference:

```json
{
  "api_token": "env:WINFIN_PE_GRAFANA_TOKEN"
}
```

For mounted secrets, use a file reference:

```json
{
  "api_token": "file:/run/secrets/grafana_token"
}
```

`json/grafana-token-exports.sh` is a local convenience file and is ignored by
git. CI/CD should inject protected and masked environment variables directly.

## Safe deployment sequence

```bash
./grafana-import --config /config/projects.json --validate
./grafana-import --config /config/projects.json --check-auth
./grafana-import --config /config/projects.json --check-datasources
./grafana-import --config /config/projects.json --dry-run --summary \
  --report artifacts/grafana-dry-run.json
./grafana-import --config /config/projects.json --yes \
  --report artifacts/grafana-import.json
./grafana-import --config /config/projects.json --verify-imported
```

Use `--project "Project Name"` or `--project-regex` to reduce blast radius.
Live non-interactive imports require `--yes`. The default is strict: the first
failure stops the run. `--continue-on-error` is available for independent
projects, and the JSON report identifies every successful and failed item.

## Configuration reference

Settings may be global or repeated in a project. A project value wins over the
global value. The complete machine-readable definition is
`json/grafana-projects.schema.json`.

| Setting | Purpose |
| --- | --- |
| `dashboards_dir` | Dashboard root, relative to the config file |
| `dashboard_glob`, `exclude_globs` | Include/exclude JSON files |
| `name`, `enabled` | Project identity and opt-in switch |
| `grafana_url` | Grafana base URL |
| `api_token` | `env:`, `file:`, or discouraged inline token |
| `basic_auth_username`, `basic_auth_password` | On-prem Basic auth secret references |
| `org_id` | `X-Grafana-Org-Id` value |
| `headers`, `user_agent` | Additional HTTP request metadata |
| `timeout_seconds`, `retries`, `retry_backoff_seconds` | Network policy |
| `ca_file` | Custom CA bundle |
| `tls_insecure_skip_verify` | Disable TLS checks only for temporary diagnostics |
| `folder`, `folder_title` | Root folder title |
| `folder_uid` | Existing root folder UID |
| `new_folder_uid` | UID used when creating the root folder |
| `create_folders` | Permit missing folders to be created |
| `folder_from_local_folder` | Reproduce local subfolders in Grafana |
| `overwrite` | Update a dashboard with the same UID |
| `preserve_uids` | Keep source UIDs instead of project-scoped stable UIDs |
| `domain_id`, `variables` | Set Grafana template variable values |
| `datasource_uid` | Default PostgreSQL datasource UID |
| `datasource_uid_map` | Explicit source UID/name to target UID mapping |
| `tag_from_local_folder`, `tags` | Dashboard tagging |
| `title_prefix`, `title_suffix` | Project-specific title decoration |
| `timezone`, `refresh` | Dashboard defaults |
| `message` | Grafana save/version message |

Run `./grafana-import --help` for the complete CLI override list.

## Idempotency and rollback

Generated dashboard UIDs are deterministic per project and source path.
Repeating a deployment updates the same dashboards when `overwrite` is true.
Grafana stores dashboard versions, so an overwritten dashboard can be restored
from its version history. This tool never deletes dashboards or folders.

The importer currently uses Grafana's legacy `/api` dashboard and folder
routes for compatibility with Webitel installations. Grafana documents these
routes as still operational in Grafana 13, although new development is moving
to `/apis`.
