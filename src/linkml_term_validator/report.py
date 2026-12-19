"""Machine-readable reports of a validation run.

The console output is for people. A caller that has to act on the findings (a
CI gate, a wrapper script) should not parse it: ``validate-data --report-file``
writes the same findings, and the run's outcome, as JSON.

Examples:
    >>> from linkml.validator.report import Severity
    >>> from linkml_term_validator.models import TermValidationResult
    >>> result = TermValidationResult(
    ...     type="binding_label_mismatch",
    ...     severity=Severity.WARN,
    ...     message="Label mismatch for 'GO:0008150'",
    ...     curie="GO:0008150",
    ...     path="annotations[0].term",
    ...     expected_label="biological_process",
    ...     found_label="bio process",
    ... )
    >>> finding = Finding.from_result(result, Path("gene.yaml"))
    >>> finding.severity, finding.check, finding.file
    ('WARN', 'binding_label_mismatch', 'gene.yaml')
    >>> report = RunReport(status=RunStatus.PASSED, exit_code=0, findings=[finding])
    >>> report.counts
    {'WARN': 1}
"""

import os
from enum import Enum
from pathlib import Path
from typing import Optional, Union

from linkml.validator.report import ValidationResult  # type: ignore[import-untyped]
from pydantic import BaseModel, Field, computed_field

from linkml_term_validator.models import TermValidationResult


# The fields a TermValidationResult adds to a plain LinkML ValidationResult.
_TERM_FIELDS = {"path", "slot", "curie", "expected_label", "found_label"}


class RunStatus(str, Enum):
    """How a validation run ended.

    Each status has its own exit code, but a report file lets a caller read
    the outcome without relying on exit codes at all.
    """

    PASSED = "passed"
    """Validation ran; nothing reached the ``--fail-on`` threshold (exit 0).
    There may still be findings below it."""

    FAILED = "failed"
    """Validation ran and at least one finding reached the threshold (exit 1)."""

    SERVICE_UNAVAILABLE = "service_unavailable"
    """An ontology service stayed unavailable; terms could not be checked."""

    SETUP_ERROR = "setup_error"
    """Invalid input or configuration, or an unusable adapter (exit 3)."""


class Finding(BaseModel):
    """One validation result, as data.

    ``curie``, ``path``, ``slot`` and the two labels are filled in where the
    check knows them, and are ``None`` otherwise.
    """

    severity: str = Field(..., description="FATAL, ERROR, WARN or INFO")
    check: str = Field(..., description="The error mode, e.g. binding_label_mismatch")
    message: str = Field(..., description="The human-readable message, as printed")
    file: Optional[str] = Field(None, description="The data file the finding is in")
    instance_index: Optional[int] = Field(
        None, description="Index of the instance within the file"
    )
    path: Optional[str] = Field(None, description="Path to the value within the instance")
    slot: Optional[str] = Field(None, description="The schema slot the value was found in")
    curie: Optional[str] = Field(None, description="The term identifier")
    expected_label: Optional[str] = Field(None, description="The ontology's label")
    found_label: Optional[Union[str, list[str]]] = Field(
        None, description="The label the data gives"
    )
    context: list[str] = Field(default_factory=list, description="Extra detail, as printed")

    @classmethod
    def from_result(cls, result: ValidationResult, file: Optional[Path] = None) -> "Finding":
        """Build a finding from a LinkML validation result.

        Args:
            result: A result from any validation plugin; the term fields are
                filled in only from a :class:`TermValidationResult`
            file: The data file the result came from

        Returns:
            The finding

        Examples:
            >>> from linkml.validator.report import Severity
            >>> plain = ValidationResult(type="other", severity=Severity.ERROR, message="m")
            >>> Finding.from_result(plain).curie is None
            True
        """
        # Only the data plugins' results know which term they are about.
        term_fields = (
            result.model_dump(include=_TERM_FIELDS)
            if isinstance(result, TermValidationResult)
            else {}
        )
        return cls(
            severity=result.severity.value,
            check=result.type,
            message=result.message,
            file=str(file) if file is not None else None,
            instance_index=result.instance_index,
            **term_fields,
            context=list(result.context),
        )


class RunReport(BaseModel):
    """The outcome of a validation run and every finding it produced."""

    status: RunStatus
    exit_code: int
    message: Optional[str] = Field(
        None, description="Why the run could not validate, for the non-validation statuses"
    )
    findings: list[Finding] = Field(default_factory=list)
    not4curation_unchecked: list[str] = Field(
        default_factory=list,
        description=(
            "Terms not vetted for a Not4Curation marker because their synonyms "
            "could not be read. Not a finding, but not a pass for them either"
        ),
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def counts(self) -> dict[str, int]:
        """Number of findings at each severity.

        Examples:
            >>> RunReport(status=RunStatus.PASSED, exit_code=0).counts
            {}
        """
        counts: dict[str, int] = {}
        for finding in self.findings:
            counts[finding.severity] = counts.get(finding.severity, 0) + 1
        return counts

    def write(self, path: Path) -> None:
        """Write the report as JSON, atomically.

        The report is written next to ``path`` and then moved into place, so a
        reader never sees a half-written file.

        Args:
            path: File to write; its directory must exist
        """
        partial = path.with_name(path.name + ".partial")
        partial.write_text(self.model_dump_json(indent=2) + "\n", encoding="utf-8")
        os.replace(partial, path)
