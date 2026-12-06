roles: lead, child, reviewer
rigor: reviewed
deliverable: any
mode: any

## Reviewed ordering

Commit the work and get the independent review of that committed version before any push or pull request.
Each fix from review gets one focused check, not a full proof run.
Run the live end-to-end proof once, after the code passes review, and have the reviewer read that run.
A wording or docs commit after the proof keeps it; a code repair gets a review of its own difference and reruns only the proof it reaches.
Record the review as an `independent-review` receipt, or `final-adversarial-review` in PR mode, only after reading it.
