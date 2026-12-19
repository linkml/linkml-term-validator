"""Tests for findings as data: --report-file, --outage-exit-code, and
severity_overrides_by_prefix.

A caller that gates on validation (a CI script) should not have to parse the
console output to tell an error from a warning, or an outage from a usage
error. These tests pin the JSON report, the exit codes that go with it, and
per-prefix severities (e.g. a label mismatch advisory for one ontology but a
hard failure for another).
"""

import json
import os
import sys
from pathlib import Path

import pytest
import requests
import yaml  # type: ignore[import-untyped]
from linkml.validator.report import Severity  # type: ignore[import-untyped]
from typer.testing import CliRunner

from linkml_term_validator.cli import app
from linkml_term_validator.models import ErrorMode
from linkml_term_validator.plugins import BindingValidationPlugin
from linkml_term_validator.utils import ConfigurationError, oak_utils

DATA_DIR = Path(__file__).parent / "data"
SCHEMA = DATA_DIR / "binding_label_schema.yaml"
MISMATCH_DATA = DATA_DIR / "binding_label_mismatch_data.yaml"
TEST_ADAPTERS = {"TEST": "simpleobo:tests/data/test_ontology.obo"}


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def valid_data(tmp_path):
    """Data whose bound term and label both match the test ontology."""
    path = tmp_path / "valid.yaml"
    path.write_text(
        "annotation_id: ann:1\nprocess:\n  id: TEST:0000006\n  label: cell_cycle\n"
    )
    return path


def write_config(tmp_path, **extras) -> Path:
    """Write an oak_config.yaml mapping TEST to the local ontology, plus extras."""
    path = tmp_path / "oak_config.yaml"
    path.write_text(yaml.safe_dump({"ontology_adapters": TEST_ADAPTERS, **extras}))
    return path


def run_validate_data(runner, tmp_path, data_paths, config, *extra_args):
    """Invoke validate-data on the binding-label schema with caching off."""
    return runner.invoke(
        app,
        [
            "validate-data",
            *[str(p) for p in data_paths],
            "--schema",
            str(SCHEMA),
            "--target-class",
            "Annotation",
            "--config",
            str(config),
            "--no-dynamic-enums",
            "--no-cache",
            "--cache-dir",
            str(tmp_path / "cache"),
            *extra_args,
        ],
    )


def read_report(path: Path) -> dict:
    return json.loads(path.read_text())


# =============================================================================
# --report-file
# =============================================================================


def test_report_file_records_label_mismatch_as_data(runner, tmp_path):
    """Each finding carries severity, check, CURIE, both labels, file and path."""
    report_path = tmp_path / "report.json"
    result = run_validate_data(
        runner, tmp_path, [MISMATCH_DATA], write_config(tmp_path),
        "--report-file", str(report_path),
    )

    assert result.exit_code == 1, result.output
    report = read_report(report_path)
    assert report["status"] == "failed"
    assert report["exit_code"] == 1
    assert report["counts"] == {"ERROR": 1}
    [finding] = report["findings"]
    assert finding["severity"] == "ERROR"
    assert finding["check"] == "binding_label_mismatch"
    assert finding["curie"] == "TEST:0000006"
    assert finding["expected_label"] == "cell_cycle"
    assert finding["found_label"] == "TOTALLY WRONG LABEL"
    assert finding["file"] == str(MISMATCH_DATA)
    assert finding["slot"] == "process"
    assert finding["path"] == "process"
    assert finding["instance_index"] == 0
    assert "Label mismatch" in finding["message"]


def test_report_file_for_clean_run(runner, tmp_path, valid_data):
    """A clean run writes a passed report with no findings."""
    report_path = tmp_path / "report.json"
    result = run_validate_data(
        runner, tmp_path, [valid_data], write_config(tmp_path),
        "--report-file", str(report_path),
    )

    assert result.exit_code == 0, result.output
    assert read_report(report_path) == {
        "status": "passed",
        "exit_code": 0,
        "message": None,
        "findings": [],
        "counts": {},
        "not4curation_unchecked": [],
    }


def test_report_file_names_the_file_of_each_finding(runner, tmp_path, valid_data):
    """With several data files, each finding names the file it came from."""
    report_path = tmp_path / "report.json"
    result = run_validate_data(
        runner, tmp_path, [valid_data, MISMATCH_DATA], write_config(tmp_path),
        "--report-file", str(report_path),
    )

    assert result.exit_code == 1, result.output
    files = [f["file"] for f in read_report(report_path)["findings"]]
    assert files == [str(MISMATCH_DATA)]


def test_warnings_pass_under_fail_on_error(runner, tmp_path):
    """Demoted to WARN, a mismatch is reported but exits 0 with --fail-on error."""
    report_path = tmp_path / "report.json"
    config = write_config(tmp_path, severity_overrides={"binding_label_mismatch": "WARN"})
    result = run_validate_data(
        runner, tmp_path, [MISMATCH_DATA], config,
        "--fail-on", "error", "--report-file", str(report_path),
    )

    assert result.exit_code == 0, result.output
    report = read_report(report_path)
    assert report["status"] == "passed"
    assert [f["severity"] for f in report["findings"]] == ["WARN"]


def test_report_file_leaves_console_output_unchanged(runner, tmp_path):
    """Asking for a report file changes nothing on the console."""
    config = write_config(tmp_path)
    without = run_validate_data(runner, tmp_path, [MISMATCH_DATA], config)
    with_report = run_validate_data(
        runner, tmp_path, [MISMATCH_DATA], config,
        "--report-file", str(tmp_path / "report.json"),
    )

    assert with_report.exit_code == without.exit_code == 1
    assert with_report.output == without.output


def test_report_file_records_setup_error(runner, tmp_path):
    """A run that cannot start still says why, in the report."""
    report_path = tmp_path / "report.json"
    result = run_validate_data(
        runner, tmp_path, [tmp_path / "missing.yaml"], write_config(tmp_path),
        "--report-file", str(report_path),
    )

    assert result.exit_code == 3, result.output
    report = read_report(report_path)
    assert report["status"] == "setup_error"
    assert report["exit_code"] == 3
    assert "missing.yaml" in report["message"]


def test_report_file_directory_must_exist(runner, tmp_path):
    """A report path in a missing directory is a setup error, not a crash at the end."""
    result = run_validate_data(
        runner, tmp_path, [MISMATCH_DATA], write_config(tmp_path),
        "--report-file", str(tmp_path / "nowhere" / "report.json"),
    )

    assert result.exit_code == 3, result.output
    assert "--report-file directory not found" in result.output


# =============================================================================
# --outage-exit-code
# =============================================================================


@pytest.fixture
def ontology_service_down(monkeypatch):
    """Every adapter answers 503, as an unavailable ontology service does."""

    class ErroringAdapter:
        def label(self, curie):
            response = requests.Response()
            response.status_code = 503
            raise requests.exceptions.HTTPError(
                "503 Server Error: Service Unavailable", response=response
            )

    monkeypatch.setattr(oak_utils, "get_adapter", lambda s: ErroringAdapter())


@pytest.mark.parametrize(
    "extra_args,expected_code",
    [
        ([], 2),
        (["--outage-exit-code", "4"], 4),
    ],
)
def test_outage_exit_code(runner, tmp_path, ontology_service_down, extra_args, expected_code):
    """An outage exits 2 by default, or the chosen code, and the report says so."""
    report_path = tmp_path / "report.json"
    config = tmp_path / "oak_config.yaml"
    config.write_text(yaml.safe_dump({"ontology_adapters": {"TEST": "ols:test"}}))
    result = run_validate_data(
        runner, tmp_path, [MISMATCH_DATA], config,
        "--report-file", str(report_path), *extra_args,
    )

    assert result.exit_code == expected_code, result.output
    assert "Unable to validate at this time" in result.output
    report = read_report(report_path)
    assert report["status"] == "service_unavailable"
    assert report["exit_code"] == expected_code
    assert "503" in report["message"]


@pytest.mark.parametrize(
    "code,expected_exit,expected_text",
    [
        # Below the option's range: Click rejects it as a usage error.
        ("0", 2, "--outage-exit-code"),
        ("1", 2, "--outage-exit-code"),
        # In range but already the setup-error code.
        ("3", 3, "reserved"),
    ],
)
def test_outage_exit_code_cannot_reuse_a_meaningful_code(
    runner, tmp_path, code, expected_exit, expected_text
):
    """An outage must never be mistaken for a pass, a failure or a setup error."""
    result = run_validate_data(
        runner, tmp_path, [MISMATCH_DATA], write_config(tmp_path),
        "--outage-exit-code", code,
    )

    assert result.exit_code == expected_exit, result.output
    assert expected_text in result.output


# =============================================================================
# severity_overrides_by_prefix
# =============================================================================


@pytest.mark.parametrize(
    "by_prefix,expected_severity,expected_exit",
    [
        ({"TEST": {"binding_label_mismatch": "ERROR"}}, "ERROR", 1),
        ({"OTHER": {"binding_label_mismatch": "ERROR"}}, "WARN", 0),
    ],
)
def test_severity_overrides_by_prefix_from_config(
    runner, tmp_path, by_prefix, expected_severity, expected_exit
):
    """A prefix-scoped override applies to that prefix's terms only."""
    report_path = tmp_path / "report.json"
    config = write_config(
        tmp_path,
        severity_overrides={"binding_label_mismatch": "WARN"},
        severity_overrides_by_prefix=by_prefix,
    )
    result = run_validate_data(
        runner, tmp_path, [MISMATCH_DATA], config,
        "--fail-on", "error", "--report-file", str(report_path),
    )

    assert result.exit_code == expected_exit, result.output
    assert [f["severity"] for f in read_report(report_path)["findings"]] == [expected_severity]


def test_severity_overrides_by_prefix_constructor_wins_over_config(tmp_path):
    """Per (prefix, mode), an explicit argument wins over oak_config.yaml."""
    config = write_config(
        tmp_path,
        severity_overrides_by_prefix={
            "TEST": {"binding_label_mismatch": "ERROR", "term_not_found": "WARN"}
        },
    )
    plugin = BindingValidationPlugin(
        oak_config_path=config,
        cache_dir=tmp_path / "cache",
        severity_overrides_by_prefix={"TEST": {"binding_label_mismatch": "INFO"}},
    )

    assert plugin.severity_for(ErrorMode.BINDING_LABEL_MISMATCH, curie="TEST:1") is Severity.INFO
    assert plugin.severity_for(ErrorMode.TERM_NOT_FOUND, curie="TEST:1") is Severity.WARN
    assert plugin.severity_for(ErrorMode.TERM_NOT_FOUND, curie="GO:1") is Severity.ERROR


@pytest.mark.parametrize(
    "bad",
    [
        ["TEST"],
        {"TEST": "ERROR"},
        {"TEST": {"no_such_mode": "ERROR"}},
        {"TEST": {"binding_label_mismatch": "LOUD"}},
    ],
)
def test_severity_overrides_by_prefix_rejects_bad_shapes(tmp_path, bad):
    """A malformed mapping is a configuration error, never silently ignored."""
    with pytest.raises(ConfigurationError):
        BindingValidationPlugin(
            cache_dir=tmp_path / "cache", severity_overrides_by_prefix=bad
        )


def test_severity_overrides_by_prefix_bad_config_exits_3(runner, tmp_path):
    """The CLI maps a malformed prefix override in oak_config.yaml to exit 3."""
    config = write_config(tmp_path, severity_overrides_by_prefix={"TEST": "ERROR"})
    result = run_validate_data(runner, tmp_path, [MISMATCH_DATA], config)

    assert result.exit_code == 3, result.output
    assert "severity_overrides_by_prefix" in result.output


# =============================================================================
# Report shape, stale reports, and partial runs
# =============================================================================

STATIC_SCHEMA = """\
id: https://example.org/static-binding
name: static-binding
prefixes:
  linkml: https://w3id.org/linkml/
  rdfs: http://www.w3.org/2000/01/rdf-schema#
default_prefix: static-binding
default_range: string
imports:
  - linkml:types
classes:
  Annotation:
    tree_root: true
    attributes:
      annotation_id:
        identifier: true
      process:
        range: Term
        inlined: true
        bindings:
          - binds_value_of: id
            range: ProcessEnum
  Term:
    attributes:
      id:
      label:
        implements:
          - rdfs:label
enums:
  ProcessEnum:
    permissible_values:
      cell_cycle:
        meaning: TEST:0000006
      grandchild:
        meaning: TEST:0000004
"""

FINDING_KEYS = {
    "severity", "check", "message", "file", "instance_index", "path", "slot",
    "curie", "expected_label", "found_label", "context",
}


class LabelOnlyAdapter:
    """Answers labels from a dict and has no alias support; a CURIE in
    ``down`` raises 503, as an unavailable ontology service does."""

    labels = {"TEST:0000006": "cell_cycle", "TEST:0000004": "grandchild term"}

    def __init__(self, down=()):
        self.down = set(down)

    def label(self, curie):
        if curie in self.down:
            response = requests.Response()
            response.status_code = 503
            raise requests.exceptions.HTTPError(
                "503 Server Error: Service Unavailable", response=response
            )
        return self.labels.get(curie)


@pytest.fixture
def static_setup(tmp_path):
    """A static-enum binding schema, an ols-style config, and two data files."""
    schema = tmp_path / "schema.yaml"
    schema.write_text(STATIC_SCHEMA)
    config = tmp_path / "oak_config.yaml"
    config.write_text(yaml.safe_dump({"ontology_adapters": {"TEST": "ols:test"}}))
    first = tmp_path / "a_mismatch.yaml"
    first.write_text("annotation_id: a\nprocess:\n  id: TEST:0000006\n  label: wrong\n")
    second = tmp_path / "b_grandchild.yaml"
    second.write_text("annotation_id: b\nprocess:\n  id: TEST:0000004\n  label: grandchild term\n")
    return schema, config, first, second


def run_static(runner, tmp_path, schema, config, data_paths, *extra_args):
    return runner.invoke(
        app,
        [
            "validate-data",
            *[str(p) for p in data_paths],
            "--schema", str(schema),
            "--target-class", "Annotation",
            "--config", str(config),
            "--no-dynamic-enums",
            "--no-cache",
            "--cache-dir", str(tmp_path / "cache"),
            *extra_args,
        ],
    )


def test_finding_keys_are_stable(runner, tmp_path):
    """The JSON shape is a public interface; pin the keys of a finding."""
    report_path = tmp_path / "report.json"
    run_validate_data(
        runner, tmp_path, [MISMATCH_DATA], write_config(tmp_path),
        "--report-file", str(report_path),
    )

    report = read_report(report_path)
    assert set(report) == {
        "status", "exit_code", "message", "findings", "counts", "not4curation_unchecked",
    }
    assert set(report["findings"][0]) == FINDING_KEYS


def test_outage_keeps_findings_from_files_already_validated(
    runner, tmp_path, monkeypatch, static_setup
):
    """Findings from files validated before an outage stay in the report."""
    schema, config, first, second = static_setup
    monkeypatch.setattr(
        oak_utils, "get_adapter", lambda s: LabelOnlyAdapter(down={"TEST:0000004"})
    )
    report_path = tmp_path / "report.json"
    result = run_static(
        runner, tmp_path, schema, config, [first, second],
        "--report-file", str(report_path), "--outage-exit-code", "4",
    )

    assert result.exit_code == 4, result.output
    report = read_report(report_path)
    assert report["status"] == "service_unavailable"
    assert [(f["check"], f["file"]) for f in report["findings"]] == [
        ("binding_label_mismatch", str(first))
    ]


def test_report_lists_terms_not_vetted_for_not4curation(
    runner, tmp_path, monkeypatch, static_setup
):
    """A term whose synonyms could not be read is named, not folded into a pass."""
    schema, config, _, second = static_setup
    monkeypatch.setattr(oak_utils, "get_adapter", lambda s: LabelOnlyAdapter())
    report_path = tmp_path / "report.json"
    result = run_static(
        runner, tmp_path, schema, config, [second], "--report-file", str(report_path)
    )

    assert result.exit_code == 0, result.output
    report = read_report(report_path)
    assert report["status"] == "passed"
    assert report["not4curation_unchecked"] == ["TEST:0000004"]


def test_stale_report_is_removed_when_the_run_crashes(runner, tmp_path, monkeypatch):
    """A report from an earlier run never survives a run that did not finish."""
    report_path = tmp_path / "report.json"
    report_path.write_text('{"status": "passed"}')

    def crash(*args, **kwargs):
        raise RuntimeError("unexpected bug")

    monkeypatch.setattr("linkml.validator.Validator.validate_source", crash)
    result = run_validate_data(
        runner, tmp_path, [MISMATCH_DATA], write_config(tmp_path),
        "--report-file", str(report_path),
    )

    assert isinstance(result.exception, RuntimeError)
    assert not report_path.exists()
    assert not report_path.with_name("report.json.partial").exists()


def test_report_file_must_not_be_a_directory(runner, tmp_path):
    """A directory as the report path is a setup error, not a crash at the end."""
    result = run_validate_data(
        runner, tmp_path, [MISMATCH_DATA], write_config(tmp_path),
        "--report-file", str(tmp_path),
    )

    assert result.exit_code == 3, result.output
    assert "--report-file is a directory" in result.output


@pytest.mark.parametrize(
    "by_prefix,expected_severity",
    [
        ({"TEST": {"term_not_found": "WARN"}}, "WARN"),
        ({"OTHER": {"term_not_found": "WARN"}}, "ERROR"),
    ],
)
def test_severity_overrides_by_prefix_for_term_not_found(
    runner, tmp_path, monkeypatch, static_setup, by_prefix, expected_severity
):
    """Prefix overrides reach the term-existence check, not just label checks."""
    schema, _, _, _ = static_setup
    config = tmp_path / "oak_config.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "ontology_adapters": {"TEST": "ols:test"},
                "severity_overrides_by_prefix": by_prefix,
            }
        )
    )
    missing = tmp_path / "missing_term.yaml"
    missing.write_text("annotation_id: c\nprocess:\n  id: TEST:9999999\n")
    monkeypatch.setattr(oak_utils, "get_adapter", lambda s: LabelOnlyAdapter())
    report_path = tmp_path / "report.json"
    run_static(runner, tmp_path, schema, config, [missing], "--report-file", str(report_path))

    severities = {f["check"]: f["severity"] for f in read_report(report_path)["findings"]}
    assert severities["term_not_found"] == expected_severity


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: -1)() == 0 or sys.platform == "win32",
    reason="root ignores directory permissions; Windows has no POSIX mode bits",
)
def test_report_file_directory_must_be_writable(runner, tmp_path):
    """A read-only report directory is a setup error before anything is validated."""
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "report.json").write_text('{"status": "passed"}')
    locked.chmod(0o555)
    try:
        result = run_validate_data(
            runner, tmp_path, [MISMATCH_DATA], write_config(tmp_path),
            "--report-file", str(locked / "report.json"),
        )
    finally:
        locked.chmod(0o755)

    assert result.exit_code == 3, result.output
    assert "not writable" in result.output
    # Rejected before the old report is touched.
    assert read_report(locked / "report.json") == {"status": "passed"}
