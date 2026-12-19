"""Pydantic models for validation configuration and results."""

from enum import Enum
from pathlib import Path
from typing import Any, Optional, Union

from linkml.validator.report import Severity  # type: ignore[import-untyped]
from linkml.validator.report import ValidationResult as LinkMLValidationResult  # type: ignore[import-untyped]
from pydantic import BaseModel, Field


class SeverityLevel(str, Enum):
    """Severity levels for validation issues."""

    ERROR = "ERROR"
    WARNING = "WARNING"
    INFO = "INFO"


class CacheStrategy(str, Enum):
    """Caching strategies for dynamic enum expansion.

    Examples:
        >>> CacheStrategy.PROGRESSIVE.value
        'progressive'
        >>> CacheStrategy.GREEDY.value
        'greedy'
    """

    PROGRESSIVE = "progressive"
    """Validate lazily and reuse positive cache hits (default, scalable)."""

    GREEDY = "greedy"
    """Expand entire enum upfront and cache all terms."""


class ErrorMode(str, Enum):
    """Categories of problem the validation plugins can report.

    Each member's value is the ``type`` field of an emitted
    ``linkml.validator.report.ValidationResult``, and each carries the severity
    it is reported at unless overridden. Passing a mapping of these to
    severities as ``severity_overrides`` lets a schema owner decide which
    problems are hard failures, without changing the plugin code.

    Members are declared as ``(value, default_severity)``; the default severity
    lives here rather than at each emission site so the two cannot drift.

    Examples:
        >>> ErrorMode.BINDING_LABEL_MISMATCH.value
        'binding_label_mismatch'
        >>> ErrorMode("term_not_found")
        <ErrorMode.TERM_NOT_FOUND: 'term_not_found'>
        >>> ErrorMode.BINDING_LABEL_MISMATCH.default_severity
        <Severity.ERROR: 'ERROR'>
        >>> ErrorMode.PERMISSIBLE_VALUE_LABEL_MISMATCH.default_severity
        <Severity.WARN: 'WARN'>
    """

    def __new__(cls, value: str, default_severity: str = "ERROR") -> "ErrorMode":
        """Attach a default severity to each member alongside its string value."""
        obj = str.__new__(cls, value)
        obj._value_ = value
        obj._default_severity = Severity(default_severity)  # type: ignore[attr-defined]
        return obj

    @property
    def default_severity(self) -> Any:
        """Severity this problem is reported at unless a config overrides it."""
        return self._default_severity  # type: ignore[attr-defined]

    BINDING_VALIDATION = ("binding_validation", "ERROR")
    """A bound field's value is outside its enum's permitted values."""

    BINDING_LABEL_INVALID = ("binding_label_invalid", "ERROR")
    """A label field is present but is not a string or list of strings."""

    BINDING_LABEL_MISMATCH = ("binding_label_mismatch", "ERROR")
    """A label field disagrees with the ontology's canonical label."""

    BINDING_NOT4CURATION = ("binding_not4curation", "ERROR")
    """A bound term is one its ontology marks as not for annotation.

    The term exists, is not obsolete, and sits inside the enum; its ontology
    simply says not to annotate with it (a ``Not4Curation`` or
    ``not_recommended_for_annotation`` synonym). Defaults to ERROR because a
    warning nobody reads reproduces the exact gap this check closes (#70);
    demote it to WARN while working through an existing backlog.
    """

    TERM_NOT_FOUND = ("term_not_found", "ERROR")
    """A term ID could not be found in the configured ontologies."""

    DYNAMIC_ENUM_VALIDATION = ("dynamic_enum_validation", "ERROR")
    """A value is outside a dynamic enum's expanded closure."""

    DYNAMIC_ENUM_NOT4CURATION = ("dynamic_enum_not4curation", "ERROR")
    """A dynamic enum value is one its ontology marks as not for annotation."""

    PERMISSIBLE_VALUE_MEANING = ("permissible_value_meaning", "ERROR")
    """A permissible value's ``meaning`` does not resolve to a real term."""

    PERMISSIBLE_VALUE_OBSOLETE = ("permissible_value_obsolete", "ERROR")
    """A permissible value's ``meaning`` points at an obsolete term."""

    PERMISSIBLE_VALUE_NOT4CURATION = ("permissible_value_not4curation", "ERROR")
    """A permissible value's ``meaning`` is a term its ontology marks as not for annotation."""

    PERMISSIBLE_VALUE_LABEL_MISMATCH = ("permissible_value_label_mismatch", "WARN")
    """A permissible value's title/description disagrees with the ontology.

    Defaults to WARN rather than ERROR because the check fuzzy-matches a
    permissible value's title/description against the ontology label, where
    cosmetic wording differences are common. ``strict_mode`` promotes it.
    """


class TermValidationResult(LinkMLValidationResult):
    """A LinkML ``ValidationResult`` that also carries the term it is about.

    The data plugins emit these instead of plain ``ValidationResult`` objects,
    so a caller can read the identifier, where it was found, and both labels as
    data instead of parsing the human-readable ``message``. It is a subclass,
    so anything that consumes LinkML validation results keeps working.

    Examples:
        >>> from linkml.validator.report import Severity
        >>> result = TermValidationResult(
        ...     type="binding_label_mismatch",
        ...     severity=Severity.WARN,
        ...     message="Label mismatch",
        ...     curie="GO:0008150",
        ...     path="annotations[0].term",
        ...     expected_label="biological_process",
        ...     found_label="bio process",
        ... )
        >>> result.curie, result.expected_label, result.found_label
        ('GO:0008150', 'biological_process', 'bio process')
    """

    curie: Optional[str] = Field(None, description="The term identifier the result is about")
    slot: Optional[str] = Field(None, description="The schema slot the value was found in")
    path: Optional[str] = Field(None, description="Path to the value within the instance")
    expected_label: Optional[str] = Field(
        None, description="The label the ontology gives the term"
    )
    found_label: Optional[Union[str, list[str]]] = Field(
        None, description="The label (or labels) the data gives the term"
    )


class ValidationIssue(BaseModel):
    """A single validation issue found during term validation.

    Examples:
        >>> issue = ValidationIssue(
        ...     enum_name="BioreactorTypeEnum",
        ...     value_name="MEMBRANE",
        ...     severity=SeverityLevel.ERROR,
        ...     message="Label mismatch",
        ...     meaning="ENVO:03600010",
        ...     expected_label="membrane bioreactor",
        ...     actual_label="membrane reactor"
        ... )
        >>> issue.enum_name
        'BioreactorTypeEnum'
        >>> issue.is_error()
        True
    """

    enum_name: str = Field(..., description="Name of the enum being validated")
    value_name: str = Field(..., description="Name of the permissible value")
    severity: SeverityLevel = Field(..., description="Severity level of the issue")
    message: str = Field(..., description="Human-readable issue description")
    meaning: Optional[str] = Field(None, description="The CURIE being validated")
    expected_label: Optional[str] = Field(None, description="Expected label from schema")
    actual_label: Optional[str] = Field(None, description="Actual label from ontology")

    def is_error(self) -> bool:
        """Check if this issue is an error.

        Returns:
            True if severity is ERROR

        Examples:
            >>> ValidationIssue(
            ...     enum_name="Test", value_name="VAL", severity=SeverityLevel.ERROR,
            ...     message="test"
            ... ).is_error()
            True
        """
        return self.severity == SeverityLevel.ERROR

    def is_warning(self) -> bool:
        """Check if this issue is a warning.

        Returns:
            True if severity is WARNING

        Examples:
            >>> ValidationIssue(
            ...     enum_name="Test", value_name="VAL", severity=SeverityLevel.WARNING,
            ...     message="test"
            ... ).is_warning()
            True
        """
        return self.severity == SeverityLevel.WARNING


class ValidationResult(BaseModel):
    """Results from validating a LinkML schema.

    Examples:
        >>> result = ValidationResult(schema_path=Path("schema.yaml"))
        >>> result.total_enums_checked
        0
        >>> result.has_errors()
        False
    """

    schema_path: Path = Field(..., description="Path to the validated schema")
    issues: list[ValidationIssue] = Field(
        default_factory=list, description="List of validation issues found"
    )
    total_enums_checked: int = Field(default=0, description="Number of enums validated")
    total_values_checked: int = Field(default=0, description="Number of permissible values checked")
    total_meanings_checked: int = Field(
        default=0, description="Number of permissible values with a meaning"
    )
    total_meanings_unchecked: int = Field(
        default=0,
        description=(
            "Meanings that could not be checked because no adapter was "
            "available for their prefix. Not valid: unknown."
        ),
    )
    not4curation_unchecked: list[str] = Field(
        default_factory=list,
        description=(
            "CURIEs whose synonyms could not be read, so the Not4Curation check "
            "did not run for them. Not clean: unknown."
        ),
    )

    def has_errors(self) -> bool:
        """Check if any errors were found.

        Returns:
            True if any issues are errors

        Examples:
            >>> result = ValidationResult(schema_path=Path("test.yaml"))
            >>> result.has_errors()
            False
            >>> result.issues.append(ValidationIssue(
            ...     enum_name="Test", value_name="VAL", severity=SeverityLevel.ERROR,
            ...     message="test"
            ... ))
            >>> result.has_errors()
            True
        """
        return any(issue.is_error() for issue in self.issues)

    def has_warnings(self) -> bool:
        """Check if any warnings were found.

        Returns:
            True if any issues are warnings

        Examples:
            >>> result = ValidationResult(schema_path=Path("test.yaml"))
            >>> result.has_warnings()
            False
        """
        return any(issue.is_warning() for issue in self.issues)

    def error_count(self) -> int:
        """Count the number of errors.

        Returns:
            Number of error-level issues

        Examples:
            >>> result = ValidationResult(schema_path=Path("test.yaml"))
            >>> result.error_count()
            0
        """
        return sum(1 for issue in self.issues if issue.is_error())

    def warning_count(self) -> int:
        """Count the number of warnings.

        Returns:
            Number of warning-level issues

        Examples:
            >>> result = ValidationResult(schema_path=Path("test.yaml"))
            >>> result.warning_count()
            0
        """
        return sum(1 for issue in self.issues if issue.is_warning())

    def print_summary(self, verbose: bool = False) -> None:
        """Print a summary of validation results.

        Args:
            verbose: If True, print detailed information
        """
        if not self.issues and not verbose:
            print("✅")
            return

        print(f"\nValidation Results for {self.schema_path}")
        print(f"{'=' * 60}")
        print(f"Enums checked: {self.total_enums_checked}")
        print(f"Values checked: {self.total_values_checked}")
        print(
            "Meanings validated: "
            f"{self.total_meanings_checked - self.total_meanings_unchecked}"
        )
        if self.total_meanings_unchecked:
            print(
                "Meanings not checked (no adapter for prefix): "
                f"{self.total_meanings_unchecked}"
            )
        if self.not4curation_unchecked:
            print(
                "Not4Curation check skipped (no synonym data): "
                f"{len(self.not4curation_unchecked)} term(s)"
            )
        print()

        errors = [i for i in self.issues if i.is_error()]
        warnings = [i for i in self.issues if i.is_warning()]

        if errors:
            print(f"❌ ERRORS ({len(errors)}):")
            for issue in errors:
                print(f"  {issue.enum_name}.{issue.value_name}: {issue.message}")
                if issue.meaning:
                    print(f"    Meaning: {issue.meaning}")
                if issue.expected_label and issue.actual_label:
                    print(f"    Expected: {issue.expected_label}")
                    print(f"    Actual: {issue.actual_label}")
            print()

        if warnings:
            print(f"⚠️  WARNINGS ({len(warnings)}):")
            for issue in warnings:
                print(f"  {issue.enum_name}.{issue.value_name}: {issue.message}")
            print()

        infos = [i for i in self.issues if i.severity == SeverityLevel.INFO]
        if infos and verbose:
            print(f"ℹ️  INFO ({len(infos)}):")
            for issue in infos:
                print(f"  {issue.enum_name}.{issue.value_name}: {issue.message}")
            print()

        if not errors and not warnings:
            print(self.clean_run_message())

    def clean_run_message(self) -> str:
        """The closing line for a run with no errors or warnings.

        A meaning that could not be checked is not a pass, so "no issues"
        is only claimed when every meaning was actually checked (#77).

        Examples:
            >>> result = ValidationResult(schema_path=Path("test.yaml"))
            >>> result.clean_run_message()
            '✅ No issues found!'
            >>> result.total_meanings_unchecked = 2
            >>> result.clean_run_message()
            '⚠️  No errors, but 2 meaning(s) could not be checked'
        """
        if self.total_meanings_unchecked:
            return (
                "⚠️  No errors, but "
                f"{self.total_meanings_unchecked} meaning(s) could not be checked"
            )
        return "✅ No issues found!"


class ValidationConfig(BaseModel):
    """Configuration for term validation.

    Examples:
        >>> config = ValidationConfig()
        >>> config.cache_dir
        PosixPath('cache')
        >>> config.strict_mode
        False
        >>> config.cache_labels
        True
        >>> config.cache_strategy
        <CacheStrategy.PROGRESSIVE: 'progressive'>
    """

    oak_adapter_string: str = Field(
        default="sqlite:obo:",
        description="Default OAK adapter string (e.g., 'sqlite:obo:', 'ols:')",
    )
    strict_mode: bool = Field(
        default=False,
        description="If True, treat warnings as errors for unconfigured prefixes",
    )
    cache_labels: bool = Field(
        default=True, description="If True, cache ontology labels to disk"
    )
    cache_enum_expansions: bool = Field(
        default=True,
        description="If True, cache expanded dynamic enum values to disk",
    )
    saturate_enum_caches: bool = Field(
        default=False,
        description="If True, materialize full enum closures and mark enum caches complete",
    )
    cache_strategy: CacheStrategy = Field(
        default=CacheStrategy.PROGRESSIVE,
        description="Caching strategy for dynamic enums: 'progressive' (default) or 'greedy'",
    )
    oak_config_path: Optional[Path] = Field(
        default=None,
        description="Path to oak_config.yaml with per-prefix adapter settings",
    )
    cache_dir: Path = Field(
        default=Path("cache"),
        description="Directory for caching ontology labels and dynamic enum expansions",
    )
    offline: bool = Field(
        default=False,
        description=(
            "If True, force offline validation: never build OAK adapters and "
            "resolve everything exclusively from the file cache, guaranteeing "
            "no external access"
        ),
    )
    check_not4curation: Optional[bool] = Field(
        default=None,
        description=(
            "Whether to flag terms whose ontology marks them as not for "
            "annotation via a synonym such as 'Not4Curation' or "
            "'not_recommended_for_annotation'. An explicit True/False wins over "
            "oak_config.yaml; None takes the config file's check_not4curation if "
            "present, else True. Consumers resolve it to a concrete bool"
        ),
    )
    not4curation_markers: Optional[list[str]] = Field(
        default=None,
        description=(
            "Substrings that identify a 'do not annotate' synonym, matched after "
            "folding aliases to lowercase alphanumerics. None uses the built-in "
            "defaults (not4curation, notforcuration, notrecommendedforannotation)"
        ),
    )
    service_retries: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "How many extra attempts a lookup gets while the ontology service "
            "reports itself unavailable (a timeout, a 5xx, a 429). None takes "
            "oak_config.yaml's service_retries if present, else 2; 0 fails fast"
        ),
    )
    service_retry_backoff: Optional[float] = Field(
        default=None,
        ge=0,
        description=(
            "Seconds to wait before the first retry, doubling for each further "
            "one. None takes oak_config.yaml's service_retry_backoff if "
            "present, else 1.0"
        ),
    )

    def get_cache_dir(self) -> Path:
        """Get the cache directory, creating it if needed.

        Returns:
            Path to cache directory

        Examples:
            >>> config = ValidationConfig()
            >>> config.get_cache_dir().name
            'cache'
        """
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        return self.cache_dir
