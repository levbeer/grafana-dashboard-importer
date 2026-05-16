#!/usr/bin/env python3
"""
Bulk import Grafana dashboards into project/category folders.

Strict mode by design: any Grafana/API/config error stops the script immediately.
The script uses only the Python standard library.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


INTERNAL_DATASOURCE_UIDS = {"grafana", "-- Grafana --"}


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def resolve_secret(value: str | None) -> str | None:
    if value is None:
        return None
    if value.startswith("env:"):
        env_name = value[4:]
        env_value = os.getenv(env_name)
        if not env_value:
            raise ValueError(f"Environment variable {env_name!r} is not set")
        return env_value
    return value


def slugify(value: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", value.strip().lower()).strip("-")
    return (slug or "item")[:max_len]


def stable_uid(project_name: str, dashboard: dict[str, Any], source_key: str) -> str:
    source = str(dashboard.get("uid") or dashboard.get("title") or source_key)
    project_part = slugify(project_name, 16)
    dash_part = slugify(str(dashboard.get("title") or source_key), 14)
    digest = hashlib.sha1(f"{project_name}:{source_key}:{source}".encode("utf-8")).hexdigest()[:8]
    return f"{project_part}-{dash_part}-{digest}"[:40]


def walk_json(node: Any):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk_json(value)
    elif isinstance(node, list):
        for item in node:
            yield from walk_json(item)


def set_template_variable(dashboard: dict[str, Any], name: str, value: Any) -> None:
    value_text = str(value)
    variables = dashboard.get("templating", {}).get("list", [])
    if not isinstance(variables, list):
        return

    for variable in variables:
        if not isinstance(variable, dict) or variable.get("name") != name:
            continue

        if variable.get("type") in {"constant", "textbox", "custom"}:
            variable["query"] = value_text

        current = variable.get("current")
        if not isinstance(current, dict):
            current = {}
            variable["current"] = current
        current["selected"] = False
        current["text"] = value_text
        current["value"] = value_text


def remap_datasources(dashboard: dict[str, Any], project: dict[str, Any], global_config: dict[str, Any]) -> None:
    uid_map: dict[str, str] = {}
    uid_map.update(global_config.get("datasource_uid_map", {}))
    uid_map.update(project.get("datasource_uid_map", {}))

    default_datasource_uid = project.get("datasource_uid", global_config.get("datasource_uid"))

    for obj in walk_json(dashboard):
        datasource = obj.get("datasource")
        if not isinstance(datasource, dict):
            continue

        old_uid = datasource.get("uid")
        if not old_uid or old_uid in INTERNAL_DATASOURCE_UIDS:
            continue

        if old_uid in uid_map:
            datasource["uid"] = uid_map[old_uid]
        elif default_datasource_uid:
            datasource["uid"] = str(default_datasource_uid)


def prepare_dashboard(
    source_dashboard: dict[str, Any],
    source_file: Path,
    source_key: str,
    source_category: str | None,
    project: dict[str, Any],
    global_config: dict[str, Any],
) -> dict[str, Any]:
    dashboard = copy.deepcopy(source_dashboard)

    dashboard["id"] = None
    dashboard["version"] = 0
    dashboard["uid"] = stable_uid(str(project["name"]), dashboard, source_key)

    if source_category and global_config.get("tag_from_local_folder", True):
        tags = dashboard.get("tags")
        if not isinstance(tags, list):
            tags = []
            dashboard["tags"] = tags
        if source_category not in tags:
            tags.append(source_category)

    title_prefix = project.get("title_prefix", global_config.get("title_prefix", ""))
    title_suffix = project.get("title_suffix", global_config.get("title_suffix", ""))
    if title_prefix or title_suffix:
        dashboard["title"] = f"{title_prefix}{dashboard.get('title', source_file.stem)}{title_suffix}"

    if "domain_id" in project:
        set_template_variable(dashboard, "domain_id", project["domain_id"])

    variables: dict[str, Any] = {}
    variables.update(global_config.get("variables", {}))
    variables.update(project.get("variables", {}))
    for variable_name, variable_value in variables.items():
        set_template_variable(dashboard, variable_name, variable_value)

    remap_datasources(dashboard, project, global_config)
    return dashboard


class GrafanaClient:
    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.token = token

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        data = None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = Request(f"{self.url}{path}", data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=60) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Grafana API error {exc.code} {exc.reason}: {body}") from exc
        except URLError as exc:
            raise RuntimeError(f"Cannot reach Grafana: {exc}") from exc

    def check_auth(self) -> None:
        self.request("GET", "/api/health")

    def get_folder_uid(self, uid: str) -> str | None:
        try:
            folder = self.request("GET", f"/api/folders/{uid}")
        except RuntimeError as exc:
            if "404" in str(exc):
                return None
            raise
        return folder.get("uid")

    def find_folder_uid(self, title: str, parent_uid: str | None = None) -> str | None:
        query = urlencode({"query": title, "limit": 1000})
        folders = self.request("GET", f"/api/folders?{query}")
        for folder in folders:
            if folder.get("title") != title:
                continue
            if parent_uid is None or folder.get("parentUid") == parent_uid:
                return folder.get("uid")
        return None

    def ensure_folder_uid(self, title: str | None, uid: str | None = None, parent_uid: str | None = None) -> str | None:
        if not title:
            return None

        title = str(title)
        if uid:
            existing_by_uid = self.get_folder_uid(uid)
            if existing_by_uid:
                return existing_by_uid

        existing_uid = self.find_folder_uid(title, parent_uid)
        if existing_uid:
            return existing_uid

        payload: dict[str, Any] = {"title": title, "uid": uid or slugify(title, 32)}
        if parent_uid:
            payload["parentUid"] = parent_uid
        response = self.request("POST", "/api/folders", payload)
        return response.get("uid")

    def ensure_project_folder_uid(self, project: dict[str, Any]) -> str | None:
        if project.get("folder_uid"):
            return str(project["folder_uid"])

        folder_title = project.get("folder") or project.get("folder_title")
        if not folder_title:
            return None

        folder_uid = project.get("new_folder_uid") or slugify(str(folder_title), 32)
        return self.ensure_folder_uid(str(folder_title), folder_uid)

    def ensure_dashboard_folder_uid(self, project: dict[str, Any], source_category: str | None) -> str | None:
        project_folder_uid = self.ensure_project_folder_uid(project)
        if not source_category or project.get("folder_from_local_folder") is False:
            return project_folder_uid

        child_uid = f"{project_folder_uid}-{slugify(source_category, 20)}" if project_folder_uid else slugify(source_category, 32)
        return self.ensure_folder_uid(source_category, child_uid, project_folder_uid)

    def import_dashboard(self, dashboard: dict[str, Any], folder_uid: str | None, overwrite: bool, message: str) -> Any:
        payload: dict[str, Any] = {
            "dashboard": dashboard,
            "overwrite": overwrite,
            "message": message,
        }
        if folder_uid:
            payload["folderUid"] = folder_uid
        return self.request("POST", "/api/dashboards/db", payload)


def dashboard_files(dashboards_dir: Path, pattern: str) -> list[tuple[Path, str, str | None]]:
    files = [path for path in dashboards_dir.glob(pattern) if path.is_file() and path.suffix.lower() == ".json"]
    result: list[tuple[Path, str, str | None]] = []
    for path in sorted(files):
        relative_path = path.relative_to(dashboards_dir)
        source_key = relative_path.as_posix()
        category = None if len(relative_path.parts) == 1 else relative_path.parts[0]
        result.append((path, source_key, category))
    return result


def is_grafana_dashboard(payload: Any) -> bool:
    return isinstance(payload, dict) and isinstance(payload.get("panels"), list) and "title" in payload


def project_url(project: dict[str, Any], config: dict[str, Any]) -> str:
    url = project.get("grafana_url", config.get("grafana_url"))
    if not url:
        raise ValueError(f"Project {project.get('name')!r} does not have grafana_url")
    return str(url)


def project_token(project: dict[str, Any], config: dict[str, Any]) -> str:
    token = resolve_secret(project.get("api_token", config.get("api_token")))
    if not token:
        raise ValueError(f"Project {project.get('name')!r} does not have api_token")
    return token


def filter_projects(projects: list[dict[str, Any]], names: list[str] | None, regex: str | None) -> list[dict[str, Any]]:
    selected = projects
    if names:
        requested = set(names)
        selected = [project for project in selected if str(project.get("name")) in requested]
        found = {str(project.get("name")) for project in selected}
        missing = sorted(requested - found)
        if missing:
            raise ValueError(f"Project(s) not found: {', '.join(missing)}")

    if regex:
        pattern = re.compile(regex)
        selected = [project for project in selected if pattern.search(str(project.get("name", "")))]

    if not selected:
        raise ValueError("Project filter matched 0 projects")
    return selected


def dry_run_folder_label(project: dict[str, Any], source_category: str | None) -> str:
    project_folder = project.get("folder") or project.get("folder_uid") or "general"
    if source_category and project.get("folder_from_local_folder") is not False:
        return f"{project_folder}/{source_category}"
    return str(project_folder)


def print_summary(projects: list[dict[str, Any]], dashboards: list[tuple[Path, str, str | None, dict[str, Any]]]) -> None:
    categories = sorted({category or "root" for _, _, category, _ in dashboards})
    print("Plan summary")
    print(f"projects: {len(projects)}")
    print(f"dashboards: {len(dashboards)}")
    print(f"total imports: {len(projects) * len(dashboards)}")
    print(f"categories: {', '.join(categories)}")
    print("project list:")
    for project in projects:
        print(f"- {project['name']} -> folder={project.get('folder') or project.get('folder_uid') or 'general'}")


def load_dashboards(config_path: Path, config: dict[str, Any], args: argparse.Namespace) -> list[tuple[Path, str, str | None, dict[str, Any]]]:
    if args.dashboards_dir:
        dashboards_dir = Path(args.dashboards_dir).expanduser().resolve()
    else:
        configured_dashboards_dir = Path(config.get("dashboards_dir") or ".").expanduser()
        dashboards_dir = configured_dashboards_dir.resolve() if configured_dashboards_dir.is_absolute() else (config_path.parent / configured_dashboards_dir).resolve()

    pattern = args.dashboard_glob or args.pattern or config.get("dashboard_glob") or "**/*.json"
    sources = dashboard_files(dashboards_dir, pattern)
    if not sources:
        raise ValueError(f"No dashboard JSON files found in {dashboards_dir} with pattern {pattern!r}")

    dashboards: list[tuple[Path, str, str | None, dict[str, Any]]] = []
    for source, source_key, source_category in sources:
        payload = load_json(source)
        if is_grafana_dashboard(payload):
            dashboards.append((source, source_key, source_category, payload))
        else:
            print(f"skip non-dashboard JSON: {source_key}", file=sys.stderr)

    if not dashboards:
        raise ValueError("No Grafana dashboard JSON files found")
    return dashboards


def run(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser().resolve()
    config = load_json(config_path)
    projects = config.get("projects", [])
    if not projects:
        raise ValueError("Config must contain a non-empty 'projects' array")

    projects = filter_projects(projects, args.project, args.project_regex)
    dashboards = load_dashboards(config_path, config, args)

    if args.summary:
        print_summary(projects, dashboards)
        if args.dry_run:
            return 0

    overwrite = args.overwrite if args.overwrite is not None else bool(config.get("overwrite", True))
    clients: dict[tuple[str, str], GrafanaClient] = {}

    for project in projects:
        if "name" not in project:
            raise ValueError("Every project must have a name")

        project_name = str(project["name"])
        client: GrafanaClient | None = None
        if not args.dry_run:
            url = project_url(project, config)
            token = project_token(project, config)
            client_key = (url, token)
            client = clients.get(client_key)
            if client is None:
                client = GrafanaClient(url, token)
                clients[client_key] = client
            if args.check_auth:
                client.check_auth()
                print(f"auth ok: {project_name} ({url})")
                continue

        for source_file, source_key, source_category, source_dashboard in dashboards:
            dashboard = prepare_dashboard(source_dashboard, source_file, source_key, source_category, project, config)
            folder_uid = dry_run_folder_label(project, source_category) if args.dry_run else client.ensure_dashboard_folder_uid(project, source_category)
            print(
                f"{'[dry-run] ' if args.dry_run else ''}{project_name}: "
                f"{source_key} -> title={dashboard.get('title')!r}, uid={dashboard.get('uid')!r}, "
                f"folder={folder_uid or 'general'}"
            )

            if args.dry_run:
                continue

            response = client.import_dashboard(dashboard, folder_uid, overwrite, f"Bulk import for {project_name}")
            url_path = response.get("url") or response.get("slug") or ""
            print(f"imported: {project_name} / {source_key} {url_path}")

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Import Grafana dashboards into multiple projects/folders.")
    parser.add_argument("--config", required=True, help="Path to projects JSON config.")
    parser.add_argument("--dashboards-dir", help="Directory with exported Grafana dashboard JSON files.")
    parser.add_argument("--pattern", help="Dashboard file glob, for example '*.json'.")
    parser.add_argument("--dashboard-glob", help="Dashboard file glob, for example 'Agents/*.json'.")
    parser.add_argument("--project", action="append", help="Import only this project name. Can be repeated.")
    parser.add_argument("--project-regex", help="Import projects with names matching this regular expression.")
    parser.add_argument("--summary", action="store_true", help="Print a short import summary before running.")
    parser.add_argument("--check-auth", action="store_true", help="Check Grafana auth for selected projects.")
    parser.add_argument("--dry-run", action="store_true", help="Show planned imports without calling Grafana.")
    overwrite_group = parser.add_mutually_exclusive_group()
    overwrite_group.add_argument("--overwrite", dest="overwrite", action="store_true", default=None)
    overwrite_group.add_argument("--no-overwrite", dest="overwrite", action="store_false")

    args = parser.parse_args()
    try:
        return run(args)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
