roles: lead, child
rigor: standard, reviewed
deliverable: change
mode: any

## Determinism over prose

A `must_happen` or `must_never` criterion that a typecheck, lint or import-boundary rule, formatter, snapshot, property or mutation test can decide belongs in the contract's `checks`, adding the rule if the repository lacks it.
Leave `assess` and review judgment for what no tool can decide.
Checks freeze at `start`, so report any such criterion left without one.
Encode a verified failure mode as a structural check or regression test, not a new prompt or instruction rule.
