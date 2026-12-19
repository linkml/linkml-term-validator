"""CLI interface for linkml-term-validator.

This CLI supports three validation modes:
1. Schema validation - validates meaning fields in permissible values
2. Data validation - validates data against dynamic enums and bindings
3. Combined validation - both schema and data validation

For integration with LinkML's validator framework, see documentation.
"""

import os
import re
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from typing import Optional

import typer
from linkml.validator import Validator  # type: ignore[import-untyped]
from linkml.validator.loaders import default_loader_for_file  # type: ignore[import-untyped]
from linkml.validator.report import Severity  # type: ignore[import-untyped]
from typing_extensions import Annotated

from linkml_term_validator.models import CacheStrategy, ValidationConfig
from linkml_term_validator.plugins import (
    BindingValidationPlugin,
    DynamicEnumPlugin,
)
from linkml_term_validator.report import Finding, RunReport, RunStatus
from linkml_term_validator.utils import (
    ConfigurationError,
    OntologyAdapterUnavailableError,
    OntologyServiceUnavailableError,
    redact_secrets,
)
from linkml_term_validator.validator import EnumValidator

app = typer.Typer(
    help="linkml-term-validator: Validating external terms in LinkML schemas and data",
    pretty_exceptions_enable=False,
    rich_markup_mode=None,
)

# Exit code for "could not validate" (service outage), kept distinct from the
# code 1 used for genuine validation failures so callers/scripts can tell an
# ontology-service outage apart from invalid data.
EXIT_SERVICE_UNAVAILABLE = 2

# Exit code for "cannot validate as set up": invalid configuration or input, or
# an adapter that cannot be built or loaded (#78). Someone has to fix the setup
# before validation can run, so retrying won't help. Distinct from 1 (the data
# failed validation) and 2 (a transient outage worth retrying).
EXIT_SETUP_ERROR = 3

# Exit codes --outage-exit-code may not take: they already mean "passed",
# "failed validation" and "setup error".
_RESERVED_EXIT_CODES = {0, 1, EXIT_SETUP_ERROR}


class FailOn(str, Enum):
    """Which validation results should make ``validate-data`` exit non-zero.

    Results are printed either way; this only selects the exit code. ``ANY`` is
    the default because it preserves this command's long-standing behavior --
    quietly becoming *less* strict on upgrade is the failure mode this
    validator exists to prevent.

    Examples:
        >>> FailOn.ERROR.value
        'error'
        >>> FailOn("warn")
        <FailOn.WARN: 'warn'>
    """

    ANY = "any"
    """Any result at all fails, whatever its severity (default)."""

    ERROR = "error"
    """Only ERROR (and FATAL) fails -- the rule ``linkml-validate`` uses."""

    WARN = "warn"
    """WARN and above fails; INFO does not."""


# Severities that count as a failure under each mode. ANY is handled separately
# because it does not inspect severity at all.
_FAIL_ON_SEVERITIES = {
    FailOn.ERROR: {Severity.FATAL, Severity.ERROR},
    FailOn.WARN: {Severity.FATAL, Severity.ERROR, Severity.WARN},
}

# INFO is reachable now that severity_overrides can demote a mode to it, so it
# gets its own marker rather than borrowing the warning one.
_SEVERITY_EMOJI = {
    Severity.FATAL: "❌",
    Severity.ERROR: "❌",
    Severity.WARN: "⚠️ ",
    Severity.INFO: "ℹ️ ",
}


def _effective_fail_on(fail_on: FailOn, strict: bool) -> FailOn:
    """Fold ``--strict`` into the ``--fail-on`` threshold.

    ``--strict`` promises that a WARN exits non-zero. It never loosens anything:
    ``any`` already fails on warnings and stays ``any``; only ``error`` is raised
    to ``warn``. This keeps ``--strict`` a stable pin for CI regardless of what
    the default threshold does in a given release.

    Examples:
        >>> _effective_fail_on(FailOn.ERROR, strict=True)
        <FailOn.WARN: 'warn'>
        >>> _effective_fail_on(FailOn.ANY, strict=True)
        <FailOn.ANY: 'any'>
        >>> _effective_fail_on(FailOn.ERROR, strict=False)
        <FailOn.ERROR: 'error'>
        >>> _effective_fail_on(FailOn.WARN, strict=True)
        <FailOn.WARN: 'warn'>
    """
    if strict and fail_on == FailOn.ERROR:
        return FailOn.WARN
    return fail_on


def _counts_as_failure(results: list, fail_on: FailOn) -> bool:
    """Decide whether a file's results should make the process exit non-zero.

    Args:
        results: ValidationResults for a single data file
        fail_on: The configured threshold

    Returns:
        True if the process should exit non-zero because of these results
    """
    if not results:
        return False
    if fail_on == FailOn.ANY:
        return True
    failing = _FAIL_ON_SEVERITIES[fail_on]
    return any(result.severity in failing for result in results)


class _ReportSink:
    """Collects findings for ``--report-file`` and writes them when the run ends.

    With no path it only collects, so commands can use it unconditionally.
    """

    def __init__(self, path: Optional[Path] = None):
        self.path = path
        self.findings: list[Finding] = []
        self.not4curation_unchecked: set[str] = set()

    def close(self, status: RunStatus, exit_code: int, message: Optional[str] = None) -> None:
        """Write the report, if a path was given."""
        if self.path is not None:
            RunReport(
                status=status,
                exit_code=exit_code,
                message=redact_secrets(message) if message is not None else None,
                findings=self.findings,
                not4curation_unchecked=sorted(self.not4curation_unchecked),
            ).write(self.path)


def _fail_service_unavailable(
    exc: OntologyServiceUnavailableError,
    exit_code: int = EXIT_SERVICE_UNAVAILABLE,
    sink: Optional[_ReportSink] = None,
) -> typer.Exit:
    """Report an ontology-service outage and return an Exit with a distinct code.

    A network outage means terms could not be checked at all, which is different
    from data being invalid. Surfacing it as "unable to validate at this time"
    (rather than "term not found") avoids mislabeling every term as bad data.
    """
    # The retry loop records what it spent, so the message can be truthful
    # whether the lookup was retried twice or not at all (--retries 0).
    attempts = getattr(exc, "attempts", None)
    tried = f" after {attempts} attempt{'s' if attempts != 1 else ''}" if attempts else ""
    typer.echo(
        f"\n🌐 Unable to validate at this time: ontology service unavailable{tried}.\n"
        f"   {redact_secrets(str(exc))}\n"
        "   Terms could not be checked; this is not a data error. Retry when the "
        "ontology service is reachable, raise --retries/--retry-wait to ride out a "
        "longer stall, or use --offline to validate against the local cache only.",
        err=True,
    )
    if sink is not None:
        sink.close(RunStatus.SERVICE_UNAVAILABLE, exit_code, str(exc))
    return typer.Exit(code=exit_code)


def _fail_adapter_unavailable(
    exc: OntologyAdapterUnavailableError, sink: Optional[_ReportSink] = None
) -> typer.Exit:
    """Report an adapter that cannot be built or loaded, with a distinct exit code.

    Every term under the prefix is unverifiable until the user fixes the cache
    or the configuration, and the message says how. Not retried: it is not an
    outage.
    """
    typer.echo(
        f"\n⛔ Unable to validate {exc.prefix} terms: no usable adapter.\n"
        f"   {exc}\n"
        "   Terms could not be checked; this is not a data error.",
        err=True,
    )
    if sink is not None:
        sink.close(RunStatus.SETUP_ERROR, EXIT_SETUP_ERROR, str(exc))
    return typer.Exit(code=EXIT_SETUP_ERROR)


def _fail_setup_error(message: str, sink: Optional[_ReportSink] = None) -> typer.Exit:
    """Report invalid configuration or input, with the setup-error exit code.

    The data was never judged, so this must not look like a validation failure.
    """
    typer.echo(f"⛔ {message}", err=True)
    if sink is not None:
        sink.close(RunStatus.SETUP_ERROR, EXIT_SETUP_ERROR, message)
    return typer.Exit(code=EXIT_SETUP_ERROR)


@contextmanager
def _exit_on_unusable_setup(
    outage_exit_code: int = EXIT_SERVICE_UNAVAILABLE,
    sink: Optional[_ReportSink] = None,
) -> Iterator[None]:
    """Turn the errors that stop validation from running into their exit codes.

    The one place that maps them, so every command agrees: an outage is 2
    (or ``outage_exit_code``); an unusable adapter or invalid configuration is
    3. Wrap both building the validator or plugins (where configuration is
    read) and running them. With a ``sink``, the outcome is also written to
    the report file.
    """
    try:
        yield
    except OntologyServiceUnavailableError as exc:
        raise _fail_service_unavailable(exc, outage_exit_code, sink) from exc
    except OntologyAdapterUnavailableError as exc:
        raise _fail_adapter_unavailable(exc, sink) from exc
    except ConfigurationError as exc:
        raise _fail_setup_error(f"Invalid configuration: {exc}", sink) from exc


# How many unchecked CURIEs to list by name before collapsing to a count.
_NOT4CURATION_UNCHECKED_LIST_LIMIT = 10


def _echo_not4curation_unchecked(unchecked: set[str], offline: bool) -> None:
    """Report terms the Not4Curation check could not vet.

    A "do not annotate" marker is a synonym, so a term whose synonyms could
    not be read has not been checked for one. Folding those into a pass would
    make a degraded run look clean (#70), so they are called out separately.
    This is a note, not a result: it never changes the exit code.
    """
    if not unchecked:
        return
    reason = (
        "offline: synonyms are not cached, so the marker cannot be read"
        if offline
        else "no synonym data available from the adapter"
    )
    typer.echo(
        f"\nℹ️  Not4Curation check skipped for {len(unchecked)} term(s) ({reason}):"
    )
    listed = sorted(unchecked)
    for curie in listed[:_NOT4CURATION_UNCHECKED_LIST_LIMIT]:
        typer.echo(f"  - {curie}")
    remaining = len(listed) - _NOT4CURATION_UNCHECKED_LIST_LIMIT
    if remaining > 0:
        typer.echo(f"  ... and {remaining} more")
    if offline:
        typer.echo("  Run once online to check these terms.")


def _echo_unknown_prefixes(validator: EnumValidator) -> None:
    """Report prefixes whose terms were skipped because no adapter was available.

    A prefix the semantic-sql server has no database for (a generic namespace
    such as dcterms) is marked as such, so the note says why (#78).
    """
    unknown = validator.get_unknown_prefixes()
    if not unknown:
        return
    no_semsql = validator.get_no_semsql_prefixes()
    typer.echo("\n⚠️  Unknown prefixes encountered (validation skipped):")
    for prefix in sorted(unknown):
        reason = " (no semantic-sql database)" if prefix in no_semsql else ""
        typer.echo(f"  - {prefix}{reason}")
    typer.echo("\nConsider adding these to oak_config.yaml to enable validation.")


# The retry knobs are shared verbatim by every command that resolves terms
# against an ontology service, so the four cannot drift apart.
RetriesOption = Annotated[
    Optional[int],
    typer.Option(
        "--retries",
        min=0,
        help=(
            "Extra attempts while the ontology service reports itself unavailable "
            "(a timeout, a 5xx, a 429), so one stalled request does not fail the "
            "run. Default: 2, unless oak_config.yaml sets service_retries; "
            "0 fails fast"
        ),
    ),
]
RetryWaitOption = Annotated[
    Optional[float],
    typer.Option(
        "--retry-wait",
        min=0,
        help=(
            "Seconds to wait before the first retry, doubling for each further "
            "one. Default: 1.0, unless oak_config.yaml sets service_retry_backoff"
        ),
    ),
]


@app.command()
def validate_schema(
    schema_path: Annotated[
        Path,
        typer.Argument(
            help="Path to LinkML YAML schema file",
            exists=True,
        ),
    ],
    adapter: Annotated[
        str,
        typer.Option(
            "--adapter",
            "-a",
            help="OAK adapter string (default: sqlite:obo:)",
        ),
    ] = "sqlite:obo:",
    strict: Annotated[
        bool,
        typer.Option(
            "--strict",
            help="Treat all warnings as errors",
        ),
    ] = False,
    no_cache: Annotated[
        bool,
        typer.Option(
            "--no-cache",
            help="Disable label caching",
        ),
    ] = False,
    cache_dir: Annotated[
        Path,
        typer.Option(
            "--cache-dir",
            help="Directory for caching ontology labels and dynamic enum expansions",
        ),
    ] = Path("cache"),
    config: Annotated[
        Optional[Path],
        typer.Option(
            "--config",
            "-c",
            help="Path to oak_config.yaml",
        ),
    ] = None,
    offline: Annotated[
        bool,
        typer.Option(
            "--offline",
            help="Force offline validation: resolve only from the cache, never access ontology services",
        ),
    ] = False,
    check_not4curation: Annotated[
        Optional[bool],
        typer.Option(
            "--check-not4curation/--no-check-not4curation",
            help=(
                "Flag terms whose ontology marks them as not for annotation "
                "(a 'Not4Curation' or 'not_recommended_for_annotation' synonym). "
                "Default: enabled, unless oak_config.yaml sets check_not4curation; "
                "an explicit flag wins over the file"
            ),
        ),
    ] = None,
    service_retries: RetriesOption = None,
    service_retry_backoff: RetryWaitOption = None,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            "-v",
            help="Verbose output",
        ),
    ] = False,
):
    """Validate meaning fields in schema enum permissible values.

    Checks that 'meaning' fields reference valid ontology terms with correct labels.

    Examples:
        linkml-term-validator validate-schema schema.yaml
        linkml-term-validator validate-schema --strict schema.yaml
        linkml-term-validator validate-schema --config oak_config.yaml schema.yaml
        linkml-term-validator validate-schema --offline schema.yaml
    """
    validation_config = ValidationConfig(
        oak_adapter_string=adapter,
        strict_mode=strict,
        cache_labels=not no_cache,
        cache_dir=cache_dir,
        oak_config_path=config,
        offline=offline,
        check_not4curation=check_not4curation,
        service_retries=service_retries,
        service_retry_backoff=service_retry_backoff,
    )

    with _exit_on_unusable_setup():
        validator = EnumValidator(validation_config)
        result = validator.validate_schema(schema_path)

    if verbose or result.has_errors() or result.has_warnings():
        result.print_summary(verbose=verbose)

    _echo_not4curation_unchecked(validator.get_not4curation_unchecked(), offline)

    # In offline mode unresolved terms are reported as errors above (not skipped),
    # so the "validation skipped / add to oak_config" note would be misleading.
    if not offline:
        _echo_unknown_prefixes(validator)

    if result.error_count() > 0:
        typer.echo(
            f"\n❌ Validation failed: {result.error_count()} error(s), {result.warning_count()} warning(s)",
            err=True,
        )
        raise typer.Exit(code=1)
    elif result.warning_count() > 0:
        typer.echo(f"\n⚠️  Validation completed with {result.warning_count()} warning(s)")
    elif not verbose:
        # Verbose already closed with print_summary's line. A meaning with no
        # adapter to check it is not a pass, so the bare ✅ is not printed (#77).
        typer.echo(
            "✅" if not result.total_meanings_unchecked else result.clean_run_message()
        )


@app.command()
def validate_data(
    data_paths: Annotated[
        list[Path],
        typer.Argument(
            help="Path(s) to data file(s) (YAML/JSON)",
        ),
    ],
    schema_path: Annotated[
        Path,
        typer.Option(
            "--schema",
            "-s",
            help="Path to LinkML schema",
            exists=True,
        ),
    ],
    target_class: Annotated[
        Optional[str],
        typer.Option(
            "--target-class",
            "-t",
            help="Target class for validation",
        ),
    ] = None,
    validate_bindings: Annotated[
        bool,
        typer.Option(
            "--bindings/--no-bindings",
            help="Validate binding constraints",
        ),
    ] = True,
    validate_dynamic_enums: Annotated[
        bool,
        typer.Option(
            "--dynamic-enums/--no-dynamic-enums",
            help="Validate against dynamic enums",
        ),
    ] = True,
    validate_labels: Annotated[
        bool,
        typer.Option(
            "--labels/--no-labels",
            help="Validate labels match ontology (default: enabled)",
        ),
    ] = True,
    lenient: Annotated[
        bool,
        typer.Option(
            "--lenient/--no-lenient",
            help="Lenient mode: don't fail when term IDs are not found in ontology",
        ),
    ] = False,
    adapter: Annotated[
        str,
        typer.Option(
            "--adapter",
            "-a",
            help="OAK adapter string (default: sqlite:obo:)",
        ),
    ] = "sqlite:obo:",
    no_cache: Annotated[
        bool,
        typer.Option(
            "--no-cache",
            help="Disable file-based label and enum caching",
        ),
    ] = False,
    cache_dir: Annotated[
        Path,
        typer.Option(
            "--cache-dir",
            help="Directory for caching ontology labels and dynamic enum expansions",
        ),
    ] = Path("cache"),
    cache_enum_expansions: Annotated[
        bool,
        typer.Option(
            "--cache-enum-expansions/--no-cache-enum-expansions",
            help="Enable file-based caching of expanded dynamic enum values",
        ),
    ] = True,
    saturate_enum_caches: Annotated[
        bool,
        typer.Option(
            "--saturate-enum-caches/--no-saturate-enum-caches",
            help="Materialize full dynamic enum closures and mark enum caches complete",
        ),
    ] = False,
    config: Annotated[
        Optional[Path],
        typer.Option(
            "--config",
            "-c",
            help="Path to oak_config.yaml",
        ),
    ] = None,
    cache_strategy: Annotated[
        str,
        typer.Option(
            "--cache-strategy",
            help="Caching strategy for dynamic enums: 'progressive' (lazy, default) or 'greedy' (expand upfront)",
        ),
    ] = "progressive",
    offline: Annotated[
        bool,
        typer.Option(
            "--offline",
            help="Force offline validation: resolve only from the cache, never access ontology services",
        ),
    ] = False,
    fail_on: Annotated[
        FailOn,
        typer.Option(
            "--fail-on",
            help=(
                "Which results cause a non-zero exit: 'any' (default, every result), "
                "'error' (only ERROR, matching linkml-validate), or 'warn' (WARN and above)"
            ),
        ),
    ] = FailOn.ANY,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict",
            help=(
                "Exit non-zero on warnings, even under --fail-on error. Affects the "
                "exit code only; results still print as WARN"
            ),
        ),
    ] = False,
    check_not4curation: Annotated[
        Optional[bool],
        typer.Option(
            "--check-not4curation/--no-check-not4curation",
            help=(
                "Flag terms whose ontology marks them as not for annotation "
                "(a 'Not4Curation' or 'not_recommended_for_annotation' synonym). "
                "Default: enabled, unless oak_config.yaml sets check_not4curation; "
                "an explicit flag wins over the file. Reported at ERROR unless "
                "severity_overrides demotes it"
            ),
        ),
    ] = None,
    service_retries: RetriesOption = None,
    service_retry_backoff: RetryWaitOption = None,
    report_file: Annotated[
        Optional[Path],
        typer.Option(
            "--report-file",
            help=(
                "Also write every finding (severity, check, CURIE, path, expected "
                "and found label, file) and the run's outcome as JSON to this file. "
                "Console output is unchanged"
            ),
        ),
    ] = None,
    outage_exit_code: Annotated[
        int,
        typer.Option(
            "--outage-exit-code",
            min=2,
            max=255,
            help=(
                "Exit code for an ontology-service outage. Default 2, which is also "
                "Click's usage-error code; pick another (e.g. 4) to tell them apart. "
                "0, 1 and 3 are reserved"
            ),
        ),
    ] = EXIT_SERVICE_UNAVAILABLE,
):
    """Validate data against dynamic enums and binding constraints.

    Validates data instances against:
    - Dynamic enum definitions (reachable_from, matches, concepts)
    - Binding constraints on nested object fields

    Accepts multiple data files - each is validated independently.

    All results are always printed. --fail-on controls only the exit code, so
    lowering it never hides a problem. Use --fail-on error to match how
    linkml-validate decides its exit code, which is what makes a
    severity_overrides demotion take effect here too.

    --strict is the stable way for CI to insist that warnings fail. It raises
    --fail-on error to warn and leaves the default alone. Unlike --strict on
    validate-schema, it does not promote warnings to ERROR in the report: it
    changes the exit code only, and results still print as WARN. It does not
    re-enable anything --lenient switched off: the two flags are independent,
    and --strict --lenient means the same as --fail-on warn --lenient.

    --report-file gives a caller the findings as data instead of console text,
    including the outcome when validation could not run (an outage or a setup
    error). A usage error is reported by Click before the command starts, so it
    writes no report.

    Examples:
        linkml-term-validator validate-data data.yaml --schema schema.yaml
        linkml-term-validator validate-data data.yaml -s schema.yaml -t Person
        linkml-term-validator validate-data *.yaml -s schema.yaml --labels
        linkml-term-validator validate-data data.yaml -s schema.yaml --offline
        linkml-term-validator validate-data data.yaml -s schema.yaml --fail-on error
        linkml-term-validator validate-data data.yaml -s schema.yaml --strict
        linkml-term-validator validate-data data.yaml -s schema.yaml --no-check-not4curation
        linkml-term-validator validate-data data.yaml -s schema.yaml --fail-on error \
          --report-file report.json --outage-exit-code 4
    """
    if report_file is not None:
        if not report_file.parent.is_dir():
            raise _fail_setup_error(f"--report-file directory not found: {report_file.parent}")
        if report_file.is_dir():
            raise _fail_setup_error(f"--report-file is a directory: {report_file}")
        # The report is replaced, not edited, so only the directory must be
        # writable. Checked now, so a run is never judged and then lost.
        if not os.access(report_file.parent, os.W_OK):
            raise _fail_setup_error(
                f"--report-file directory is not writable: {report_file.parent}"
            )
        # A report left by an earlier run must not pass for this run's outcome
        # if this one never gets to write (a crash, a kill).
        report_file.unlink(missing_ok=True)
    sink = _ReportSink(report_file)

    if outage_exit_code in _RESERVED_EXIT_CODES:
        raise _fail_setup_error(
            f"--outage-exit-code {outage_exit_code} is reserved: 0 means passed, "
            "1 failed validation, 3 a setup error",
            sink,
        )

    # Verify all data files exist
    for data_path in data_paths:
        if not data_path.exists():
            raise _fail_setup_error(f"File not found: {data_path}", sink)

    # Parse cache strategy
    try:
        strategy = CacheStrategy(cache_strategy)
    except ValueError:
        valid = ", ".join(s.value for s in CacheStrategy)
        raise _fail_setup_error(
            f"--cache-strategy must be one of: {valid}, got: {cache_strategy!r}", sink
        ) from None

    # --strict can only tighten the threshold, never loosen it. The requested
    # value is kept so messages can say what the user typed.
    requested_fail_on = fail_on
    fail_on = _effective_fail_on(fail_on, strict)

    # Build plugin list based on options
    plugins = []

    # Building a plugin reads oak_config.yaml, so a bad config surfaces here.
    with _exit_on_unusable_setup(outage_exit_code, sink):
        if validate_dynamic_enums:
            plugins.append(
                DynamicEnumPlugin(
                    oak_adapter_string=adapter,
                    cache_labels=not no_cache,
                    cache_dir=cache_dir,
                    oak_config_path=config,
                    cache_enum_expansions=cache_enum_expansions and not no_cache,
                    saturate_enum_caches=saturate_enum_caches and not no_cache,
                    cache_strategy=strategy,
                    offline=offline,
                    check_not4curation=check_not4curation,
                    service_retries=service_retries,
                    service_retry_backoff=service_retry_backoff,
                )
            )

        if validate_bindings:
            plugins.append(
                BindingValidationPlugin(
                    oak_adapter_string=adapter,
                    validate_labels=validate_labels,
                    strict=not lenient,
                    cache_labels=not no_cache,
                    cache_dir=cache_dir,
                    oak_config_path=config,
                    cache_enum_expansions=cache_enum_expansions and not no_cache,
                    saturate_enum_caches=saturate_enum_caches and not no_cache,
                    cache_strategy=strategy,
                    offline=offline,
                    check_not4curation=check_not4curation,
                    service_retries=service_retries,
                    service_retry_backoff=service_retry_backoff,
                )
            )

    if not plugins:
        raise _fail_setup_error("No validation enabled. Use --bindings or --dynamic-enums", sink)

    # Create validator with plugins
    validator = Validator(
        schema=str(schema_path),
        validation_plugins=plugins,
    )

    # Validate each data file
    total_issues = 0
    files_with_issues = []
    failed_files = []

    for data_path in data_paths:
        loader = default_loader_for_file(data_path)
        with _exit_on_unusable_setup(outage_exit_code, sink):
            report = validator.validate_source(loader, target_class=target_class)
        sink.findings.extend(Finding.from_result(result, data_path) for result in report.results)

        if len(report.results) == 0:
            if len(data_paths) > 1:
                typer.echo(f"✅ {data_path.name}")
        else:
            # Every result is reported regardless of --fail-on; the threshold
            # decides only the exit code, never what the user gets to see.
            files_with_issues.append(data_path)
            failed = _counts_as_failure(report.results, fail_on)
            if failed:
                failed_files.append(data_path)
            total_issues += len(report.results)
            # A file whose results all sit below the threshold is not a failure,
            # so its header must not say so.
            if len(data_paths) > 1:
                marker = "❌" if failed else "⚠️ "
                typer.echo(f"\n{marker} {data_path.name} - {len(report.results)} issue(s):")
            elif failed:
                typer.echo(f"\n❌ Validation failed with {len(report.results)} issue(s):\n")
            else:
                typer.echo(f"\n⚠️  {len(report.results)} issue(s) reported:\n")
            for result in report.results:
                severity_emoji = _SEVERITY_EMOJI.get(result.severity, "⚠️ ")
                typer.echo(f"  {severity_emoji} {result.severity.name}: {result.message}")
                if result.context:
                    for ctx in result.context:
                        typer.echo(f"      {ctx}")

    # Output summary
    if len(data_paths) > 1:
        typer.echo("")
        if files_with_issues:
            # Under the default threshold every file with issues is a failure, so
            # keep the long-standing wording; "had issues" only appears when
            # --fail-on has actually spared some of them.
            noun = "failed" if len(failed_files) == len(files_with_issues) else "had issues"
            typer.echo(
                f"Summary: {len(files_with_issues)}/{len(data_paths)} files {noun}, "
                f"{total_issues} total issue(s)"
            )
        else:
            typer.echo(f"✅ All {len(data_paths)} files passed validation")
    elif not files_with_issues:
        # Single file success
        typer.echo("✅ Validation passed")

    if files_with_issues and not failed_files:
        threshold = f"--fail-on {requested_fail_on.value}"
        if fail_on != requested_fail_on:
            threshold += f" (raised to {fail_on.value} by --strict)"
        typer.echo(
            f"\n⚠️  {total_issues} issue(s) reported, none at or above the "
            f"{threshold} threshold; exiting 0."
        )

    # Terms whose synonyms could not be read were not vetted for a
    # Not4Curation marker. Say so; a clean exit must not imply they were.
    unchecked: set[str] = set()
    for plugin in plugins:
        unchecked |= plugin.get_not4curation_unchecked()
    _echo_not4curation_unchecked(unchecked, offline)
    sink.not4curation_unchecked = unchecked

    if failed_files:
        sink.close(RunStatus.FAILED, 1)
        raise typer.Exit(code=1)
    sink.close(RunStatus.PASSED, 0)


@app.command(name="validate")
def validate_all(
    input_path: Annotated[
        Path,
        typer.Argument(
            help="Path to schema or data file",
            exists=True,
        ),
    ],
    schema_path: Annotated[
        Optional[Path],
        typer.Option(
            "--schema",
            "-s",
            help="Path to LinkML schema (for data validation)",
            exists=True,
        ),
    ] = None,
    adapter: Annotated[
        str,
        typer.Option(
            "--adapter",
            "-a",
            help="OAK adapter string (default: sqlite:obo:)",
        ),
    ] = "sqlite:obo:",
    strict: Annotated[
        bool,
        typer.Option(
            "--strict",
            help=(
                "Treat warnings as errors. Schema mode promotes them to ERROR; "
                "data mode makes them exit non-zero (exit code only)"
            ),
        ),
    ] = False,
    lenient: Annotated[
        bool,
        typer.Option(
            "--lenient/--no-lenient",
            help="Lenient mode: don't fail when term IDs are not found (data validation)",
        ),
    ] = False,
    no_cache: Annotated[
        bool,
        typer.Option(
            "--no-cache",
            help="Disable file-based label and enum caching",
        ),
    ] = False,
    cache_dir: Annotated[
        Path,
        typer.Option(
            "--cache-dir",
            help="Directory for caching ontology labels and dynamic enum expansions",
        ),
    ] = Path("cache"),
    cache_enum_expansions: Annotated[
        bool,
        typer.Option(
            "--cache-enum-expansions/--no-cache-enum-expansions",
            help="Enable file-based caching of expanded dynamic enum values",
        ),
    ] = True,
    saturate_enum_caches: Annotated[
        bool,
        typer.Option(
            "--saturate-enum-caches/--no-saturate-enum-caches",
            help="Materialize full dynamic enum closures and mark enum caches complete",
        ),
    ] = False,
    config: Annotated[
        Optional[Path],
        typer.Option(
            "--config",
            "-c",
            help="Path to oak_config.yaml",
        ),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            "-v",
            help="Verbose output",
        ),
    ] = False,
    cache_strategy: Annotated[
        str,
        typer.Option(
            "--cache-strategy",
            help="Caching strategy for dynamic enums: 'progressive' (lazy, default) or 'greedy' (expand upfront)",
        ),
    ] = "progressive",
    offline: Annotated[
        bool,
        typer.Option(
            "--offline",
            help="Force offline validation: resolve only from the cache, never access ontology services",
        ),
    ] = False,
    fail_on: Annotated[
        FailOn,
        typer.Option(
            "--fail-on",
            help=(
                "Data validation: which results cause a non-zero exit: 'any' (default), "
                "'error' (matching linkml-validate), or 'warn'"
            ),
        ),
    ] = FailOn.ANY,
    check_not4curation: Annotated[
        Optional[bool],
        typer.Option(
            "--check-not4curation/--no-check-not4curation",
            help=(
                "Flag terms whose ontology marks them as not for annotation "
                "(a 'Not4Curation' or 'not_recommended_for_annotation' synonym). "
                "Default: enabled, unless oak_config.yaml sets check_not4curation; "
                "an explicit flag wins over the file"
            ),
        ),
    ] = None,
    service_retries: RetriesOption = None,
    service_retry_backoff: RetryWaitOption = None,
):
    """Validate schemas or data (auto-detect mode).

    - If --schema is NOT provided: validates input as a LinkML schema
    - If --schema IS provided: validates input as data against the schema

    --strict applies in both modes. In schema mode it promotes warnings to
    ERROR in the report. In data mode it only makes warnings exit non-zero,
    whatever --fail-on says. It does not re-enable checks --lenient turned off.

    Examples:
        # Schema validation (default)
        linkml-term-validator validate schema.yaml

        # Data validation
        linkml-term-validator validate data.yaml --schema schema.yaml

        # Both at once
        linkml-term-validator validate schema.yaml --verbose
    """
    if schema_path:
        # Data validation mode - call validate_data directly
        validate_data(
            data_paths=[input_path],
            schema_path=schema_path,
            target_class=None,
            validate_bindings=True,
            validate_dynamic_enums=True,
            validate_labels=True,
            lenient=lenient,
            adapter=adapter,
            no_cache=no_cache,
            cache_dir=cache_dir,
            cache_enum_expansions=cache_enum_expansions,
            saturate_enum_caches=saturate_enum_caches,
            config=config,
            cache_strategy=cache_strategy,
            offline=offline,
            fail_on=fail_on,
            strict=strict,
            check_not4curation=check_not4curation,
            service_retries=service_retries,
            service_retry_backoff=service_retry_backoff,
        )
    else:
        # Schema validation mode (backward compatible) - call validate_schema directly
        validate_schema(
            schema_path=input_path,
            adapter=adapter,
            strict=strict,
            no_cache=no_cache,
            cache_dir=cache_dir,
            config=config,
            offline=offline,
            check_not4curation=check_not4curation,
            service_retries=service_retries,
            service_retry_backoff=service_retry_backoff,
            verbose=verbose,
        )


@app.command(name="migrate-cache")
def migrate_cache(
    cache_dir: Annotated[
        Path,
        typer.Option(
            "--cache-dir",
            help="Directory containing cache files",
        ),
    ] = Path("cache"),
    adapter: Annotated[
        str,
        typer.Option(
            "--adapter",
            "-a",
            help="OAK adapter string (default: sqlite:obo:)",
        ),
    ] = "sqlite:obo:",
    config: Annotated[
        Optional[Path],
        typer.Option(
            "--config",
            "-c",
            help="Path to oak_config.yaml",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Show what would change without writing",
        ),
    ] = False,
    refresh_labels: Annotated[
        bool,
        typer.Option(
            "--refresh-labels",
            help="Re-fetch labels from ontology and update changed ones",
        ),
    ] = False,
    sort_only: Annotated[
        bool,
        typer.Option(
            "--sort-only",
            help="Only sort and deduplicate cache files without fetching labels",
        ),
    ] = False,
):
    """Migrate and normalize cache files to eliminate spurious diffs.

    This command normalizes existing cache files by:
    - Sorting entries by CURIE for deterministic output
    - Deduplicating entries (keeping the latest timestamp)
    - Optionally re-fetching labels to update relabelings

    Use this after upgrading linkml-term-validator to normalize existing
    cache files and prevent spurious diffs in version control.

    Examples:
        linkml-term-validator migrate-cache
        linkml-term-validator migrate-cache --refresh-labels
        linkml-term-validator migrate-cache --dry-run
        linkml-term-validator migrate-cache --sort-only
    """
    import csv
    from datetime import datetime

    from linkml_term_validator.plugins.dynamic_enum_plugin import DynamicEnumPlugin

    if not cache_dir.exists():
        raise _fail_setup_error(f"Cache directory not found: {cache_dir}")

    # Find all terms.csv files
    terms_files = sorted(cache_dir.glob("*/terms.csv"))
    if not terms_files:
        typer.echo("No cache files found to migrate.")
        return

    # Create a plugin instance for label lookups if refreshing
    plugin = None
    if refresh_labels:
        with _exit_on_unusable_setup():
            plugin = DynamicEnumPlugin(
                oak_adapter_string=adapter,
                cache_labels=False,  # Don't write cache during migration
                cache_dir=cache_dir,
                oak_config_path=config,
            )

    total_files = 0
    total_updated = 0
    total_relabeled = 0
    total_removed_dupes = 0

    for terms_file in terms_files:
        total_files += 1

        # Load existing entries preserving all data
        entries: dict[str, dict[str, str]] = {}
        dupes = 0
        with open(terms_file) as f:
            reader = csv.DictReader(f)
            for row in reader:
                curie = row["curie"]
                if curie in entries:
                    dupes += 1
                    # Keep the one with the later timestamp
                    existing_ts = entries[curie].get("retrieved_at", "")
                    new_ts = row.get("retrieved_at", "")
                    if new_ts > existing_ts:
                        entries[curie] = {
                            "label": row["label"],
                            "retrieved_at": new_ts,
                        }
                else:
                    entries[curie] = {
                        "label": row["label"],
                        "retrieved_at": row.get("retrieved_at", ""),
                    }

        total_removed_dupes += dupes

        # Optionally refresh labels from ontology
        relabeled = 0
        if refresh_labels and plugin and not sort_only:
            for curie in list(entries.keys()):
                old_label = entries[curie]["label"]
                with _exit_on_unusable_setup():
                    new_label = plugin.get_ontology_label(curie)
                if new_label and new_label != old_label:
                    relabeled += 1
                    if dry_run:
                        typer.echo(f"  {curie}: '{old_label}' -> '{new_label}'")
                    else:
                        entries[curie] = {
                            "label": new_label,
                            "retrieved_at": datetime.now().isoformat(),
                        }

        total_relabeled += relabeled

        # Check if file needs rewriting (sort order, dupes, relabelings)
        sorted_curies = sorted(entries.keys())
        needs_rewrite = dupes > 0 or relabeled > 0

        # Check if already sorted
        if not needs_rewrite:
            existing_curies = []
            with open(terms_file) as f:
                reader = csv.DictReader(f)
                for row in reader:
                    existing_curies.append(row["curie"])
            if existing_curies != sorted_curies:
                needs_rewrite = True

        if needs_rewrite:
            total_updated += 1
            status_parts = []
            if dupes > 0:
                status_parts.append(f"{dupes} dupes removed")
            if relabeled > 0:
                status_parts.append(f"{relabeled} relabeled")
            if not status_parts:
                status_parts.append("sorted")
            status = ", ".join(status_parts)

            if dry_run:
                typer.echo(f"  Would update {terms_file} ({status})")
            else:
                with open(terms_file, "w", newline="") as f:
                    writer = csv.DictWriter(f, fieldnames=["curie", "label", "retrieved_at"], lineterminator="\n")
                    writer.writeheader()
                    for c in sorted_curies:
                        writer.writerow(
                            {
                                "curie": c,
                                "label": entries[c]["label"],
                                "retrieved_at": entries[c]["retrieved_at"],
                            }
                        )
                typer.echo(f"  Updated {terms_file} ({status})")
        else:
            if dry_run:
                typer.echo(f"  {terms_file} - no changes needed")

    # Summary
    typer.echo(f"\nMigration {'preview' if dry_run else 'complete'}:")
    typer.echo(f"  Files scanned: {total_files}")
    typer.echo(f"  Files {'needing' if dry_run else 'updated'}: {total_updated}")
    if total_removed_dupes > 0:
        typer.echo(f"  Duplicates removed: {total_removed_dupes}")
    if total_relabeled > 0:
        typer.echo(f"  Labels updated: {total_relabeled}")


@app.command()
def validate_text_file(
    file_path: Annotated[
        Path,
        typer.Argument(
            help="Path to the text or markdown file to validate",
            exists=True,
        ),
    ],
    regex: Annotated[
        str,
        typer.Option(
            "--regex",
            "-r",
            help='Regex pattern with capture groups for CURIE and label. '
            'Default matches: @term CURIE "label"',
        ),
    ] = r'@term (\S+) "([^"]*)"',
    curie_group: Annotated[
        int,
        typer.Option(
            "--curie-group",
            help="Capture group index (1-based) for the CURIE",
        ),
    ] = 1,
    label_group: Annotated[
        int,
        typer.Option(
            "--label-group",
            help="Capture group index (1-based) for the label",
        ),
    ] = 2,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict",
            help="Treat unresolvable CURIEs as errors (even for unconfigured prefixes)",
        ),
    ] = False,
    adapter: Annotated[
        str,
        typer.Option(
            "--adapter",
            "-a",
            help="OAK adapter string (default: sqlite:obo:)",
        ),
    ] = "sqlite:obo:",
    config: Annotated[
        Optional[Path],
        typer.Option(
            "--config",
            "-c",
            help="Path to oak_config.yaml",
        ),
    ] = None,
    no_cache: Annotated[
        bool,
        typer.Option(
            "--no-cache",
            help="Disable label caching",
        ),
    ] = False,
    cache_dir: Annotated[
        Path,
        typer.Option(
            "--cache-dir",
            help="Directory for caching ontology labels",
        ),
    ] = Path("cache"),
    offline: Annotated[
        bool,
        typer.Option(
            "--offline",
            help="Force offline validation: resolve only from the cache, never access ontology services",
        ),
    ] = False,
    check_not4curation: Annotated[
        Optional[bool],
        typer.Option(
            "--check-not4curation/--no-check-not4curation",
            help=(
                "Flag terms whose ontology marks them as not for annotation "
                "(a 'Not4Curation' or 'not_recommended_for_annotation' synonym). "
                "Default: enabled, unless oak_config.yaml sets check_not4curation; "
                "an explicit flag wins over the file"
            ),
        ),
    ] = None,
    service_retries: RetriesOption = None,
    service_retry_backoff: RetryWaitOption = None,
    verbose: Annotated[
        bool,
        typer.Option(
            "--verbose",
            "-v",
            help="Verbose output: show each validated term",
        ),
    ] = False,
):
    """Validate ontology term CURIEs and labels embedded in a text or markdown file.

    Reads the file, extracts CURIE+label pairs using the specified regex,
    then resolves each CURIE via OAK and checks that the label matches.

    With --strict, CURIEs that cannot be resolved are reported as errors
    rather than silently skipped.

    Examples:

        linkml-term-validator validate-text-file document.md

        linkml-term-validator validate-text-file document.md \\
          --regex '@term (\\S+) "([^"]*)"' \\
          --curie-group 1 --label-group 2 \\
          --config oak_config.yaml --strict -v
    """
    # Compile regex, bail out early on syntax error
    try:
        pattern = re.compile(regex)
    except re.error as exc:
        raise _fail_setup_error(f"Invalid regex pattern: {exc}") from exc

    # Validate group indices against the pattern
    num_groups = pattern.groups
    for grp_name, grp_idx in [("--curie-group", curie_group), ("--label-group", label_group)]:
        if grp_idx < 1 or grp_idx > num_groups:
            raise _fail_setup_error(
                f"{grp_name} {grp_idx} is out of range (pattern has {num_groups} group(s))"
            )

    # Extract (curie, label, location) triples from the file
    text = file_path.read_text(encoding="utf-8")
    pairs: list[tuple[str, str, str]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for match in pattern.finditer(line):
            curie = match.group(curie_group)
            label = match.group(label_group)
            location = f"line:{line_no}"
            pairs.append((curie, label, location))

    if not pairs:
        typer.echo(f"⚠️  No matches found in {file_path} with pattern: {regex}")
        return

    # Set up EnumValidator with the given config
    validation_config = ValidationConfig(
        oak_adapter_string=adapter,
        strict_mode=strict,
        cache_labels=not no_cache,
        cache_dir=cache_dir,
        oak_config_path=config,
        offline=offline,
        check_not4curation=check_not4curation,
        service_retries=service_retries,
        service_retry_backoff=service_retry_backoff,
    )
    with _exit_on_unusable_setup():
        validator = EnumValidator(validation_config)
        issues = validator.validate_curie_label_pairs(pairs)

    unchecked_terms = validator.get_unchecked_terms()

    # Print results
    if verbose:
        valid_curies = {issue.value_name for issue in issues}
        for curie, label, location in pairs:
            if curie in valid_curies:
                pass  # will be shown in error block below
            elif curie in unchecked_terms:
                typer.echo(f"  ℹ️  {location} {curie} \"{label}\" (not checked: no adapter)")
            else:
                typer.echo(f"  ✅ {location} {curie} \"{label}\"")

    if issues:
        for issue in issues:
            typer.echo(
                f"  ❌ {issue.enum_name} {issue.value_name}: {issue.message}"
            )

    # Offline mode reports unresolved terms as errors, so the "skipped" note
    # (and the oak_config suggestion) would be misleading there.
    if not offline:
        _echo_unknown_prefixes(validator)

    _echo_not4curation_unchecked(validator.get_not4curation_unchecked(), offline)

    error_count = sum(1 for i in issues if i.is_error())
    total = len(pairs)

    if error_count > 0:
        typer.echo(
            f"\n❌ Validation failed: {error_count} error(s) in {total} CURIE(s)",
            err=True,
        )
        raise typer.Exit(code=1)

    lead = "\n" if verbose else ""
    unchecked = sum(1 for curie, _, _ in pairs if curie in unchecked_terms)
    if unchecked:
        # Terms with no adapter to ask were not validated, so "all validated"
        # would be a false pass (#77). Still exit 0: nothing was found wrong.
        typer.echo(
            f"{lead}⚠️  No errors, but {unchecked} of {total} CURIE(s) "
            "could not be checked"
        )
    else:
        typer.echo(f"{lead}✅ All {total} CURIE(s) validated successfully")


def main():
    """Main entry point for the CLI.

    An error nothing else handled would print as a raw traceback, and an
    adapter's error text can carry a credential from the request URL (#75).
    The traceback is still printed in full, for debugging, but redacted.
    """
    try:
        app()
    except Exception as exc:  # noqa: BLE001 - last resort, re-reported below
        text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        sys.stderr.write(redact_secrets(text))
        sys.exit(1)


if __name__ == "__main__":
    main()
