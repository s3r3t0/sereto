import json
import re
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from unittest.mock import Mock

import pytest
from semver import Version

from sereto.config import VersionConfig
from sereto.enums import TargetExposure
from sereto.exceptions import SeretoValueError
from sereto.models.config import ConfigModel, validate_target_ids_unchanged
from sereto.models.date import Date, DateRange, DateType, SeretoDate
from sereto.models.person import Person, PersonType
from sereto.models.target import TargetDastModel, TargetMobileModel, TargetModel, TargetSastModel, parse_target_model
from sereto.models.version import ProjectVersion, SeretoVersion
from sereto.target import Target

TARGET_TEST_CONTEXT = {
    "categories": [
        "dast",
        "sast",
        "mobile",
        "portal",
    ]
}


@pytest.fixture
def persisted_config(tmp_path, monkeypatch):
    class Settings:
        categories = TARGET_TEST_CONTEXT["categories"]

    monkeypatch.setattr("sereto.models.target.load_settings_function", Settings)
    templates = tmp_path / "templates"
    templates.mkdir()
    target_path = tmp_path / "target_web"
    target_path.mkdir()
    (target_path / "findings.toml").write_text("", encoding="utf-8")
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "sereto_version": "0.9.0",
                "version_configs": {
                    "v1.0": {
                        "id": "PRJ",
                        "name": "Project",
                        "version_description": "Initial",
                        "targets": [{"id": "web", "category": "dast", "name": "Web"}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return Config.load_from(path, templates=templates, risk_due_dates={}), templates


@pytest.mark.parametrize("operation", ["validate", "save", "update_json", "update_model"])
@pytest.mark.parametrize("invalid", ["person", "date_range"])
def test_persistence_revalidates_nested_models(persisted_config, operation, invalid):
    config, templates = persisted_config
    original = config.path.read_bytes()
    if invalid == "person":
        config.last_config.people.append(Person(type="author").model_copy(update={"name": 123}))
    else:
        date_range = DateRange(start="01-Jan-2026", end="02-Jan-2026")
        date_range = date_range.model_copy(update={"end": date_range.start})
        config.last_config.dates.append(Date.model_construct(type=DateType.pentest_ongoing, date=date_range))

    with pytest.raises(SeretoValueError, match="invalid config"):
        if operation == "validate":
            config.validate()
        elif operation == "save":
            config.save()
        else:
            model = config.to_model()
            data = model if operation == "update_model" else model.model_dump_json(warnings=False)
            config.update(data, templates=templates)

    assert config.path.read_bytes() == original
    assert not list(config.path.parent.glob(".config.json.*.tmp"))


@pytest.mark.parametrize("operation", ["validate", "save"])
@pytest.mark.parametrize("invalid", ["missing_directory", "wrong_directory", "target_version", "config_version"])
def test_config_validation_rejects_inconsistent_target_state(persisted_config, invalid, operation):
    config, _ = persisted_config
    original = config.path.read_bytes()
    target = config.last_config.targets[0]
    match invalid:
        case "missing_directory":
            (target.path / "findings.toml").unlink()
            target.path.rmdir()
        case "wrong_directory":
            target.path = config.path.parent / "other"
            target.path.mkdir()
        case "target_version":
            target.version = ProjectVersion.from_str("v2.0")
        case "config_version":
            config.last_config.version = ProjectVersion.from_str("v2.0")

    with pytest.raises((SeretoPathError, SeretoValueError)):
        getattr(config, operation)()

    assert config.path.read_bytes() == original


@pytest.mark.parametrize("invalid", [None, "missing", "file", "wrong_path"])
def test_target_validates_its_directory(persisted_config, invalid):
    config, _ = persisted_config
    target = config.last_config.targets[0]
    original = config.path.read_bytes()
    if invalid == "missing":
        target.path = config.path.parent / "missing"
    elif invalid == "file":
        target.path = config.path
    elif invalid == "wrong_path":
        target.path = config.path.parent / "other"
        target.path.mkdir()

    if invalid is None:
        target.validate(config.path.parent)
    else:
        with pytest.raises(SeretoPathError):
            target.validate(config.path.parent)

    assert config.path.read_bytes() == original


@pytest.mark.parametrize("invalid", ["name", "locator", "document", "mobile"])
def test_target_validation_revalidates_its_model(persisted_config, invalid):
    config, _ = persisted_config
    target = config.last_config.targets[0]
    original = config.path.read_bytes()
    payload = {"id": "web", "category": "dast", "name": "Web"}
    if invalid == "name":
        target.data = target.data.model_copy(update={"name": 123})
    elif invalid == "locator":
        target.data = target.data.model_copy(update={"locators": [{"type": "ip", "value": "invalid"}]})
    elif invalid == "document":
        target.data = target.data.model_copy(update={"documents": [{"type": "api", "value": 123}]})
    else:
        target.data = parse_target_model({**payload, "category": "mobile"}, context=TARGET_TEST_CONTEXT)
        target.data.android = target.data.android.model_copy(update={"package_name": 123})

    with pytest.raises(SeretoValueError, match="invalid target"):
        target.validate(config.path.parent)

    assert config.path.read_bytes() == original


@pytest.mark.parametrize("invalid", ["name", "person", "date_range", "duplicate_targets"])
def test_version_validation_revalidates_its_model(persisted_config, invalid):
    config, _ = persisted_config
    version_config = config.last_config
    original = config.path.read_bytes()
    if invalid == "name":
        version_config.name = 123
    elif invalid == "person":
        version_config.people.append(Person(type="author").model_copy(update={"name": 123}))
    elif invalid == "date_range":
        date_range = DateRange.model_construct(start=SeretoDate("02-Jan-2026"), end=SeretoDate("01-Jan-2026"))
        version_config.dates.append(Date.model_construct(type=DateType.pentest_ongoing, date=date_range))
    else:
        target = version_config.targets[0]
        other = replace(target, data=target.data.model_copy(update={"id": "other"}))
        other.path = config.path.parent / other.directory_name
        other.path.mkdir()
        version_config.targets.append(other)

    with pytest.raises(SeretoValueError, match="invalid version config"):
        version_config.validate(config.path.parent)

    assert config.path.read_bytes() == original


@pytest.mark.parametrize("owner", ["config", "version", "target"])
@pytest.mark.parametrize("invalid", ["wrong_type", "root", "coercible_root"])
def test_validation_rejects_invalid_runtime_versions(persisted_config, owner, invalid):
    config, _ = persisted_config
    original = config.path.read_bytes()
    if owner == "config":
        config.sereto_version = (
            123
            if invalid == "wrong_type"
            else SeretoVersion.model_construct(
                root="1.0.0" if invalid == "coercible_root" else Version(1, 0, 0, prerelease="rc")
            )
        )
        validate = config.validate
    else:
        obj = config.last_config if owner == "version" else config.last_config.targets[0]
        obj.version = (
            123
            if invalid == "wrong_type"
            else ProjectVersion.model_construct(root="v1.0" if invalid == "coercible_root" else Version(1, 0, 1))
        )

        def validate():
            obj.validate(config.path.parent)

    with pytest.raises(SeretoValueError):
        validate()

    assert config.path.read_bytes() == original


@pytest.mark.parametrize("owner,entrypoint", [("config", "config"), ("version", "version"), ("version", "config")])
@pytest.mark.parametrize(
    "policy",
    [
        [],
        {"unknown": {Risk.high: timedelta(days=1)}},
        {TargetExposure.external: {"unknown": timedelta(days=1)}},
        {TargetExposure.external: {Risk.high: "P1D"}},
        {TargetExposure.external: {Risk.high: 1}},
    ],
)
def test_validation_rejects_invalid_runtime_deadline_policies(persisted_config, owner, entrypoint, policy):
    config, _ = persisted_config
    original = config.path.read_bytes()
    obj = config if owner == "config" else config.last_config
    obj.risk_due_dates = policy

    with pytest.raises(SeretoValueError, match="risk_due_dates"):
        if entrypoint == "config":
            config.validate()
        else:
            config.last_config.validate(config.path.parent)

    assert config.path.read_bytes() == original


@pytest.mark.parametrize(
    "policy", [{}, {TargetExposure.external: {}}, {TargetExposure.internal: {Risk.low: timedelta(days=-1)}}]
)
def test_validation_preserves_existing_deadline_policy_rules(persisted_config, policy):
    config, _ = persisted_config
    config.risk_due_dates = policy
    config.last_config.risk_due_dates = policy

    config.validate()
    config.last_config.validate(config.path.parent)

    assert config.risk_due_dates is policy
    assert config.last_config.risk_due_dates is policy


@pytest.mark.parametrize(
    "owner,invalid",
    [
        ("config", []),
        ("config", {"v1.0": None}),
        ("config", {ProjectVersion.from_str("v1.0"): None}),
        ("version", ()),
        ("version", [None]),
        ("dates", ()),
        ("dates", [{"type": "report_sent", "date": "01-Jan-2026"}]),
        ("people", ()),
        ("people", [{"type": "author", "name": "Author"}]),
        ("target", {}),
    ],
)
def test_validation_rejects_invalid_runtime_containers(persisted_config, owner, invalid):
    config, _ = persisted_config
    original = config.path.read_bytes()
    if owner == "config":
        config.version_configs = invalid
    elif owner in {"version", "dates", "people"}:
        setattr(config.last_config, "targets" if owner == "version" else owner, invalid)
    else:
        config.last_config.targets[0].data = invalid

    with pytest.raises(SeretoValueError):
        if owner == "config":
            config.validate()
        elif owner in {"version", "dates", "people"}:
            config.last_config.validate(config.path.parent)
        else:
            config.last_config.targets[0].validate(config.path.parent)

    assert config.path.read_bytes() == original


@pytest.mark.parametrize("entrypoint", ["target", "version", "config"])
def test_validation_rejects_target_ids_that_loading_would_regenerate(persisted_config, entrypoint):
    config, _ = persisted_config
    target = config.last_config.targets[0]
    target.data = target.data.model_copy(update={"id": ""})
    target.path = config.path.parent / "target_"
    target.path.mkdir()

    with pytest.raises(SeretoValueError, match="target ID"):
        if entrypoint == "target":
            target.validate(config.path.parent)
        elif entrypoint == "version":
            config.last_config.validate(config.path.parent)
        else:
            config.validate()


@pytest.mark.parametrize("owner", ["config", "target"])
def test_validation_rejects_invalid_runtime_paths(persisted_config, owner):
    config, _ = persisted_config
    obj = config if owner == "config" else config.last_config.targets[0]
    obj.path = str(obj.path)

    with pytest.raises(SeretoPathError, match="expected Path"):
        if owner == "config":
            config.validate()
        else:
            obj.validate(Path(config.path).parent)


@pytest.mark.parametrize("root", ["v1.0", Version(1, 0, 1)])
def test_validation_rejects_invalid_version_mapping_keys(persisted_config, root):
    config, _ = persisted_config
    config.version_configs = {ProjectVersion.model_construct(root=root): config.last_config}

    with pytest.raises(SeretoValueError):
        config.validate()


def test_validation_rejects_mismatched_version_mapping_without_targets(persisted_config):
    config, _ = persisted_config
    config.last_config.targets.clear()
    config.last_config.version = ProjectVersion.from_str("v2.0")

    with pytest.raises(SeretoValueError, match="does not match its version key"):
        config.validate()


@pytest.mark.parametrize("entrypoint", ["config", "version"])
def test_validation_parses_subtree_once(persisted_config, monkeypatch, entrypoint):
    config, _ = persisted_config
    target = config.last_config.targets[0]
    date = Date(type=DateType.report_sent, date=SeretoDate("01-Jan-2026"))
    person = Person(type="author", name="Author")
    config.last_config.dates.append(date)
    config.last_config.people.append(person)
    model_type = ConfigModel if entrypoint == "config" else VersionConfigModel
    parse = Mock(wraps=model_type.model_validate_json)

    def unexpected_reparse(*args, **kwargs):
        pytest.fail("Do not validate or construct child models separately")

    if entrypoint == "config":
        monkeypatch.setattr(VersionConfigModel, "model_validate_json", unexpected_reparse)
    monkeypatch.setattr(model_type, "model_validate_json", parse)
    monkeypatch.setattr(VersionConfig, "to_model", unexpected_reparse)
    monkeypatch.setattr(Target, "validate", unexpected_reparse)
    if entrypoint == "config":
        snapshot = config.validate().version_configs[config.last_version]
    else:
        snapshot = config.last_config.validate(config.path.parent)

    parse.assert_called_once()
    assert snapshot.targets[0] == target.data and snapshot.targets[0] is not target.data
    assert snapshot.dates[0] == date and snapshot.dates[0] is not date
    assert snapshot.people[0] == person and snapshot.people[0] is not person


@pytest.mark.parametrize("owner,cross_version", [("config", False), ("version", False), ("config", True)])
def test_validation_rejects_shared_directories_through_symlinks(persisted_config, owner, cross_version):
    config, _ = persisted_config
    target = config.last_config.targets[0]
    if cross_version:
        version = ProjectVersion.from_str("v2.0")
        other = replace(target, version=version)
        other.path = config.path.parent / other.directory_name
        config.version_configs[version] = replace(config.last_config, version=version, targets=[other])
    else:
        other = replace(target, data=target.data.model_copy(update={"id": "api", "name": "API"}))
        other.path = config.path.parent / other.directory_name
        config.last_config.targets.append(other)
    other.path.symlink_to(target.path, target_is_directory=True)

    with pytest.raises(SeretoPathError, match="shared by"):
        if owner == "config":
            config.validate()
        else:
            config.last_config.validate(config.path.parent)


def test_version_validation_rejects_wrong_target_version(persisted_config):
    config, _ = persisted_config
    config.last_config.targets[0].version = ProjectVersion.from_str("v2.0")

    with pytest.raises(SeretoValueError, match="has version v2.0, expected v1.0"):
        config.last_config.validate(config.path.parent)


def test_config_validation_returns_fresh_model_without_writing(persisted_config):
    config, _ = persisted_config
    original = config.path.read_bytes()
    person = Person(type="author", name="Author")
    config.last_config.people.append(person)
    model = config.validate()

    assert isinstance(model, ConfigModel)
    assert model.version_configs[config.last_version].people[0] == person
    assert model.version_configs[config.last_version].people[0] is not person
    assert model.sereto_version.root is not config.sereto_version.root
    assert next(iter(model.version_configs)).root is not config.last_version.root
    assert config.path.read_bytes() == original


def test_config_validation_returns_reloadable_data_without_validating_findings(persisted_config):
    config, _ = persisted_config
    config.last_config.targets[0].findings = None

    snapshot = config.validate()

    reparsed = ConfigModel.model_validate_json(
        snapshot.model_dump_json(warnings="error"), context={"project_path": config.path.parent}
    )
    assert reparsed == snapshot


@pytest.mark.parametrize("operation", ["validate", "save"])
def test_config_validates_each_target_once(persisted_config, monkeypatch, operation):
    config, _ = persisted_config
    target = config.last_config.targets[0]
    other = replace(target, data=target.data.model_copy(update={"id": "api", "name": "API"}))
    other.path = config.path.parent / other.directory_name
    other.path.mkdir()
    config.last_config.targets.append(other)
    checks = []
    for item in config.last_config.targets:
        check = Mock(wraps=item.check_runtime)
        monkeypatch.setattr(item, "check_runtime", check)
        checks.append(check)

    getattr(config, operation)()

    for check in checks:
        check.assert_called_once_with(config.path.parent, expected_version=config.last_version)


def test_save_uses_the_validated_model_once(persisted_config, monkeypatch):
    config, _ = persisted_config
    validate = Mock(wraps=config.validate)
    monkeypatch.setattr(config, "validate", validate)

    config.save()

    validate.assert_called_once_with()


def test_save_does_not_replace_a_directory(persisted_config):
    config, _ = persisted_config
    config.path.unlink()
    config.path.mkdir()

    with pytest.raises(SeretoPathError, match="already exists"):
        config.save()

    assert config.path.is_dir()


def test_update_saves_replacement_before_updating_live_state(persisted_config, monkeypatch):
    config, templates = persisted_config
    replacement = config.to_model()
    replacement.version_configs[config.last_version].name = "Updated"
    save = Config.save
    saved = []

    def save_candidate(candidate):
        assert candidate is not config
        assert config.last_config.name == "Project"
        save(candidate)
        saved.append(candidate)

    monkeypatch.setattr(Config, "save", save_candidate)

    config.update(replacement, templates=templates)

    assert len(saved) == 1
    assert config.last_config is saved[0].last_config
    assert json.loads(config.path.read_text())["version_configs"]["v1.0"]["name"] == "Updated"


@pytest.mark.parametrize("operation", ["save", "update"])
@pytest.mark.parametrize("failure", ["write", "fsync", "replace"])
def test_persistence_failure_preserves_file_and_live_state(persisted_config, monkeypatch, operation, failure):
    config, templates = persisted_config
    original = config.path.read_bytes()
    original_versions = config.version_configs
    candidate = config.to_model()
    candidate.version_configs[config.last_version].name = "Updated"

    def fail(*args, **kwargs):
        raise OSError("simulated persistence failure")

    match failure:
        case "write":

            @contextmanager
            def failing_file(*args, **kwargs):
                with NamedTemporaryFile(*args, **kwargs) as temporary:
                    write = temporary.write

                    def partial_write(content):
                        write(content[:10])
                        temporary.flush()
                        fail()

                    temporary.write = partial_write
                    yield temporary

            monkeypatch.setattr("sereto.config.NamedTemporaryFile", failing_file, raising=False)
        case "fsync":
            monkeypatch.setattr("sereto.config.fsync", fail, raising=False)
        case "replace":
            monkeypatch.setattr(Path, "replace", fail)

    with pytest.raises(SeretoPathError, match="simulated persistence failure"):
        if operation == "save":
            config.save()
        else:
            config.update(candidate, templates=templates)

    assert config.path.read_bytes() == original
    assert config.version_configs is original_versions
    assert config.last_config.name == "Project"
    assert not list(config.path.parent.glob(".config.json.*.tmp"))


def test_save_preserves_permissions_and_symlinks(persisted_config):
    config, _ = persisted_config
    destination = config.path
    destination.chmod(0o640)
    link = destination.parent / "linked-config.json"
    link.symlink_to(destination.name)
    config.path = link
    config.last_config.name = "Updated"

    config.save()

    assert link.is_symlink()
    assert destination.stat().st_mode & 0o777 == 0o640
    assert json.loads(destination.read_text())["version_configs"]["v1.0"]["name"] == "Updated"
    assert not list(destination.parent.glob(".config.json.*.tmp"))


@pytest.mark.parametrize("existing", [False, True])
def test_save_writes_reloadable_config_without_reloading_findings(persisted_config, monkeypatch, existing):
    config, templates = persisted_config
    if not existing:
        config.path.unlink()

    with monkeypatch.context() as patch:

        def unexpected_load(*args, **kwargs):
            pytest.fail("Saving should not reload findings")

        patch.setattr(Target, "load", unexpected_load)
        config.save()

    assert config.path.read_bytes().endswith(b"\n")
    restored = Config.load_from(config.path, templates=templates, risk_due_dates={})
    assert restored.to_model() == config.to_model()
    assert not list(config.path.parent.glob(".config.json.*.tmp"))


@pytest.mark.parametrize("category", ["dast", "sast", "mobile", "portal"])
def test_save_preserves_nested_data_and_target_subtypes(persisted_config, category):
    config, templates = persisted_config
    config.last_config.targets[0].data = parse_target_model(
        {
            "id": "web",
            "category": category,
            "name": "Web",
            "locators": [
                {"type": "url", "value": "https://example.com/"},
                {"type": "ip", "value": "192.0.2.1"},
            ],
            "documents": [{"type": "api", "value": "openapi.json"}],
            "custom": {"enabled": True},
        },
        context=TARGET_TEST_CONTEXT,
    )
    config.last_config.people.append(Person(type="author", name="Author", email="author@example.com"))
    config.last_config.dates.extend(
        [
            Date(type=DateType.report_sent, date=SeretoDate("03-Jan-2026")),
            Date(
                type=DateType.pentest_ongoing,
                date=DateRange(start="01-Jan-2026", end="02-Jan-2026"),
            ),
        ]
    )

    config.save()

    restored = Config.load_from(config.path, templates=templates, risk_due_dates={})
    assert restored.to_model() == config.to_model()
    assert type(restored.last_config.targets[0].data) is type(config.last_config.targets[0].data)


def test_save_allows_targets_added_through_runtime_workflow(persisted_config):
    config, templates = persisted_config
    path = config.path.parent / "target_new"
    path.mkdir()
    (path / "findings.toml").write_text("", encoding="utf-8")
    target = Target.load(
        data=parse_target_model(
            {"id": "new", "category": "dast", "name": "New"},
            context=TARGET_TEST_CONTEXT,
        ),
        path=path,
        version=config.last_version,
        templates=templates,
    )
    config.last_config.add_target(target)

    config.save()

    restored = Config.load_from(config.path, templates=templates, risk_due_dates={})
    assert [target.data.id for target in restored.last_config.targets] == ["web", "new"]


def test_update_replaces_state_only_after_successful_save(persisted_config):
    config, templates = persisted_config
    previous = config.last_config
    candidate = config.to_model()
    candidate.version_configs[config.last_version].name = "Updated"

    config.update(candidate, templates=templates)

    assert config.last_config is not previous
    assert previous.name == "Project"
    assert config.last_config.name == "Updated"
    assert Config.load_from(config.path, templates=templates, risk_due_dates={}).last_config.name == "Updated"


def test_update_still_rejects_changed_target_ids(persisted_config):
    config, templates = persisted_config
    original = config.path.read_bytes()
    candidate = json.loads(config.to_model().model_dump_json())
    candidate["version_configs"]["v1.0"]["targets"][0]["id"] = "other"

    with pytest.raises(SeretoValueError, match="Target IDs cannot be changed"):
        config.update(json.dumps(candidate), templates=templates)

    assert config.path.read_bytes() == original
    assert config.last_config.targets[0].data.id == "web"


def test_save_still_rejects_shared_target_directories(persisted_config):
    config, _ = persisted_config
    original = config.path.read_bytes()
    config.last_config.targets.append(replace(config.last_config.targets[0]))

    with pytest.raises(SeretoPathError, match="shared by"):
        config.save()

    assert config.path.read_bytes() == original


@pytest.mark.parametrize("second_version", ["v1.0", "v2.0"])
@pytest.mark.parametrize("shared_directory", [False, True])
def test_validate_target_directories_identifies_conflicting_targets(tmp_path, second_version, shared_directory):
    configs = {}
    for target_id, version_str in [("api", "v1.0"), ("web", second_version)]:
        version = ProjectVersion.from_str(version_str)
        path = tmp_path / ("shared" if shared_directory else target_id)
        target = Target(
            data=TargetModel.model_validate(
                {"id": target_id, "category": "dast", "name": target_id}, context=TARGET_TEST_CONTEXT
            ),
            findings=Findings(groups=[], target_dir=path, target_locators=[]),
            path=path,
            version=version,
        )
        if version not in configs:
            configs[version] = VersionConfig(
                version=version, id="PRJ", name="Project", version_description="Desc", risk_due_dates={}
            )
        configs[version].targets.append(target)

    if shared_directory:
        with pytest.raises(SeretoPathError) as exc:
            _validate_target_directories(configs.values())
        assert str(exc.value) == (
            f"Target directory '{(tmp_path / 'shared').resolve()}' is shared by "
            f"target 'api' in v1.0 and target 'web' in {second_version}. "
            "Each target needs a separate directory; use 'target_<id>_<version>'."
        )
    else:
        _validate_target_directories(configs.values())


@pytest.mark.parametrize("version,suffix", [("v1.0", ""), ("v2.0", "_v2.0")])
@pytest.mark.parametrize("swapped_ids", [False, True])
def test_config_model_rejects_ambiguous_target_directories(tmp_path, version, suffix, swapped_ids):
    targets = [{"category": "dast", "name": "Alpha", "id": "dast_beta"}]
    if swapped_ids:
        targets.append({"category": "dast", "name": "Beta", "id": "dast_alpha"})
    for name in ("alpha", "beta"):
        directory = tmp_path / f"target_dast_{name}{suffix}"
        directory.mkdir()
        (directory / "findings.toml").write_text(f'name = "{name}"\n')
    payload = {
        "sereto_version": "0.9.0",
        "version_configs": {
            version: {"id": "PRJ", "name": "Project", "version_description": "Initial", "targets": targets}
        },
    }
    config_path = tmp_path / "config.json"
    original = json.dumps(payload)
    config_path.write_text(original)

    with pytest.raises(SeretoValueError, match="ambiguous target directories") as exc:
        ConfigModel.load_from(config_path)

    assert f"target_dast_alpha{suffix}" in str(exc.value)
    assert f"target_dast_beta{suffix}" in str(exc.value)
    assert config_path.read_text() == original
    for name in ("alpha", "beta"):
        assert (tmp_path / f"target_dast_{name}{suffix}" / "findings.toml").read_text() == f'name = "{name}"\n'


@pytest.mark.parametrize("version,suffix", [("v1.0", ""), ("v2.0", "_v2.0")])
@pytest.mark.parametrize(
    "old_id,directory_id",
    [
        ("arbitrary_metadata", "dast_alpha"),
        ("dast_alpha", "dast_alpha"),
        ("stable_id", "stable_id"),
        (None, "dast_alpha"),
        ("invalid legacy id", "dast_alpha"),
    ],
)
def test_config_model_preserves_unambiguous_target_directories(tmp_path, version, suffix, old_id, directory_id):
    (tmp_path / f"target_{directory_id}{suffix}").mkdir()
    payload = {
        "sereto_version": "0.9.0",
        "version_configs": {
            version: {
                "id": "PRJ",
                "name": "Project",
                "version_description": "Initial",
                "targets": [{"category": "dast", "name": "Alpha", "id": old_id}],
            }
        },
    }
    context = {**TARGET_TEST_CONTEXT, "project_path": tmp_path}

    config = ConfigModel.model_validate(payload, context=context)
    reloaded = ConfigModel.model_validate_json(config.model_dump_json(), context=context)

    assert config.version_configs[ProjectVersion.from_str(version)].targets[0].id == directory_id
    assert reloaded.version_configs[ProjectVersion.from_str(version)].targets[0].id == directory_id
    assert payload["version_configs"][version]["targets"][0]["id"] == old_id


def test_config_model_loads_legacy_dast_target_as_dast_model():
    config = ConfigModel.model_validate(
        {
            "sereto_version": "1.0.0",
            "version_configs": {
                "v1.0": {
                    "id": "PRJ",
                    "name": "Project",
                    "version_description": "Initial",
                    "targets": [
                        {
                            "category": "dast",
                            "name": "WebApp",
                            "internal": True,
                        }
                    ],
                    "dates": [],
                    "people": [],
                }
            },
        },
        context=TARGET_TEST_CONTEXT,
    )

    version_config = next(iter(config.version_configs.values()))
    target = version_config.targets[0]

    assert isinstance(target, TargetDastModel)
    assert target.exposure == TargetExposure.internal

    dumped = config.model_dump()
    dumped_target = next(iter(dumped["version_configs"].values()))["targets"][0]
    assert dumped_target["exposure"] == TargetExposure.internal
    assert "internal" not in dumped_target


def test_config_model_coerces_targets_to_expected_subclasses():
    config = ConfigModel.model_validate(
        {
            "sereto_version": "1.0.0",
            "version_configs": {
                "v1.0": {
                    "id": "PRJ",
                    "name": "Project",
                    "version_description": "Initial",
                    "targets": [
                        {"category": "dast", "name": "WebApp", "internal": False},
                        {"category": "sast", "name": "Source"},
                        {"category": "mobile", "name": "App"},
                        {"category": "portal", "name": "Generic"},
                    ],
                    "dates": [],
                    "people": [],
                }
            },
        },
        context=TARGET_TEST_CONTEXT,
    )

    targets = next(iter(config.version_configs.values())).targets

    assert isinstance(targets[0], TargetDastModel)
    assert targets[0].exposure == TargetExposure.external
    assert isinstance(targets[1], TargetSastModel)
    assert isinstance(targets[2], TargetMobileModel)
    assert type(targets[3]) is TargetModel


# -------------------- VersionConfig.filter_targets tests ---------------------


class _FT_DataStub:
    __slots__ = ("category", "name")

    def __init__(self, category: str, name: str):
        self.category = category
        self.name = name


class _FT_TargetStub:
    """Minimal Target-like stub exposing only .data.category and .data.name"""

    __slots__ = ("data",)

    def __init__(self, category: str, name: str):
        self.data = _FT_DataStub(category, name)


def _make_vc_with_targets(spec: list[tuple[str, str]]) -> VersionConfig:
    return VersionConfig(
        version=ProjectVersion.from_str("v1.0"),
        id="PRJ",
        name="Project",
        version_description="Desc",
        risk_due_dates={},
        targets=[_FT_TargetStub(cat, nm) for cat, nm in spec],
        dates=[],
        people=[],
    )


def _target_names(targets):
    return [t.data.name for t in targets]


def test_filter_targets_no_targets_returns_empty():
    vc = _make_vc_with_targets([])
    assert vc.filter_targets() == []
    assert vc.filter_targets(category="web") == []
    assert vc.filter_targets(name=".*") == []


def test_filter_targets_no_filters_returns_all():
    spec = [("web", "App1"), ("api", "Service"), ("db", "Database")]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets()
    assert _target_names(res) == ["App1", "Service", "Database"]


def test_filter_targets_single_category_string():
    spec = [("web", "Front"), ("api", "Gateway"), ("web", "Portal")]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(category="web")
    assert _target_names(res) == ["Front", "Portal"]


def test_filter_targets_category_iterable_list():
    spec = [("web", "F"), ("api", "G"), ("db", "D"), ("cache", "C")]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(category=["api", "db"])
    assert _target_names(res) == ["G", "D"]


def test_filter_targets_category_iterable_tuple():
    spec = [("web", "F"), ("api", "G"), ("db", "D")]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(category=("db", "nope"))
    assert _target_names(res) == ["D"]


def test_filter_targets_category_with_duplicates():
    spec = [("web", "F"), ("api", "G"), ("db", "D")]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(category=["web", "web", "api"])
    assert _target_names(res) == ["F", "G"]


def test_filter_targets_name_regex_simple():
    spec = [("web", "Frontend"), ("api", "Gateway"), ("web", "Frontdoor")]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(name=r"Front.*")
    assert _target_names(res) == ["Frontend", "Frontdoor"]


def test_filter_targets_name_regex_middle_match():
    spec = [("web", "my-awesome-app"), ("web", "core-module"), ("web", "util-lib")]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(name=r"-module$")
    assert _target_names(res) == ["core-module"]


def test_filter_targets_name_regex_special_chars():
    spec = [("web", "app[v1]"), ("web", "app(v2)"), ("web", "app{v3}")]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(name=r"app\[v1]")
    assert _target_names(res) == ["app[v1]"]


def test_filter_targets_combined_category_and_name():
    spec = [("web", "admin-ui"), ("web", "public-ui"), ("api", "admin-api"), ("api", "public-api")]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(category="api", name=r"admin")
    assert _target_names(res) == ["admin-api"]


def test_filter_targets_category_non_matching():
    spec = [("web", "A"), ("api", "B")]
    vc = _make_vc_with_targets(spec)
    assert vc.filter_targets(category="db") == []


def test_filter_targets_name_non_matching():
    spec = [("web", "A"), ("api", "B")]
    vc = _make_vc_with_targets(spec)
    assert vc.filter_targets(name="Z$") == []


def test_filter_targets_inverse_no_filters_returns_empty():
    spec = [("web", "A"), ("api", "B")]
    vc = _make_vc_with_targets(spec)
    assert vc.filter_targets(inverse=True) == []  # because filtered = all, inverse = none


def test_filter_targets_inverse_category():
    spec = [("web", "Front"), ("api", "Gateway"), ("db", "Data")]
    vc = _make_vc_with_targets(spec)
    inverse = vc.filter_targets(category=["web", "api"], inverse=True)
    assert _target_names(inverse) == ["Data"]


def test_filter_targets_inverse_name():
    spec = [("web", "Front"), ("web", "Portal"), ("web", "Site")]
    vc = _make_vc_with_targets(spec)
    inverse = vc.filter_targets(name=r"^P", inverse=True)
    assert _target_names(inverse) == ["Front", "Site"]


def test_filter_targets_inverse_combination():
    spec = [
        ("web", "admin-ui"),
        ("web", "public-ui"),
        ("api", "admin-api"),
        ("api", "public-api"),
        ("db", "schema"),
    ]
    vc = _make_vc_with_targets(spec)
    inverse = vc.filter_targets(category=["web", "api"], name="admin", inverse=True)
    # filtered would be admin-ui + admin-api -> so inverse = others
    assert _target_names(inverse) == ["public-ui", "public-api", "schema"]


def test_filter_targets_order_preserved():
    spec = [("web", f"App{i}") for i in range(5)]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(category="web")
    assert _target_names(res) == [f"App{i}" for i in range(5)]  # same order


def test_filter_targets_does_not_mutate_targets():
    spec = [("web", "A"), ("api", "B")]
    vc = _make_vc_with_targets(spec)
    before_ids = [id(t) for t in vc.targets]
    _ = vc.filter_targets(category="web")
    after_ids = [id(t) for t in vc.targets]
    assert before_ids == after_ids


def test_filter_targets_multiple_calls_idempotent():
    spec = [("web", "A"), ("api", "B"), ("db", "C")]
    vc = _make_vc_with_targets(spec)
    first = vc.filter_targets(category=["api", "db"])
    second = vc.filter_targets(category=["api", "db"])
    assert _target_names(first) == _target_names(second) == ["B", "C"]


def test_filter_targets_unchanged_when_regex_compiled_reused():
    spec = [("web", "Frontend"), ("api", "Gateway"), ("web", "Frontdoor")]
    vc = _make_vc_with_targets(spec)
    pattern = re.compile(r"Front.*")
    res = vc.filter_targets(name=pattern.pattern)  # provide the string pattern
    assert _target_names(res) == ["Frontend", "Frontdoor"]


def test_filter_targets_all_filters_reduce_to_none_with_inverse():
    spec = [("web", "A"), ("api", "B"), ("db", "C")]
    vc = _make_vc_with_targets(spec)
    # Filtering picks all (broad regex), inverse = empty
    inverse = vc.filter_targets(category=["web", "api", "db"], name=".*", inverse=True)
    assert inverse == []


def test_filter_targets_partial_overlap_categories():
    spec = [("web", "A"), ("api", "B"), ("db", "C")]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(category=["web", "missing", "api"])
    assert _target_names(res) == ["A", "B"]


def test_filter_targets_large_dataset_performance_subset():
    spec = [("type" + str(i % 5), f"name_{i}") for i in range(200)]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(category=["type1", "type3"], name=r"name_1\d{2}$")  # match 1xx numbers
    # collect expected manually
    expected = [f"name_{i}" for i in range(200) if (i % 5 in (1, 3)) and re.search(r"name_1\d{2}$", f"name_{i}")]
    assert _target_names(res) == expected


def test_filter_targets_category_generator():
    spec = [("web", "A"), ("api", "B"), ("db", "C"), ("web", "D")]
    vc = _make_vc_with_targets(spec)
    gen = (c for c in ["api", "db"])
    res = vc.filter_targets(category=gen)
    assert _target_names(res) == ["B", "C"]


def test_filter_targets_inverse_equals_complement():
    spec = [("web", "A"), ("api", "B"), ("db", "C"), ("cache", "D")]
    vc = _make_vc_with_targets(spec)
    filtered = vc.filter_targets(category=["web", "db"])
    inverse = vc.filter_targets(category=["web", "db"], inverse=True)
    assert sorted(_target_names(filtered) + _target_names(inverse)) == sorted(["A", "B", "C", "D"])
    assert set(_target_names(filtered)).isdisjoint(_target_names(inverse))


def test_filter_targets_name_case_sensitivity():
    spec = [("web", "Front"), ("web", "front"), ("web", "FRONT")]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(name="^Front$")
    assert _target_names(res) == ["Front"]


@pytest.mark.parametrize(
    "category_arg,expected",
    [
        ("web", ["A1", "A2"]),
        (["web"], ["A1", "A2"]),
        (["web", "api"], ["A1", "B1", "A2"]),
        (("api", "db"), ["B1", "D1"]),
        (["missing"], []),
    ],
)
def test_filter_targets_parametrized_category_forms(category_arg, expected):
    spec = [("web", "A1"), ("api", "B1"), ("cache", "C1"), ("db", "D1"), ("web", "A2")]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(category=category_arg)
    assert _target_names(res) == expected


@pytest.mark.parametrize(
    "regex,expected",
    [
        (r".*ui$", ["admin-ui", "public-ui"]),
        (r"^admin", ["admin-ui", "admin-api"]),
        (r"^public", ["public-ui", "public-api"]),
        (r"api$", ["admin-api", "public-api"]),
        (r"nomatch", []),
    ],
)
def test_filter_targets_parametrized_name(regex, expected):
    spec = [("web", "admin-ui"), ("web", "public-ui"), ("api", "admin-api"), ("api", "public-api")]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(name=regex)
    assert sorted(_target_names(res)) == sorted(expected)


def test_filter_targets_result_is_new_list_each_call():
    spec = [("web", "A"), ("api", "B")]
    vc = _make_vc_with_targets(spec)
    r1 = vc.filter_targets(category="web")
    r2 = vc.filter_targets(category="web")
    assert r1 is not r2
    assert _target_names(r1) == _target_names(r2) == ["A"]


def test_filter_targets_inverse_on_empty_selection_returns_all():
    spec = [("web", "A"), ("api", "B")]
    vc = _make_vc_with_targets(spec)
    inverse = vc.filter_targets(category="db", inverse=True)
    assert _target_names(inverse) == ["A", "B"]


def test_filter_targets_complex_combination_multiple_categories_and_regex():
    spec = [
        ("web", "portal-ui"),
        ("web", "admin-ui"),
        ("api", "admin-api"),
        ("api", "public-api"),
        ("db", "db-admin"),
        ("worker", "admin-worker"),
    ]
    vc = _make_vc_with_targets(spec)
    res = vc.filter_targets(category=["web", "api", "worker"], name=r"admin")
    assert _target_names(res) == ["admin-ui", "admin-api", "admin-worker"]


# ----------------- end VersionConfig.filter_targets tests --------------------


# -------------------- VersionConfig.filter_dates tests --------------------


def _make_vc_with_dates(dates: list[Date]) -> VersionConfig:
    return VersionConfig(
        version=ProjectVersion.from_str("v1.0"),
        id="PRJ",
        name="Project",
        version_description="Desc",
        risk_due_dates={},
        targets=[],
        dates=dates,
        people=[],
    )


def test_filter_dates_no_args_returns_all():
    dates = [
        Date(type=DateType.review, date=SeretoDate("01-Jan-2024")),
        Date(type=DateType.report_sent, date=SeretoDate("05-Jan-2024")),
    ]
    vc = _make_vc_with_dates(dates)
    res = vc.filter_dates()
    assert res == dates


def test_filter_dates_type_string():
    dates = [
        Date(type=DateType.review, date=SeretoDate("01-Jan-2024")),
        Date(type=DateType.report_sent, date=SeretoDate("02-Jan-2024")),
    ]
    vc = _make_vc_with_dates(dates)
    res = vc.filter_dates(type="review")
    assert len(res) == 1 and res[0].type == DateType.review


def test_filter_dates_type_iterable_mixed():
    dates = [
        Date(type=DateType.review, date=SeretoDate("01-Jan-2024")),
        Date(type=DateType.report_sent, date=SeretoDate("02-Jan-2024")),
        Date(type=DateType.sow_sent, date=SeretoDate("03-Jan-2024")),
    ]
    vc = _make_vc_with_dates(dates)
    res = vc.filter_dates(type=[DateType.review, "report_sent"])
    assert [d.type for d in res] == [DateType.review, DateType.report_sent]


def test_filter_dates_type_generator():
    dates = [
        Date(type=DateType.review, date=SeretoDate("01-Jan-2024")),
        Date(type=DateType.report_sent, date=SeretoDate("02-Jan-2024")),
        Date(type=DateType.sow_sent, date=SeretoDate("03-Jan-2024")),
    ]
    vc = _make_vc_with_dates(dates)
    gen = (t for t in ["review", "sow_sent"])
    res = vc.filter_dates(type=gen)
    assert [d.type for d in res] == [DateType.review, DateType.sow_sent]


def test_filter_dates_start_end_inclusive_single_dates():
    dates = [
        Date(type=DateType.review, date=SeretoDate("10-Feb-2024")),
        Date(type=DateType.report_sent, date=SeretoDate("15-Feb-2024")),
        Date(type=DateType.sow_sent, date=SeretoDate("20-Feb-2024")),
    ]
    vc = _make_vc_with_dates(dates)
    res = vc.filter_dates(start=SeretoDate("10-Feb-2024"), end=SeretoDate("15-Feb-2024"))
    assert [d.date for d in res] == [SeretoDate("10-Feb-2024"), SeretoDate("15-Feb-2024")]


def test_filter_dates_ranges_fully_within_required():
    rng_in = Date(
        type=DateType.pentest_ongoing,
        date=DateRange(start=SeretoDate("05-Mar-2024"), end=SeretoDate("07-Mar-2024")),
    )
    rng_partial = Date(
        type=DateType.pentest_ongoing,
        date=DateRange(start=SeretoDate("01-Mar-2024"), end=SeretoDate("06-Mar-2024")),
    )  # starts before window
    dates = [
        rng_in,
        rng_partial,
        Date(type=DateType.review, date=SeretoDate("06-Mar-2024")),
    ]
    vc = _make_vc_with_dates(dates)
    res = vc.filter_dates(type="pentest_ongoing", start=SeretoDate("03-Mar-2024"), end=SeretoDate("08-Mar-2024"))
    assert res == [rng_in]  # partial excluded


def test_filter_dates_first_date_prefers_earliest_range_start():
    dates = [
        Date(
            type=DateType.pentest_ongoing,
            date=DateRange(start=SeretoDate("10-Apr-2024"), end=SeretoDate("12-Apr-2024")),
        ),
        Date(type=DateType.review, date=SeretoDate("09-Apr-2024")),
        Date(
            type=DateType.pentest_ongoing,
            date=DateRange(start=SeretoDate("08-Apr-2024"), end=SeretoDate("11-Apr-2024")),
        ),
    ]
    vc = _make_vc_with_dates(dates)
    first = vc.filter_dates(type=["pentest_ongoing", "review"], first_date=True)
    assert first == SeretoDate("08-Apr-2024")


def test_filter_dates_last_date_uses_range_end():
    dates = [
        Date(
            type=DateType.pentest_ongoing,
            date=DateRange(start=SeretoDate("01-May-2024"), end=SeretoDate("05-May-2024")),
        ),
        Date(type=DateType.review, date=SeretoDate("07-May-2024")),
        Date(
            type=DateType.pentest_ongoing,
            date=DateRange(start=SeretoDate("10-May-2024"), end=SeretoDate("15-May-2024")),
        ),
    ]
    vc = _make_vc_with_dates(dates)
    last = vc.filter_dates(type="pentest_ongoing", last_date=True)
    assert last == SeretoDate("15-May-2024")


def test_filter_dates_first_and_last_together_error():
    vc = _make_vc_with_dates([])
    with pytest.raises(SeretoValueError, match="cannot specify both first_date and last_date"):
        vc.filter_dates(first_date=True, last_date=True)


def test_filter_dates_inverse_with_first_date_error():
    vc = _make_vc_with_dates([])
    with pytest.raises(SeretoValueError, match="cannot specify inverse with first_date or last_date"):
        vc.filter_dates(first_date=True, inverse=True)


def test_filter_dates_inverse_basic():
    dates = [
        Date(type=DateType.review, date=SeretoDate("01-Jun-2024")),
        Date(type=DateType.report_sent, date=SeretoDate("02-Jun-2024")),
        Date(type=DateType.sow_sent, date=SeretoDate("03-Jun-2024")),
    ]
    vc = _make_vc_with_dates(dates)
    inv = vc.filter_dates(type=["review", "report_sent"], inverse=True)
    assert len(inv) == 1 and inv[0].type == DateType.sow_sent


def test_filter_dates_inverse_all_selected_gives_empty():
    dates = [
        Date(type=DateType.review, date=SeretoDate("01-Jul-2024")),
        Date(type=DateType.report_sent, date=SeretoDate("02-Jul-2024")),
    ]
    vc = _make_vc_with_dates(dates)
    inv = vc.filter_dates(type=["review", "report_sent"], inverse=True)
    assert inv == []


def test_filter_dates_first_date_none_when_no_match():
    vc = _make_vc_with_dates([Date(type=DateType.review, date=SeretoDate("01-Aug-2024"))])
    assert vc.filter_dates(type="report_sent", first_date=True) is None


def test_filter_dates_last_date_none_when_no_match():
    vc = _make_vc_with_dates([Date(type=DateType.review, date=SeretoDate("01-Sep-2024"))])
    assert vc.filter_dates(type="report_sent", last_date=True) is None


def test_filter_dates_start_after_end_returns_empty():
    dates = [Date(type=DateType.review, date=SeretoDate("10-Oct-2024"))]
    vc = _make_vc_with_dates(dates)
    res = vc.filter_dates(start=SeretoDate("11-Oct-2024"), end=SeretoDate("01-Oct-2024"))
    assert res == []


def test_filter_dates_invalid_type_string_raises():
    vc = _make_vc_with_dates([])
    with pytest.raises(ValueError):
        vc.filter_dates(type="not_a_real_type")


def test_filter_dates_order_preserved():
    dates = [
        Date(type=DateType.sow_sent, date=SeretoDate("01-Nov-2024")),
        Date(type=DateType.review, date=SeretoDate("02-Nov-2024")),
        Date(type=DateType.report_sent, date=SeretoDate("03-Nov-2024")),
    ]
    vc = _make_vc_with_dates(dates)
    res = vc.filter_dates(type=["sow_sent", "review", "report_sent"])
    assert res == dates


def test_filter_dates_multiple_calls_idempotent():
    dates = [
        Date(type=DateType.review, date=SeretoDate("01-Dec-2024")),
        Date(type=DateType.report_sent, date=SeretoDate("02-Dec-2024")),
    ]
    vc = _make_vc_with_dates(dates)
    a = vc.filter_dates(type="review")
    b = vc.filter_dates(type="review")
    assert a is not b
    assert a[0] is b[0]


def test_filter_dates_string_parsing_for_start_end():
    dates = [
        Date(type=DateType.review, date=SeretoDate("05-Jan-2025")),
        Date(type=DateType.report_sent, date=SeretoDate("10-Jan-2025")),
        Date(type=DateType.sow_sent, date=SeretoDate("15-Jan-2025")),
    ]
    vc = _make_vc_with_dates(dates)
    res = vc.filter_dates(start="06-Jan-2025", end="15-Jan-2025")
    assert [d.type for d in res] == [DateType.report_sent, DateType.sow_sent]


def test_filter_dates_inverse_complement():
    dates = [
        Date(type=DateType.review, date=SeretoDate("01-Feb-2025")),
        Date(type=DateType.report_sent, date=SeretoDate("02-Feb-2025")),
        Date(type=DateType.sow_sent, date=SeretoDate("03-Feb-2025")),
        Date(
            type=DateType.pentest_ongoing,
            date=DateRange(start=SeretoDate("04-Feb-2025"), end=SeretoDate("06-Feb-2025")),
        ),
    ]
    vc = _make_vc_with_dates(dates)
    filt = vc.filter_dates(type=["review", "sow_sent"])
    inv = vc.filter_dates(type=["review", "sow_sent"], inverse=True)
    assert set(filt).isdisjoint(inv)
    assert sorted(filt + inv, key=lambda d: (str(d.type), repr(d.date))) == sorted(
        dates, key=lambda d: (str(d.type), repr(d.date))
    )


@pytest.mark.parametrize(
    "start,end,expected_types",
    [
        (None, None, ["review", "report_sent", "sow_sent"]),
        ("02-Mar-2025", None, ["report_sent", "sow_sent"]),
        (None, "02-Mar-2025", ["review", "report_sent"]),
        ("02-Mar-2025", "02-Mar-2025", ["report_sent"]),
    ],
)
def test_filter_dates_parametrized_start_end(start, end, expected_types):
    dates = [
        Date(type=DateType.review, date=SeretoDate("01-Mar-2025")),
        Date(type=DateType.report_sent, date=SeretoDate("02-Mar-2025")),
        Date(type=DateType.sow_sent, date=SeretoDate("03-Mar-2025")),
    ]
    vc = _make_vc_with_dates(dates)
    res = vc.filter_dates(start=start, end=end)
    assert [d.type.value for d in res] == expected_types


def test_filter_dates_first_date_with_only_ranges():
    dates = [
        Date(
            type=DateType.pentest_ongoing,
            date=DateRange(start=SeretoDate("10-Apr-2025"), end=SeretoDate("12-Apr-2025")),
        ),
        Date(
            type=DateType.pentest_ongoing,
            date=DateRange(start=SeretoDate("05-Apr-2025"), end=SeretoDate("06-Apr-2025")),
        ),
    ]
    vc = _make_vc_with_dates(dates)
    first = vc.filter_dates(type="pentest_ongoing", first_date=True)
    assert first == SeretoDate("05-Apr-2025")


def test_filter_dates_last_date_with_only_single_dates():
    dates = [
        Date(type=DateType.review, date=SeretoDate("01-May-2025")),
        Date(type=DateType.review, date=SeretoDate("03-May-2025")),
        Date(type=DateType.review, date=SeretoDate("02-May-2025")),
    ]
    vc = _make_vc_with_dates(dates)
    last = vc.filter_dates(type="review", last_date=True)
    assert last == SeretoDate("03-May-2025")


def test_filter_dates_no_mutation_on_calls():
    dates = [
        Date(type=DateType.review, date=SeretoDate("01-Jun-2025")),
        Date(type=DateType.report_sent, date=SeretoDate("02-Jun-2025")),
    ]
    vc = _make_vc_with_dates(dates)
    before_ids = [id(d) for d in vc.dates]
    _ = vc.filter_dates(type="review")
    _ = vc.filter_dates(type="review", inverse=True)
    after_ids = [id(d) for d in vc.dates]
    assert before_ids == after_ids


# ------------------ end VersionConfig.filter_dates tests -------------------


# -------------------- VersionConfig.filter_people tests ---------------------


class _FP_PersonStub:
    """Minimal stub exposing attributes used by filter_people."""

    __slots__ = ("type", "name", "business_unit", "email", "role")

    def __init__(self, type, name=None, business_unit=None, email=None, role=None):
        self.type = type
        self.name = name
        self.business_unit = business_unit
        self.email = email
        self.role = role


def _make_vc_with_people(people):
    return VersionConfig(
        version=ProjectVersion.from_str("v1.0"),
        id="PRJ",
        name="Project",
        version_description="Desc",
        risk_due_dates={},
        targets=[],
        dates=[],
        people=people,
    )


def _people_names(people):
    return [p.name for p in people]


def test_filter_people_no_people_returns_empty():
    vc = _make_vc_with_people([])
    assert vc.filter_people() == []
    assert vc.filter_people(name=".*") == []


def test_filter_people_no_filters_returns_all():
    types = list(PersonType)
    t1 = types[0]
    people = [
        _FP_PersonStub(t1, "Alice", "Eng", "alice@example.org", "Developer"),
        _FP_PersonStub(t1, "Bob", "Ops", "bob@example.org", "Admin"),
    ]
    vc = _make_vc_with_people(people)
    res = vc.filter_people()
    assert res == people


def test_filter_people_order_preserved():
    types = list(PersonType)
    t1 = types[0]
    people = [_FP_PersonStub(t1, f"User{i}", f"BU{i % 2}", f"user{i}@ex.org", "Role") for i in range(6)]
    vc = _make_vc_with_people(people)
    res = vc.filter_people(name=r"User[0-5]")
    assert res == people


def test_filter_people_type_string():
    types = list(PersonType)
    if len(types) < 2:
        pytest.skip("Need at least two PersonType members")
    t1, t2 = types[:2]
    people = [
        _FP_PersonStub(t1, "Alice"),
        _FP_PersonStub(t2, "Bob"),
        _FP_PersonStub(t1, "Aaron"),
    ]
    vc = _make_vc_with_people(people)
    res = vc.filter_people(type=t1.value)
    assert _people_names(res) == ["Alice", "Aaron"]


def test_filter_people_type_iterable_list():
    types = list(PersonType)
    if len(types) < 3:
        pytest.skip("Need at least three PersonType members")
    t1, t2, t3 = types[:3]
    people = [
        _FP_PersonStub(t1, "Alice"),
        _FP_PersonStub(t2, "Bob"),
        _FP_PersonStub(t3, "Charlie"),
        _FP_PersonStub(t1, "Aaron"),
    ]
    vc = _make_vc_with_people(people)
    res = vc.filter_people(type=[t2.value, t3.value])
    assert _people_names(res) == ["Bob", "Charlie"]


def test_filter_people_type_generator():
    types = list(PersonType)
    if len(types) < 2:
        pytest.skip("Need at least two PersonType members")
    t1, t2 = types[:2]
    people = [
        _FP_PersonStub(t1, "Alice"),
        _FP_PersonStub(t2, "Bob"),
        _FP_PersonStub(t1, "Aaron"),
    ]
    vc = _make_vc_with_people(people)
    gen = (x for x in [t1.value])
    res = vc.filter_people(type=gen)
    assert _people_names(res) == ["Alice", "Aaron"]


def test_filter_people_type_with_duplicates_in_iterable():
    types = list(PersonType)
    t1 = types[0]
    people = [
        _FP_PersonStub(t1, "Alice"),
        _FP_PersonStub(t1, "Aaron"),
    ]
    vc = _make_vc_with_people(people)
    res = vc.filter_people(type=[t1.value, t1.value, t1.value])
    assert _people_names(res) == ["Alice", "Aaron"]


def test_filter_people_name_regex_simple():
    t = list(PersonType)[0]
    people = [
        _FP_PersonStub(t, "Alice"),
        _FP_PersonStub(t, "Bob"),
        _FP_PersonStub(t, "Alicia"),
    ]
    vc = _make_vc_with_people(people)
    res = vc.filter_people(name=r"^Ali")
    assert _people_names(res) == ["Alice", "Alicia"]


def test_filter_people_name_regex_case_sensitivity():
    t = list(PersonType)[0]
    people = [
        _FP_PersonStub(t, "Alice"),
        _FP_PersonStub(t, "alice"),
        _FP_PersonStub(t, "ALICE"),
    ]
    vc = _make_vc_with_people(people)
    res = vc.filter_people(name=r"^Alice$")
    assert _people_names(res) == ["Alice"]


def test_filter_people_business_unit_regex():
    t = list(PersonType)[0]
    people = [
        _FP_PersonStub(t, "Alice", "Engineering"),
        _FP_PersonStub(t, "Bob", "Operations"),
        _FP_PersonStub(t, "Charlie", "Eng-Platform"),
    ]
    vc = _make_vc_with_people(people)
    res = vc.filter_people(business_unit=r"^Eng")
    assert _people_names(res) == ["Alice", "Charlie"]


def test_filter_people_email_regex_special_chars():
    t = list(PersonType)[0]
    people = [
        _FP_PersonStub(t, "Alice", email="alice+dev@example.org"),
        _FP_PersonStub(t, "Bob", email="bob@example.org"),
        _FP_PersonStub(t, "Charlie", email="charlie.test@example.org"),
    ]
    vc = _make_vc_with_people(people)
    res = vc.filter_people(email=r"\+dev@")
    assert _people_names(res) == ["Alice"]


def test_filter_people_role_regex():
    t = list(PersonType)[0]
    people = [
        _FP_PersonStub(t, "Alice", role="Lead Developer"),
        _FP_PersonStub(t, "Bob", role="Developer"),
        _FP_PersonStub(t, "Charlie", role="Security Analyst"),
    ]
    vc = _make_vc_with_people(people)
    res = vc.filter_people(role=r"Developer$")
    assert _people_names(res) == ["Alice", "Bob"]


def test_filter_people_combined_filters():
    types = list(PersonType)
    if len(types) < 2:
        pytest.skip("Need at least two PersonType members")
    t1, t2 = types[:2]
    people = [
        _FP_PersonStub(t1, "Alice", "Engineering", "alice@example.org", "Developer"),
        _FP_PersonStub(t2, "Bob", "Engineering", "bob@example.org", "Developer"),
        _FP_PersonStub(t1, "Aaron", "Engineering", "aaron@example.org", "Manager"),
    ]
    vc = _make_vc_with_people(people)
    res = vc.filter_people(type=t1.value, name=r"^A", role="Developer")
    assert _people_names(res) == ["Alice"]


def test_filter_people_ignores_none_attributes():
    t = list(PersonType)[0]
    people = [
        _FP_PersonStub(t, None, None, None, None),
        _FP_PersonStub(t, "Alice", "Eng", "alice@example.org", "Dev"),
    ]
    vc = _make_vc_with_people(people)
    res = vc.filter_people(name="Alice", business_unit="Eng", email="alice@", role="Dev")
    assert _people_names(res) == ["Alice"]


def test_filter_people_name_non_matching():
    t = list(PersonType)[0]
    people = [
        _FP_PersonStub(t, "Alice"),
        _FP_PersonStub(t, "Bob"),
    ]
    vc = _make_vc_with_people(people)
    assert vc.filter_people(name="^Z") == []


def test_filter_people_inverse_basic():
    t = list(PersonType)[0]
    people = [
        _FP_PersonStub(t, "Alice"),
        _FP_PersonStub(t, "Aaron"),
        _FP_PersonStub(t, "Bob"),
    ]
    vc = _make_vc_with_people(people)
    inv = vc.filter_people(name="^A", inverse=True)
    assert _people_names(inv) == ["Bob"]


def test_filter_people_inverse_all_selected_empty():
    t = list(PersonType)[0]
    people = [_FP_PersonStub(t, "Alice"), _FP_PersonStub(t, "Bob")]
    vc = _make_vc_with_people(people)
    inv = vc.filter_people(name=r".*", inverse=True)
    assert inv == []


def test_filter_people_inverse_on_empty_selection_returns_all():
    t = list(PersonType)[0]
    people = [_FP_PersonStub(t, "Alice"), _FP_PersonStub(t, "Bob")]
    vc = _make_vc_with_people(people)
    inv = vc.filter_people(name="^Z", inverse=True)
    assert _people_names(inv) == ["Alice", "Bob"]


def test_filter_people_inverse_complement():
    t = list(PersonType)[0]
    people = [
        _FP_PersonStub(t, "Alice"),
        _FP_PersonStub(t, "Aaron"),
        _FP_PersonStub(t, "Bob"),
        _FP_PersonStub(t, "Charlie"),
    ]
    vc = _make_vc_with_people(people)
    filt = vc.filter_people(name="^A")
    inv = vc.filter_people(name="^A", inverse=True)
    assert set(filt).isdisjoint(inv)
    assert sorted(_people_names(filt) + _people_names(inv)) == sorted(["Alice", "Aaron", "Bob", "Charlie"])


def test_filter_people_multiple_calls_idempotent():
    t = list(PersonType)[0]
    people = [_FP_PersonStub(t, "Alice"), _FP_PersonStub(t, "Aaron"), _FP_PersonStub(t, "Bob")]
    vc = _make_vc_with_people(people)
    r1 = vc.filter_people(name="^A")
    r2 = vc.filter_people(name="^A")
    assert _people_names(r1) == _people_names(r2) == ["Alice", "Aaron"]
    assert r1 is not r2


def test_filter_people_does_not_mutate_people():
    t = list(PersonType)[0]
    people = [_FP_PersonStub(t, "Alice"), _FP_PersonStub(t, "Bob")]
    vc = _make_vc_with_people(people)
    before_ids = [id(p) for p in vc.people]
    _ = vc.filter_people(name="Alice")
    after_ids = [id(p) for p in vc.people]
    assert before_ids == after_ids


def test_filter_people_result_is_new_list_each_call():
    t = list(PersonType)[0]
    people = [_FP_PersonStub(t, "Alice"), _FP_PersonStub(t, "Aaron")]
    vc = _make_vc_with_people(people)
    a = vc.filter_people(name="^A")
    b = vc.filter_people(name="^A")
    assert a is not b
    assert a[0] is b[0]


@pytest.mark.parametrize(
    "regex,expected",
    [
        (r"^Al", ["Alice"]),
        (r"a", ["Charlie"]),  # case sensitive
        (r".*", ["Alice", "Bob", "Charlie"]),
        (r"nomatch", []),
    ],
)
def test_filter_people_parametrized_name(regex, expected):
    t = list(PersonType)[0]
    people = [
        _FP_PersonStub(t, "Alice"),
        _FP_PersonStub(t, "Bob"),
        _FP_PersonStub(t, "Charlie"),
    ]
    vc = _make_vc_with_people(people)
    res = vc.filter_people(name=regex)
    assert sorted(_people_names(res)) == sorted(expected)


def test_filter_people_type_parametrized_forms():
    types = list(PersonType)
    if len(types) < 2:
        pytest.skip("Need at least two PersonType members")
    t1, t2 = types[:2]
    people = [
        _FP_PersonStub(t1, "Alice"),
        _FP_PersonStub(t2, "Bob"),
        _FP_PersonStub(t1, "Aaron"),
    ]
    vc = _make_vc_with_people(people)

    # str
    r_str = vc.filter_people(type=t1.value)
    assert _people_names(r_str) == ["Alice", "Aaron"]

    # list
    r_list = vc.filter_people(type=[t2.value])
    assert _people_names(r_list) == ["Bob"]

    # tuple (multiple)
    r_tuple = vc.filter_people(type=(t1.value, t2.value))
    assert _people_names(r_tuple) == ["Alice", "Bob", "Aaron"]


def test_filter_people_large_dataset_subset():
    t = list(PersonType)[0]
    people = [
        _FP_PersonStub(
            t,
            f"User{i}",
            business_unit="Engineering" if i % 3 == 0 else "Ops",
            email=f"user{i}@example.org",
            role="Dev" if i % 5 else "Lead",
        )
        for i in range(200)
    ]
    vc = _make_vc_with_people(people)
    # Select engineering dev users with id ending in 0
    res = vc.filter_people(business_unit="Eng", role="Dev", name=r"0$")
    expected = [
        p.name for p in people if p.business_unit.startswith("Eng") and p.role == "Dev" and re.search(r"0$", p.name)
    ]
    assert _people_names(res) == expected


def test_filter_people_complex_combination_multiple_criteria():
    types = list(PersonType)
    t1 = types[0]
    people = [
        _FP_PersonStub(t1, "Alice Smith", "Engineering", "alice.smith@example.org", "Lead Developer"),
        _FP_PersonStub(t1, "Alice Jones", "Engineering", "alice.j@example.org", "Developer"),
        _FP_PersonStub(t1, "Bob Stone", "Operations", "bob.stone@example.org", "Developer"),
        _FP_PersonStub(t1, "Charlie", "Engineering", "charlie@example.org", "QA"),
    ]
    vc = _make_vc_with_people(people)
    res = vc.filter_people(name=r"Alice", business_unit=r"Engineering", email=r"@example\.org$", role="Developer$")
    assert _people_names(res) == ["Alice Smith", "Alice Jones"]


# ------------------ end VersionConfig.filter_people tests -------------------


# --------------- VersionConfig.report_sent_date property tests ---------------


def make_version_config(dates: list[Date]) -> VersionConfig:
    return VersionConfig(
        version=ProjectVersion.from_str("v1.0"),
        id="PRJ",
        name="Project",
        version_description="Desc",
        risk_due_dates={},  # not needed for report_sent_date property
        targets=[],
        dates=dates,
        people=[],
    )


def test_report_sent_date_no_dates():
    vc = make_version_config([])
    assert vc.report_sent_date is None


def test_report_sent_date_only_review():
    d = Date(type=DateType.review, date=SeretoDate("10-Jan-2024"))
    vc = make_version_config([d])
    assert vc.report_sent_date == SeretoDate("10-Jan-2024")


def test_report_sent_date_only_report_sent():
    d = Date(type=DateType.report_sent, date=SeretoDate("15-Feb-2024"))
    vc = make_version_config([d])
    assert vc.report_sent_date == SeretoDate("15-Feb-2024")


def test_report_sent_date_only_pentest_ongoing_range():
    r = Date(
        type=DateType.pentest_ongoing,
        date=DateRange(start=SeretoDate("01-Mar-2024"), end=SeretoDate("05-Mar-2024")),
    )
    vc = make_version_config([r])
    # For a range the end date should be used
    assert vc.report_sent_date == SeretoDate("05-Mar-2024")


def test_report_sent_date_review_after_pentest_range():
    pentest = Date(
        type=DateType.pentest_ongoing,
        date=DateRange(start=SeretoDate("01-Apr-2024"), end=SeretoDate("05-Apr-2024")),
    )
    review = Date(type=DateType.review, date=SeretoDate("07-Apr-2024"))
    vc = make_version_config([pentest, review])
    assert vc.report_sent_date == SeretoDate("07-Apr-2024")


def test_report_sent_date_report_sent_after_review_and_pentest():
    pentest = Date(
        type=DateType.pentest_ongoing,
        date=DateRange(start=SeretoDate("01-May-2024"), end=SeretoDate("03-May-2024")),
    )
    review = Date(type=DateType.review, date=SeretoDate("04-May-2024"))
    report_sent = Date(type=DateType.report_sent, date=SeretoDate("06-May-2024"))
    vc = make_version_config([pentest, review, report_sent])
    assert vc.report_sent_date == SeretoDate("06-May-2024")


def test_report_sent_date_multiple_reviews_picks_latest():
    review1 = Date(type=DateType.review, date=SeretoDate("10-Jun-2024"))
    review2 = Date(type=DateType.review, date=SeretoDate("12-Jun-2024"))
    vc = make_version_config([review1, review2])
    assert vc.report_sent_date == SeretoDate("12-Jun-2024")


def test_report_sent_date_multiple_pentest_ranges_picks_latest_end():
    p1 = Date(
        type=DateType.pentest_ongoing,
        date=DateRange(start=SeretoDate("01-Jul-2024"), end=SeretoDate("05-Jul-2024")),
    )
    p2 = Date(
        type=DateType.pentest_ongoing,
        date=DateRange(start=SeretoDate("10-Jul-2024"), end=SeretoDate("15-Jul-2024")),
    )
    vc = make_version_config([p1, p2])
    assert vc.report_sent_date == SeretoDate("15-Jul-2024")


def test_report_sent_date_ignores_other_types_and_finds_latest_relevant():
    sow_sent = Date(type=DateType.sow_sent, date=SeretoDate("20-Aug-2024"))
    sow_sent_2 = Date(type=DateType.sow_sent, date=SeretoDate("18-Aug-2024"))
    report_sent = Date(type=DateType.report_sent, date=SeretoDate("22-Aug-2024"))
    vc = make_version_config([sow_sent_2, sow_sent, report_sent])
    assert vc.report_sent_date == SeretoDate("22-Aug-2024")


def test_report_sent_date_no_relevant_date():
    sow_sent = Date(type=DateType.sow_sent, date=SeretoDate("20-Aug-2024"))
    sow_sent_2 = Date(type=DateType.sow_sent, date=SeretoDate("18-Aug-2024"))
    vc = make_version_config([sow_sent_2, sow_sent])
    assert vc.report_sent_date is None


def test_report_sent_date_unsorted_input():
    # Provide dates in random order to ensure chronological selection
    d1 = Date(type=DateType.review, date=SeretoDate("05-Sep-2024"))
    d2 = Date(type=DateType.report_sent, date=SeretoDate("07-Sep-2024"))
    d3 = Date(
        type=DateType.pentest_ongoing, date=DateRange(start=SeretoDate("01-Sep-2024"), end=SeretoDate("03-Sep-2024"))
    )
    vc = make_version_config([d1, d3, d2])
    assert vc.report_sent_date == SeretoDate("07-Sep-2024")


def test_report_sent_date_all_three_types_mixed():
    pentest = Date(
        type=DateType.pentest_ongoing,
        date=DateRange(start=SeretoDate("01-Nov-2024"), end=SeretoDate("04-Nov-2024")),
    )
    review = Date(type=DateType.review, date=SeretoDate("06-Nov-2024"))
    report_sent = Date(type=DateType.report_sent, date=SeretoDate("08-Nov-2024"))
    vc = make_version_config([review, pentest, report_sent])
    assert vc.report_sent_date == SeretoDate("08-Nov-2024")


def test_report_sent_is_not_last_date():
    pentest = Date(
        type=DateType.pentest_ongoing,
        date=DateRange(start=SeretoDate("01-Nov-2024"), end=SeretoDate("07-Nov-2024")),
    )
    review = Date(type=DateType.review, date=SeretoDate("05-Nov-2024"))
    report_sent = Date(type=DateType.report_sent, date=SeretoDate("05-Nov-2024"))
    vc = make_version_config([review, pentest, report_sent])
    assert vc.report_sent_date == SeretoDate("05-Nov-2024")


@pytest.mark.parametrize(
    "dates,expected",
    [
        ([], None),
        ([Date(type=DateType.review, date=SeretoDate("01-Dec-2024"))], SeretoDate("01-Dec-2024")),
        (
            [
                Date(type=DateType.review, date=SeretoDate("01-Dec-2024")),
                Date(type=DateType.report_sent, date=SeretoDate("05-Dec-2024")),
            ],
            SeretoDate("05-Dec-2024"),
        ),
        (
            [
                Date(
                    type=DateType.pentest_ongoing,
                    date=DateRange(start=SeretoDate("01-Dec-2024"), end=SeretoDate("03-Dec-2024")),
                ),
                Date(type=DateType.review, date=SeretoDate("04-Dec-2024")),
            ],
            SeretoDate("04-Dec-2024"),
        ),
        (
            [
                Date(type=DateType.review, date=SeretoDate("10-Dec-2024")),
                Date(
                    type=DateType.pentest_ongoing,
                    date=DateRange(start=SeretoDate("05-Dec-2024"), end=SeretoDate("12-Dec-2024")),
                ),
            ],
            SeretoDate("12-Dec-2024"),
        ),
    ],
)
def test_report_sent_date_parametrized(dates, expected):
    vc = make_version_config(dates)
    assert vc.report_sent_date == expected


def test_report_sent_date_not_mutated_on_access():
    # Accessing property should not alter underlying dates list
    d1 = Date(type=DateType.review, date=SeretoDate("01-Jan-2025"))
    d2 = Date(type=DateType.report_sent, date=SeretoDate("03-Jan-2025"))
    vc = make_version_config([d1, d2])
    before = list(vc.dates)
    _ = vc.report_sent_date
    after = list(vc.dates)
    assert before == after


def test_report_sent_date_with_many_entries():
    dates = [
        Date(type=DateType.review, date=SeretoDate("01-Feb-2025")),
        Date(type=DateType.review, date=SeretoDate("05-Feb-2025")),
        Date(
            type=DateType.pentest_ongoing,
            date=DateRange(start=SeretoDate("02-Feb-2025"), end=SeretoDate("06-Feb-2025")),
        ),
        Date(type=DateType.report_sent, date=SeretoDate("07-Feb-2025")),
        Date(
            type=DateType.pentest_ongoing,
            date=DateRange(start=SeretoDate("08-Feb-2025"), end=SeretoDate("10-Feb-2025")),
        ),
    ]
    vc = make_version_config(dates)
    assert vc.report_sent_date == SeretoDate("07-Feb-2025")


# -------------------- end report_sent_date property tests --------------------

# --------------- VersionConfig.total_open_risks property tests ---------------


class _StubRisks:
    def __init__(self, sum_open: int):
        self.sum_open = sum_open


class _StubFindings:
    def __init__(self, sum_open: int):
        self.risks = _StubRisks(sum_open)
        # noise attributes that must not affect total_open_risks
        self.sum_closed = 999999  # should be ignored


class _StubTarget:
    def __init__(self, sum_open: int):
        self.findings = _StubFindings(sum_open)


def make_version_config_with_open_risks(open_counts: list[int]) -> VersionConfig:
    return VersionConfig(
        version=ProjectVersion.from_str("v1.0"),
        id="PRJ",
        name="Project",
        version_description="Desc",
        risk_due_dates={},
        targets=[_StubTarget(c) for c in open_counts],
        dates=[],
        people=[],
    )


def test_total_open_risks_no_targets():
    vc = make_version_config_with_open_risks([])
    assert vc.total_open_risks == 0


def test_total_open_risks_single_zero():
    vc = make_version_config_with_open_risks([0])
    assert vc.total_open_risks == 0


def test_total_open_risks_single_nonzero():
    vc = make_version_config_with_open_risks([7])
    assert vc.total_open_risks == 7


def test_total_open_risks_multiple_targets():
    vc = make_version_config_with_open_risks([1, 3, 5, 0, 2])
    assert vc.total_open_risks == 11


def test_total_open_risks_large_numbers():
    counts = [10_000, 250_000, 1_000_000]
    vc = make_version_config_with_open_risks(counts)
    assert vc.total_open_risks == sum(counts)


def test_total_open_risks_mutation_reflected():
    vc = make_version_config_with_open_risks([2, 3])
    assert vc.total_open_risks == 5
    # mutate underlying object
    vc.targets[0].findings.risks.sum_open = 10
    assert vc.total_open_risks == 13
    vc.targets[1].findings.risks.sum_open = 0
    assert vc.total_open_risks == 10


def test_total_open_risks_add_target_manually():
    vc = make_version_config_with_open_risks([4, 6])
    assert vc.total_open_risks == 10
    vc.targets.append(_StubTarget(9))  # bypass add_target to avoid pydantic validation
    assert vc.total_open_risks == 19


def test_total_open_risks_remove_target():
    vc = make_version_config_with_open_risks([5, 8, 1])
    assert vc.total_open_risks == 14
    del vc.targets[1]
    assert vc.total_open_risks == 6


def test_total_open_risks_order_irrelevant():
    counts_a = [4, 1, 7, 3]
    counts_b = list(reversed(counts_a))
    vc_a = make_version_config_with_open_risks(counts_a)
    vc_b = make_version_config_with_open_risks(counts_b)
    assert vc_a.total_open_risks == vc_b.total_open_risks == sum(counts_a)


def test_total_open_risks_ignores_non_sum_open_fields():
    vc = make_version_config_with_open_risks([2])
    # Add misleading attribute at target level
    vc.targets[0].findings.sum_open = 999  # should not be used (property drills to findings.risks.sum_open)
    assert vc.total_open_risks == 2


def test_total_open_risks_not_cached():
    vc = make_version_config_with_open_risks([1])
    first = vc.total_open_risks
    vc.targets[0].findings.risks.sum_open = 5
    second = vc.total_open_risks
    assert first == 1 and second == 5


@pytest.mark.parametrize(
    "counts,expected",
    [
        ([], 0),
        ([0], 0),
        ([1], 1),
        ([0, 0, 0], 0),
        ([1, 2, 3], 6),
        ([10, 0, 5, 5], 20),
    ],
)
def test_total_open_risks_parametrized(counts, expected):
    vc = make_version_config_with_open_risks(counts)
    assert vc.total_open_risks == expected


def test_total_open_risks_does_not_mutate_targets():
    counts = [1, 2, 3]
    vc = make_version_config_with_open_risks(counts)
    before_ids = [id(t) for t in vc.targets]
    _ = vc.total_open_risks
    after_ids = [id(t) for t in vc.targets]
    assert before_ids == after_ids
    assert [t.findings.risks.sum_open for t in vc.targets] == counts


# ------------------ end total_open_risks property tests ------------------

# ---------------- VersionConfig.sum_risks property tests ---------------------


class _SumRisksStub:
    """Simple Risks-like object supporting addition for testing VersionConfig.sum_risks."""

    __slots__ = ("critical", "high", "medium", "low", "info", "sum_open")

    def __init__(self, critical=0, high=0, medium=0, low=0, info=0):
        self.critical = critical
        self.high = high
        self.medium = medium
        self.low = low
        self.info = info
        # emulate existing attribute accessed elsewhere (not required here, but consistent)
        self.sum_open = critical + high + medium + low + info

    def __add__(self, other):
        if not isinstance(other, _SumRisksStub):
            return NotImplemented
        return _SumRisksStub(
            self.critical + other.critical,
            self.high + other.high,
            self.medium + other.medium,
            self.low + other.low,
            self.info + other.info,
        )

    def as_tuple(self):
        return (self.critical, self.high, self.medium, self.low, self.info)

    def __repr__(self):
        return f"_SumRisksStub(c={self.critical},h={self.high},m={self.medium},l={self.low},i={self.info})"


class _SumRisksFindingsStub:
    def __init__(self, risks: _SumRisksStub):
        self.risks = risks


class _SumRisksTargetStub:
    """Mimics only the attributes VersionConfig needs (findings.risks)."""

    def __init__(self, risks: _SumRisksStub):
        self.findings = _SumRisksFindingsStub(risks)


def make_version_config_with_risk_objects(risk_objs: list[_SumRisksStub]) -> VersionConfig:
    return VersionConfig(
        version=ProjectVersion.from_str("v1.0"),
        id="PRJ",
        name="Project",
        version_description="Desc",
        risk_due_dates={},
        targets=[_SumRisksTargetStub(r) for r in risk_objs],
        dates=[],
        people=[],
    )


def _aggregate_manual(risk_objs: list[_SumRisksStub]) -> tuple[int, int, int, int, int]:
    return tuple(sum(getattr(r, attr) for r in risk_objs) for attr in ("critical", "high", "medium", "low", "info"))


def test_sum_risks_single_target_identity():
    r = _SumRisksStub(critical=1, high=2, medium=3, low=4, info=5)
    vc = make_version_config_with_risk_objects([r])
    result = vc.sum_risks
    assert result is r  # reduce should return the single element unchanged
    assert result.as_tuple() == (1, 2, 3, 4, 5)


def test_sum_risks_two_targets_addition():
    a = _SumRisksStub(1, 0, 2, 0, 1)
    b = _SumRisksStub(0, 3, 1, 4, 0)
    vc = make_version_config_with_risk_objects([a, b])
    res = vc.sum_risks
    # Should be a new object (since a + b creates new)
    assert res is not a and res is not b
    assert res.as_tuple() == (1, 3, 3, 4, 1)


def test_sum_risks_multiple_targets_order_independent():
    objs = [
        _SumRisksStub(1, 2, 0, 0, 1),
        _SumRisksStub(0, 1, 3, 1, 0),
        _SumRisksStub(2, 0, 1, 4, 2),
    ]
    vc_a = make_version_config_with_risk_objects(list(objs))
    vc_b = make_version_config_with_risk_objects(list(reversed(objs)))
    expected = _aggregate_manual(objs)
    assert vc_a.sum_risks.as_tuple() == expected
    assert vc_b.sum_risks.as_tuple() == expected


def test_sum_risks_large_numbers():
    a = _SumRisksStub(10_000, 20_000, 30_000, 40_000, 50_000)
    b = _SumRisksStub(1, 2, 3, 4, 5)
    c = _SumRisksStub(999_999, 0, 0, 0, 1)
    vc = make_version_config_with_risk_objects([a, b, c])
    res = vc.sum_risks
    assert res.as_tuple() == (
        10_000 + 1 + 999_999,
        20_000 + 2 + 0,
        30_000 + 3 + 0,
        40_000 + 4 + 0,
        50_000 + 5 + 1,
    )


def test_sum_risks_mutation_reflected_on_reaccess():
    a = _SumRisksStub(1, 1, 1, 1, 1)
    b = _SumRisksStub(2, 2, 2, 2, 2)
    vc = make_version_config_with_risk_objects([a, b])
    first = vc.sum_risks.as_tuple()
    assert first == (3, 3, 3, 3, 3)
    # mutate underlying risk object
    a.high = 10
    a.sum_open = a.critical + a.high + a.medium + a.low + a.info
    second = vc.sum_risks.as_tuple()
    assert second == (3, 12, 3, 3, 3)


def test_sum_risks_result_does_not_mutate_underlying_for_multiple():
    a = _SumRisksStub(1, 1, 1, 1, 1)
    b = _SumRisksStub(2, 2, 2, 2, 2)
    vc = make_version_config_with_risk_objects([a, b])
    res = vc.sum_risks
    # modify aggregated result
    res.critical = 999
    # underlying must remain unchanged
    assert a.critical == 1 and b.critical == 2
    # Recompute property -> unaffected by modification to previous aggregated object
    again = vc.sum_risks
    assert again.as_tuple() == (3, 3, 3, 3, 3)


def test_sum_risks_does_not_reorder_targets():
    objs = [
        _SumRisksStub(1, 0, 0, 0, 0),
        _SumRisksStub(0, 1, 0, 0, 0),
        _SumRisksStub(0, 0, 1, 0, 0),
    ]
    vc = make_version_config_with_risk_objects(objs)
    before_ids = [id(t) for t in vc.targets]
    _ = vc.sum_risks
    after_ids = [id(t) for t in vc.targets]
    assert before_ids == after_ids


def test_sum_risks_empty_returns_zero_object():
    vc = make_version_config_with_risk_objects([])
    res = vc.sum_risks  # desired: no exception
    for attr in ("critical", "high", "medium", "low", "info"):
        assert getattr(res, attr) == 0
    assert res.sum_open == 0


def test_sum_risks_empty_mutation_does_not_persist():
    vc = make_version_config_with_risk_objects([])
    first = vc.sum_risks
    # Mutate returned object (should not affect future accesses once implemented)
    if hasattr(first, "critical"):
        first.critical = 999
    second = vc.sum_risks
    # Second access should still yield zeros
    for attr in ("critical", "high", "medium", "low", "info"):
        assert getattr(second, attr) == 0


def test_sum_risks_empty_idempotent():
    vc = make_version_config_with_risk_objects([])
    a = vc.sum_risks
    b = vc.sum_risks
    # Both accesses should yield objects that (a) compare equal via attributes and
    # (b) may or may not be the same identity (implementation choice). We assert attribute equality only.
    for attr in ("critical", "high", "medium", "low", "info"):
        assert getattr(a, attr) == getattr(b, attr) == 0


@pytest.mark.parametrize(
    "risk_sets,expected",
    [
        ([(0, 0, 0, 0, 0)], (0, 0, 0, 0, 0)),
        ([(1, 2, 3, 4, 5)], (1, 2, 3, 4, 5)),
        ([(1, 0, 0, 0, 0), (0, 1, 2, 0, 3)], (1, 1, 2, 0, 3)),
        ([(2, 2, 2, 2, 2), (3, 1, 0, 4, 0), (0, 5, 1, 0, 6)], (5, 8, 3, 6, 8)),
    ],
)
def test_sum_risks_parametrized(risk_sets, expected):
    objs = [_SumRisksStub(*vals) for vals in risk_sets]
    vc = make_version_config_with_risk_objects(objs)
    assert vc.sum_risks.as_tuple() == expected


def test_sum_risks_many_targets_scaling():
    objs = [_SumRisksStub(i % 3, i % 5, i % 7, i % 11, i % 13) for i in range(1, 51)]
    vc = make_version_config_with_risk_objects(objs)
    res = vc.sum_risks.as_tuple()
    manual = _aggregate_manual(objs)
    assert res == manual


# ------------------ end sum_risks property tests ------------------

# --------------------- VersionConfig.report_name property tests ---------------------


def _make_vc_from_id_ver(proj_id: str, version_str: str) -> VersionConfig:
    return VersionConfig(
        version=ProjectVersion.from_str(version_str),
        id=proj_id,
        name="Some Name",
        version_description="Desc",
        risk_due_dates={},
        targets=[],
        dates=[],
        people=[],
    )


def test_report_name_initial_version_no_suffix():
    vc = _make_vc_from_id_ver("PRJ", "v1.0")
    assert vc.report_name == "PRJ - Report.pdf"


def test_report_name_minor_version_included():
    vc = _make_vc_from_id_ver("PRJ", "v1.1")
    assert vc.report_name == "PRJ - Report v1.1.pdf"


def test_report_name_major_version_included():
    vc = _make_vc_from_id_ver("ABC", "v2.0")
    assert vc.report_name == "ABC - Report v2.0.pdf"


def test_report_name_id_with_spaces_and_symbols():
    vc = _make_vc_from_id_ver("My Project-01", "v1.2")
    assert vc.report_name == "My Project-01 - Report v1.2.pdf"


def test_report_name_stability_multiple_access():
    vc = _make_vc_from_id_ver("PRJ", "v1.3")
    first = vc.report_name
    second = vc.report_name
    assert first == second == "PRJ - Report v1.3.pdf"


def test_report_name_updates_when_version_changes():
    vc = _make_vc_from_id_ver("PRJ", "v1.0")
    assert vc.report_name == "PRJ - Report.pdf"
    vc.version = ProjectVersion.from_str("v1.4")
    assert vc.report_name == "PRJ - Report v1.4.pdf"
    vc.version = ProjectVersion.from_str("v1.0")  # revert back to baseline
    assert vc.report_name == "PRJ - Report.pdf"


def test_report_name_no_trailing_or_leading_spaces():
    vc = _make_vc_from_id_ver("PRJ", "v3.0")
    name = vc.report_name
    assert name == name.strip()
    assert "  " not in name


def test_report_name_different_ids_independent():
    vc1 = _make_vc_from_id_ver("PRJ1", "v1.0")
    vc2 = _make_vc_from_id_ver("PRJ2", "v1.5")
    assert vc1.report_name == "PRJ1 - Report.pdf"
    assert vc2.report_name == "PRJ2 - Report v1.5.pdf"


def test_report_name_case_sensitivity_in_id():
    vc = _make_vc_from_id_ver("prj", "v1.2")
    assert vc.report_name == "prj - Report v1.2.pdf"


def test_report_name_large_version_numbers():
    vc = _make_vc_from_id_ver("PRJ", "v10.7")
    assert vc.report_name == "PRJ - Report v10.7.pdf"


def test_report_name_multiple_changes_sequence():
    vc = _make_vc_from_id_ver("SEQ", "v1.0")
    expected = [
        ("v1.0", "SEQ - Report.pdf"),
        ("v1.1", "SEQ - Report v1.1.pdf"),
        ("v2.0", "SEQ - Report v2.0.pdf"),
        ("v1.0", "SEQ - Report.pdf"),
    ]
    for ver, exp in expected:
        vc.version = ProjectVersion.from_str(ver)
        assert vc.report_name == exp


@pytest.mark.parametrize(
    "proj_id,version,expected",
    [
        ("PRJ", "v1.0", "PRJ - Report.pdf"),
        ("PRJ", "v1.1", "PRJ - Report v1.1.pdf"),
        ("ACME", "v2.0", "ACME - Report v2.0.pdf"),
        ("X", "v9.9", "X - Report v9.9.pdf"),
        ("Complex ID_123", "v1.2", "Complex ID_123 - Report v1.2.pdf"),
    ],
)
def test_report_name_parametrized(proj_id, version, expected):
    vc = _make_vc_from_id_ver(proj_id, version)
    assert vc.report_name == expected


def test_report_name_does_not_mutate_state():
    vc = _make_vc_from_id_ver("IMMUT", "v1.2")
    before_id = vc.id
    before_version = vc.version
    _ = vc.report_name
    assert vc.id == before_id
    assert vc.version == before_version


# ------------------- end VersionConfig.report_name property tests -------------------

# --------------------- VersionConfig.sow_name property tests ---------------------


def test_sow_name_initial_version_no_suffix():
    vc = _make_vc_from_id_ver("PRJ", "v1.0")
    assert vc.sow_name == "PRJ - Statement of Work.pdf"


def test_sow_name_minor_version_included():
    vc = _make_vc_from_id_ver("PRJ", "v1.1")
    assert vc.sow_name == "PRJ - Statement of Work v1.1.pdf"


def test_sow_name_major_version_included():
    vc = _make_vc_from_id_ver("ACME", "v2.0")
    assert vc.sow_name == "ACME - Statement of Work v2.0.pdf"


def test_sow_name_id_with_spaces_and_symbols():
    vc = _make_vc_from_id_ver("My Project-01", "v1.2")
    assert vc.sow_name == "My Project-01 - Statement of Work v1.2.pdf"


def test_sow_name_stability_multiple_access():
    vc = _make_vc_from_id_ver("PRJ", "v1.3")
    first = vc.sow_name
    second = vc.sow_name
    assert first == second == "PRJ - Statement of Work v1.3.pdf"


def test_sow_name_updates_when_version_changes():
    vc = _make_vc_from_id_ver("PRJ", "v1.0")
    assert vc.sow_name == "PRJ - Statement of Work.pdf"
    vc.version = ProjectVersion.from_str("v1.4")
    assert vc.sow_name == "PRJ - Statement of Work v1.4.pdf"
    vc.version = ProjectVersion.from_str("v1.0")
    assert vc.sow_name == "PRJ - Statement of Work.pdf"


def test_sow_name_no_trailing_or_leading_spaces():
    vc = _make_vc_from_id_ver("PRJ", "v3.0")
    name = vc.sow_name
    assert name == name.strip()
    assert "  " not in name


def test_sow_name_different_ids_independent():
    vc1 = _make_vc_from_id_ver("PRJ1", "v1.0")
    vc2 = _make_vc_from_id_ver("PRJ2", "v1.5")
    assert vc1.sow_name == "PRJ1 - Statement of Work.pdf"
    assert vc2.sow_name == "PRJ2 - Statement of Work v1.5.pdf"


def test_sow_name_case_sensitivity_in_id():
    vc = _make_vc_from_id_ver("prj", "v1.2")
    assert vc.sow_name == "prj - Statement of Work v1.2.pdf"


def test_sow_name_large_version_numbers():
    vc = _make_vc_from_id_ver("PRJ", "v10.7")
    assert vc.sow_name == "PRJ - Statement of Work v10.7.pdf"


def test_sow_name_multiple_changes_sequence():
    vc = _make_vc_from_id_ver("SEQ", "v1.0")
    expected = [
        ("v1.0", "SEQ - Statement of Work.pdf"),
        ("v1.1", "SEQ - Statement of Work v1.1.pdf"),
        ("v2.0", "SEQ - Statement of Work v2.0.pdf"),
        ("v1.0", "SEQ - Statement of Work.pdf"),
    ]
    for ver, exp in expected:
        vc.version = ProjectVersion.from_str(ver)
        assert vc.sow_name == exp


@pytest.mark.parametrize(
    "proj_id,version,expected",
    [
        ("PRJ", "v1.0", "PRJ - Statement of Work.pdf"),
        ("PRJ", "v1.1", "PRJ - Statement of Work v1.1.pdf"),
        ("ACME", "v2.0", "ACME - Statement of Work v2.0.pdf"),
        ("X", "v9.9", "X - Statement of Work v9.9.pdf"),
        ("Complex ID_123", "v1.2", "Complex ID_123 - Statement of Work v1.2.pdf"),
    ],
)
def test_sow_name_parametrized(proj_id, version, expected):
    vc = _make_vc_from_id_ver(proj_id, version)
    assert vc.sow_name == expected


def test_sow_name_does_not_mutate_state():
    vc = _make_vc_from_id_ver("IMMUT", "v1.2")
    before_id = vc.id
    before_version = vc.version
    _ = vc.sow_name
    assert vc.id == before_id
    assert vc.version == before_version


def test_sow_name_reversion_from_higher_version():
    vc = _make_vc_from_id_ver("REV", "v2.0")
    assert vc.sow_name == "REV - Statement of Work v2.0.pdf"
    vc.version = ProjectVersion.from_str("v1.0")
    assert vc.sow_name == "REV - Statement of Work.pdf"


def test_sow_name_sequential_minor_versions():
    vc = _make_vc_from_id_ver("MINOR", "v1.0")
    for minor in range(1, 6):
        ver = f"v1.{minor}"
        vc.version = ProjectVersion.from_str(ver)
        assert vc.sow_name == f"MINOR - Statement of Work {ver}.pdf"


# ------------------- end VersionConfig.sow_name property tests -------------------


# ------------------- validate_target_ids_unchanged tests -------------------


def _ids_config(*targets: dict) -> ConfigModel:
    return ConfigModel.model_validate(
        {
            "sereto_version": "1.0.0",
            "version_configs": {
                "v1.0": {
                    "id": "PRJ",
                    "name": "Project",
                    "version_description": "Initial",
                    "targets": list(targets),
                    "dates": [],
                    "people": [],
                }
            },
        },
        context=TARGET_TEST_CONTEXT,
    )


def _target(id: str | None, name: str, category: str = "sast") -> dict:
    data = {"category": category, "name": name}
    if id is not None:
        data["id"] = id
    return data


@pytest.fixture
def ids_project(tmp_path):
    for directory in ("target_aaa", "target_bbb"):
        (tmp_path / directory).mkdir()
    return tmp_path


def test_target_ids_unchanged_accepts_unchanged_ids_and_renames(ids_project):
    current = _ids_config(_target("aaa", "one"), _target("bbb", "two"))
    updated = _ids_config(_target("aaa", "renamed"), _target("bbb", "two"))

    validate_target_ids_unchanged(current, updated, ids_project)


def test_target_ids_unchanged_rejects_new_id_without_directory(ids_project):
    current = _ids_config(_target("aaa", "one"))
    updated = _ids_config(_target("ccc", "other"))

    with pytest.raises(SeretoValueError, match="does not belong to any existing target"):
        validate_target_ids_unchanged(current, updated, ids_project)


def test_target_ids_unchanged_rejects_replacing_protected_id(ids_project):
    (ids_project / "target_ccc").mkdir()
    current = _ids_config(_target("aaa", "one"))
    updated = _ids_config(_target("ccc", "one"))

    with pytest.raises(SeretoValueError, match="expected 'aaa'"):
        validate_target_ids_unchanged(current, updated, ids_project)


def test_target_ids_unchanged_rejects_swapped_names(ids_project):
    current = _ids_config(_target("aaa", "one"), _target("bbb", "two"))
    updated = _ids_config(_target("aaa", "two"), _target("bbb", "one"))

    with pytest.raises(SeretoValueError, match="rename one target to a temporary name first"):
        validate_target_ids_unchanged(current, updated, ids_project)


def test_target_ids_unchanged_allows_reusing_name_of_removed_target(ids_project):
    current = _ids_config(_target("aaa", "one"), _target("bbb", "two"))
    updated = _ids_config(_target("bbb", "one"))

    validate_target_ids_unchanged(current, updated, ids_project)


def test_target_ids_unchanged_rejects_letter_case_change(ids_project):
    current = _ids_config(_target("aaa", "one"))
    updated = _ids_config(_target("AAA", "renamed"))

    with pytest.raises(SeretoValueError, match="differs only in letter case"):
        validate_target_ids_unchanged(current, updated, ids_project)


@pytest.mark.parametrize("current_id", [None, "missing"])
def test_target_ids_unchanged_allows_repairing_id_without_directory(ids_project, current_id):
    (ids_project / "target_sast_old").mkdir()
    current = _ids_config(_target(current_id, "new"))
    updated = _ids_config(_target("sast_old", "new"))

    validate_target_ids_unchanged(current, updated, ids_project)


def test_target_ids_unchanged_keeps_unprotected_id(ids_project):
    current = _ids_config(_target("missing", "one"))
    updated = _ids_config(_target("missing", "one"))

    validate_target_ids_unchanged(current, updated, ids_project)


# ------------------- end validate_target_ids_unchanged tests -------------------


# ------------------- VersionConfig.select_target tests -------------------


class _ST_DataStub:
    __slots__ = ("id", "category", "name")

    def __init__(self, id: str, category: str, name: str):
        self.id = id
        self.category = category
        self.name = name


class _ST_TargetStub:
    __slots__ = ("data",)

    def __init__(self, id: str, category: str, name: str):
        self.data = _ST_DataStub(id, category, name)


def _make_vc_with_id_targets(spec: list[tuple[str, str, str]]) -> VersionConfig:
    vc = _make_vc_with_targets([])
    vc.targets = [_ST_TargetStub(id, cat, nm) for id, cat, nm in spec]
    return vc


@pytest.mark.parametrize("selector", ["web", "WEB", "Web"])
def test_select_target_by_id_is_case_insensitive(selector):
    vc = _make_vc_with_id_targets([("Web", "dast", "Portal"), ("api", "dast", "API")])

    assert vc.select_target(categories=TARGET_TEST_CONTEXT["categories"], selector=selector).data.id == "Web"


def test_select_target_unknown_id_raises():
    vc = _make_vc_with_id_targets([("web", "dast", "Portal"), ("api", "dast", "API")])

    with pytest.raises(SeretoValueError, match="no target matching selector"):
        vc.select_target(categories=TARGET_TEST_CONTEXT["categories"], selector="other")


# ------------------- end VersionConfig.select_target tests -------------------
