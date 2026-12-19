# Configure and diagnose term checks

## Identify what is actually constrained

Start from the failing field and schema, not just the CURIE. Inspect the target
class, slot range, binding `binds_value_of`, enum definitions, and label
annotations. Canonical labels can be declared with `implements: [rdfs:label]`.
Arbitrary nested `id`/`label` pairs do not acquire a binding just because their
names look familiar.

Static enum `meaning` checks, dynamic enums, and bindings cover different
inputs. For `reachable_from`, inspect source nodes and relationship types:
roots are excluded unless `include_self` is enabled. Also inspect `matches`
and `concepts` definitions where used. Diagnose a wrong range before widening
an enum; expansion changes which concepts the schema permits.

A structural validator may permit an unconstrained qualifier, while LTV never
checks its contents. Make the coverage gap explicit and use a dedicated field
or additional validator according to the project's schema policy.

## Configure ontology access

Pass the project's config explicitly with `--config` (`-c` in LTV).
The default `sqlite:obo:` adapter downloads a prebuilt database per ontology
prefix on first use; `ols:` uses a remote service; `simpleobo:` reads a local
file. Choose sources for their required capabilities and version, not merely
to silence an unavailable service.

A `sqlite:obo:` download can take minutes and run to gigabytes (ChEBI is over
4 GB unpacked). OAK keeps these databases in its own data directory
(`~/.data/oaklib`, or `$OAKLIB_HOME`/`$PYSTOW_HOME`), not in LTV's
`--cache-dir`. In CI, persist both between runs, or every job pays the
download again.

For a small local ontology at `ontologies/test.obo`:

```yaml
ontology_adapters:
  TEST: simpleobo:ontologies/test.obo
check_not4curation: true
```

Resolve relative paths from the repository context used by the runner. Check
prefix spelling and the schema's `source_ontology` too; it can select a
different source for an enum. Inspect skipped/unconfigured-prefix diagnostics
instead of assuming every CURIE in the file was checked.

Not4Curation checks are enabled by default unless configuration disables them;
an explicit check/no-check CLI flag takes precedence. Missing synonym data is
reported as unchecked and does not itself fail the command. Offline runs cannot
read these markers from label caches. A successful exit is not proof that this
check covered every term.

## Diagnose cache problems

Record cache paths and ontology source/version before refreshing. With
`--offline`, adapters are not constructed even for local OBO files. An absent
label or membership row can mean missing coverage, not an invalid term.

Distinguish label cache presence from membership in the slot's dynamic enum.
Progressive enum caches accumulate values and can be incomplete; do not infer
the ontology's full allowed set by reading one CSV. Use the project's refresh
or expansion workflow and verify the result against the configured source.
A refreshed label alone does not resolve a missing ancestor relationship.
After schema, ontology, or adapter changes, recheck cache validity rather than
assuming old rows still describe the new constraints.

For label caches, the built-in remedy is `migrate-cache`: it sorts and
deduplicates each `<cache-dir>/<prefix>/terms.csv`, and `--refresh-labels`
re-fetches labels so an ontology relabeling reaches the cache. Run it with the
project's `--config` and `--cache-dir`: without `--config` it falls back to
`sqlite:obo:`, which can read labels from a different source than the gate
uses or start a large download. Run it with `--dry-run` first and review the
diff like any other data change; a dry run with `--refresh-labels` still makes
every lookup. A term that no longer resolves keeps its old cached label
without a message, so a refresh does not prove every cached term still
exists. It does not touch dynamic-enum membership caches.

## Separate reported severity from the runner's exit rule

Check the installed release and exact entry point before changing policy.

| Entry point | Policy to inspect |
| --- | --- |
| `validate-data` | `--fail-on any` (default) fails on every result; `error` fails on ERROR; `warn` includes WARN. `--strict` raises an `error` threshold to include warnings without enabling disabled checks. `--report-file` writes the findings and outcome as JSON; read it instead of parsing console text. `--outage-exit-code` moves an outage off exit code 2. |
| `validate-schema` | Uses its own `--strict` behavior for label and unresolved-term checks; it has no `--fail-on` option. Ordinary warnings can finish with exit 0. |
| `validate` (auto-detect) | With `--schema`, validates data and follows the `validate-data` policy, including `--fail-on` and `--lenient`, but always enables bindings, dynamic enums, and labels and passes no target class (LinkML infers one). It is not interchangeable with a project's `validate-data --labels --target-class X` recipe when reproducing a gate failure. Without it, validates a schema and follows the `validate-schema` policy; `--fail-on` has no effect there. |
| `validate-text-file` | `--strict` makes unresolved CURIEs errors even for unconfigured prefixes; it is not the data command's severity threshold. |
| `linkml-validate` with LTV plugins | Inspect both plugin result severity and the host runner's failure threshold. A printed warning need not fail the host command. |

In schema validation, label mismatches for explicitly configured prefixes are
already errors. With a fallback adapter and an unconfigured prefix they can be
warnings; `--strict` promotes them. Preserve the config when reproducing this.

For data/plugin validation, the shared OAK config can override individual error
modes, for example:

```yaml
severity_overrides:
  binding_label_mismatch: ERROR
```

This sets result severity, not the CLI threshold. Use recognized error-mode
names from the installed release and verify with a deliberate mismatch.
`--lenient` disables term-existence failures in data validation independently
of the failure threshold. Do not add it, disable a check, or demote findings as
an incidental data repair.

An ontology service failure is reported as "Unable to validate at this time"
with exit 2; Click usage errors (an unknown flag, a missing argument) also use
2. Exit 3 means validation could not run as set up: invalid input, an invalid
or missing `oak_config.yaml`, or a prefix whose adapter cannot be built or
loaded. Follow its message, which names what to fix. Neither 2 nor 3 says
anything about the data. Inspect the diagnostic before classifying the run. Data validation findings normally fail with exit 1 when
they meet the chosen threshold. Project wrappers may implement additional
policy, so preserve their diagnostics as well.

## Investigate text annotations and semantic mismatches

For `@term CURIE "label"` annotations, `validate-text-file` can check extracted
pairs. Custom formats need `--regex`, `--curie-group`, and `--label-group`.
Confirm the extractor finds intended annotations; zero matches is not coverage.

If the pair resolves correctly but conflicts with the record's surrounding
name or claim, inspect definitions and source evidence before changing it.
Never automatically canonicalize the label of an ID copied from an unverified
research report. A corrected label can make the wrong biological entity
self-consistent and conceal the mistake. Consult the
[LTV documentation](https://linkml.github.io/linkml-term-validator/) for the installed
release's plugin and binding options.
