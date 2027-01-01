"""Unit tests for PathPolicy sanitize and check_length (Req 2.6, 2.7)."""

from __future__ import annotations

import pytest

from ocm.connectors.fakes import FakeChat, FakeStorage
from ocm.connectors.interface import ProviderLimits
from ocm.engine.path_policy import (
    PATH_TOO_LONG,
    PathPolicy,
    SubstitutionRule,
    join_path,
)

ONEDRIVE = ProviderLimits(
    max_path_length=400,
    invalid_chars=frozenset('\\:*?"<>|'),
    reserved_names=frozenset({"CON", "PRN", "AUX", "NUL"}),
)
policy = PathPolicy()


def test_valid_name_is_unchanged_and_no_original_recorded() -> None:
    result = policy.sanitize("Q3 report.docx", ONEDRIVE)
    assert result.name == "Q3 report.docx"
    assert result.original_name is None
    assert not result.changed


def test_invalid_chars_replaced_with_default_and_original_recorded() -> None:
    result = policy.sanitize('a:b*c?"d".txt', ONEDRIVE)
    assert result.name == "a_b_c__d_.txt"
    assert result.original_name == 'a:b*c?"d".txt'
    assert result.changed


def test_separator_and_nul_always_invalid() -> None:
    result = policy.sanitize("a/b\x00c", ProviderLimits(max_path_length=100))
    assert result.name == "a_b_c"


def test_configurable_rule_with_overrides() -> None:
    rule = SubstitutionRule(replacement="-", overrides={":": " - ", "?": ""})
    result = policy.sanitize("time: now? <x>", ONEDRIVE, rule)
    assert result.name == "time -  now -x-"
    assert PathPolicy(rule).sanitize("a:b", ONEDRIVE).name == "a - b"


def test_replacement_that_is_itself_invalid_is_stripped() -> None:
    limits = ProviderLimits(max_path_length=100, invalid_chars=frozenset("_:"))
    result = policy.sanitize("a:b", limits)
    assert result.name == "ab"
    assert result.original_name == "a:b"


def test_name_of_only_invalid_chars_falls_back_to_non_empty() -> None:
    limits = ProviderLimits(max_path_length=100, invalid_chars=frozenset("_:"))
    result = policy.sanitize("::", limits)
    assert result.name != ""
    assert not set(result.name) & limits.invalid_chars


def test_reserved_name_gets_suffix_case_insensitive() -> None:
    assert policy.sanitize("con", ONEDRIVE).name == "con_"
    limits = ProviderLimits(max_path_length=100, reserved_names=frozenset({"A", "A_"}))
    assert policy.sanitize("a", limits).name == "a__"


def test_sanitize_is_idempotent_on_examples() -> None:
    for name in ["x:y", "CON", "", "a/b", "ok.txt"]:
        once = policy.sanitize(name, ONEDRIVE)
        twice = policy.sanitize(once.name, ONEDRIVE)
        assert twice.name == once.name
        assert twice.original_name is None


def test_override_keys_must_be_single_characters() -> None:
    with pytest.raises(ValueError):
        SubstitutionRule(overrides={"ab": "_"})


def test_check_length_boundary() -> None:
    limits = ProviderLimits(max_path_length=10)
    assert policy.check_length("/" + "a" * 9, limits) is None  # exactly 10
    assert policy.check_length("/" + "a" * 10, limits) == PATH_TOO_LONG


@pytest.mark.parametrize(
    ("parent", "expected"),
    [("", "/f.txt"), ("/", "/f.txt"), ("/Docs", "/Docs/f.txt"), ("/Docs/", "/Docs/f.txt")],
)
def test_join_path(parent: str, expected: str) -> None:
    assert join_path(parent, "f.txt") == expected


def test_resolve_sanitizes_then_checks_full_path() -> None:
    ok = policy.resolve("/Docs", "a:b.txt", ONEDRIVE)
    assert ok.dest_path == "/Docs/a_b.txt"
    assert ok.original_name == "a:b.txt"
    assert ok.ok

    limits = ProviderLimits(max_path_length=12, invalid_chars=frozenset(":"))
    too_long = policy.resolve("/Docs", "abcdef.txt", limits)
    assert too_long.dest_path == "/Docs/abcdef.txt"
    assert too_long.error_code == PATH_TOO_LONG
    assert not too_long.ok


def test_sanitized_names_are_accepted_by_fake_connector_limits() -> None:
    for limits in (FakeStorage.default_limits, FakeChat.default_limits):
        name = policy.sanitize('re: "plan"?.txt', limits).name
        assert not set(name) & limits.invalid_chars
