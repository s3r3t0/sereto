from collections.abc import Sequence
from ipaddress import ip_address
from pathlib import Path
from typing import cast

import pytest
import tomlkit
from pydantic import AnyUrl

from sereto.enums import Risk
from sereto.exceptions import SeretoValueError
from sereto.finding import FindingGroup, Findings, SubFinding
from sereto.models.locator import IpLocatorModel, LocatorModel, UrlLocatorModel


def _sf(name: str, locators: Sequence[LocatorModel]) -> SubFinding:
    return SubFinding(name=name, risk=Risk.low, vars={}, path=Path(__file__), locators=list(locators))


def _serialize(locs: Sequence[LocatorModel]) -> list[tuple[str, str]]:
    return [(loc.type, str(loc.value)) for loc in locs]


def _url(value: str) -> AnyUrl:
    return cast(AnyUrl, value)


def _loc_list(*locs: LocatorModel) -> list[LocatorModel]:
    return list(locs)


def test_locators_use_explicit_group_list():
    group = FindingGroup(
        name="web",
        explicit_risk=None,
        sub_findings=[_sf("a", []), _sf("b", [])],
        _target_locators=_loc_list(
            UrlLocatorModel(value=_url("https://target")),
            IpLocatorModel(value=ip_address("10.0.0.1")),
        ),
        _finding_group_locators=_loc_list(
            UrlLocatorModel(value=_url("https://group")),
            IpLocatorModel(value=ip_address("10.0.0.10")),
        ),
        _show_locator_types=["url", "ip"],
    )

    assert _serialize(group.locators) == [
        ("url", "https://group/"),
        ("ip", "10.0.0.10"),
    ]


def test_locators_union_when_all_subfindings_have_entries():
    group = FindingGroup(
        name="api",
        explicit_risk=None,
        sub_findings=[
            _sf(
                "a",
                [
                    UrlLocatorModel(value=_url("https://a")),
                    IpLocatorModel(value=ip_address("192.168.0.1")),
                ],
            ),
            _sf(
                "b",
                [
                    UrlLocatorModel(value=_url("https://b")),
                    UrlLocatorModel(value=_url("https://a")),
                ],
            ),
        ],
        _target_locators=_loc_list(IpLocatorModel(value=ip_address("10.0.0.1"))),
        _finding_group_locators=_loc_list(),
        _show_locator_types=["url", "ip"],
    )

    assert _serialize(group.locators) == [
        ("url", "https://a/"),
        ("ip", "192.168.0.1"),
        ("url", "https://b/"),
    ]


def test_locators_partial_subfindings_include_target_fallback():
    group = FindingGroup(
        name="mixed",
        explicit_risk=None,
        sub_findings=[
            _sf("a", [UrlLocatorModel(value=_url("https://app"))]),
            _sf("b", []),
        ],
        _target_locators=_loc_list(
            IpLocatorModel(value=ip_address("10.10.10.10")),
            UrlLocatorModel(value=_url("https://target")),
        ),
        _finding_group_locators=_loc_list(),
        _show_locator_types=["url", "ip"],
    )

    assert _serialize(group.locators) == [
        ("url", "https://app/"),
        ("ip", "10.10.10.10"),
        ("url", "https://target/"),
    ]


def test_group_subfinding_locators_hide_duplicates():
    group = FindingGroup(
        name="web",
        explicit_risk=None,
        sub_findings=[_sf("a", [UrlLocatorModel(value=_url("https://shared"))])],
        _target_locators=_loc_list(),
        _finding_group_locators=_loc_list(UrlLocatorModel(value=_url("https://shared"))),
        _show_locator_types=["url"],
    )

    assert group.subfinding_locators(group.sub_findings[0]) == []


def test_group_subfinding_locators_return_unique_values():
    group = FindingGroup(
        name="api",
        explicit_risk=None,
        sub_findings=[
            _sf(
                "a",
                [
                    UrlLocatorModel(value=_url("https://group")),
                    IpLocatorModel(value=ip_address("10.0.0.20")),
                ],
            )
        ],
        _target_locators=_loc_list(),
        _finding_group_locators=_loc_list(UrlLocatorModel(value=_url("https://group"))),
        _show_locator_types=["url", "ip"],
    )

    assert _serialize(group.subfinding_locators(group.sub_findings[0])) == [
        ("url", "https://group/"),
        ("ip", "10.0.0.20"),
    ]


def test_group_subfinding_locators_ignore_hidden_types():
    group = FindingGroup(
        name="hidden",
        explicit_risk=None,
        sub_findings=[_sf("a", [IpLocatorModel(value=ip_address("10.1.1.1"))])],
        _target_locators=_loc_list(),
        _finding_group_locators=_loc_list(),
        _show_locator_types=["url"],
    )

    assert group.subfinding_locators(group.sub_findings[0]) == []


def test_subfinding_locators_detects_equality_ignoring_order():
    sub = _sf(
        "ordered",
        [
            UrlLocatorModel(value=_url("https://same")),
            IpLocatorModel(value=ip_address("10.0.0.8")),
        ],
    )
    group = FindingGroup(
        name="order",
        explicit_risk=None,
        sub_findings=[sub],
        _target_locators=_loc_list(),
        _finding_group_locators=_loc_list(
            IpLocatorModel(value=ip_address("10.0.0.8")),
            UrlLocatorModel(value=_url("https://same")),
        ),
        _show_locator_types=["url", "ip"],
    )

    assert group.subfinding_locators(sub) == []


def test_subfinding_locators_return_unique_values_when_group_has_additional_context():
    sub_a = _sf(
        "a",
        [
            UrlLocatorModel(value=_url("https://service-a")),
            UrlLocatorModel(value=_url("https://service-a")),
        ],
    )
    sub_b = _sf("b", [IpLocatorModel(value=ip_address("10.0.0.2"))])
    group = FindingGroup(
        name="with-extra",
        explicit_risk=None,
        sub_findings=[sub_a, sub_b],
        _target_locators=_loc_list(),
        _finding_group_locators=_loc_list(),
        _show_locator_types=["url", "ip"],
    )

    assert _serialize(group.subfinding_locators(sub_a)) == [("url", "https://service-a/")]


def test_subfinding_locators_fallbacks_to_target_when_sub_is_empty():
    empty = _sf("empty", [])
    other = _sf("other", [UrlLocatorModel(value=_url("https://other"))])
    group = FindingGroup(
        name="fallback",
        explicit_risk=None,
        sub_findings=[empty, other],
        _target_locators=_loc_list(
            IpLocatorModel(value=ip_address("172.16.0.1")),
            UrlLocatorModel(value=_url("https://fallback")),
        ),
        _finding_group_locators=_loc_list(),
        _show_locator_types=["ip"],
    )

    assert _serialize(group.subfinding_locators(empty)) == [("ip", "172.16.0.1")]


def test_subfinding_locators_filters_disallowed_types_in_subresults():
    sub_a = _sf(
        "filtered",
        [
            IpLocatorModel(value=ip_address("10.0.0.1")),
            UrlLocatorModel(value=_url("https://hidden")),
        ],
    )
    sub_b = _sf("peer", [IpLocatorModel(value=ip_address("10.0.0.2"))])
    group = FindingGroup(
        name="filter-types",
        explicit_risk=None,
        sub_findings=[sub_a, sub_b],
        _target_locators=_loc_list(),
        _finding_group_locators=_loc_list(),
        _show_locator_types=["ip"],
    )

    assert _serialize(group.subfinding_locators(sub_a)) == [("ip", "10.0.0.1")]


def test_subfinding_locators_returns_empty_when_only_explicit_group_locators_exist():
    sub = _sf("empty", [])
    group = FindingGroup(
        name="explicit",
        explicit_risk=None,
        sub_findings=[sub],
        _target_locators=_loc_list(IpLocatorModel(value=ip_address("192.0.2.5"))),
        _finding_group_locators=_loc_list(UrlLocatorModel(value=_url("https://explicit"))),
        _show_locator_types=["url", "ip"],
    )

    assert group.subfinding_locators(sub) == []


@pytest.mark.parametrize(
    "show_types, sub_locators, sub_peer_locators, group_locators, target_locators, expected",
    [
        pytest.param(
            [],
            _loc_list(
                UrlLocatorModel(value=_url("https://hidden")),
                IpLocatorModel(value=ip_address("198.51.100.1")),
            ),
            [],
            _loc_list(),
            _loc_list(),
            [],
            id="no-visible-types",
        ),
        pytest.param(
            ["url"],
            _loc_list(),
            [],
            _loc_list(IpLocatorModel(value=ip_address("203.0.113.5"))),
            _loc_list(UrlLocatorModel(value=_url("https://target-only"))),
            [("url", "https://target-only/")],
            id="hidden-explicit-fallback",
        ),
        pytest.param(
            ["url"],
            _loc_list(IpLocatorModel(value=ip_address("10.0.0.11"))),
            [],
            _loc_list(),
            _loc_list(
                UrlLocatorModel(value=_url("https://visible-target")),
                IpLocatorModel(value=ip_address("192.168.1.2")),
            ),
            [("url", "https://visible-target/")],
            id="sub-hidden-type-fallback",
        ),
        pytest.param(
            ["url"],
            _loc_list(),
            [_loc_list(UrlLocatorModel(value=_url("https://peer-context")))],
            _loc_list(),
            _loc_list(),
            [],
            id="peer-context-only",
        ),
        pytest.param(
            ["url"],
            _loc_list(),
            [_loc_list(UrlLocatorModel(value=_url("https://peer-context")))],
            _loc_list(),
            _loc_list(
                UrlLocatorModel(value=_url("https://visible-target")),
                IpLocatorModel(value=ip_address("198.51.100.1")),
            ),
            [("url", "https://visible-target/")],
            id="peer-context-with-visible-fallback",
        ),
    ],
)
def test_subfinding_locators_handles_filtered_types_and_fallbacks(
    show_types: list[str],
    sub_locators: list[LocatorModel],
    sub_peer_locators: list[list[LocatorModel]],
    group_locators: list[LocatorModel],
    target_locators: list[LocatorModel],
    expected: list[tuple[str, str]],
) -> None:
    sub = _sf("primary", sub_locators)
    peers = [_sf(f"peer-{idx}", locs) for idx, locs in enumerate(sub_peer_locators, start=1)]
    group = FindingGroup(
        name="filtered",
        explicit_risk=None,
        sub_findings=[sub, *peers],
        _target_locators=target_locators,
        _finding_group_locators=group_locators,
        _show_locator_types=show_types,
    )

    assert _serialize(group.subfinding_locators(sub)) == expected


def test_subfinding_locators_returns_empty_when_peer_already_exposes_context():
    empty = _sf("empty", [])
    peer = _sf("peer", [UrlLocatorModel(value=_url("https://peer-only"))])
    group = FindingGroup(
        name="peer-coverage",
        explicit_risk=None,
        sub_findings=[empty, peer],
        _target_locators=_loc_list(),
        _finding_group_locators=_loc_list(),
        _show_locator_types=["url"],
    )

    assert group.subfinding_locators(empty) == []


def test_subfinding_locators_ignore_description_mismatches():
    sub = _sf(
        "described",
        [
            UrlLocatorModel(value=_url("https://same"), description="sub detail"),
            IpLocatorModel(value=ip_address("10.0.0.42")),
        ],
    )
    group = FindingGroup(
        name="descriptions",
        explicit_risk=None,
        sub_findings=[sub],
        _target_locators=_loc_list(),
        _finding_group_locators=_loc_list(
            UrlLocatorModel(value=_url("https://same"), description="group detail"),
            IpLocatorModel(value=ip_address("10.0.0.42"), description="group detail"),
        ),
        _show_locator_types=["url", "ip"],
    )

    assert group.subfinding_locators(sub) == []


_FINDINGS_TOML = """# Header comment

["Group A"]
risk = "high"
findings = ["a"]

# Comment about group B
["Group B"]   # inline comment
findings = [
  "b1",
  "b2",
]

["Group C"]
findings = ["c"]
"""


def _findings(target_dir: Path, content: str = _FINDINGS_TOML) -> Findings:
    (target_dir / "findings.toml").write_text(content, encoding="utf-8")
    groups = [
        FindingGroup(
            name=name, sub_findings=[], _target_locators=[], _finding_group_locators=[], _show_locator_types=[]
        )
        for name in ("Group A", "Group B", "Group C")
    ]
    return Findings(groups=groups, target_dir=target_dir, target_locators=[])


def test_reorder_groups_persists_order(tmp_path: Path):
    findings = _findings(tmp_path)
    a, b, c = (g.uname for g in findings.groups)
    original = tomlkit.parse(_FINDINGS_TOML).unwrap()

    findings.reorder_groups([c, b, a])

    assert [g.name for g in findings.groups] == ["Group C", "Group B", "Group A"]
    reordered = tomlkit.parse((tmp_path / "findings.toml").read_text(encoding="utf-8")).unwrap()
    assert list(reordered) == ["Group C", "Group B", "Group A"]
    assert reordered == original


@pytest.mark.parametrize("order", [["finding_group_group_a"], ["finding_group_group_a"] * 3])
def test_reorder_groups_rejects_incomplete_order(tmp_path: Path, order: list[str]):
    findings = _findings(tmp_path)

    with pytest.raises(SeretoValueError):
        findings.reorder_groups(order)
    assert (tmp_path / "findings.toml").read_text(encoding="utf-8") == _FINDINGS_TOML


def test_reorder_groups_rejects_file_changed_on_disk(tmp_path: Path):
    content = _FINDINGS_TOML.replace("Group C", "Group D")
    findings = _findings(tmp_path, content)
    a, b, c = (g.uname for g in findings.groups)

    with pytest.raises(SeretoValueError):
        findings.reorder_groups([c, b, a])
    assert (tmp_path / "findings.toml").read_text(encoding="utf-8") == content
    assert [g.name for g in findings.groups] == ["Group A", "Group B", "Group C"]
