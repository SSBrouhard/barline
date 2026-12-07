roles: reviewer
rigor: standard, reviewed
deliverable: change
mode: any

## Reviewing tests

For each new or edited test, look for its failure output against the code it should reject, in any language.
Check that it failed at its own assertion, not at an import, setup or missing dependency.
Missing or wrong-reason output is a finding: ask for the run before accepting the test.
