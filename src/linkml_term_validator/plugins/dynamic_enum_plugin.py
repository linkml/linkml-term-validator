"""Plugin for validating data against dynamic enum definitions.

This module provides the DynamicEnumPlugin which validates slot values
against dynamic enums defined using ontology queries (reachable_from,
matches, concepts, etc.).

Example:
    >>> from linkml_term_validator.plugins import DynamicEnumPlugin
    >>> plugin = DynamicEnumPlugin()
    >>> plugin.expanded_enums
    {}
"""

from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, Literal, Optional

from linkml.validator.report import ValidationResult  # type: ignore[import-untyped]
from linkml.validator.validation_context import ValidationContext  # type: ignore[import-untyped]

from linkml_term_validator.models import CacheStrategy, ErrorMode, TermValidationResult
from linkml_term_validator.plugins.base import (
    BaseOntologyPlugin,
    PrefixSeverityOverrides,
    SeverityOverrides,
)
from linkml_term_validator.utils import not4curation_message, obsolete_term_message


class DynamicEnumPlugin(BaseOntologyPlugin):
    """Validates data values against dynamically-defined enums.

    This plugin materializes dynamic enums (those using reachable_from, matches,
    concepts, etc.) and validates data instance values against the expanded enum.

    For validation via bindings (nested objects), use BindingValidationPlugin instead.
    This plugin handles direct slot ranges.

    Example:
        # Schema
        enums:
          NeuronTypeEnum:
            reachable_from:
              source_ontology: obo:cl
              source_nodes:
                - CL:0000540  # neuron
              relationship_types:
                - rdfs:subClassOf

        # Data validation
        cell_type: CL:0000100  # ← Validates this is reachable from CL:0000540
    """

    def __init__(
        self,
        oak_adapter_string: str = "sqlite:obo:",
        cache_labels: bool = True,
        cache_enum_expansions: bool = True,
        saturate_enum_caches: bool = False,
        cache_dir: Path | str = Path("cache"),
        oak_config_path: Optional[Path | str] = None,
        cache_strategy: Literal["progressive", "greedy"] | CacheStrategy = CacheStrategy.PROGRESSIVE,
        offline: bool = False,
        severity_overrides: Optional[SeverityOverrides] = None,
        severity_overrides_by_prefix: Optional[PrefixSeverityOverrides] = None,
        check_not4curation: Optional[bool] = None,
        not4curation_markers: Optional[Iterable[str]] = None,
        service_retries: Optional[int] = None,
        service_retry_backoff: Optional[float] = None,
    ):
        """Initialize dynamic enum plugin.

        Args:
            oak_adapter_string: Default OAK adapter string (e.g., "sqlite:obo:")
            cache_labels: Whether to cache ontology labels to disk
            cache_enum_expansions: Whether to cache expanded dynamic enum values to disk
            saturate_enum_caches: Whether progressive validation should materialize full enum closures
            cache_dir: Directory for label cache files
            oak_config_path: Path to oak_config.yaml for per-prefix adapters
            cache_strategy: Caching strategy for dynamic enums ('progressive' or 'greedy')
            offline: If True, force offline validation: never build OAK adapters
                and resolve everything exclusively from the file cache
            severity_overrides: Mapping of ErrorMode to severity, e.g.
                ``{"dynamic_enum_validation": "WARN"}``
            severity_overrides_by_prefix: Mapping of CURIE prefix to a
                ``severity_overrides`` mapping that applies only to terms with
                that prefix, e.g.
                ``{"NCBITaxon": {"dynamic_enum_validation": "WARN"}}``
            check_not4curation: Flag an enum member whose ontology marks it as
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
            severity_overrides=severity_overrides,
            severity_overrides_by_prefix=severity_overrides_by_prefix,
            cache_labels=cache_labels,
            cache_enum_expansions=cache_enum_expansions,
            saturate_enum_caches=saturate_enum_caches,
            cache_dir=cache_dir,
            oak_config_path=oak_config_path,
            cache_strategy=cache_strategy,
            offline=offline,
            check_not4curation=check_not4curation,
            not4curation_markers=not4curation_markers,
            service_retries=service_retries,
            service_retry_backoff=service_retry_backoff,
        )
        self.schema_view = None
        self.expanded_enums: dict[str, set[str]] = {}

    def pre_process(self, context: ValidationContext) -> None:
        """Materialize dynamic enums before processing instances.

        For greedy caching: expands all dynamic enums upfront.
        For progressive caching: skips expansion (will validate lazily).
        """
        self.schema_view = context.schema_view

        # Only expand all dynamic enums upfront for greedy caching
        if self.schema_view is None:
            return

        if self.cache_strategy == CacheStrategy.GREEDY:
            for enum_name, enum_def in self.schema_view.all_enums().items():
                if not self.is_dynamic_enum(enum_def):
                    continue
                # Offline, skip pre-expanding an un-materialized enum: process()
                # then falls back to the per-value path, which surfaces the clear
                # "not materialized" diagnostic and writes nothing.
                if self._offline_skip_pre_expansion(enum_def):
                    continue
                self.expanded_enums[enum_name] = self.expand_enum(enum_def, self.schema_view)

    def process(self, instance: dict, context: ValidationContext) -> Iterator[ValidationResult]:
        """Validate instance slot values against dynamic enums.

        For progressive mode: validates lazily using ontology lookup.
        For greedy mode: validates against pre-expanded enum values.

        Args:
            instance: Data instance to validate
            context: Validation context

        Yields:
            ValidationResult for each validation failure
        """
        if not self.schema_view or not context.target_class:
            return

        target_class = context.target_class

        # Validate each field in the instance
        for slot_name, value in instance.items():
            # Get induced slot for this class
            try:
                slot = self.schema_view.induced_slot(slot_name, target_class)
            except (KeyError, AttributeError):
                # Slot not found in schema - let other validators handle this
                continue

            # Check if slot range is an enum
            if not slot.range:
                continue

            enum_def = self.schema_view.get_enum(slot.range)
            if not enum_def or not self.is_dynamic_enum(enum_def):
                continue

            # For greedy mode, use pre-expanded values
            if self.cache_strategy == CacheStrategy.GREEDY and slot.range in self.expanded_enums:
                yield from self._validate_enum_value_greedy(
                    slot_name=slot_name,
                    value=value,
                    enum_name=slot.range,
                    instance=instance,
                    target_class=target_class,
                )
            else:
                # Progressive mode: validate lazily
                yield from self._validate_enum_value_progressive(
                    slot_name=slot_name,
                    value=value,
                    enum_def=enum_def,
                    instance=instance,
                    target_class=target_class,
                )

    def _validate_enum_value_greedy(
        self,
        slot_name: str,
        value: Any,
        enum_name: str,
        instance: dict,
        target_class: str,
    ) -> Iterator[ValidationResult]:
        """Validate a slot value against a pre-expanded dynamic enum (greedy mode).

        Args:
            slot_name: Name of the slot
            value: Value to validate (may be single or list)
            enum_name: Name of the enum
            instance: Full instance being validated
            target_class: Name of the class being validated

        Yields:
            ValidationResult if value not in enum
        """
        allowed_values = self.expanded_enums[enum_name]

        # Handle multivalued slots
        values = value if isinstance(value, list) else [value]

        for val in values:
            # Skip None values
            if val is None:
                continue

            # Convert to string for comparison
            val_str = str(val)

            if val_str not in allowed_values:
                yield TermValidationResult(
                    type="dynamic_enum_validation",
                    severity=self.severity_for(ErrorMode.DYNAMIC_ENUM_VALIDATION, curie=val_str),
                    message=f"Value '{val_str}' not in dynamic enum '{enum_name}' (expanded from ontology)",
                    instance=instance,
                    instantiates=target_class,
                    curie=val_str,
                    slot=slot_name,
                    context=[
                        f"slot: {slot_name}",
                        f"enum: {enum_name}",
                        f"allowed_values: {len(allowed_values)} terms",
                    ],
                )
                continue

            # Membership passed. The closure (and its cache) includes every
            # descendant, flagged or not, so the "do not annotate" check has to
            # run on the accepted value itself.
            yield from self._check_not4curation(
                val_str, enum_name, slot_name, instance, target_class, "validation: greedy"
            )

    def _validate_enum_value_progressive(
        self,
        slot_name: str,
        value: Any,
        enum_def: Any,
        instance: dict,
        target_class: str,
    ) -> Iterator[ValidationResult]:
        """Validate a slot value against a dynamic enum using progressive caching.

        Args:
            slot_name: Name of the slot
            value: Value to validate (may be single or list)
            enum_def: EnumDefinition object
            instance: Full instance being validated
            target_class: Name of the class being validated

        Yields:
            ValidationResult if value not in enum
        """
        # Handle multivalued slots
        values = value if isinstance(value, list) else [value]

        for val in values:
            # Skip None values
            if val is None:
                continue

            # Convert to string for comparison
            val_str = str(val)

            # Use progressive validation (checks cache, then ontology, adds to cache if valid)
            if not self.is_value_in_enum(val_str, enum_def, self.schema_view):
                # Offline with an unmaterialized dynamic enum is a cache problem,
                # not a data error - report it as such rather than "not in enum".
                if self._offline_dynamic_enum_unmaterialized(enum_def):
                    message = self._offline_unmaterialized_enum_message(val_str, enum_def.name)
                    validation_note = "validation: offline (enum cache not materialized)"
                elif self.is_obsolete(val_str):
                    # The term exists but is deprecated, so it is never a member of
                    # an active-hierarchy enum. Say so explicitly - "not in enum"
                    # would send the user hunting for a term that should simply be
                    # replaced with its successor.
                    message = (
                        f"{obsolete_term_message(val_str)}; "
                        f"not valid for dynamic enum '{enum_def.name}'"
                    )
                    validation_note = "validation: progressive (obsolete term)"
                else:
                    message = (
                        f"Value '{val_str}' not in dynamic enum "
                        f"'{enum_def.name}' (expanded from ontology)"
                    )
                    validation_note = "validation: progressive (lazy)"
                yield TermValidationResult(
                    type="dynamic_enum_validation",
                    severity=self.severity_for(ErrorMode.DYNAMIC_ENUM_VALIDATION, curie=val_str),
                    message=message,
                    instance=instance,
                    instantiates=target_class,
                    curie=val_str,
                    slot=slot_name,
                    context=[
                        f"slot: {slot_name}",
                        f"enum: {enum_def.name}",
                        validation_note,
                    ],
                )
                continue

            # Membership passed, possibly straight from the enum cache. A cached
            # positive hit says nothing about a "do not annotate" synonym, so the
            # check runs on the accepted value regardless of how it was accepted.
            yield from self._check_not4curation(
                val_str,
                enum_def.name or "unknown",
                slot_name,
                instance,
                target_class,
                "validation: progressive",
            )

    def _check_not4curation(
        self,
        value: str,
        enum_name: str,
        slot_name: str,
        instance: dict,
        target_class: str,
        validation_note: str,
    ) -> Iterator[ValidationResult]:
        """Report an accepted enum value its ontology marks as not for annotation.

        Args:
            value: The CURIE that passed enum membership
            enum_name: Name of the enum it was accepted into
            slot_name: Name of the slot
            instance: Full instance being validated
            target_class: Name of the class being validated
            validation_note: Context line naming the membership path taken

        Yields:
            One ``dynamic_enum_not4curation`` result if the term is flagged
        """
        markers = self.not4curation_markers_for(value)
        if not markers:
            return
        yield TermValidationResult(
            type="dynamic_enum_not4curation",
            severity=self.severity_for(ErrorMode.DYNAMIC_ENUM_NOT4CURATION, curie=value),
            message=(
                f"{not4curation_message(value, markers)}; "
                f"accepted into dynamic enum '{enum_name}' but should not be used"
            ),
            instance=instance,
            instantiates=target_class,
            curie=value,
            slot=slot_name,
            context=[
                f"slot: {slot_name}",
                f"enum: {enum_name}",
                f"{validation_note} (not4curation marker)",
            ],
        )
