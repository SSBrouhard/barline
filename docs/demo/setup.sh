# Setup for demo.tape: a throwaway repo and ledger, with barline already started on a task.
# Requires `barline` on PATH. Source it from bash: `source docs/demo/setup.sh`.
demo=$(mktemp -d)
mkdir "$demo/repo"
git -C "$demo/repo" init -q
git -C "$demo/repo" config user.name 'Barline Demo'
git -C "$demo/repo" config user.email 'demo@example.invalid'
printf 'ready\n' > "$demo/repo/source.txt"
git -C "$demo/repo" add source.txt
git -C "$demo/repo" commit -qm 'Initial demo'
cat > "$demo/contract.json" <<'JSON'
{
  "goal": "Keep source.txt ready.",
  "owner_request": "The README demonstration.",
  "mode": "local",
  "non_goals": ["Publication"],
  "must_happen": ["source.txt contains ready followed by a newline"],
  "must_never": ["Use a stale check result"],
  "policy_sources": ["This demonstration"],
  "checks": {
    "content": {
      "argv": ["git", "diff", "--exit-code", "HEAD", "--", "source.txt"],
      "timeout_seconds": 10,
      "expected_exit": 0
    }
  },
  "required_external": []
}
JSON
barline --state "$demo/session.json" init >/dev/null
barline --state "$demo/session.json" start --task demo --repo "$demo/repo" --contract "$demo/contract.json" >/dev/null
cd "$demo/repo"

# summary: print only the fields a reader needs from Barline's JSON output.
summary() {
  python3 -c '
import json, sys
d = json.load(sys.stdin)
print(d.get("status") or d.get("validation"))
for h in d.get("holds", []):
    print("  " + h["code"], "->", h["next"])
'
}
export PS1='$ '
clear
