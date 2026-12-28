"""Regression tests for minus-only dynamic enum validation (issue #46)."""

from pathlib import Path

import pytest
from linkml_runtime.linkml_model import EnumDefinition
from typer.testing import CliRunner

from linkml_term_validator.cli import app
from linkml_term_validator.plugins import DynamicEnumPlugin


def test_minus_only_enum_is_dynamic(tmp_path):
    """A subtraction expression alone must still reach dynamic enum handling."""
    plugin = DynamicEnumPlugin(cache_dir=tmp_path / "cache", cache_labels=False)
    enum_def = EnumDefinition(name="ExcludedTerms", minus=[{"concepts": ["TEST:0000002"]}])
    assert plugin.is_dynamic_enum(enum_def)
    assert not plugin.is_dynamic_enum(EnumDefinition(name="StaticEnum"))
    assert plugin.expand_enum(enum_def, use_cache=False) == set()


@pytest.mark.parametrize("strategy", ["progressive", "greedy"])
@pytest.mark.parametrize("offline", [False, True])
def test_validate_minus_only_enum(tmp_path, strategy, offline):
    """The real CLI must not silently pass a value in a minus-only enum."""
    schema = tmp_path / "schema.yaml"
    schema.write_text("""
id: https://example.org/minus-only
name: minus-only
prefixes:
  TEST: http://example.org/TEST_
default_range: string
classes:
  Sample:
    attributes:
      term:
        range: ExcludedTerms
enums:
  ExcludedTerms:
    minus:
      - concepts: [TEST:0000002]
""")
    data = tmp_path / "data.yaml"
    data.write_text("term: TEST:0000002\n")
    config = tmp_path / "config.yaml"
    ontology = Path(__file__).parent / "data" / "test_ontology.obo"
    config.write_text(f"ontology_adapters:\n  TEST: simpleobo:{ontology.resolve()}\n")
    cache_dir = tmp_path / "cache"
    args = [
        "validate-data",
        str(data),
        "--schema",
        str(schema),
        "--target-class",
        "Sample",
        "--config",
        str(config),
        "--no-bindings",
        "--cache-strategy",
        strategy,
        "--cache-dir",
        str(cache_dir),
    ]
    if offline:
        args.append("--offline")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1, result.output
    if offline:
        assert "not materialized" in result.output
        assert not list(cache_dir.glob("enums/*.complete"))
    else:
        assert "not in dynamic enum 'ExcludedTerms'" in result.output
