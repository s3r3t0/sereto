import json

import pytest

from sereto.cli.config import edit_config
from sereto.config import Config
from sereto.exceptions import SeretoPathError, SeretoValueError
from sereto.models.settings import Settings
from sereto.project import Project


@pytest.fixture
def project(tmp_path):
    settings = Settings(projects_path=tmp_path, templates_path=tmp_path)
    return Project(_settings=settings, _project_path=tmp_path)


@pytest.fixture
def repaired_config():
    return {
        "sereto_version": "0.9.0",
        "version_configs": {"v1.0": {"id": "PRJ", "name": "Repaired", "version_description": "Initial"}},
    }


@pytest.mark.parametrize("existing", ["malformed", "bad_schema", "missing_target"])
def test_interactive_edit_repairs_unloadable_config(project, repaired_config, monkeypatch, existing):
    candidate = json.dumps(repaired_config)
    match existing:
        case "malformed":
            original = '{ "version_configs":\n'
        case "bad_schema":
            original = '{"sereto_version":"0.9.0","version_configs":{"v1.0":{}}}\n'
        case "missing_target":
            repaired_config["version_configs"]["v1.0"]["targets"] = [{"id": "web", "category": "dast", "name": "Web"}]
            original = json.dumps(repaired_config)
            monkeypatch.setattr("sereto.models.target.load_settings_function", lambda: project.settings)

    project.config_path.write_text(original, encoding="utf-8")

    def editor(*, text, extension):
        assert text == original
        assert extension == ".json"
        assert project.config_path.read_text(encoding="utf-8") == original
        return candidate

    monkeypatch.setattr("click.edit", editor)
    with monkeypatch.context() as patch:
        patch.setattr(Config, "load_from", lambda *args, **kwargs: pytest.fail("Loaded the original config"))
        edit_config(project)
        assert project.config.last_config.name == "Repaired"

    assert json.loads(project.config_path.read_bytes())["version_configs"]["v1.0"]["name"] == "Repaired"


def test_interactive_edit_refreshes_cached_config(project, repaired_config, monkeypatch):
    project.config_path.write_text(json.dumps(repaired_config), encoding="utf-8")
    assert project.config.last_config.name == "Repaired"
    repaired_config["version_configs"]["v1.0"]["name"] = "Updated"
    monkeypatch.setattr("click.edit", lambda **kwargs: json.dumps(repaired_config))

    edit_config(project)

    assert project.config.last_config.name == "Updated"


@pytest.mark.parametrize("outcome", ["cancel", "invalid_json", "missing_target"])
def test_interactive_edit_preserves_original_if_not_validated(project, repaired_config, monkeypatch, outcome):
    original = b'{"version_configs":\r\n'
    project.config_path.write_bytes(original)
    error = None
    match outcome:
        case "cancel":
            candidate = None
        case "invalid_json":
            candidate = "{"
            error = SeretoValueError
        case "missing_target":
            repaired_config["version_configs"]["v1.0"]["targets"] = [{"id": "web", "category": "dast", "name": "Web"}]
            monkeypatch.setattr("sereto.models.target.load_settings_function", lambda: project.settings)
            candidate = json.dumps(repaired_config)
            error = SeretoPathError

    monkeypatch.setattr("click.edit", lambda **kwargs: candidate)
    if error is None:
        edit_config(project)
    else:
        with pytest.raises(error):
            edit_config(project)

    assert project.config_path.read_bytes() == original


def test_non_interactive_edit_updates_loaded_config(project, repaired_config, monkeypatch):
    project.config_path.write_text(json.dumps(repaired_config), encoding="utf-8")
    current = project.config
    monkeypatch.setattr("click.edit", lambda **kwargs: pytest.fail("Opened an editor in non-interactive mode"))

    edit_config(project, non_interactive=True, extra_json='{"name":"Updated"}')

    assert current.last_config.name == "Updated"
    assert json.loads(project.config_path.read_bytes())["version_configs"]["v1.0"]["name"] == "Updated"


def test_interactive_edit_starts_with_default_config_if_missing(project, monkeypatch):
    def editor(*, text, extension):
        assert json.loads(text)["version_configs"]["v1.0"]["version_description"] == "Initial"
        return None

    monkeypatch.setattr("click.edit", editor)
    edit_config(project)

    assert project.config.last_config.version_description == "Initial"
