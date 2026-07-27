#!/usr/bin/env python3
"""
Bulk import Grafana dashboards into project/category folders.

Strict mode by design: any Grafana/API/config error stops the script immediately.
The script uses only the Python standard library.
"""

from __future__ import annotations

import argparse
import base64
import copy
import datetime as dt
import hashlib
import json
import os
import re
import socket
import ssl
import sys
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen


INTERNAL_DATASOURCE_UIDS = {"grafana", "-- Grafana --"}
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
VERSION = "2.0.0"


class ConfigError(ValueError):
    """Invalid importer configuration or command-line input."""


class GrafanaAPIError(RuntimeError):
    """Grafana returned an HTTP error."""

    def __init__(self, status: int, reason: str, body: str):
        self.status = status
        detail = body.strip()
        try:
            parsed = json.loads(detail)
            if isinstance(parsed, dict):
                detail = str(parsed.get("message") or parsed.get("error") or detail)
        except json.JSONDecodeError:
            pass
        super().__init__(f"Grafana API error {status} {reason}: {detail or 'empty response'}")


def load_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"File not found: {path}") from exc
    except PermissionError as exc:
        raise ConfigError(f"Cannot read file: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {path} at line {exc.lineno}, column {exc.colno}: {exc.msg}") from exc


def resolve_secret(value: str | None, base_dir: Path | None = None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError("Secret reference must be a string")
    if value.startswith("env:"):
        env_name = value[4:]
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name):
            raise ConfigError(f"Invalid environment variable name: {env_name!r}")
        env_value = os.getenv(env_name)
        if not env_value:
            raise ConfigError(f"Environment variable {env_name!r} is not set or empty")
        return env_value
    if value.startswith("file:"):
        secret_path = Path(value[5:]).expanduser()
        if not secret_path.is_absolute() and base_dir:
            secret_path = base_dir / secret_path
        try:
            secret = secret_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ConfigError(f"Cannot read secret file {secret_path}: {exc}") from exc
        if not secret:
            raise ConfigError(f"Secret file is empty: {secret_path}")
        return secret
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


def stable_folder_uid(parent_uid: str | None, title: str) -> str:
    source = f"{parent_uid or 'root'}:{title}"
    digest = hashlib.sha1(source.encode("utf-8")).hexdigest()[:8]
    return f"{slugify(title, 31)}-{digest}"[:40]


def parse_key_value(value: str, option: str) -> tuple[str, str]:
    if "=" not in value:
        raise ConfigError(f"{option} expects NAME=VALUE, got {value!r}")
    key, item_value = value.split("=", 1)
    key = key.strip()
    if not key:
        raise ConfigError(f"{option} name cannot be empty")
    return key, item_value


def merged_value(project: dict[str, Any], config: dict[str, Any], key: str, default: Any = None) -> Any:
    return project[key] if key in project else config.get(key, default)


def validate_config(config: Any, config_path: Path) -> list[str]:
    if not isinstance(config, dict):
        raise ConfigError(f"Config root must be a JSON object: {config_path}")

    projects = config.get("projects")
    if not isinstance(projects, list) or not projects:
        raise ConfigError("Config must contain a non-empty 'projects' array")

    warnings: list[str] = []
    names: set[str] = set()
    for index, project in enumerate(projects, start=1):
        label = f"projects[{index - 1}]"
        if not isinstance(project, dict):
            raise ConfigError(f"{label} must be an object")
        name = project.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"{label}.name must be a non-empty string")
        if name in names:
            raise ConfigError(f"Duplicate project name: {name!r}")
        names.add(name)

        url = merged_value(project, config, "grafana_url")
        if url is not None:
            parsed_url = urlparse(str(url))
            if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
                raise ConfigError(f"Project {name!r} has invalid grafana_url: {url!r}")

        for mapping_key in ("variables", "datasource_uid_map", "headers"):
            mapping = merged_value(project, config, mapping_key, {})
            if not isinstance(mapping, dict):
                raise ConfigError(f"Project {name!r}: {mapping_key} must be an object")
        for list_key in ("tags",):
            items = project.get(list_key, [])
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                raise ConfigError(f"Project {name!r}: {list_key} must be an array of strings")

        timeout = merged_value(project, config, "timeout_seconds", 60)
        retries = merged_value(project, config, "retries", 2)
        backoff = merged_value(project, config, "retry_backoff_seconds", 1.0)
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ConfigError(f"Project {name!r}: timeout_seconds must be greater than 0")
        if not isinstance(retries, int) or retries < 0:
            raise ConfigError(f"Project {name!r}: retries must be an integer >= 0")
        if not isinstance(backoff, (int, float)) or backoff < 0:
            raise ConfigError(f"Project {name!r}: retry_backoff_seconds must be >= 0")

        ca_file = merged_value(project, config, "ca_file")
        insecure = bool(merged_value(project, config, "tls_insecure_skip_verify", False))
        if ca_file and insecure:
            raise ConfigError(f"Project {name!r}: ca_file and tls_insecure_skip_verify cannot be used together")

        token_ref = merged_value(project, config, "api_token")
        basic_username = merged_value(project, config, "basic_auth_username")
        basic_password = merged_value(project, config, "basic_auth_password")
        if token_ref and (basic_username or basic_password):
            raise ConfigError(f"Project {name!r}: configure either api_token or basic auth, not both")
        if bool(basic_username) != bool(basic_password):
            raise ConfigError(f"Project {name!r}: both basic_auth_username and basic_auth_password are required")
        if isinstance(token_ref, str) and token_ref and not token_ref.startswith(("env:", "file:")):
            warnings.append(
                f"Project {name!r}: api_token is inline; use env:VARIABLE or file:/run/secrets/... instead"
            )

    for key in ("exclude_globs", "tags"):
        value = config.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ConfigError(f"{key} must be an array of strings")
    return warnings


def walk_json(node: Any):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk_json(value)
    elif isinstance(node, list):
        for item in node:
            yield from walk_json(item)


def set_template_variable(dashboard: dict[str, Any], name: str, value: Any) -> bool:
    value_text = str(value)
    variables = dashboard.get("templating", {}).get("list", [])
    if not isinstance(variables, list):
        return False

    found = False
    for variable in variables:
        if not isinstance(variable, dict) or variable.get("name") != name:
            continue
        found = True

        if variable.get("type") in {"constant", "textbox", "custom"}:
            variable["query"] = value_text

        current = variable.get("current")
        if not isinstance(current, dict):
            current = {}
            variable["current"] = current
        current["selected"] = False
        current["text"] = value_text
        current["value"] = value_text
    return found


def remap_datasources(dashboard: dict[str, Any], project: dict[str, Any], global_config: dict[str, Any]) -> None:
    uid_map: dict[str, str] = {}
    uid_map.update(global_config.get("datasource_uid_map", {}))
    uid_map.update(project.get("datasource_uid_map", {}))

    default_datasource_uid = project.get("datasource_uid", global_config.get("datasource_uid"))

    for obj in walk_json(dashboard):
        datasource = obj.get("datasource")
        if isinstance(datasource, str):
            if datasource not in INTERNAL_DATASOURCE_UIDS and datasource in uid_map:
                obj["datasource"] = str(uid_map[datasource])
            continue
        if not isinstance(datasource, dict):
            continue

        old_uid = datasource.get("uid")
        old_name = datasource.get("name")
        datasource_type = datasource.get("type")
        if old_uid in INTERNAL_DATASOURCE_UIDS or datasource_type in {"datasource", "grafana"}:
            continue

        old_identifier = old_uid or old_name
        mapped_uid = uid_map.get(str(old_identifier)) if old_identifier else None
        if mapped_uid:
            datasource["uid"] = str(mapped_uid)
            datasource.pop("name", None)
        elif default_datasource_uid and datasource_type in {"grafana-postgresql-datasource", "postgres"}:
            datasource["uid"] = str(default_datasource_uid)
            datasource.pop("name", None)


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
    preserve_uids = project.get("preserve_uids", global_config.get("preserve_uids", False))
    if not preserve_uids or not dashboard.get("uid"):
        dashboard["uid"] = stable_uid(str(project["name"]), dashboard, source_key)

    if source_category and merged_value(project, global_config, "tag_from_local_folder", True):
        tags = dashboard.get("tags")
        if not isinstance(tags, list):
            tags = []
            dashboard["tags"] = tags
        if source_category not in tags:
            tags.append(source_category)

    configured_tags: list[str] = []
    configured_tags.extend(global_config.get("tags", []))
    configured_tags.extend(project.get("tags", []))
    if configured_tags:
        tags = dashboard.get("tags")
        if not isinstance(tags, list):
            tags = []
            dashboard["tags"] = tags
        for tag in configured_tags:
            if tag not in tags:
                tags.append(tag)

    title_prefix = merged_value(project, global_config, "title_prefix", "")
    title_suffix = merged_value(project, global_config, "title_suffix", "")
    if title_prefix or title_suffix:
        dashboard["title"] = f"{title_prefix}{dashboard.get('title', source_file.stem)}{title_suffix}"

    timezone = merged_value(project, global_config, "timezone")
    if timezone:
        dashboard["timezone"] = str(timezone)

    refresh = merged_value(project, global_config, "refresh")
    if refresh is not None:
        dashboard["refresh"] = str(refresh)

    domain_id = merged_value(project, global_config, "domain_id")
    if domain_id is not None:
        set_template_variable(dashboard, "domain_id", domain_id)

    variables: dict[str, Any] = {}
    variables.update(global_config.get("variables", {}))
    variables.update(project.get("variables", {}))
    for variable_name, variable_value in variables.items():
        set_template_variable(dashboard, variable_name, variable_value)

    remap_datasources(dashboard, project, global_config)
    return dashboard


class GrafanaClient:
    def __init__(
        self,
        url: str,
        authorization: str,
        *,
        org_id: int | str | None = None,
        headers: dict[str, Any] | None = None,
        timeout: float = 60,
        retries: int = 2,
        retry_backoff: float = 1.0,
        tls_insecure_skip_verify: bool = False,
        ca_file: str | None = None,
        user_agent: str = f"GrafanaDashboardImporter/{VERSION}",
    ):
        self.url = url.rstrip("/")
        self.timeout = float(timeout)
        self.retries = retries
        self.retry_backoff = float(retry_backoff)
        self.default_headers = {
            "Authorization": authorization,
            "Accept": "application/json",
            "User-Agent": user_agent,
        }
        if org_id is not None:
            self.default_headers["X-Grafana-Org-Id"] = str(org_id)
        for key, value in (headers or {}).items():
            if str(key).lower() == "authorization":
                raise ConfigError("Custom headers cannot override Authorization")
            self.default_headers[str(key)] = str(value)

        if tls_insecure_skip_verify:
            self.ssl_context = ssl._create_unverified_context()
        elif ca_file:
            self.ssl_context = ssl.create_default_context(cafile=str(ca_file))
        else:
            self.ssl_context = None

        self._folder_cache: dict[tuple[str | None, str], str] = {}

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        data = None
        headers = dict(self.default_headers)
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = Request(f"{self.url}{path}", data=data, headers=headers, method=method)
        for attempt in range(self.retries + 1):
            try:
                with urlopen(request, timeout=self.timeout, context=self.ssl_context) as response:
                    raw = response.read().decode("utf-8")
                    if not raw:
                        return {}
                    try:
                        return json.loads(raw)
                    except json.JSONDecodeError as exc:
                        raise RuntimeError(f"Grafana returned invalid JSON for {method} {path}") from exc
            except HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                if exc.code in RETRYABLE_HTTP_CODES and attempt < self.retries:
                    retry_after = exc.headers.get("Retry-After")
                    try:
                        delay = float(retry_after) if retry_after else self.retry_backoff * (2**attempt)
                    except ValueError:
                        delay = self.retry_backoff * (2**attempt)
                    time.sleep(max(0, delay))
                    continue
                raise GrafanaAPIError(exc.code, str(exc.reason), body) from exc
            except (URLError, TimeoutError, socket.timeout) as exc:
                if attempt < self.retries:
                    time.sleep(self.retry_backoff * (2**attempt))
                    continue
                reason = getattr(exc, "reason", exc)
                raise RuntimeError(f"Cannot reach Grafana at {self.url}: {reason}") from exc
        raise RuntimeError("Grafana request failed after retries")

    def check_auth(self) -> dict[str, Any]:
        response = self.request("GET", "/api/org/")
        if not isinstance(response, dict):
            raise RuntimeError("Unexpected response from Grafana authentication check")
        return response

    def check_datasource(self, uid: str) -> dict[str, Any]:
        response = self.request("GET", f"/api/datasources/uid/{quote(uid, safe='')}")
        if not isinstance(response, dict):
            raise RuntimeError(f"Unexpected response while checking datasource {uid!r}")
        return response

    def get_dashboard(self, uid: str) -> dict[str, Any] | None:
        try:
            response = self.request("GET", f"/api/dashboards/uid/{quote(uid, safe='')}")
        except GrafanaAPIError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(response, dict):
            raise RuntimeError(f"Unexpected response while reading dashboard {uid!r}")
        return response

    def get_folder_uid(self, uid: str) -> str | None:
        try:
            folder = self.request("GET", f"/api/folders/{quote(uid, safe='')}")
        except GrafanaAPIError as exc:
            if exc.status == 404:
                return None
            raise
        if isinstance(folder, dict) and folder.get("uid"):
            return str(folder["uid"])
        return None

    def find_folder_uid(self, title: str, parent_uid: str | None = None) -> str | None:
        cached = self._folder_cache.get((parent_uid, title))
        if cached:
            return cached
        query = urlencode({"query": title, "limit": 1000})
        folders = self.request("GET", f"/api/folders?{query}")
        if not isinstance(folders, list):
            raise RuntimeError("Unexpected response while listing Grafana folders")
        for folder in folders:
            if not isinstance(folder, dict) or folder.get("title") != title:
                continue
            folder_parent_uid = folder.get("parentUid")
            if parent_uid is not None and folder_parent_uid != parent_uid:
                continue
            if parent_uid is None and folder_parent_uid:
                continue
            uid = folder.get("uid")
            if uid:
                self._folder_cache[(parent_uid, title)] = str(uid)
                return str(uid)
        return None

    def ensure_folder_uid(
        self,
        title: str | None,
        uid: str | None = None,
        parent_uid: str | None = None,
        create: bool = True,
    ) -> str | None:
        if not title:
            return None

        title = str(title)
        cached = self._folder_cache.get((parent_uid, title))
        if cached:
            return cached
        if uid:
            existing_by_uid = self.get_folder_uid(uid)
            if existing_by_uid:
                self._folder_cache[(parent_uid, title)] = existing_by_uid
                return existing_by_uid

        existing_uid = self.find_folder_uid(title, parent_uid)
        if existing_uid:
            return existing_uid
        if not create:
            raise ConfigError(f"Grafana folder does not exist and folder creation is disabled: {title!r}")

        payload: dict[str, Any] = {"title": title, "uid": uid or stable_folder_uid(parent_uid, title)}
        if parent_uid:
            payload["parentUid"] = parent_uid
        response = self.request("POST", "/api/folders", payload)
        created_uid = response.get("uid") if isinstance(response, dict) else None
        if not created_uid:
            raise RuntimeError(f"Grafana did not return a UID for folder {title!r}")
        self._folder_cache[(parent_uid, title)] = str(created_uid)
        return str(created_uid)

    def ensure_project_folder_uid(self, project: dict[str, Any], config: dict[str, Any]) -> str | None:
        folder_uid = merged_value(project, config, "folder_uid")
        folder_title = merged_value(project, config, "folder") or merged_value(project, config, "folder_title")
        create = bool(merged_value(project, config, "create_folders", True))
        if folder_uid and not folder_title:
            existing = self.get_folder_uid(str(folder_uid))
            if existing:
                return existing
            raise ConfigError(f"Configured folder_uid does not exist: {folder_uid!r}")
        if not folder_title:
            return None
        new_folder_uid = merged_value(project, config, "new_folder_uid")
        return self.ensure_folder_uid(
            str(folder_title),
            str(new_folder_uid or folder_uid or stable_folder_uid(None, str(folder_title))),
            create=create,
        )

    def ensure_dashboard_folder_uid(
        self,
        project: dict[str, Any],
        config: dict[str, Any],
        source_category: str | None,
    ) -> str | None:
        parent_uid = self.ensure_project_folder_uid(project, config)
        if not source_category or merged_value(project, config, "folder_from_local_folder", True) is False:
            return parent_uid

        create = bool(merged_value(project, config, "create_folders", True))
        for part in source_category.split("/"):
            parent_uid = self.ensure_folder_uid(
                part,
                stable_folder_uid(parent_uid, part),
                parent_uid,
                create=create,
            )
        return parent_uid

    def import_dashboard(
        self,
        dashboard: dict[str, Any],
        folder_uid: str | None,
        overwrite: bool,
        message: str,
    ) -> Any:
        payload: dict[str, Any] = {
            "dashboard": dashboard,
            "overwrite": overwrite,
            "message": message,
        }
        if folder_uid:
            payload["folderUid"] = folder_uid
        return self.request("POST", "/api/dashboards/db", payload)


def dashboard_files(
    dashboards_dir: Path,
    pattern: str,
    exclude_patterns: list[str] | None = None,
) -> list[tuple[Path, str, str | None]]:
    if not dashboards_dir.is_dir():
        raise ConfigError(f"Dashboard directory does not exist: {dashboards_dir}")
    try:
        files = [path for path in dashboards_dir.glob(pattern) if path.is_file() and path.suffix.lower() == ".json"]
    except (ValueError, OSError) as exc:
        raise ConfigError(f"Invalid dashboard glob {pattern!r}: {exc}") from exc
    result: list[tuple[Path, str, str | None]] = []
    for path in sorted(files):
        relative_path = path.relative_to(dashboards_dir)
        source_key = relative_path.as_posix()
        if any(relative_path.match(exclude) for exclude in (exclude_patterns or [])):
            continue
        category = None if len(relative_path.parts) == 1 else "/".join(relative_path.parts[:-1])
        result.append((path, source_key, category))
    return result


def is_grafana_dashboard(payload: Any) -> bool:
    return isinstance(payload, dict) and isinstance(payload.get("panels"), list) and "title" in payload


def unwrap_dashboard(payload: Any) -> dict[str, Any] | None:
    if is_grafana_dashboard(payload):
        return payload
    if isinstance(payload, dict) and is_grafana_dashboard(payload.get("dashboard")):
        return payload["dashboard"]
    return None


def project_url(project: dict[str, Any], config: dict[str, Any]) -> str:
    url = project.get("grafana_url", config.get("grafana_url"))
    if not url:
        raise ConfigError(f"Project {project.get('name')!r} does not have grafana_url")
    return str(url)


def project_authorization(project: dict[str, Any], config: dict[str, Any], config_dir: Path) -> str:
    token_ref = merged_value(project, config, "api_token")
    if token_ref:
        token = resolve_secret(token_ref, config_dir)
        return f"Bearer {token}"

    username_ref = merged_value(project, config, "basic_auth_username")
    password_ref = merged_value(project, config, "basic_auth_password")
    if username_ref and password_ref:
        username = resolve_secret(str(username_ref), config_dir)
        password = resolve_secret(str(password_ref), config_dir)
        encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        return f"Basic {encoded}"

    raise ConfigError(
        f"Project {project.get('name')!r} does not have api_token or basic authentication configured"
    )


def filter_projects(projects: list[dict[str, Any]], names: list[str] | None, regex: str | None) -> list[dict[str, Any]]:
    selected = [project for project in projects if project.get("enabled", True) is not False]
    if names:
        requested = set(names)
        selected = [project for project in selected if str(project.get("name")) in requested]
        found = {str(project.get("name")) for project in selected}
        missing = sorted(requested - found)
        if missing:
            raise ConfigError(f"Enabled project(s) not found: {', '.join(missing)}")

    if regex:
        try:
            pattern = re.compile(regex)
        except re.error as exc:
            raise ConfigError(f"Invalid --project-regex: {exc}") from exc
        selected = [project for project in selected if pattern.search(str(project.get("name", "")))]

    if not selected:
        raise ConfigError("Project filter matched 0 enabled projects")
    return selected


def dry_run_folder_label(
    project: dict[str, Any],
    config: dict[str, Any],
    source_category: str | None,
) -> str:
    project_folder = (
        merged_value(project, config, "folder")
        or merged_value(project, config, "folder_uid")
        or "general"
    )
    if source_category and merged_value(project, config, "folder_from_local_folder", True) is not False:
        return f"{project_folder}/{source_category}"
    return str(project_folder)


def print_summary(
    projects: list[dict[str, Any]],
    dashboards: list[tuple[Path, str, str | None, dict[str, Any]]],
    config: dict[str, Any],
) -> None:
    categories = sorted({category or "root" for _, _, category, _ in dashboards})
    print("Plan summary")
    print(f"projects: {len(projects)}")
    print(f"dashboards: {len(dashboards)}")
    print(f"total imports: {len(projects) * len(dashboards)}")
    print(f"categories: {', '.join(categories)}")
    print("project list:")
    for project in projects:
        folder = merged_value(project, config, "folder") or merged_value(project, config, "folder_uid") or "general"
        print(f"- {project['name']} -> folder={folder}")


def load_dashboards(
    config_path: Path,
    config: dict[str, Any],
    args: argparse.Namespace,
) -> list[tuple[Path, str, str | None, dict[str, Any]]]:
    if args.dashboards_dir:
        dashboards_dir = Path(args.dashboards_dir).expanduser().resolve()
    else:
        configured_dashboards_dir = Path(config.get("dashboards_dir") or ".").expanduser()
        dashboards_dir = (
            configured_dashboards_dir.resolve()
            if configured_dashboards_dir.is_absolute()
            else (config_path.parent / configured_dashboards_dir).resolve()
        )

    pattern = args.dashboard_glob or args.pattern or config.get("dashboard_glob") or "**/*.json"
    excludes = list(config.get("exclude_globs", []))
    excludes.extend(args.exclude_dashboard_glob or [])
    sources = dashboard_files(dashboards_dir, pattern, excludes)
    if not sources:
        raise ConfigError(f"No dashboard JSON files found in {dashboards_dir} with pattern {pattern!r}")

    dashboards: list[tuple[Path, str, str | None, dict[str, Any]]] = []
    for source, source_key, source_category in sources:
        payload = load_json(source)
        dashboard = unwrap_dashboard(payload)
        if dashboard:
            dashboards.append((source, source_key, source_category, dashboard))
        else:
            print(f"skip non-dashboard JSON: {source_key}", file=sys.stderr)

    if not dashboards:
        raise ConfigError("No Grafana dashboard JSON files found")
    return dashboards


def apply_cli_overrides(
    projects: list[dict[str, Any]],
    args: argparse.Namespace,
) -> list[dict[str, Any]]:
    projects = copy.deepcopy(projects)
    direct_overrides = {
        "grafana_url": args.grafana_url,
        "org_id": args.org_id,
        "folder": args.folder,
        "folder_uid": args.folder_uid,
        "new_folder_uid": args.new_folder_uid,
        "domain_id": args.domain_id,
        "datasource_uid": args.datasource_uid,
        "timezone": args.timezone,
        "refresh": args.refresh,
        "title_prefix": args.title_prefix,
        "title_suffix": args.title_suffix,
        "timeout_seconds": args.timeout,
        "retries": args.retries,
        "retry_backoff_seconds": args.retry_backoff,
        "ca_file": args.ca_file,
        "overwrite": args.overwrite,
        "preserve_uids": args.preserve_uids,
        "create_folders": args.create_folders,
        "folder_from_local_folder": args.folder_from_local_folder,
        "tag_from_local_folder": args.tag_from_local_folder,
        "tls_insecure_skip_verify": args.tls_insecure_skip_verify,
    }

    variables = dict(parse_key_value(item, "--variable") for item in (args.variable or []))
    datasource_map = dict(parse_key_value(item, "--datasource-map") for item in (args.datasource_map or []))
    headers = dict(parse_key_value(item, "--header") for item in (args.header or []))

    for project in projects:
        for key, value in direct_overrides.items():
            if value is not None:
                project[key] = value
        if args.token_env:
            project["api_token"] = f"env:{args.token_env}"
            project.pop("basic_auth_username", None)
            project.pop("basic_auth_password", None)
        if variables:
            project.setdefault("variables", {}).update(variables)
        if datasource_map:
            project.setdefault("datasource_uid_map", {}).update(datasource_map)
        if headers:
            project.setdefault("headers", {}).update(headers)
        if args.tag:
            project.setdefault("tags", []).extend(args.tag)
    return projects


def project_client(
    project: dict[str, Any],
    config: dict[str, Any],
    config_path: Path,
) -> GrafanaClient:
    ca_file = merged_value(project, config, "ca_file")
    if ca_file:
        ca_path = Path(str(ca_file)).expanduser()
        if not ca_path.is_absolute():
            ca_path = config_path.parent / ca_path
        ca_file = str(ca_path.resolve())
    headers: dict[str, Any] = {}
    headers.update(config.get("headers", {}))
    headers.update(project.get("headers", {}))
    return GrafanaClient(
        project_url(project, config),
        project_authorization(project, config, config_path.parent),
        org_id=merged_value(project, config, "org_id"),
        headers=headers,
        timeout=float(merged_value(project, config, "timeout_seconds", 60)),
        retries=int(merged_value(project, config, "retries", 2)),
        retry_backoff=float(merged_value(project, config, "retry_backoff_seconds", 1.0)),
        tls_insecure_skip_verify=bool(merged_value(project, config, "tls_insecure_skip_verify", False)),
        ca_file=ca_file,
        user_agent=str(merged_value(project, config, "user_agent", f"GrafanaDashboardImporter/{VERSION}")),
    )


def project_datasource_uids(project: dict[str, Any], config: dict[str, Any]) -> list[str]:
    uids: set[str] = set()
    default_uid = merged_value(project, config, "datasource_uid")
    if default_uid:
        uids.add(str(default_uid))
    uid_map: dict[str, Any] = {}
    uid_map.update(config.get("datasource_uid_map", {}))
    uid_map.update(project.get("datasource_uid_map", {}))
    uids.update(str(value) for value in uid_map.values() if value)
    return sorted(uids)


def export_dashboard(output_dir: Path, project_name: str, source_key: str, dashboard: dict[str, Any]) -> Path:
    project_dir = (output_dir / slugify(project_name, 50)).resolve()
    destination = (project_dir / source_key).resolve()
    try:
        destination.relative_to(project_dir)
    except ValueError as exc:
        raise ConfigError(f"Unsafe dashboard export path: {source_key!r}") from exc
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(dashboard, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return destination


def write_report(path: str | None, report: dict[str, Any]) -> None:
    if not path:
        return
    destination = Path(path).expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def confirm_live_import(projects: int, dashboards: int, assume_yes: bool) -> None:
    if assume_yes:
        return
    if not sys.stdin.isatty():
        raise ConfigError("Live import requires --yes in a non-interactive shell")
    answer = input(f"Import {dashboards} dashboard(s) into {projects} project(s)? [y/N] ").strip().lower()
    if answer not in {"y", "yes"}:
        raise ConfigError("Import cancelled")


def run(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser().resolve()
    config = load_json(config_path)
    warnings = validate_config(config, config_path)
    projects = filter_projects(config["projects"], args.project, args.project_regex)
    projects = apply_cli_overrides(projects, args)
    effective_config = copy.deepcopy(config)
    effective_config["projects"] = projects
    warnings.extend(validate_config(effective_config, config_path))
    for warning in dict.fromkeys(warnings):
        print(f"warning: {warning}", file=sys.stderr)

    if args.list_projects:
        for project in config["projects"]:
            state = "enabled" if project.get("enabled", True) is not False else "disabled"
            print(f"{project['name']}\t{state}")
        return 0

    clients: dict[str, GrafanaClient] = {}
    if args.check_auth or args.check_datasources:
        for project in projects:
            project_name = str(project["name"])
            client = project_client(project, config, config_path)
            clients[project_name] = client
            org = client.check_auth()
            print(
                f"auth ok: {project_name} -> {project_url(project, config)} "
                f"(org={org.get('name') or org.get('id') or 'current'})"
            )
            if args.check_datasources:
                for uid in project_datasource_uids(project, config):
                    datasource = client.check_datasource(uid)
                    print(f"datasource ok: {project_name} -> {datasource.get('name') or uid} ({uid})")
        return 0

    dashboards = load_dashboards(config_path, config, args)
    if args.summary or args.summary_only or (not args.dry_run and not args.validate):
        print_summary(projects, dashboards, config)
    if args.summary_only:
        return 0

    prepared: list[tuple[dict[str, Any], Path, str, str | None, dict[str, Any]]] = []
    for project in projects:
        seen_uids: set[str] = set()
        for source_file, source_key, source_category, source_dashboard in dashboards:
            dashboard = prepare_dashboard(
                source_dashboard,
                source_file,
                source_key,
                source_category,
                project,
                config,
            )
            uid = str(dashboard.get("uid") or "")
            if not uid:
                raise ConfigError(f"Prepared dashboard has no UID: {project['name']} / {source_key}")
            if uid in seen_uids:
                raise ConfigError(f"Duplicate prepared dashboard UID for {project['name']}: {uid}")
            seen_uids.add(uid)
            prepared.append((project, source_file, source_key, source_category, dashboard))

    if args.export_dir:
        output_dir = Path(args.export_dir).expanduser().resolve()
        for project, _, source_key, _, dashboard in prepared:
            export_dashboard(output_dir, str(project["name"]), source_key, dashboard)
        print(f"exported {len(prepared)} prepared dashboard(s) to {output_dir}")

    if args.validate:
        print(f"validation ok: {len(projects)} project(s), {len(dashboards)} dashboard(s)")
        return 0

    if args.verify_imported:
        verified = 0
        for project in projects:
            project_name = str(project["name"])
            client = project_client(project, config, config_path)
            client.check_auth()
            for prepared_project, _, source_key, _, expected in prepared:
                if prepared_project is not project:
                    continue
                uid = str(expected["uid"])
                response = client.get_dashboard(uid)
                if response is None:
                    raise ConfigError(f"Imported dashboard not found: {project_name} / {source_key} ({uid})")
                actual = response.get("dashboard")
                if not isinstance(actual, dict):
                    raise RuntimeError(f"Grafana returned no dashboard model for UID {uid}")
                if actual.get("uid") != uid or actual.get("title") != expected.get("title"):
                    raise RuntimeError(
                        f"Imported dashboard differs from plan: {project_name} / {source_key} ({uid})"
                    )
                verified += 1
                if not args.quiet:
                    print(f"[{verified}/{len(prepared)}] verified: {project_name} / {source_key}")
        print(f"verification ok: {verified} imported dashboard(s)")
        return 0

    if not args.dry_run:
        confirm_live_import(len(projects), len(dashboards), args.yes)
        for project in projects:
            project_name = str(project["name"])
            client = project_client(project, config, config_path)
            clients[project_name] = client
            org = client.check_auth()
            if not args.quiet:
                print(f"preflight ok: {project_name} (org={org.get('name') or org.get('id') or 'current'})")
            if args.preflight_datasources:
                for uid in project_datasource_uids(project, config):
                    client.check_datasource(uid)

    started_at = dt.datetime.now(dt.timezone.utc)
    report: dict[str, Any] = {
        "version": VERSION,
        "started_at": started_at.isoformat(),
        "dry_run": args.dry_run,
        "projects": [str(project["name"]) for project in projects],
        "dashboard_count": len(dashboards),
        "total": len(prepared),
        "succeeded": 0,
        "planned": 0,
        "failed": 0,
        "results": [],
    }

    for index, (project, _, source_key, source_category, dashboard) in enumerate(prepared, start=1):
        project_name = str(project["name"])
        folder_label = dry_run_folder_label(project, config, source_category)
        result = {
            "project": project_name,
            "source": source_key,
            "title": dashboard.get("title"),
            "uid": dashboard.get("uid"),
            "folder": folder_label,
        }
        try:
            if args.dry_run:
                result["status"] = "planned"
                report["planned"] += 1
                if not args.quiet:
                    print(
                        f"[{index}/{len(prepared)}] planned: {project_name} / {source_key} "
                        f"-> {folder_label} (uid={dashboard.get('uid')})"
                    )
            else:
                client = clients[project_name]
                folder_uid = client.ensure_dashboard_folder_uid(project, config, source_category)
                overwrite = bool(merged_value(project, config, "overwrite", True))
                message = args.message or str(
                    merged_value(project, config, "message", f"Dashboard import for {project_name}")
                )
                response = client.import_dashboard(dashboard, folder_uid, overwrite, message)
                result["status"] = "imported"
                result["folder_uid"] = folder_uid
                result["url"] = response.get("url") if isinstance(response, dict) else None
                report["succeeded"] += 1
                if not args.quiet:
                    print(
                        f"[{index}/{len(prepared)}] imported: {project_name} / {source_key} "
                        f"{result.get('url') or ''}".rstrip()
                    )
        except Exception as exc:
            result["status"] = "failed"
            result["error"] = str(exc)
            report["failed"] += 1
            print(f"[{index}/{len(prepared)}] failed: {project_name} / {source_key}: {exc}", file=sys.stderr)
            report["results"].append(result)
            report["finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
            write_report(args.report, report)
            if not args.continue_on_error:
                raise
            continue
        report["results"].append(result)

    report["finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    write_report(args.report, report)
    if not args.quiet:
        if args.dry_run:
            print(f"dry-run complete: {report['planned']} planned, {report['failed']} failed")
        else:
            print(f"import complete: {report['succeeded']} imported, {report['failed']} failed")
        if args.report:
            print(f"report: {Path(args.report).expanduser().resolve()}")
    return 1 if report["failed"] else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safely validate, transform, and import Grafana dashboards into one or more projects.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--config", required=True, help="Path to the JSON project config.")

    selection = parser.add_argument_group("dashboard and project selection")
    selection.add_argument("--dashboards-dir", help="Directory containing dashboard JSON files.")
    selection.add_argument("--dashboard-glob", help="Include glob, for example 'calls/*.json'.")
    selection.add_argument("--pattern", help="Deprecated alias for --dashboard-glob.")
    selection.add_argument(
        "--exclude-dashboard-glob",
        action="append",
        help="Exclude glob; repeat for multiple patterns.",
    )
    selection.add_argument("--project", action="append", help="Exact project name; repeat to select several.")
    selection.add_argument("--project-regex", help="Regular expression selecting project names.")

    modes = parser.add_argument_group("safe modes and output")
    modes.add_argument("--list-projects", action="store_true", help="List configured projects and exit.")
    modes.add_argument("--validate", action="store_true", help="Validate config and dashboards without network calls.")
    modes.add_argument("--check-auth", action="store_true", help="Verify Grafana authentication and exit.")
    modes.add_argument(
        "--check-datasources",
        action="store_true",
        help="Verify authentication and configured target datasources, then exit.",
    )
    modes.add_argument(
        "--verify-imported",
        action="store_true",
        help="Verify every planned dashboard currently exists in Grafana with the expected UID and title.",
    )
    modes.add_argument("--dry-run", action="store_true", help="Print the complete import plan without API writes.")
    modes.add_argument("--summary", action="store_true", help="Print a plan summary before processing.")
    modes.add_argument("--summary-only", action="store_true", help="Print a plan summary and exit.")
    modes.add_argument("--export-dir", help="Write transformed dashboard JSON files to this directory.")
    modes.add_argument("--report", help="Write a machine-readable JSON run report.")
    modes.add_argument("--quiet", action="store_true", help="Suppress per-dashboard success output.")

    overrides = parser.add_argument_group("project overrides")
    overrides.add_argument("--grafana-url", help="Override Grafana URL for all selected projects.")
    overrides.add_argument("--token-env", help="Environment variable containing the service account token.")
    overrides.add_argument("--org-id", help="Set X-Grafana-Org-Id.")
    overrides.add_argument("--folder", help="Override the root destination folder title.")
    overrides.add_argument("--folder-uid", help="Use an existing root destination folder UID.")
    overrides.add_argument("--new-folder-uid", help="UID to use if the root folder must be created.")
    overrides.add_argument("--domain-id", help="Override the domain_id template variable.")
    overrides.add_argument("--variable", action="append", metavar="NAME=VALUE", help="Set a dashboard variable.")
    overrides.add_argument("--datasource-uid", help="Default target PostgreSQL datasource UID.")
    overrides.add_argument(
        "--datasource-map",
        action="append",
        metavar="OLD=NEW",
        help="Map a source datasource UID/name to a target UID.",
    )
    overrides.add_argument("--tag", action="append", help="Add a dashboard tag; repeat as needed.")
    overrides.add_argument("--timezone", help="Override dashboard timezone.")
    overrides.add_argument("--refresh", help="Override dashboard refresh interval, for example 30s.")
    overrides.add_argument("--title-prefix", help="Prefix every imported dashboard title.")
    overrides.add_argument("--title-suffix", help="Suffix every imported dashboard title.")
    overrides.add_argument("--message", help="Grafana dashboard save message.")
    overrides.add_argument("--header", action="append", metavar="NAME=VALUE", help="Add a custom HTTP header.")

    behavior = parser.add_argument_group("import behavior")
    overwrite = behavior.add_mutually_exclusive_group()
    overwrite.add_argument("--overwrite", dest="overwrite", action="store_true", default=None)
    overwrite.add_argument("--no-overwrite", dest="overwrite", action="store_false")
    preserve = behavior.add_mutually_exclusive_group()
    preserve.add_argument("--preserve-uids", dest="preserve_uids", action="store_true", default=None)
    preserve.add_argument("--regenerate-uids", dest="preserve_uids", action="store_false")
    folders = behavior.add_mutually_exclusive_group()
    folders.add_argument("--create-folders", dest="create_folders", action="store_true", default=None)
    folders.add_argument("--no-create-folders", dest="create_folders", action="store_false")
    local_folders = behavior.add_mutually_exclusive_group()
    local_folders.add_argument(
        "--folder-from-local-folder",
        dest="folder_from_local_folder",
        action="store_true",
        default=None,
    )
    local_folders.add_argument(
        "--no-folder-from-local-folder",
        dest="folder_from_local_folder",
        action="store_false",
    )
    local_tags = behavior.add_mutually_exclusive_group()
    local_tags.add_argument(
        "--tag-from-local-folder",
        dest="tag_from_local_folder",
        action="store_true",
        default=None,
    )
    local_tags.add_argument("--no-tag-from-local-folder", dest="tag_from_local_folder", action="store_false")
    behavior.add_argument(
        "--continue-on-error",
        action="store_true",
        help="Process remaining dashboards after an import failure.",
    )
    behavior.add_argument(
        "--no-preflight-datasources",
        dest="preflight_datasources",
        action="store_false",
        default=True,
        help="Skip datasource existence checks before a live import.",
    )
    behavior.add_argument("--yes", action="store_true", help="Confirm live import; required in CI/non-interactive use.")

    network = parser.add_argument_group("network and TLS")
    network.add_argument("--timeout", type=float, help="HTTP request timeout in seconds.")
    network.add_argument("--retries", type=int, help="Retries for timeouts, 429, and 5xx responses.")
    network.add_argument("--retry-backoff", type=float, help="Initial exponential retry delay in seconds.")
    network.add_argument("--ca-file", help="Custom CA certificate bundle.")
    tls = network.add_mutually_exclusive_group()
    tls.add_argument(
        "--tls-insecure-skip-verify",
        dest="tls_insecure_skip_verify",
        action="store_true",
        default=None,
        help="Disable TLS certificate verification (not recommended).",
    )
    tls.add_argument("--verify-tls", dest="tls_insecure_skip_verify", action="store_false")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return run(args)
    except KeyboardInterrupt:
        print("error: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
