"""Plugin for validating meaning fields in enum permissible values."""

from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Optional

from linkml.validator.report import Severity, ValidationResult  # type: ignore[import-untyped]
from linkml.validator.validation_context import ValidationContext  # type: ignore[import-untyped]
from linkml_runtime.linkml_model import PermissibleValue

from linkml_term_validator.models import ErrorMode
from linkml_term_validator.plugins.base import (
    BaseOntologyPlugin,
    PrefixSeverityOverrides,
    SeverityOverrides,
)
from linkml_term_validator.utils import (
    no_semsql_database_message,
    not4curation_message,
    obsolete_term_message,
)


class PermissibleValueMeaningPlugin(BaseOntologyPlugin):
    """Validates that meaning fields in enum permissible_values reference valid ontology terms.

    This plugin is designed for schema validation - it checks that the schema itself
    is well-formed with respect to ontology term references in enum definitions.

    Example:
        enums:
          BiologicalProcessEnum:
            permissible_values:
              CELL_CYCLE:
                title: cell cycle
                meaning: GO:0007049  # ← Validates this exists and label matches
    """

    def __init__(
        self,
        oak_adapter_string: str = "sqlite:obo:",
        cache_labels: bool = True,
        cache_dir: Path | str = Path("cache"),
        oak_config_path: Optional[Path | str] = None,
        strict_mode: bool = False,
        offline: bool = False,
        severity_overrides: Optional[SeverityOverrides] = None,
        severity_overrides_by_prefix: Optional[PrefixSeverityOverrides] = None,
        check_not4curation: Optional[bool] = None,
        not4curation_markers: Optional[Iterable[str]] = None,
        service_retries: Optional[int] = None,
        service_retry_backoff: Optional[float] = None,
    ):
        """Initialize permissible value meaning plugin.

        Args:
            oak_adapter_string: Default OAK adapter string (e.g., "sqlite:obo:")
            cache_labels: Whether to cache ontology labels to disk
            cache_dir: Directory for label cache files
            oak_config_path: Path to oak_config.yaml for per-prefix adapters
            strict_mode: If True, treat warnings as errors
            offline: If True, force offline validation: never build OAK adapters
                and resolve everything exclusively from the file cache
            severity_overrides: Mapping of ErrorMode to severity, e.g.
                ``{"permissible_value_label_mismatch": "ERROR"}``. Takes
                precedence over ``strict_mode`` for the modes it names.
            severity_overrides_by_prefix: Mapping of CURIE prefix to a
                ``severity_overrides`` mapping that applies only to terms with
                that prefix, e.g.
                ``{"GO": {"permissible_value_label_mismatch": "ERROR"}}``
            check_not4curation: Flag a ``meaning`` whose ontology marks it as
                not for annotation (#70). Explicit value wins over
                ``oak_config.yaml``; None takes the config file's, else True
            not4curation_markers: Custom marker substrings; explicit wins over
                the config file; None takes the config file's, else defaults
            service_retries: Extra attempts while the ontology service reports
                itself unavailable; explicit wins over the config file's
                ``service_retries``; None takes that, else 2 (0 fails fast)
            service_retry_backoff: Seconds before the first retry, doubling
                thereafter; explicit wins over the config file's
                ``service_retry_backoff``; None takes that, else 1.0
        """
        super().__init__(
            oak_adapter_string=oak_adapter_string,
            cache_labels=cache_labels,
            cache_dir=cache_dir,
            oak_config_path=oak_config_path,
            offline=offline,
            severity_overrides=severity_overrides,
            severity_overrides_by_prefix=severity_overrides_by_prefix,
            check_not4curation=check_not4curation,
            not4curation_markers=not4curation_markers,
            service_retries=service_retries,
            service_retry_backoff=service_retry_backoff,
        )
        self.strict_mode = strict_mode
        self.schema_view = None

    def pre_process(self, context: ValidationContext) -> None:
        """Initialize schema view before processing."""
        self.schema_view = context.schema_view

    def process(self, instance: dict, context: ValidationContext) -> Iterator[ValidationResult]:
        """Validate enum permissible_values in schema.

        Note: This validates the schema itself, not data instances.
        The 'instance' parameter is typically ignored for schema validation.

        Args:
            instance: Schema data (typically ignored)
            context: Validation context with schema_view

        Yields:
            ValidationResult for each validation issue found
        """
        if not self.schema_view:
            return

        # Iterate through all enums in the schema
        for enum_name, enum_def in self.schema_view.all_enums().items():
            if not enum_def.permissible_values:
                continue

            # Check each permissible value with a meaning
            for pv_name, pv in enum_def.permissible_values.items():
                if not pv.meaning:
                    continue

                # Validate the meaning reference
                yield from self._validate_meaning(
                    enum_name=enum_name,
                    pv_name=pv_name,
                    pv=pv,
                    meaning=pv.meaning,
                )

    def _validate_meaning(
        self,
        enum_name: str,
        pv_name: str,
        pv: PermissibleValue,
        meaning: str,
    ) -> Iterator[ValidationResult]:
        """Validate a single meaning field.

        Args:
            enum_name: Name of the enum
            pv_name: Name of the permissible value
            pv: PermissibleValue object
            meaning: CURIE to validate

        Yields:
            ValidationResult if validation fails
        """
        # Get ontology label
        ontology_label = self.get_ontology_label(meaning)

        if ontology_label is None:
            # A prefix the semantic-sql server has no database for was never
            # looked up, so it must not be reported as "not found" (#78). It
            # stays at the same severity: this plugin fails on every meaning
            # it could not resolve.
            prefix = self._get_prefix(meaning)
            if prefix is not None and prefix in self.ontology.get_no_semsql_prefixes():
                message = no_semsql_database_message(meaning, prefix)
            else:
                message = f"Ontology term '{meaning}' not found"
            yield ValidationResult(
                type="permissible_value_meaning",
                severity=self.severity_for(ErrorMode.PERMISSIBLE_VALUE_MEANING, curie=meaning),
                message=message,
                instance={"enum": enum_name, "value": pv_name, "meaning": meaning},
                instantiates=enum_name,
                context=[f"enum: {enum_name}", f"value: {pv_name}"],
            )
            return

        # An obsolete term resolves to a label, so it slips past the "not found"
        # check above. Flag it explicitly and stop before the label-match check
        # (obsolete labels are typically prefixed with "obsolete " and would only
        # add a noisier, less actionable mismatch warning on top).
        if self.is_obsolete(meaning):
            yield ValidationResult(
                type="permissible_value_obsolete",
                severity=self.severity_for(ErrorMode.PERMISSIBLE_VALUE_OBSOLETE, curie=meaning),
                message=obsolete_term_message(meaning),
                instance={"enum": enum_name, "value": pv_name, "meaning": meaning},
                instantiates=enum_name,
                context=[f"enum: {enum_name}", f"value: {pv_name}"],
            )
            return

        # A term its ontology marks "not for annotation" is neither missing nor
        # obsolete: it resolves, its label matches, and it is reachable. Only its
        # synonyms say not to use it. Report that, then carry on to the label
        # check, which is still meaningful for a live term.
        markers = self.not4curation_markers_for(meaning)
        if markers:
            yield ValidationResult(
                type="permissible_value_not4curation",
                severity=self.severity_for(ErrorMode.PERMISSIBLE_VALUE_NOT4CURATION, curie=meaning),
                message=not4curation_message(meaning, markers),
                instance={
                    "enum": enum_name,
                    "value": pv_name,
                    "meaning": meaning,
                    "markers": markers,
                },
                instantiates=enum_name,
                context=[f"enum: {enum_name}", f"value: {pv_name}"],
            )

        # Check if label matches
        if pv.title or pv.description:
            # Extract aliases from PV (title, description)
            aliases = self.extract_aliases(pv, pv_name)

            # Normalize ontology label
            normalized_ontology = self.normalize_string(ontology_label)

            # Check if any alias matches
            if normalized_ontology not in aliases:
                # Passing None when not in strict mode defers to the mode's own
                # declared default, so that default lives in exactly one place.
                severity = self.severity_for(
                    ErrorMode.PERMISSIBLE_VALUE_LABEL_MISMATCH,
                    Severity.ERROR if self.strict_mode else None,
                    curie=meaning,
                )

                # Build expected vs actual message
                expected_labels = [pv.title] if pv.title else []
                if pv.description:
                    expected_labels.append(pv.description)

                yield ValidationResult(
                    type="permissible_value_label_mismatch",
                    severity=severity,
                    message=f"Label mismatch for {meaning}: expected one of {expected_labels}, but ontology has '{ontology_label}'",
                    instance={
                        "enum": enum_name,
                        "value": pv_name,
                        "meaning": meaning,
                        "expected": expected_labels,
                        "actual": ontology_label,
                    },
                    instantiates=enum_name,
                    context=[f"enum: {enum_name}", f"value: {pv_name}"],
                )

    def extract_aliases(self, pv: PermissibleValue, pv_name: str) -> set[str]:
        """Extract normalized aliases from a permissible value.

        Args:
            pv: PermissibleValue object
            pv_name: Name of the permissible value

        Returns:
            Set of normalized alias strings
        """
        aliases = {self.normalize_string(pv_name)}

        if pv.title:
            aliases.add(self.normalize_string(pv.title))

        if pv.description:
            aliases.add(self.normalize_string(pv.description))

        # Handle explicit aliases
        if hasattr(pv, "aliases") and pv.aliases:
            for alias in pv.aliases:
                aliases.add(self.normalize_string(alias))

        return aliases

    def post_process(self, context: ValidationContext) -> None:
        """Report unknown prefixes after validation."""
        unknown = self.get_unknown_prefixes()
        if unknown:
            # Note: We don't yield results here because post_process doesn't return an iterator
            # Unknown prefixes will be reported via logging or could be added to context
            pass
