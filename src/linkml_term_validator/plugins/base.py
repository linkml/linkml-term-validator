"""Base plugin with shared OAK adapter and caching logic.

This module provides the base class for ontology validation plugins,
including shared functionality for OAK adapter management, caching,
and dynamic enum expansion.

Example:
    >>> from linkml_term_validator.plugins import BindingValidationPlugin
    >>> plugin = BindingValidationPlugin()
    >>> plugin._get_prefix("GO:0008150")
    'GO'
    >>> plugin._get_prefix("invalid-no-colon")
    >>> plugin.normalize_string("Hello, World!")
    'hello world'
"""

import csv
import hashlib
import inspect
import json
import logging
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Literal, Optional, Union
from urllib.parse import quote

from linkml.validator.plugins import ValidationPlugin  # type: ignore[import-untyped]
from linkml.validator.report import Severity  # type: ignore[import-untyped]
from linkml.validator.validation_context import ValidationContext  # type: ignore[import-untyped]
from linkml_runtime.linkml_model import EnumDefinition

from linkml_term_validator.cache_utils import atomic_write_csv, locked_cache_file
from linkml_term_validator.models import CacheStrategy, ErrorMode, ValidationConfig
from linkml_term_validator.utils import (
    ConfigurationError,
    OntologyAccess,
    OntologyServiceUnavailableError,
    get_prefix,
    normalize_string,
    parse_not4curation_config,
    raise_if_service_unavailable,
    redact_secrets,
    scrub_exception_secrets,
)

logger = logging.getLogger(__name__)

# Accepted shape for severity_overrides: keys and values may each arrive as a
# plain string (the YAML case) or as their enum member.
SeverityOverrides = Mapping[Union[str, ErrorMode], Union[str, Severity]]

# severity_overrides scoped to one CURIE prefix each, e.g. so a label mismatch
# can be advisory for GO but a hard failure for NCBITaxon.
PrefixSeverityOverrides = Mapping[str, SeverityOverrides]


class BaseOntologyPlugin(ValidationPlugin):
    """Base class for ontology validation plugins.

    Provides shared functionality:
    - OAK adapter management with per-prefix adapters
    - Multi-level caching (in-memory + file-based CSV)
    - Label normalization for fuzzy matching
    - Unknown prefix tracking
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
        """Initialize base ontology plugin.

        Args:
            oak_adapter_string: Default OAK adapter string (e.g., "sqlite:obo:")
            cache_labels: Whether to cache ontology labels to disk
            cache_enum_expansions: Whether to cache expanded dynamic enum values to disk
            saturate_enum_caches: Whether progressive validation should materialize full enum closures
            cache_dir: Directory for label cache files
            oak_config_path: Path to oak_config.yaml for per-prefix adapters
            cache_strategy: Caching strategy for dynamic enums - "progressive" (default) or "greedy"
            offline: If True, force offline validation: never build OAK adapters
                and resolve everything exclusively from the file cache
            severity_overrides: Mapping of :class:`~linkml_term_validator.models.ErrorMode`
                (or its string value) to the severity that problem should be
                reported at, e.g. ``{"binding_label_mismatch": "ERROR"}``.
                Use this to make a normally-advisory problem a hard failure --
                ``linkml-validate`` exits non-zero only on ``ERROR``.
            severity_overrides_by_prefix: Mapping of CURIE prefix to a
                ``severity_overrides`` mapping that applies only to terms with
                that prefix, e.g. ``{"NCBITaxon": {"binding_label_mismatch":
                "ERROR"}}``. For a term with that prefix it wins over
                ``severity_overrides``.
            check_not4curation: Whether to flag terms whose ontology marks
                them as not for annotation via a synonym such as
                ``Not4Curation`` or ``not_recommended_for_annotation`` (#70).
                An explicit ``True``/``False`` wins over ``oak_config.yaml``;
                ``None`` (default) takes the config file's
                ``check_not4curation`` if present, else ``True``. Reported at
                ERROR unless ``severity_overrides`` demotes the
                ``*_not4curation`` modes.
            not4curation_markers: Substrings identifying such a synonym,
                matched after folding aliases to lowercase alphanumerics.
                An explicit list wins over the config file; ``None`` takes
                the config file's ``not4curation_markers`` if present, else
                the built-in defaults.
            service_retries: How many extra attempts a lookup gets while the
                ontology service reports itself unavailable (a timeout, a 5xx,
                a 429), so one stalled request does not fail the run. An
                explicit value wins over the config file's ``service_retries``;
                ``None`` takes that if present, else 2. ``0`` fails fast.
            service_retry_backoff: Seconds before the first retry, doubling for
                each further one. An explicit value wins over the config file's
                ``service_retry_backoff``; ``None`` takes that if present,
                else 1.0.
        """
        # Convert string to enum if needed
        if isinstance(cache_strategy, str):
            cache_strategy = self._parse_cache_strategy(cache_strategy)

        self.severity_overrides = self._normalize_severity_overrides(severity_overrides)
        self.severity_overrides_by_prefix = self._normalize_prefix_severity_overrides(
            severity_overrides_by_prefix
        )

        self.config = ValidationConfig(
            oak_adapter_string=oak_adapter_string,
            cache_labels=cache_labels,
            cache_enum_expansions=cache_enum_expansions,
            saturate_enum_caches=saturate_enum_caches,
            cache_dir=Path(cache_dir) if isinstance(cache_dir, str) else cache_dir,
            oak_config_path=(
                Path(oak_config_path) if isinstance(oak_config_path, str) else oak_config_path
            ),
            cache_strategy=cache_strategy,
            offline=offline,
            check_not4curation=check_not4curation,
            not4curation_markers=(
                list(not4curation_markers) if not4curation_markers is not None else None
            ),
            service_retries=service_retries,
            service_retry_backoff=service_retry_backoff,
        )
        # Remember what was passed explicitly, so _load_oak_config_extras can
        # let the config file fill only the unset values.
        self._check_not4curation_explicit = check_not4curation is not None
        self._not4curation_markers_explicit = not4curation_markers is not None

        # Shared ontology access (adapter management + label caching).
        self.ontology = OntologyAccess(
            oak_adapter_string=self.config.oak_adapter_string,
            cache_labels=self.config.cache_labels,
            cache_dir=self.config.cache_dir,
            oak_config_path=self.config.oak_config_path,
            offline=self.config.offline,
            not4curation_markers=self.config.not4curation_markers,
            service_retries=self.config.service_retries,
            service_retry_backoff=self.config.service_retry_backoff,
        )

        # Enum-expansion caches (plugin-specific, not shared).
        self._enum_cache: dict[str, set[str]] = {}  # enum_name -> cached values
        self._closed_enum_caches: set[str] = set()  # enum_name -> cache is known complete

        # Read plugin-specific extras (cache strategy/flags) from the same
        # oak_config.yaml the ontology service already parsed.
        if self.ontology.loaded_config:
            self._load_oak_config_extras(self.ontology.loaded_config)
        # Resolve the Not4Curation switch to a concrete bool once the config
        # file has had its say; nothing was set means the check is on.
        if self.config.check_not4curation is None:
            self.config.check_not4curation = True

    @property
    def cache_strategy(self) -> CacheStrategy:
        """Get the cache strategy for dynamic enums."""
        return self.config.cache_strategy

    @staticmethod
    def _normalize_severity_overrides(
        overrides: Optional[SeverityOverrides],
    ) -> dict[str, Severity]:
        """Validate and normalize an ErrorMode -> Severity mapping.

        Both keys and values are accepted as strings (as they arrive from YAML)
        or as enum members. Unknown names raise rather than being ignored, so a
        typo in a config file surfaces immediately instead of silently leaving a
        problem at its default severity.

        Args:
            overrides: Raw mapping from config, or None

        Returns:
            Mapping of ErrorMode value -> Severity

        Raises:
            ConfigurationError: If the input is not a mapping, a key is not an
                ErrorMode, or a value is not a Severity
        """
        if not overrides:
            return {}
        if not isinstance(overrides, Mapping):
            raise ConfigurationError(
                f"severity_overrides must be a mapping of error mode to severity, "
                f"got {type(overrides).__name__}: {overrides!r}"
            )

        normalized: dict[str, Severity] = {}
        for raw_mode, raw_severity in overrides.items():
            # getattr(..., "value") unwraps any enum member uniformly. str() alone
            # is not enough: on a (str, Enum) subclass it yields "Class.MEMBER".
            mode_value = str(getattr(raw_mode, "value", raw_mode)).strip().lower()
            try:
                mode = ErrorMode(mode_value)
            except ValueError:
                valid = ", ".join(sorted(m.value for m in ErrorMode))
                raise ConfigurationError(
                    f"Unknown severity_overrides key: {raw_mode!r}. Valid keys are: {valid}"
                ) from None

            severity_value = str(getattr(raw_severity, "value", raw_severity)).strip().upper()
            # "WARNING" is accepted as an alias for "WARN" because this project's
            # own SeverityLevel enum spells it that way.
            if severity_value == "WARNING":
                severity_value = "WARN"
            try:
                severity = Severity(severity_value)
            except ValueError:
                valid = ", ".join(s.value for s in Severity)
                raise ConfigurationError(
                    f"Unknown severity for '{mode.value}': {raw_severity!r}. "
                    f"Valid severities are: {valid}"
                ) from None

            normalized[mode.value] = severity
        return normalized

    @classmethod
    def _normalize_prefix_severity_overrides(
        cls,
        overrides: Optional[PrefixSeverityOverrides],
    ) -> dict[str, dict[str, Severity]]:
        """Validate and normalize a prefix -> (ErrorMode -> Severity) mapping.

        Prefixes are kept exactly as written (CURIE prefixes are
        case-sensitive); each inner mapping is checked like
        ``severity_overrides``.

        Args:
            overrides: Raw mapping from config, or None

        Returns:
            Mapping of prefix -> ErrorMode value -> Severity

        Raises:
            ConfigurationError: If the input or an inner value is not a mapping,
                or an inner key or value is invalid

        Examples:
            >>> BaseOntologyPlugin._normalize_prefix_severity_overrides(
            ...     {"NCBITaxon": {"binding_label_mismatch": "error"}}
            ... )
            {'NCBITaxon': {'binding_label_mismatch': <Severity.ERROR: 'ERROR'>}}
        """
        if not overrides:
            return {}
        if not isinstance(overrides, Mapping):
            raise ConfigurationError(
                "severity_overrides_by_prefix must be a mapping of prefix to a "
                f"severity_overrides mapping, got {type(overrides).__name__}: {overrides!r}"
            )
        normalized: dict[str, dict[str, Severity]] = {}
        for prefix, inner in overrides.items():
            if not isinstance(inner, Mapping):
                raise ConfigurationError(
                    f"severity_overrides_by_prefix[{prefix!r}] must be a mapping of "
                    f"error mode to severity, got {type(inner).__name__}: {inner!r}"
                )
            normalized[str(prefix)] = cls._normalize_severity_overrides(inner)
        return normalized

    def severity_for(
        self,
        error_mode: ErrorMode,
        default: Optional[Severity] = None,
        curie: Optional[str] = None,
    ) -> Severity:
        """Resolve the severity to report a problem at.

        Args:
            error_mode: The category of problem being reported
            default: Severity to fall back to instead of the mode's own default.
                Only for modes whose baseline depends on other configuration,
                such as ``PermissibleValueMeaningPlugin.strict_mode``.
            curie: The term the problem is about, if any. An override in
                ``severity_overrides_by_prefix`` for its prefix wins over
                ``severity_overrides``.

        Returns:
            The prefix-scoped override, else the configured override, else
            ``default``, else the mode's default

        Examples:
            >>> from linkml_term_validator.plugins import BindingValidationPlugin
            >>> from linkml_term_validator.models import ErrorMode
            >>> plugin = BindingValidationPlugin(
            ...     severity_overrides={"binding_label_mismatch": "WARN"}
            ... )
            >>> plugin.severity_for(ErrorMode.BINDING_LABEL_MISMATCH)
            <Severity.WARN: 'WARN'>
            >>> plugin.severity_for(ErrorMode.BINDING_LABEL_INVALID)
            <Severity.ERROR: 'ERROR'>

            A prefix-scoped override wins for terms with that prefix only:

            >>> plugin = BindingValidationPlugin(
            ...     severity_overrides={"binding_label_mismatch": "WARN"},
            ...     severity_overrides_by_prefix={
            ...         "NCBITaxon": {"binding_label_mismatch": "ERROR"}
            ...     },
            ... )
            >>> plugin.severity_for(ErrorMode.BINDING_LABEL_MISMATCH, curie="NCBITaxon:9606")
            <Severity.ERROR: 'ERROR'>
            >>> plugin.severity_for(ErrorMode.BINDING_LABEL_MISMATCH, curie="GO:0008150")
            <Severity.WARN: 'WARN'>
        """
        prefix = self._get_prefix(curie) if curie else None
        if prefix is not None:
            prefix_overrides = self.severity_overrides_by_prefix.get(prefix, {})
            if error_mode.value in prefix_overrides:
                return prefix_overrides[error_mode.value]
        if error_mode.value in self.severity_overrides:
            return self.severity_overrides[error_mode.value]
        return default if default is not None else error_mode.default_severity

    def _load_oak_config_extras(self, config: dict[str, Any]) -> None:
        """Apply plugin-specific overrides from the parsed oak_config.yaml.

        The ``ontology_adapters`` mapping is handled by the shared
        :class:`~linkml_term_validator.utils.OntologyAccess`. This reads the
        remaining cache-strategy keys from the same already-parsed config.

        Args:
            config: Parsed oak_config.yaml contents
        """
        if "cache_strategy" in config:
            self.config.cache_strategy = self._parse_cache_strategy(config["cache_strategy"])
        if "cache_enum_expansions" in config:
            self.config.cache_enum_expansions = self._parse_bool_config_value(
                config["cache_enum_expansions"], "cache_enum_expansions"
            )
        if "saturate_enum_caches" in config:
            self.config.saturate_enum_caches = self._parse_bool_config_value(
                config["saturate_enum_caches"], "saturate_enum_caches"
            )
        if "severity_overrides" in config:
            # Explicit constructor arguments win over the shared config file.
            self.severity_overrides = {
                **self._normalize_severity_overrides(config["severity_overrides"]),
                **self.severity_overrides,
            }
        if "severity_overrides_by_prefix" in config:
            # Same precedence, per (prefix, mode): an explicit constructor
            # argument wins over the file.
            from_file = self._normalize_prefix_severity_overrides(
                config["severity_overrides_by_prefix"]
            )
            for prefix, modes in self.severity_overrides_by_prefix.items():
                from_file[prefix] = {**from_file.get(prefix, {}), **modes}
            self.severity_overrides_by_prefix = from_file
        # Not4Curation keys: unlike cache_strategy, an explicit constructor
        # argument (which is also how the CLI flag arrives) wins over the
        # config file. The file only fills in what was left unset, so
        # ``--no-check-not4curation`` is never silently ignored.
        check, markers = parse_not4curation_config(config)
        if check is not None and not self._check_not4curation_explicit:
            self.config.check_not4curation = check
        if markers is not None and not self._not4curation_markers_explicit:
            self.ontology.not4curation_markers = markers
            self.config.not4curation_markers = list(markers)

    @staticmethod
    def _parse_bool_config_value(value: Any, field_name: str) -> bool:
        """Parse a boolean config value without accepting arbitrary truthy strings."""
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized == "true":
                return True
            if normalized == "false":
                return False
        raise ConfigurationError(
            f"{field_name} must be a boolean or 'true'/'false', got: {value!r}"
        )

    @staticmethod
    def _parse_cache_strategy(value: Any) -> CacheStrategy:
        """Parse a cache strategy, naming the valid values when it is unknown."""
        try:
            return CacheStrategy(value)
        except ValueError:
            valid = ", ".join(s.value for s in CacheStrategy)
            raise ConfigurationError(
                f"cache_strategy must be one of: {valid}, got: {value!r}"
            ) from None

    # =========================================================================
    # Ontology-access delegation (see linkml_term_validator.utils.OntologyAccess)
    # =========================================================================

    @staticmethod
    def _get_prefix(curie: str) -> Optional[str]:
        """Extract prefix from a CURIE (e.g., "GO" from "GO:0008150")."""
        return get_prefix(curie)

    def _is_prefix_configured(self, prefix: str) -> bool:
        """Check if a prefix has a non-empty adapter configured in oak_config."""
        return self.ontology.is_prefix_configured(prefix)

    def _get_cache_file(self, prefix: str) -> Path:
        """Get the cache file path for a prefix."""
        return self.ontology.get_cache_file(prefix)

    def _load_cache(self, prefix: str) -> dict[str, str]:
        """Load cached labels for a prefix as a CURIE -> label dict."""
        return self.ontology.load_cache(prefix)

    def _load_cache_with_timestamps(self, prefix: str) -> dict[str, dict[str, str]]:
        """Load cached labels with timestamps for a prefix."""
        return self.ontology.load_cache_with_timestamps(prefix)

    def _save_to_cache(self, prefix: str, curie: str, label: str) -> None:
        """Save a label to the cache (locked, atomic, timestamp-preserving)."""
        self.ontology.save_to_cache(prefix, curie, label)

    def _get_adapter(self, prefix: str) -> object | None:
        """Get an OAK adapter for a prefix (or None if unavailable)."""
        return self.ontology.get_adapter(prefix)

    def get_ontology_label(self, curie: str) -> Optional[str]:
        """Get the label for an ontology term using multi-level caching."""
        return self.ontology.get_label(curie)

    @staticmethod
    def normalize_string(s: str) -> str:
        """Normalize a string for comparison (lowercase, depunctuated)."""
        return normalize_string(s)

    def get_unknown_prefixes(self) -> set[str]:
        """Get set of prefixes that were encountered but not configured."""
        return self.ontology.get_unknown_prefixes()

    def is_obsolete(self, curie: str) -> Optional[bool]:
        """Return whether an ontology term is obsolete (None if undeterminable)."""
        return self.ontology.is_obsolete(curie)

    def not4curation_markers_for(self, curie: str) -> Optional[list[str]]:
        """Return the "do not annotate" markers an ontology attaches to a term.

        The check runs only when ``check_not4curation`` is on. When it is off
        nothing is looked up and nothing is recorded as unchecked, since the
        user asked for no check at all.

        Args:
            curie: A CURIE like "XCO:0000294"

        Returns:
            The matching aliases (empty when clean or when the check is off),
            or ``None`` when the term could not be checked. See
            :meth:`OntologyAccess.find_not4curation_markers`.
        """
        if not self.config.check_not4curation:
            return []
        return self.ontology.find_not4curation_markers(curie)

    def get_not4curation_unchecked(self) -> set[str]:
        """CURIEs the Not4Curation check could not vet (no synonym data).

        These are not clean. They are unknown, and callers should say so rather
        than count them as passed. Returns a copy.
        """
        return self.ontology.get_not4curation_unchecked()

    # =========================================================================
    # Enum Caching
    # =========================================================================

    def _get_enum_cache_key(self, enum_def: EnumDefinition) -> str:
        """Generate a cache key from enum definition.

        The key incorporates every dynamic construct that affects the expanded
        value set (reachable_from, concepts, matches, permissible_values,
        include, minus, inherits) so the cache is invalidated when any of them
        changes.

        Backward compatibility: an enum that uses only the fields covered by
        the pre-0.4.1 key (``reachable_from`` and ``concepts``) produces the
        exact same key string — and therefore the same cache filename — as it
        did in 0.4.0. This keeps existing caches valid across upgrades instead
        of orphaning every enum expansion. The constructs added in 0.4.1 (#36)
        only *extend* the key when they are actually present, so they can never
        perturb the legacy hash for enums that don't use them. Note this
        deliberately keeps the cache *key* stable while the expansion-behavior
        fixes (#34, #37) still ship; users who want the corrected expansions
        for an already-cached enum can rebuild by clearing the cache directory.

        Args:
            enum_def: Enum definition

        Returns:
            A hash string for cache file naming
        """
        key_parts = [enum_def.name or ""]

        # Legacy-compatible segment: emit the same four key_parts (and the same
        # include_self/traverse_up defaults) as pre-0.4.1 so the hash is stable.
        if enum_def.reachable_from:
            query = enum_def.reachable_from
            key_parts.append(f"rf:{','.join(sorted(query.source_nodes or []))}")
            key_parts.append(f"rt:{','.join(sorted(query.relationship_types or []))}")
            key_parts.append(f"is:{query.include_self if hasattr(query, 'include_self') else True}")
            key_parts.append(f"tu:{query.traverse_up if hasattr(query, 'traverse_up') else False}")

        if enum_def.concepts:
            key_parts.append(f"c:{','.join(sorted(enum_def.concepts))}")

        # Constructs added in 0.4.1 (#36): only extend the key when present so
        # enums that don't use them keep their legacy hash.
        if enum_def.matches:
            key_parts.append(f"m:{self._matches_key(enum_def.matches)}")

        if enum_def.permissible_values:
            key_parts.append(f"pv:{self._permissible_values_key(enum_def.permissible_values)}")

        # Set-operation clauses also change the expanded value set; sort so the
        # key is independent of clause ordering.
        if enum_def.include:
            key_parts.append(
                "inc:" + ",".join(sorted(self._enum_expression_key(e) for e in enum_def.include))
            )
        if enum_def.minus:
            key_parts.append(
                "min:" + ",".join(sorted(self._enum_expression_key(e) for e in enum_def.minus))
            )
        if enum_def.inherits:
            key_parts.append(f"inh:{','.join(sorted(enum_def.inherits))}")

        # Create a short hash for filename
        key_string = "|".join(key_parts)
        return hashlib.md5(key_string.encode()).hexdigest()[:12]

    @staticmethod
    def _reachable_from_include_self(query: Any) -> bool:
        """Return the effective include_self value for a reachable_from query."""
        return bool(getattr(query, "include_self", False))

    @staticmethod
    def _reachability_key(query: Any) -> str:
        """Serialize a reachable_from query deterministically for cache keys.

        Used only for *nested* reachable_from clauses inside include/minus
        expressions, which have no pre-0.4.1 cache to preserve. Do NOT use this
        for the top-level ``reachable_from`` segment in ``_get_enum_cache_key``:
        it intentionally diverges from the legacy serialization (``sn:`` prefix,
        and ``is:`` from :meth:`_reachable_from_include_self` rather than the raw
        value), so routing the top-level path through here would change the hash
        and re-churn every existing cache — the exact regression that method's
        legacy-compatible block avoids.
        """
        parts = [
            f"sn:{','.join(sorted(query.source_nodes or []))}",
            f"rt:{','.join(sorted(query.relationship_types or []))}",
            f"is:{BaseOntologyPlugin._reachable_from_include_self(query)}",
            f"tu:{query.traverse_up if hasattr(query, 'traverse_up') else False}",
        ]
        return "|".join(parts)

    @staticmethod
    def _matches_key(query: Any) -> str:
        """Serialize a matches query deterministically for cache keys."""
        source_ontology = getattr(query, "source_ontology", None)
        return json.dumps(
            {
                "identifier_pattern": getattr(query, "identifier_pattern", None),
                "source_ontology": str(source_ontology) if source_ontology is not None else None,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    @staticmethod
    def _permissible_values_key(permissible_values: Any) -> str:
        """Serialize permissible values as the expanded names and meanings."""
        parts = []
        items = permissible_values.items() if hasattr(permissible_values, "items") else permissible_values._items()
        for pv_name, pv in items:
            if isinstance(pv, dict):
                meaning = pv.get("meaning")
            else:
                meaning = getattr(pv, "meaning", None)
            parts.append([str(pv_name), str(meaning) if meaning is not None else None])
        return json.dumps(sorted(parts), separators=(",", ":"))

    def _enum_expression_key(self, expr: Any) -> str:
        """Serialize an include/minus enum expression deterministically."""
        parts: list[str] = []
        if getattr(expr, "reachable_from", None):
            parts.append(self._reachability_key(expr.reachable_from))
        if getattr(expr, "matches", None):
            parts.append(f"m:{self._matches_key(expr.matches)}")
        if getattr(expr, "concepts", None):
            parts.append(f"c:{','.join(sorted(expr.concepts))}")
        if getattr(expr, "permissible_values", None):
            parts.append(f"pv:{self._permissible_values_key(expr.permissible_values)}")
        return "(" + "|".join(parts) + ")"

    def _get_enum_cache_file(self, enum_name: str, cache_key: str) -> Path:
        """Get the cache file path for an enum.

        Args:
            enum_name: Name of the enum
            cache_key: Hash of the enum definition

        Returns:
            Path to the cache CSV file
        """
        enum_dir = self.config.cache_dir / "enums"
        enum_dir.mkdir(parents=True, exist_ok=True)
        # Use enum name + cache key to allow for definition changes
        safe_name = re.sub(r"[^\w\-]", "_", enum_name.lower())
        return enum_dir / f"{safe_name}_{cache_key}.csv"

    def _get_enum_cache_marker_file(self, enum_def: EnumDefinition) -> Path:
        """Get the completion-marker file for a fully materialized enum cache."""
        cache_key = self._get_enum_cache_key(enum_def)
        cache_file = self._get_enum_cache_file(enum_def.name or "unknown", cache_key)
        return cache_file.with_suffix(f"{cache_file.suffix}.complete")

    def _is_enum_cache_complete(self, enum_def: EnumDefinition) -> bool:
        """Check whether an enum cache is explicitly marked complete."""
        return self._get_enum_cache_marker_file(enum_def).exists()

    def _mark_enum_cache_complete(self, enum_def: EnumDefinition) -> None:
        """Mark an enum cache as a fully materialized closure."""
        marker_file = self._get_enum_cache_marker_file(enum_def)
        marker_file.write_text("complete\n")

    def _clear_enum_cache_complete_marker(self, enum_def: EnumDefinition) -> None:
        """Remove the completion marker so the cache is treated as partial."""
        marker_file = self._get_enum_cache_marker_file(enum_def)
        if marker_file.exists():
            marker_file.unlink()

    def _load_enum_cache(self, enum_def: EnumDefinition) -> Optional[set[str]]:
        """Load cached enum values if available.

        Reads a simple CSV file with header 'curie' and one CURIE per line.

        Args:
            enum_def: Enum definition

        Returns:
            Set of cached values, or None if cache miss
        """
        # Offline mode always consults the enum cache, even when enum-expansion
        # caching (writing) is disabled, since the cache is the only permitted source.
        if not self.config.cache_enum_expansions and not self.config.offline:
            return None

        cache_key = self._get_enum_cache_key(enum_def)
        cache_file = self._get_enum_cache_file(enum_def.name or "unknown", cache_key)

        if not cache_file.exists():
            return None

        values: set[str] = set()
        with open(cache_file) as f:
            reader = csv.DictReader(f)
            for row in reader:
                values.add(row["curie"])
        return values

    def _save_enum_cache(self, enum_def: EnumDefinition, values: set[str], complete: bool = True) -> None:
        """Save expanded enum values to cache (greedy mode - writes all values).

        Writes a simple CSV file with header 'curie' and one CURIE per line.

        Args:
            enum_def: Enum definition
            values: Set of expanded values to cache
        """
        if not self.config.cache_enum_expansions:
            return

        cache_key = self._get_enum_cache_key(enum_def)
        cache_file = self._get_enum_cache_file(enum_def.name or "unknown", cache_key)

        with locked_cache_file(cache_file):
            atomic_write_csv(
                cache_file,
                ["curie"],
                ({"curie": curie} for curie in sorted(values)),
            )

            if complete:
                self._mark_enum_cache_complete(enum_def)
            else:
                self._clear_enum_cache_complete_marker(enum_def)

    def _add_to_enum_cache(self, enum_def: EnumDefinition, value: str) -> None:
        """Add a single value to the enum cache (progressive mode).

        Merges the CURIE with existing cached values and rewrites the cache sorted
        by CURIE for deterministic output.

        Args:
            enum_def: Enum definition
            value: CURIE to add to cache
        """
        if not self.config.cache_enum_expansions:
            return

        cache_key = self._get_enum_cache_key(enum_def)
        cache_file = self._get_enum_cache_file(enum_def.name or "unknown", cache_key)

        with locked_cache_file(cache_file):
            existing = self._load_enum_cache(enum_def) or set()
            existing.add(value)
            self._clear_enum_cache_complete_marker(enum_def)
            atomic_write_csv(
                cache_file,
                ["curie"],
                ({"curie": curie} for curie in sorted(existing)),
            )

    def pre_process(self, context: ValidationContext) -> None:
        """Hook called before instances are processed.

        Subclasses can override to perform initialization.
        """
        pass

    def post_process(self, context: ValidationContext) -> None:
        """Hook called after instances are processed.

        Subclasses can override to perform cleanup.
        """
        pass

    # =========================================================================
    # Progressive Validation (for cache_strategy="progressive")
    # =========================================================================

    def _offline_dynamic_enum_unmaterialized(self, enum_def: EnumDefinition) -> bool:
        """Whether offline validation cannot confirm membership of a dynamic enum.

        In offline mode a dynamic enum can only be validated from a materialized
        (``.complete``) closure. Without one, membership cannot be confirmed and a
        failed check is a cache-incompleteness problem, not a data error.
        """
        return (
            self.config.offline
            and self.is_dynamic_enum(enum_def)
            and not self._is_enum_cache_complete(enum_def)
        )

    def _offline_skip_pre_expansion(self, enum_def: EnumDefinition) -> bool:
        """Whether greedy pre-expansion of a dynamic enum must be skipped offline.

        Offline, a dynamic enum can only be pre-expanded from a materialized
        (``.complete``) closure; otherwise expansion builds no adapter and yields
        a bogus set. In that case it is skipped so validation falls back to the
        per-value path, which surfaces the clear diagnostic and writes nothing.
        Shared by the plugin ``pre_process`` implementations to avoid drift.
        """
        return self.config.offline and not self._is_enum_cache_complete(enum_def)

    @staticmethod
    def _offline_unmaterialized_enum_message(value: str, enum_name: Optional[str]) -> str:
        """Diagnostic for an unmaterialized dynamic enum under offline validation."""
        return (
            f"Cannot validate '{value}' against dynamic enum '{enum_name}' offline: "
            "enum closure not materialized in cache "
            "(materialize it online first with --saturate-enum-caches or "
            "--cache-strategy greedy, then re-run offline)"
        )

    def is_value_in_enum(
        self, value: str, enum_def: EnumDefinition, schema_view: Any = None
    ) -> bool:
        """Check if a value is valid for an enum using progressive caching.

        This method is used when cache_strategy is "progressive". It:
        1. Checks the in-memory cache
        2. Checks the file cache
        3. Reuses complete enum caches only when they are explicitly marked
        4. Optionally saturates the cache by materializing the full enum on demand
        5. Otherwise falls back to per-value ontology checks

        Args:
            value: CURIE to validate
            enum_def: Enum definition to validate against
            schema_view: SchemaView for resolving inherited enums (optional)

        Returns:
            True if value is valid for the enum
        """
        enum_name = enum_def.name or "unknown"

        # 1. Check in-memory cache
        if enum_name in self._enum_cache:
            if value in self._enum_cache[enum_name]:
                return True
            if enum_name in self._closed_enum_caches:
                return False

        # 2. Check file cache
        cached = self._load_enum_cache(enum_def)
        if cached is not None:
            # Store in memory for future lookups
            self._enum_cache[enum_name] = cached
            if self._is_enum_cache_complete(enum_def):
                self._closed_enum_caches.add(enum_name)
                return value in cached
            if value in cached:
                return True

        # Progressive mode only treats a cache as authoritative when it carries an
        # explicit completion marker. Otherwise fall back to ontology checks or
        # opt-in saturation so legacy append-only caches remain safe.
        #
        # Offline mode never saturates: expansion would build no adapter and yield
        # an empty/partial set, which _save_enum_cache would then persist WITH a
        # .complete marker, poisoning the cache for future runs. Skip it so offline
        # falls through to per-value checks (which surface a clear diagnostic).
        if (
            self.config.cache_enum_expansions
            and self.config.saturate_enum_caches
            and not self.config.offline
            and self.is_dynamic_enum(enum_def)
            and schema_view is not None
        ):
            expanded = self.expand_enum(enum_def, schema_view, use_cache=True)
            return value in expanded

        # 3. Check static permissible values first (fast)
        if enum_def.permissible_values:
            if value in enum_def.permissible_values:
                self._enum_cache.setdefault(enum_name, set()).add(value)
                return True
            # Check meanings
            for pv in enum_def.permissible_values.values():
                if pv.meaning == value:
                    self._enum_cache.setdefault(enum_name, set()).add(value)
                    return True

        # 4. Check concepts
        if enum_def.concepts and value in enum_def.concepts:
            self._enum_cache.setdefault(enum_name, set()).add(value)
            self._add_to_enum_cache(enum_def, value)
            return True

        # 5. Query ontology for reachable_from (dynamic)
        if enum_def.reachable_from:
            if self._is_value_in_reachable_from(value, enum_def.reachable_from):
                # Valid - add to caches
                self._enum_cache.setdefault(enum_name, set()).add(value)
                self._add_to_enum_cache(enum_def, value)
                return True

        # 6. Handle inherits (recurse into parent enums)
        if enum_def.inherits and schema_view is not None:
            for parent_enum_name in enum_def.inherits:
                parent_enum = schema_view.get_enum(parent_enum_name)
                if parent_enum and self.is_value_in_enum(value, parent_enum, schema_view):
                    self._enum_cache.setdefault(enum_name, set()).add(value)
                    self._add_to_enum_cache(enum_def, value)
                    return True

        return False

    def _is_value_in_reachable_from(self, value: str, query: Any) -> bool:
        """Check if a value is within the reachable_from closure.

        Uses OAK's ancestors method to check if the value is a descendant
        (or ancestor, depending on traverse_up) of the source nodes.

        Args:
            value: CURIE to check
            query: ReachabilityQuery object

        Returns:
            True if value is within the closure
        """
        if not query.source_nodes:
            return False

        # Get prefix and adapter for the value
        prefix = self._get_prefix(value)
        if not prefix:
            return False

        adapter = self._get_adapter(prefix)
        if not adapter:
            return False

        # Check if value exists in ontology first
        label = self.get_ontology_label(value)
        if label is None:
            return False  # Term doesn't exist or adapter lookup failed

        predicates = query.relationship_types if query.relationship_types else ["rdfs:subClassOf"]
        include_self = self._reachable_from_include_self(query)

        # Check if value is reachable from any source node
        for source_node in query.source_nodes:
            # Reflexive case: the source node itself.
            if include_self and value == source_node:
                return True
            if value == source_node:
                continue

            # A traversal failure for one submitted value must not abort the
            # whole run. Remote adapters can raise here rather than returning an
            # empty result - notably OLS answers the ancestors endpoint for an
            # obsolete (detached) term with a payload that omits ``_embedded``,
            # which its OAK adapter dereferences straight into a KeyError. Treat
            # any such failure as "not reachable via this source node".
            try:
                if query.traverse_up:
                    # value must be an ancestor of source_node (we traverse up
                    # from the source), i.e. value appears among source_node's
                    # ancestors.
                    ancestors = self._traverse(
                        adapter=adapter,
                        method_name="ancestors",
                        start_curie=source_node,
                        predicates=predicates,
                        reflexive=include_self,
                    )
                    if ancestors and value in ancestors:
                        return True
                else:
                    # value must be a descendant of source_node, i.e. source_node
                    # appears among value's ancestors.
                    ancestors = self._traverse(
                        adapter=adapter,
                        method_name="ancestors",
                        start_curie=value,
                        predicates=predicates,
                        reflexive=include_self,
                    )
                    if ancestors and source_node in ancestors:
                        return True
            except OntologyServiceUnavailableError:
                raise
            except Exception as e:  # noqa: BLE001 - adapters raise varied errors
                # A service outage is not "unreachable via this source node" -
                # membership is undeterminable - so fail fast instead of silently
                # dropping the term as out-of-enum.
                raise_if_service_unavailable(value, e)
                logger.debug(
                    "Reachability check failed for %s from %s: %s",
                    value,
                    source_node,
                    redact_secrets(str(e)),
                )
                continue

        return False

    def _traverse(
        self,
        adapter: object,
        method_name: str,
        start_curie: str,
        predicates: list[str],
        reflexive: bool,
    ) -> set[str]:
        """Call an OAK traversal method, riding out a transient service outage.

        Graph traversal is the other half of the work that talks to an ontology
        service (``OntologyAccess`` covers label, obsolescence and alias
        lookups), so it gets the same retry policy: a stalled request costs a
        backoff, not the run.
        """
        return self.ontology.retry_service_call(
            lambda: self._call_graph_traversal(
                adapter=adapter,
                method_name=method_name,
                start_curie=start_curie,
                predicates=predicates,
                reflexive=reflexive,
            ),
            f"traversing {method_name} from {start_curie}",
        )

    @staticmethod
    def _call_graph_traversal(
        adapter: object,
        method_name: str,
        start_curie: str,
        predicates: list[str],
        reflexive: bool,
    ) -> set[str]:
        """Call an OAK traversal method across adapter signature variants."""
        method = getattr(adapter, method_name, None)
        if method is None:
            return set()

        kwargs: dict[str, Any] = {"predicates": predicates}
        supports_reflexive = False
        try:
            supports_reflexive = "reflexive" in inspect.signature(method).parameters
        except (TypeError, ValueError):
            pass
        if supports_reflexive:
            kwargs["reflexive"] = reflexive

        # Some adapters typed as accepting ``Union[str, list[str]]`` still treat
        # bare strings as iterables of characters. Passing a list is portable.
        #
        # A failure here is deliberately allowed to propagate: greedy
        # expand_enum only caches a closure after a fully successful expansion,
        # so swallowing the error would let a partial/empty result be persisted
        # as ``.complete`` (see #35). Per-value progressive checks that need to
        # tolerate a single unreachable term catch the failure at their own call
        # site instead. A network outage is normalized to
        # OntologyServiceUnavailableError so it surfaces as "unable to validate"
        # rather than a raw adapter traceback; anything else propagates with
        # any credential in its message masked (a wrong BioPortal key answers
        # 401 with the key in the URL, #75).
        #
        # Materializing the result stays INSIDE the guard: OAK traversals often
        # answer with a generator, so the requests only run while the set is
        # being built. Building it outside would let a read timeout escape
        # unclassified - never retried, and a raw traceback in greedy expansion
        # or a silent "not reachable" in the progressive check.
        try:
            values = set(method([start_curie], **kwargs) or [])
        except OntologyServiceUnavailableError:
            raise
        except Exception as e:  # noqa: BLE001 - adapters raise varied errors
            raise_if_service_unavailable(start_curie, e)
            raise scrub_exception_secrets(e)
        if reflexive:
            values.add(start_curie)
        else:
            values.discard(start_curie)
        return values

    # =========================================================================
    # Dynamic Enum Expansion (for cache_strategy="greedy")
    # =========================================================================

    def is_dynamic_enum(self, enum_def: EnumDefinition) -> bool:
        """Check if an enum uses dynamic definition (reachable_from, matches, etc.).

        Dynamic enums are defined using ontology queries rather than static
        permissible values. They need to be expanded at validation time.

        Args:
            enum_def: Enum definition to check

        Returns:
            True if enum is dynamic (uses reachable_from, matches, concepts, etc.)

        Example:
            >>> from linkml_runtime.linkml_model import EnumDefinition
            >>> from linkml_term_validator.plugins import BindingValidationPlugin
            >>> plugin = BindingValidationPlugin()

            A static enum (only permissible_values):
            >>> static_enum = EnumDefinition(name="StaticEnum")
            >>> plugin.is_dynamic_enum(static_enum)
            False

            A dynamic enum would have reachable_from, matches, or concepts set.
        """
        return bool(
            enum_def.reachable_from
            or enum_def.matches
            or enum_def.concepts
            or enum_def.include
            or enum_def.minus
            or enum_def.inherits
        )

    def expand_enum(
        self, enum_def: EnumDefinition, schema_view: Any = None, use_cache: bool = True
    ) -> set[str]:
        """Expand a dynamic enum definition to a set of allowed values.

        This method materializes dynamic enums by querying the ontology
        and collecting all terms that match the enum's constraints.
        Results are cached for performance.

        Args:
            enum_def: Enum definition to expand
            schema_view: SchemaView for resolving inherited enums (optional)
            use_cache: Whether to use file-based caching (default: True)

        Returns:
            Set of allowed CURIE strings

        Example:
            >>> from linkml_runtime.linkml_model import EnumDefinition
            >>> from linkml_term_validator.plugins import BindingValidationPlugin
            >>> plugin = BindingValidationPlugin()

            Static enum with permissible values:
            >>> static = EnumDefinition(
            ...     name="TestEnum",
            ...     permissible_values={"A": {"meaning": "TEST:001"}, "B": {"meaning": "TEST:002"}}
            ... )
            >>> sorted(plugin.expand_enum(static))
            ['A', 'B', 'TEST:001', 'TEST:002']
        """
        enum_name = enum_def.name or "unknown"

        # Check in-memory cache first, but only trust dynamic enum caches when they
        # are known complete.
        if enum_name in self._enum_cache and (
            not self.is_dynamic_enum(enum_def) or enum_name in self._closed_enum_caches
        ):
            return self._enum_cache[enum_name]

        # Check file cache for dynamic enums only when explicitly marked complete.
        if use_cache and self.is_dynamic_enum(enum_def) and self._is_enum_cache_complete(enum_def):
            cached = self._load_enum_cache(enum_def)
            if cached is not None:
                self._enum_cache[enum_name] = cached
                self._closed_enum_caches.add(enum_name)
                return cached

        # Expand the enum
        values: set[str] = set()

        # Handle reachable_from
        if enum_def.reachable_from:
            values.update(self._expand_reachable_from(enum_def.reachable_from))

        # Handle matches
        if enum_def.matches:
            values.update(self._expand_matches(enum_def.matches))

        # Handle concepts
        if enum_def.concepts:
            values.update(enum_def.concepts)

        # Handle include (union)
        if enum_def.include:
            for include_expr in enum_def.include:
                values.update(self._expand_enum_expression(include_expr))

        # Handle minus (set difference)
        if enum_def.minus:
            for minus_expr in enum_def.minus:
                values -= self._expand_enum_expression(minus_expr)

        # Handle inherits
        if enum_def.inherits and schema_view is not None:
            for parent_enum_name in enum_def.inherits:
                parent_enum = schema_view.get_enum(parent_enum_name)
                if parent_enum:
                    values.update(self.expand_enum(parent_enum, schema_view, use_cache))

        # Also include static permissible_values if present
        if enum_def.permissible_values:
            for pv_name, pv in enum_def.permissible_values.items():
                # Add the PV name
                values.add(pv_name)
                # Add the meaning if present
                if pv.meaning:
                    values.add(pv.meaning)

        # Cache the result in memory.
        self._enum_cache[enum_name] = values

        # A freshly-expanded dynamic closure is only authoritative when built with
        # ontology access. Offline, an adapter is never built (a complete cache
        # would have returned via the fast path above), so this result is
        # empty/partial - never mark it complete or persist it, or we would poison
        # the cache with a bogus ".complete" closure (see issue #51).
        if self.is_dynamic_enum(enum_def) and not self.config.offline:
            self._closed_enum_caches.add(enum_name)
            if use_cache:
                self._save_enum_cache(enum_def, values)

        return values

    def _expand_enum_expression(self, expr: Any) -> set[str]:
        """Expand an enum expression (for include/minus).

        Args:
            expr: Enum expression object

        Returns:
            Set of CURIEs
        """
        values: set[str] = set()

        if hasattr(expr, "reachable_from") and expr.reachable_from:
            values.update(self._expand_reachable_from(expr.reachable_from))

        if hasattr(expr, "matches") and expr.matches:
            values.update(self._expand_matches(expr.matches))

        if hasattr(expr, "concepts") and expr.concepts:
            values.update(expr.concepts)

        if hasattr(expr, "permissible_values") and expr.permissible_values:
            for pv_name, pv in expr.permissible_values.items():
                values.add(pv_name)
                if pv.meaning:
                    values.add(pv.meaning)

        return values

    def _expand_reachable_from(self, query: Any) -> set[str]:
        """Expand reachable_from query using OAK.

        Uses OAK's ancestors/descendants methods to traverse the ontology
        graph and collect reachable terms.

        Args:
            query: ReachabilityQuery object with source_nodes, relationship_types, etc.

        Returns:
            Set of reachable CURIEs

        Example:
            Given a simple ontology with:
            - TEST:0000001 (root)
              - TEST:0000002 (child, is_a root)

            A reachable_from query starting from TEST:0000001 would return
            its descendants (TEST:0000002) and optionally itself if include_self=True.
        """
        values: set[str] = set()

        # Get adapter for source ontology
        if not query.source_nodes:
            return values

        first_node = query.source_nodes[0]
        prefix = self._get_prefix(first_node)
        if not prefix:
            return values

        adapter = self._get_adapter(prefix)
        if not adapter:
            return values

        # Get relationship types (predicates)
        predicates = query.relationship_types if query.relationship_types else ["rdfs:subClassOf"]

        # Use OAK to get descendants or ancestors. A query failure is allowed to
        # propagate: expand_enum writes its cache only after a fully successful
        # expansion, so a partial/empty result is never persisted as complete
        # (see #35).
        include_self = self._reachable_from_include_self(query)
        for source_node in query.source_nodes:
            if query.traverse_up:
                # Get ancestors
                ancestors_result = self._traverse(
                    adapter=adapter,
                    method_name="ancestors",
                    start_curie=source_node,
                    predicates=predicates,
                    reflexive=include_self,
                )
                if ancestors_result:
                    values.update(ancestors_result)
            else:
                # Get descendants (default)
                descendants_result = self._traverse(
                    adapter=adapter,
                    method_name="descendants",
                    start_curie=source_node,
                    predicates=predicates,
                    reflexive=include_self,
                )
                if not descendants_result:
                    # Same retry policy as _traverse: this fallback is the path
                    # OLS-backed enums actually take when descendants() answers
                    # nothing, so a stalled page must not end the expansion.
                    descendants_result = self.ontology.retry_service_call(
                        lambda: self._ols_descendants(
                            adapter=adapter,
                            source_node=source_node,
                            predicates=predicates,
                            reflexive=include_self,
                        ),
                        f"paging OLS descendants of {source_node}",
                    )
                if descendants_result:
                    values.update(descendants_result)

        return values

    @staticmethod
    def _ols_descendants(
        adapter: object,
        source_node: str,
        predicates: list[str],
        reflexive: bool,
    ) -> set[str]:
        """Fallback descendant expansion for OAK OLS adapters without descendants()."""
        if predicates != ["rdfs:subClassOf"]:
            logger.debug(
                "Skipping OLS descendant fallback for %s because only rdfs:subClassOf "
                "is supported by the fallback, got predicates=%s",
                source_node,
                predicates,
            )
            return set()

        client = getattr(adapter, "client", None)
        focus_ontology = getattr(adapter, "focus_ontology", None)
        curie_to_uri = getattr(adapter, "curie_to_uri", None)
        if not client or not focus_ontology or not curie_to_uri or not hasattr(client, "get_paged"):
            return set()

        iri = curie_to_uri(source_node)
        if not iri:
            return set()

        # OLS4 requires double-encoded IRIs in term-path endpoints.
        encoded_iri = quote(quote(iri, safe=""), safe="")
        # The request AND the iteration of its pages sit inside the guard:
        # get_paged answers with a generator, so the HTTP calls run while the
        # set is being built (the same trap as _call_graph_traversal). A network
        # failure is normalized so it is retried and, if it persists, reported
        # as "unable to validate" instead of a raw client traceback.
        try:
            records = client.get_paged(
                f"ontologies/{focus_ontology}/terms/{encoded_iri}/descendants",
                key="terms",
            )
            values = {
                record["obo_id"]
                for record in records
                if isinstance(record, dict) and isinstance(record.get("obo_id"), str)
            }
        except OntologyServiceUnavailableError:
            raise
        except Exception as e:  # noqa: BLE001 - clients raise varied errors
            raise_if_service_unavailable(source_node, e)
            raise scrub_exception_secrets(e)
        if reflexive:
            values.add(source_node)
        else:
            values.discard(source_node)
        return values

    def _expand_matches(self, query: Any) -> set[str]:
        """Expand matches query using pattern matching.

        Args:
            query: MatchQuery object

        Returns:
            Set of matching CURIEs

        Note:
            This is a placeholder - full implementation would require
            iterating through all terms in an ontology.
        """
        # This would require querying the ontology for all terms matching a pattern
        # For now, return empty set - this is a more advanced feature
        return set()
