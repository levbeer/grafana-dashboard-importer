from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "import_grafana_dashboards",
    ROOT / "py" / "import_grafana_dashboards.py",
)
assert SPEC and SPEC.loader
importer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(importer)


class ImporterTests(unittest.TestCase):
    def test_stable_uid_is_repeatable_and_grafana_safe(self):
        dashboard = {"title": "Calls / Overview", "uid": "source"}
        first = importer.stable_uid("Demo Project", dashboard, "Calls/Overview.json")
        second = importer.stable_uid("Demo Project", dashboard, "Calls/Overview.json")
        self.assertEqual(first, second)
        self.assertLessEqual(len(first), 40)
        self.assertRegex(first, r"^[a-z0-9_-]+$")

    def test_prepare_dashboard_applies_project_settings(self):
        source = {
            "id": 123,
            "uid": "source-uid",
            "title": "Overview",
            "version": 9,
            "tags": ["existing"],
            "panels": [
                {
                    "datasource": {
                        "type": "grafana-postgresql-datasource",
                        "uid": "old-postgres",
                    }
                },
                {"datasource": {"type": "grafana", "uid": "grafana"}},
            ],
            "templating": {
                "list": [
                    {
                        "name": "domain_id",
                        "type": "constant",
                        "query": "old",
                        "current": {"value": "old", "text": "old"},
                    },
                    {
                        "name": "token",
                        "type": "constant",
                        "query": "secret",
                        "current": {"value": "secret", "text": "secret"},
                    },
                ]
            },
        }
        project = {
            "name": "Demo",
            "domain_id": 42,
            "datasource_uid": "target-postgres",
            "timezone": "Europe/Kyiv",
            "refresh": "30s",
            "title_prefix": "[Managed] ",
            "variables": {"token": ""},
            "tags": ["project"],
        }
        config = {"tag_from_local_folder": True, "tags": ["managed"]}
        result = importer.prepare_dashboard(
            source,
            Path("Calls/Overview.json"),
            "Calls/Overview.json",
            "Calls",
            project,
            config,
        )

        self.assertIsNone(result["id"])
        self.assertEqual(result["version"], 0)
        self.assertNotEqual(result["uid"], "source-uid")
        self.assertEqual(result["title"], "[Managed] Overview")
        self.assertEqual(result["timezone"], "Europe/Kyiv")
        self.assertEqual(result["refresh"], "30s")
        self.assertEqual(result["panels"][0]["datasource"]["uid"], "target-postgres")
        self.assertEqual(result["panels"][1]["datasource"]["uid"], "grafana")
        self.assertEqual(result["templating"]["list"][0]["current"]["value"], "42")
        self.assertEqual(result["templating"]["list"][1]["query"], "")
        self.assertEqual(result["tags"], ["existing", "Calls", "managed", "project"])
        self.assertEqual(source["id"], 123, "source dashboard must not be mutated")

    def test_datasource_map_supports_name_and_legacy_string(self):
        dashboard = {
            "panels": [
                {"datasource": {"type": "custom", "name": "Source Name"}},
                {"datasource": "legacy-source"},
            ]
        }
        importer.remap_datasources(
            dashboard,
            {"datasource_uid_map": {"Source Name": "target-a", "legacy-source": "target-b"}},
            {},
        )
        self.assertEqual(dashboard["panels"][0]["datasource"]["uid"], "target-a")
        self.assertNotIn("name", dashboard["panels"][0]["datasource"])
        self.assertEqual(dashboard["panels"][1]["datasource"], "target-b")

    def test_dashboard_files_support_nested_categories_and_excludes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "Calls" / "Nested").mkdir(parents=True)
            (root / "Calls" / "Nested" / "keep.json").write_text("{}", encoding="utf-8")
            (root / "Calls" / "Nested" / "skip.backup.json").write_text("{}", encoding="utf-8")
            files = importer.dashboard_files(root, "**/*.json", ["**/*.backup.json"])
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0][1], "Calls/Nested/keep.json")
        self.assertEqual(files[0][2], "Calls/Nested")

    def test_unwrap_dashboard_export(self):
        dashboard = {"title": "Wrapped", "panels": []}
        self.assertEqual(importer.unwrap_dashboard({"dashboard": dashboard, "meta": {}}), dashboard)

    def test_resolve_secret_from_environment_and_file(self):
        with mock.patch.dict(os.environ, {"TEST_GRAFANA_TOKEN": "from-env"}):
            self.assertEqual(importer.resolve_secret("env:TEST_GRAFANA_TOKEN"), "from-env")
        with tempfile.TemporaryDirectory() as temporary:
            secret_file = Path(temporary) / "token"
            secret_file.write_text("from-file\n", encoding="utf-8")
            self.assertEqual(importer.resolve_secret("file:token", Path(temporary)), "from-file")

    def test_validate_config_rejects_duplicate_projects(self):
        config = {"projects": [{"name": "Same"}, {"name": "Same"}]}
        with self.assertRaisesRegex(importer.ConfigError, "Duplicate project"):
            importer.validate_config(config, Path("config.json"))

    @mock.patch.object(importer.time, "sleep")
    @mock.patch.object(importer, "urlopen")
    def test_client_retries_retryable_http_error(self, urlopen_mock, _sleep_mock):
        error = HTTPError(
            "https://grafana.example/api/org/",
            503,
            "Unavailable",
            {},
            io.BytesIO(b'{"message":"try again"}'),
        )
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({"id": 1}).encode()
        urlopen_mock.side_effect = [error, response]
        client = importer.GrafanaClient(
            "https://grafana.example",
            "Bearer test",
            retries=1,
            retry_backoff=0,
        )
        self.assertEqual(client.check_auth(), {"id": 1})
        self.assertEqual(urlopen_mock.call_count, 2)


if __name__ == "__main__":
    unittest.main()
