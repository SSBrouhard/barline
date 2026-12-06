roles: lead, child, reviewer
rigor: reviewed
deliverable: any
mode: any

## Reviewed ordering

Commit the work and get the independent review of that committed version before any push or pull request.
Each fix from review gets one focused check, not a full proof run.
Run the live end-to-end proof once, after the code passes review, and have the reviewer read that run.
Checks, the scope assessment and receipts count only on the exact final tree, so any later commit, even wording, needs them recorded again; a code repair also gets a review of its own difference.
Record the review as an `independent-review` receipt, or `final-adversarial-review` in PR mode, only after reading it.
