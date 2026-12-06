roles: lead, child
rigor: any
deliverable: operation
mode: any

## Operation readback

An operation changes something outside the repository, so the tree fingerprint cannot see its effect.
Before acting, confirm prerequisites with the cheapest call that changes nothing, and record the current state you will change.
After acting, read the live state back from its authoritative source and compare it with the intended result.
Record that readback as an `operation-readback` receipt naming the source you actually consulted.
Never claim a write succeeded without the readback.
