# Validation Types

linkml-term-validator provides three distinct types of validation, each implemented as a composable LinkML ValidationPlugin.

## Schema Validation (Permissible Values)

**Plugin**: `PermissibleValueMeaningPlugin`

Validates that `meaning` fields in enum permissible values reference valid ontology terms with correct labels.

### What it checks

- The ontology term exists in the source ontology
- The term's canonical label matches the expected label from the schema
- Expected labels can come from: permissible value name, `title`, `description`, `aliases`, or annotation values

### Example

**Schema:**

```yaml
enums:
  BiologicalProcessEnum:
    permissible_values:
      BIOLOGICAL_PROCESS:
        title: biological process
        meaning: GO:0008150  # ← Validated
```

**What gets validated:**

1. Check that `GO:0008150` exists in the Gene Ontology
2. Retrieve the canonical label from GO (should be "biological_process")
3. Compare against expected labels: "BIOLOGICAL_PROCESS", "biological process"
4. Report if there's a mismatch or if the term doesn't exist

### When to use

- Validating LinkML schemas before publishing
- CI/CD checks on schema files
- Catching typos in term references

### Commands

```bash
# Basic validation
linkml-term-validator validate-schema schema.yaml

# With strict mode
linkml-term-validator validate-schema --strict schema.yaml
```

## Dynamic Enum Validation

**Plugin**: `DynamicEnumPlugin`

Validates data values against dynamic enum constraints defined via `reachable_from`, explicit `concepts`, enum expressions, and inherited enums.

Dynamic enums define valid values using ontology queries rather than explicit lists, enabling flexible, extensible validation.

### What it checks

- Data values match the ontology query constraints
- For `reachable_from`: value is a descendant of specified source nodes
- For `concepts`: value is one of the specified concepts
- For `include`, `minus`, and `inherits`: composed enum expressions are expanded

`matches` expressions are recognized in LinkML enum definitions and cache keys, but full pattern-match validation is not implemented yet.

### Example

**Schema:**

```yaml
enums:
  NeuronTypeEnum:
    description: Any neuron type
    reachable_from:
      source_ontology: sqlite:obo:cl
      source_nodes:
        - CL:0000540  # neuron
      relationship_types:
        - rdfs:subClassOf
```

**Data:**

```yaml
neurons:
  - id: "1"
    cell_type: CL:0000100  # Valid - is a descendant of CL:0000540
  - id: "2"
    cell_type: GO:0008150  # INVALID - not a neuron type
```

### Important semantics

- Source nodes themselves are **EXCLUDED** by default
- Only descendants (via specified relationship types) are included
- Use actual descendant terms in your data, not the source node

### When to use

- Validating curated data files
- Ensuring data conforms to ontology-based constraints
- Flexible validation without hardcoding all valid values

### Commands

```bash
# Validate data with dynamic enums
linkml-term-validator validate-data data.yaml --schema schema.yaml

# With specific target class
linkml-term-validator validate-data data.yaml -s schema.yaml -t Person
```

## Binding Validation

**Plugin**: `BindingValidationPlugin`

Validates that nested object fields satisfy binding range constraints.

Bindings allow you to constrain the values of nested object fields based on dynamic enums, providing type safety for ontology references.

### What it checks

- The value in the nested object's field matches the binding's range constraint
- The label in the nested object matches the ontology's canonical label, unless label validation is disabled
- **Recursively validates all nested structures** - bindings on deeply nested classes are validated with full JSON path tracking

### Explicit Label Field Declaration

Use `implements` or `slot_uri` to explicitly declare which fields should be validated as labels:

```yaml
classes:
  GOTerm:
    attributes:
      id:
        identifier: true
      name:
        implements:
          - rdfs:label  # Option 1: implements list
      # OR
      label:
        slot_uri: rdfs:label  # Option 2: slot_uri
```

Supported label properties:

- `rdfs:label` - Standard RDF label
- `skos:prefLabel` - SKOS preferred label
- `schema:name` - Schema.org name
- `oboInOwl:hasExactSynonym` - OBO exact synonym

If no `implements` or `slot_uri` is specified, the validator falls back to looking for a field named `label` (convention-based).

### Example

**Schema:**

```yaml
classes:
  GeneAnnotation:
    slots:
      - gene
      - go_term
    slot_usage:
      go_term:
        range: GOTerm
        bindings:
          - binds_value_of: id
            range: BiologicalProcessEnum  # ← Binding constraint

  GOTerm:
    slots:
      - id
      - label

enums:
  BiologicalProcessEnum:
    reachable_from:
      source_ontology: sqlite:obo:go
      source_nodes:
        - GO:0008150  # biological_process
      relationship_types:
        - rdfs:subClassOf
```

**Data:**

```yaml
annotations:
  - gene: BRCA1
    go_term:
      id: GO:0007049  # Valid - is a biological process
      label: cell cycle
```

**What gets validated:**

1. Check that `go_term.id` value (`GO:0007049`) satisfies the `BiologicalProcessEnum` constraint
2. Check that `go_term.label` matches the canonical label from GO unless label validation is disabled

### When to use

- Validating complex nested data structures
- Enforcing ontology constraints on object references
- Label validation for AI-generated data

### Commands

```bash
# Validate bindings only
linkml-term-validator validate-data data.yaml --schema schema.yaml

# Disable label validation if needed
linkml-term-validator validate-data data.yaml --schema schema.yaml --no-labels
```

## Label Matching

When validating `meaning` fields, the validator compares the ontology's canonical label against multiple expected sources:

1. **Permissible value name** (e.g., `BIOLOGICAL_PROCESS`)
2. **Title field** (e.g., `title: biological process`)
3. **Description field**
4. **Aliases** (e.g., `aliases: [biological_process, bio process]`)
5. **Annotation values** for tags like `label`, `display_name`, `synonym`

Labels are normalized before comparison:

- Lowercased
- Spaces/underscores treated as equivalent
- Multiple whitespace collapsed to single space

This flexible matching reduces false positives from minor formatting differences.

## Severity Levels

Validation results are reported with different severity levels:

- **ERROR** - Serious issue that should block data/schema acceptance
  - Configured prefix with label mismatch
  - Term not found in the adapter that was searched (configured or auto-created)
  - Dynamic enum constraint violation
  - Binding constraint violation
  - Binding label mismatch, and a malformed binding label

- **WARN** - Potential issue that may need attention
  - Permissible value label mismatch in non-strict mode
  - Unconfigured prefix with label mismatch (when verbose)

- **INFO** - Informational message
  - No adapter for the prefix, so the term could not be checked (counted as
    "not checked", never as validated)
  - Unknown prefix summary

These are defaults, not fixed rules. Each problem the plugins report has an
error mode, and the severity of any mode can be changed — see
[Severity Overrides](plugin-reference.md#severity-overrides):

```yaml
plugins:
  "linkml_term_validator.plugins.BindingValidationPlugin":
    severity_overrides:
      binding_label_mismatch: WARN
```

### Severity and exit codes

Severity only matters if something acts on it, and the two commands differ:

| Command | Exits non-zero when |
|---------|---------------------|
| `linkml-validate` | any result is `ERROR` |
| `linkml-term-validator validate-data` | any result at all, by default (`--fail-on any`) |
| `linkml-term-validator validate-schema` | any result is `ERROR` |

So under `linkml-validate` a `WARN` is printed and the build still passes. To
make `validate-data` use the same rule — which is what lets a
`severity_overrides` demotion take effect there too — pass `--fail-on error`.
All results are printed under every threshold; `--fail-on` changes only the
exit code.

To act on findings in a script, read them as data rather than parsing the
console: `validate-data --report-file report.json` writes each finding's
severity, check, CURIE, labels and location as JSON (see
[Report file](cli-reference.md#report-file)). A severity can also be set for
one ontology only with
[`severity_overrides_by_prefix`](plugin-reference.md#per-prefix-overrides).

### Strict Mode

Use `--strict` to treat all warnings as errors:

```bash
linkml-term-validator validate-schema --strict schema.yaml
linkml-term-validator validate-data data.yaml -s schema.yaml --strict
```

The flag does not mean quite the same thing on the two commands:

| Command | What `--strict` does |
|---------|----------------------|
| `validate-schema` | Promotes warnings to `ERROR` in the report itself. Counts and printed severities change. |
| `validate-data` | Changes the exit code only. Results still print as `WARN`. |

On `validate-data`, `--strict` guarantees that a `WARN` exits non-zero. It
only ever tightens the threshold: with the default `--fail-on any` it changes
nothing, and with `--fail-on error` it raises the threshold to `warn`. Pin it
in CI when you want warnings to fail regardless of what the default does in
a given release.

`--strict` and `--lenient` are independent. `--lenient` turns off the binding
term-existence check (except under `--offline`, where it always runs), and
`--strict` does not bring it back. `--strict --lenient` means the same as
`--fail-on warn --lenient`: skip existence checks, but fail on any warning
that is still reported, such as a label mismatch. The `validate` command
accepts `--strict` and `--fail-on` in data mode too.

## See Also

- [Configuration](configuration.md) - How to configure ontology adapters
- [Caching](caching.md) - Understanding the caching system
- [Anti-Hallucination](anti-hallucination.md) - Using validation for AI guardrails
