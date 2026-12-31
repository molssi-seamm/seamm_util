"""Interpolation of dollar signs in INI and command-line options."""

import configparser

import pytest

from seamm_util.argument_parser import ArgumentParser


def make_parser(tmp_path, monkeypatch, text, **kwargs):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    ini = tmp_path / "seamm.ini"
    ini.write_text("[SEAMM]\n" + text)
    parser = ArgumentParser(ini_files=[str(ini)], **kwargs)
    parser.add_parser("SEAMM")
    parser.add_argument("SEAMM", "--label", default="item")
    parser.add_argument("SEAMM", "--message", default="")
    return parser


def test_literal_dollars_and_nested_references(tmp_path, monkeypatch):
    parser = make_parser(
        tmp_path, monkeypatch, "label = cost$5\nmessage = ${label} / $$10 / end$\n"
    )
    options = parser.parse_args([])
    expected = "cost$5 / $10 / end$"
    assert options["SEAMM"]["message"] == expected
    assert parser.get("SEAMM", "message") == expected
    assert dict(parser.items("SEAMM"))["message"] == expected


def test_command_line_dollars_override_ini(tmp_path, monkeypatch):
    parser = make_parser(tmp_path, monkeypatch, "message = ${label}\n")
    options = parser.parse_args(["--label", "a$b"])
    assert options["SEAMM"]["message"] == "a$b"


def test_escaped_reference_stays_literal(tmp_path, monkeypatch):
    parser = make_parser(tmp_path, monkeypatch, "message = $${label}\n")
    parser.parse_args([])
    assert parser.get("SEAMM", "message") == "${label}"
    assert dict(parser.items("SEAMM"))["message"] == "${label}"


def test_cross_section_reference_with_dollars(tmp_path, monkeypatch):
    parser = make_parser(
        tmp_path, monkeypatch, "message = $$${other:price}\n[other]\nprice = 5$\n"
    )
    parser.add_parser("other")
    parser.add_argument("other", "--price")
    assert parser.parse_args([])["SEAMM"]["message"] == "$5$"


def test_items_expands_only_the_supplied_overrides(tmp_path, monkeypatch):
    parser = make_parser(
        tmp_path, monkeypatch, "label = $5\nmessage = $${label}\n[other]\nprice = 2$\n"
    )
    parser.add_parser("other")
    parser.add_argument("other", "--price")
    parser.parse_args([])
    overrides = {"message": "${label} / ${other:price} / $3", "unused": "${absent}"}
    items = dict(parser.items("SEAMM", vars=overrides))
    assert items["message"] == "$5 / 2$ / $3"
    assert "unused" not in items
    raw = dict(parser.items("SEAMM", raw=True, vars=overrides))
    assert raw["message"] == overrides["message"]
    assert parser.get("SEAMM", "message") == "${label}"


def test_malformed_reference_still_raises(tmp_path, monkeypatch):
    parser = make_parser(tmp_path, monkeypatch, "message = ${label\n")
    with pytest.raises(configparser.InterpolationSyntaxError):
        parser.parse_args([])


def test_explicit_interpolation_policy_is_respected(tmp_path, monkeypatch):
    parser = make_parser(tmp_path, monkeypatch, "message = $5 $$\n", interpolation=None)
    assert parser.parse_args([])["SEAMM"]["message"] == "$5 $$"

    parser = make_parser(
        tmp_path,
        monkeypatch,
        "message = $5\n",
        interpolation=configparser.ExtendedInterpolation(),
    )
    with pytest.raises(configparser.InterpolationSyntaxError):
        parser.parse_args([])
