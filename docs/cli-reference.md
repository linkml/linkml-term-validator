# CLI Reference

Complete command-line interface reference for `linkml-term-validator`.

## Commands

`linkml-term-validator` currently exposes five commands:

| Command | Purpose |
|---------|---------|
| `validate-schema` | Validate `meaning` fields in schema enum permissible values |
| `validate-data` | Validate data against dynamic enums and binding constraints |
| `validate` | Auto-detect schema validation vs data validation based on `--schema` |
| `migrate-cache` | Normalize label cache CSV files after upgrades or relabeling |
| `validate-text-file` | Validate CURIE/label pairs embedded in text or Markdown |

## validate-schema

Validates that enum permissible value `meaning` fields reference resolvable ontology terms and that schema labels match ontology labels.

```bash
linkml-term-validator validate-schema [OPTIONS] SCHEMA_PATH
```

| Option | Default | Description |
|--------|---------|-------------|
| `--adapter`, `-a` | `sqlite:obo:` | Default OAK adapter string |
| `--strict` | `false` | Treat warnings as errors |
| `--no-cache` | `false` | Disable label cache writes |
| `--cache-dir` | `cache` | Directory for label and enum caches |
| `--config`, `-c` | none | Path to `oak_config.yaml` |
| `--offline` | `false` | Resolve only from the cache; never build OAK adapters |
| `--retries` | `2` | Extra attempts while the ontology service reports itself unavailable (timeout, 5xx, 429). `0` fails fast |
| `--retry-wait` | `1.0` | Seconds before the first retry, doubling for each further one (a single wait is capped at 60s; a `Retry-After` header wins when it asks for longer) |
| `--check-not4curation / --no-check-not4curation` | `--check-not4curation` | Flag terms their ontology marks as not for annotation (see [Not4Curation check](plugin-reference.md#not4curation-check)) |
| `--verbose`, `-v` | `false` | Print validation summary details |

Examples:

```bash
linkml-term-validator validate-schema schema.yaml
linkml-term-validator validate-schema schema.yaml --strict
linkml-term-validator validate-schema schema.yaml --config oak_config.yaml
linkml-term-validator validate-schema schema.yaml --offline --cache-dir cache
```

## validate-data

Validates one or more YAML/JSON data files against dynamic enum ranges and/or binding constraints.

```bash
linkml-term-validator validate-data [OPTIONS] DATA_PATHS...
```

| Option | Default | Description |
|--------|---------|-------------|
| `--schema`, `-s` | required | LinkML schema path |
| `--target-class`, `-t` | none | Target class for validation |
| `--bindings / --no-bindings` | `--bindings` | Enable or disable binding validation |
| `--dynamic-enums / --no-dynamic-enums` | `--dynamic-enums` | Enable or disable dynamic enum validation |
| `--labels / --no-labels` | `--labels` | Enable or disable ontology label checks in bindings |
| `--lenient / --no-lenient` | `--no-lenient` | Do not fail binding existence checks when term IDs are not found |
| `--adapter`, `-a` | `sqlite:obo:` | Default OAK adapter string |
| `--no-cache` | `false` | Disable file-based label and enum cache writes |
| `--cache-dir` | `cache` | Directory for label and enum caches |
| `--cache-enum-expansions / --no-cache-enum-expansions` | `--cache-enum-expansions` | Enable or disable dynamic enum expansion cache writes |
| `--saturate-enum-caches / --no-saturate-enum-caches` | `--no-saturate-enum-caches` | Materialize full dynamic enum closures and mark caches complete |
| `--config`, `-c` | none | Path to `oak_config.yaml` |
| `--cache-strategy` | `progressive` | `progressive` for lazy checks or `greedy` for upfront expansion |
| `--offline` | `false` | Resolve only from the cache; never build OAK adapters |
| `--retries` | `2` | Extra attempts while the ontology service reports itself unavailable (timeout, 5xx, 429). `0` fails fast |
| `--retry-wait` | `1.0` | Seconds before the first retry, doubling for each further one (a single wait is capped at 60s; a `Retry-After` header wins when it asks for longer) |
| `--check-not4curation / --no-check-not4curation` | `--check-not4curation` | Flag terms their ontology marks as not for annotation (see [Not4Curation check](plugin-reference.md#not4curation-check)) |
| `--fail-on` | `any` | Which results exit non-zero: `any`, `error` (matches `linkml-validate`), or `warn` |
| `--strict` | `false` | Exit non-zero on warnings, overriding `--fail-on error`. Exit code only; results still print as `WARN`. Does not re-enable checks `--lenient` turned off |
| `--check-not4curation / --no-check-not4curation` | `--check-not4curation` | Flag terms their ontology marks as not for annotation (`Not4Curation`, `not_recommended_for_annotation`). Reported at `ERROR` unless `severity_overrides` demotes it. Terms whose synonyms could not be read are listed in a non-gating note |
| `--report-file` | none | Also write every finding and the run's outcome as JSON to this file (see [Report file](#report-file)). Console output is unchanged |
| `--outage-exit-code` | `2` | Exit code for an ontology-service outage. `2` is also Click's usage-error code; choose another (e.g. `4`) to tell them apart. `0`, `1` and `3` are reserved |

Examples:

```bash
linkml-term-validator validate-data data.yaml --schema schema.yaml
linkml-term-validator validate-data data.yaml -s schema.yaml -t GeneAnnotation
linkml-term-validator validate-data data/*.yaml -s schema.yaml --config oak_config.yaml
linkml-term-validator validate-data data.yaml -s schema.yaml --no-bindings
linkml-term-validator validate-data data.yaml -s schema.yaml --no-dynamic-enums
linkml-term-validator validate-data data.yaml -s schema.yaml --no-labels
linkml-term-validator validate-data data.yaml -s schema.yaml --saturate-enum-caches
linkml-term-validator validate-data data.yaml -s schema.yaml --strict
# CI gate: only errors fail, findings as data, outages distinguishable
linkml-term-validator validate-data data.yaml -s schema.yaml --fail-on error \
  --report-file report.json --outage-exit-code 4
```

### Report file

The console output is meant for people. A script that has to act on the
findings should not parse it: `--report-file report.json` writes the same
findings, and how the run ended, as JSON.

```json
{
  "status": "failed",
  "exit_code": 1,
  "message": null,
  "findings": [
    {
      "severity": "ERROR",
      "check": "binding_label_mismatch",
      "message": "Label mismatch for 'NCBITaxon:3055': expected 'Chlamydomonas reinhardtii', got 'CHLRE'",
      "file": "genes/CHLRE/CHLRE_ABC1.yaml",
      "instance_index": 0,
      "path": "taxon",
      "slot": "taxon",
      "curie": "NCBITaxon:3055",
      "expected_label": "Chlamydomonas reinhardtii",
      "found_label": "CHLRE",
      "context": ["path: taxon", "slot: taxon", "label_field: label", "curie: NCBITaxon:3055"]
    }
  ],
  "counts": {"ERROR": 1}
}
```

| Field | Meaning |
|-------|---------|
| `status` | `passed` (nothing reached the `--fail-on` threshold; there may still be findings below it), `failed`, `service_unavailable` or `setup_error` |
| `exit_code` | The code the process exits with |
| `message` | Why validation could not run, for `service_unavailable` and `setup_error`; otherwise `null` |
| `findings[].severity` | `ERROR`, `WARN`, `INFO` (after any [severity overrides](plugin-reference.md#severity-overrides)) |
| `findings[].check` | The error mode, e.g. `binding_label_mismatch`, `term_not_found`, `dynamic_enum_validation` |
| `findings[].curie`, `path`, `slot` | The term and where it was found, when the check knows them |
| `findings[].expected_label`, `found_label` | The ontology's label and the data's label, for `binding_label_mismatch` (`found_label` is a list when the data gives several) |
| `findings[].file`, `instance_index` | The data file and the instance within it |
| `counts` | Number of findings at each severity |
| `not4curation_unchecked` | Terms that could not be vetted for a [Not4Curation](plugin-reference.md#not4curation-check) marker because their synonyms could not be read (e.g. offline). Not findings, but not checked either |

Dynamic-enum findings (`dynamic_enum_validation`, `dynamic_enum_not4curation`)
are about a slot of the instance itself, so they have `slot` but no `path`.

The report is written for every run that gets as far as the command itself,
including an ontology-service outage and a setup error. A report left at the
same path by an earlier run is deleted as soon as the command starts, and the
new one is moved into place only when complete, so a missing report means the
run did not finish: it crashed or was killed. A usage error (an unknown option,
a missing argument) is rejected by Click before the command starts, so it
neither writes a report nor deletes an old one; remove the file before the run,
as below, if you read it afterwards.

Together with `--fail-on error` (only `ERROR` exits non-zero) and
`--outage-exit-code`, a CI gate can rely on exit codes alone, and on the report
for detail:

```bash
rm -f report.json
linkml-term-validator validate-data data/*.yaml -s schema.yaml -c oak_config.yaml \
  --fail-on error --report-file report.json --outage-exit-code 4
case $? in
  0) echo "passed (warnings, if any, are in report.json)" ;;
  1) echo "errors"; exit 1 ;;
  4) echo "ontology service unavailable: skipped" ;;
  *) echo "usage or setup error, or a crash"; exit 1 ;;
esac
```

Offline dynamic enum validation requires a complete enum cache. Populate it online first:

```bash
linkml-term-validator validate-data data.yaml -s schema.yaml \
  --cache-dir cache --saturate-enum-caches

linkml-term-validator validate-data data.yaml -s schema.yaml \
  --cache-dir cache --offline
```

## validate

Convenience command that calls schema validation unless `--schema` is supplied. With `--schema`, it validates the input as data against that schema.

```bash
linkml-term-validator validate [OPTIONS] INPUT_PATH
```

The options mirror the relevant `validate-schema` and `validate-data` options:

```bash
# Schema validation
linkml-term-validator validate schema.yaml

# Data validation
linkml-term-validator validate data.yaml --schema schema.yaml

# Data validation, exit code decided by severity as linkml-validate does
linkml-term-validator validate data.yaml --schema schema.yaml --fail-on error

# Data validation, warnings fail regardless of --fail-on
linkml-term-validator validate data.yaml --schema schema.yaml --strict
```

## migrate-cache

Normalizes existing label cache files.

```bash
linkml-term-validator migrate-cache [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--cache-dir` | `cache` | Directory containing cache files |
| `--adapter`, `-a` | `sqlite:obo:` | OAK adapter string used when refreshing labels |
| `--config`, `-c` | none | Path to `oak_config.yaml` |
| `--dry-run` | `false` | Preview changes without writing |
| `--refresh-labels` | `false` | Re-fetch labels from ontology and update changed labels |
| `--sort-only` | `false` | Only sort and deduplicate cache files |

Use this after upgrading, after merging cache files, or when you want deterministic cache diffs:

```bash
linkml-term-validator migrate-cache --dry-run
linkml-term-validator migrate-cache --sort-only
linkml-term-validator migrate-cache --refresh-labels --config oak_config.yaml
```

## validate-text-file

Validates CURIE/label pairs extracted from text or Markdown with a regular expression.

```bash
linkml-term-validator validate-text-file [OPTIONS] FILE_PATH
```

The default regex matches annotations like `@term GO:0008150 "biological process"`.

| Option | Default | Description |
|--------|---------|-------------|
| `--regex`, `-r` | `@term (\S+) "([^"]*)"` | Regex with capture groups for CURIE and label |
| `--curie-group` | `1` | Capture group index for the CURIE |
| `--label-group` | `2` | Capture group index for the label |
| `--strict` | `false` | Treat unresolvable CURIEs as errors, even for unconfigured prefixes |
| `--adapter`, `-a` | `sqlite:obo:` | Default OAK adapter string |
| `--config`, `-c` | none | Path to `oak_config.yaml` |
| `--no-cache` | `false` | Disable label cache writes |
| `--cache-dir` | `cache` | Directory for label caches |
| `--offline` | `false` | Resolve only from the cache; never build OAK adapters |
| `--retries` | `2` | Extra attempts while the ontology service reports itself unavailable (timeout, 5xx, 429). `0` fails fast |
| `--retry-wait` | `1.0` | Seconds before the first retry, doubling for each further one (a single wait is capped at 60s; a `Retry-After` header wins when it asks for longer) |
| `--check-not4curation / --no-check-not4curation` | `--check-not4curation` | Flag terms their ontology marks as not for annotation (see [Not4Curation check](plugin-reference.md#not4curation-check)) |
| `--verbose`, `-v` | `false` | Show each validated term |

Examples:

```bash
linkml-term-validator validate-text-file document.md

linkml-term-validator validate-text-file document.md \
  --regex '([^=]+)=(TEST:\d+)' \
  --label-group 1 \
  --curie-group 2 \
  --config tests/data/test_oak_config.yaml
```

## Exit Codes

| Code | Meaning |
|------|---------|
| `0` | No validation errors |
| `1` | Validation failed: the data or schema has errors at or above the `--fail-on` threshold |
| `2` | Click usage error (an unknown option, a missing argument), or unable to validate: the ontology service was unreachable (network outage, or a transient HTTP status — 5xx, 408 timeout, or 429 rate-limit), so terms could not be checked. This is distinct from invalid data — retry when the service is reachable, or use `--offline` to validate against the local cache only. The lookup is retried first (`--retries`, default 2, with an exponential `--retry-wait`), so this code means the service stayed unavailable across every attempt, not that one request stalled. Once the attempts are spent validation *fails fast*: the run aborts on that outage rather than reporting every subsequent term as missing. Across a multi-file `validate-data` run this means one prefix's transient outage stops the whole run, including files that were fully resolvable from the local cache. |
| `3` | Unable to validate as set up: someone has to fix the setup before validation can run, so retrying won't help. This covers invalid input (a data file or cache directory not found, an invalid `--regex` or `--cache-strategy`, no validation enabled), invalid configuration (an `oak_config.yaml` that is missing, is not valid YAML, or has an invalid value such as an unknown `severity_overrides` key), and a prefix whose adapter cannot be built or loaded (a broken cached `sqlite:obo:` database, or `oak_config.yaml` mapping a prefix to a `sqlite:obo:` database the server does not have; see [Prefixes without a semantic-sql database](ontology-access.md#prefixes-without-a-semantic-sql-database)). The message says what to fix. Like `2`, this is not a data error. |

On `validate-data`, `--outage-exit-code N` makes an outage exit with `N`
instead of `2`, so it cannot be confused with a usage error, and
`--report-file` records the outcome as `status` (`passed`, `failed`,
`service_unavailable`, `setup_error`) whatever the exit code.

## See Also

- [Configuration](configuration.md)
- [Caching](caching.md)
- [Schema Validation](schema-validation.md)
- [Data Validation](data-validation.md)
- [Binding Validation](binding-validation.md)
