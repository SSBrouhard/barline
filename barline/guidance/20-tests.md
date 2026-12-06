roles: lead, child
rigor: standard, reviewed
deliverable: change
mode: any

## Test proof

Test only a stated intent: the request, a standing rule or the bug being fixed, and name that source in the test.
Use realistic fixtures. Type the expected value or derive it from the input, never from the code under test, and assert what that code did, not what a stand-in returned.
Use the cheapest layer that sees the intent.
Before relying on a new or edited test, see it fail once against code it should reject.
A contract check can enforce this with `fail_first` (a tests-first commit id and the unchanged test paths) and `repeat` (consecutive passes with no retries).
A test your change adds or edits is never a suspected flake: your change owns its failure.
Fix an intermittent failure where it comes from, with no retry or sleep.
