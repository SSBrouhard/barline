#!/usr/bin/env python3
"""Audit and A/B test the guidance that `barline brief` hands to agents.

`--mode audit` is offline. `--mode ab` calls a model and is opt-in. See evals/README.md.
"""
import argparse
import concurrent.futures
import itertools
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
from barline.core import DELIVERABLES, RIGOR_ORDER, SELECTORS  # noqa: E402

VOCABULARY = {"roles": ("lead", "child", "reviewer"), "rigor": RIGOR_ORDER,
              "deliverable": DELIVERABLES, "mode": ("local", "pr")}
STOPWORDS = set("a an and any are as at be before but by do for from in is it its never no not of on one only "
                "or so that the then this to until what when with you your".split())
OVERLAP_THRESHOLD = 0.4


def tokens(text):
    """Rough estimate; measured input tokens from a live run are the better number."""
    return round(len(text) / 4)


def load_guidance(folder):
    """Parse like barline.core.guidance_sections, but report every fault instead of stopping at one."""
    files, errors = {}, []
    for path in sorted(folder.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        head, blank, body = text.partition("\n\n")
        tags = {}
        for line in head.splitlines():
            key, _, value = line.partition(":")
            tags[key.strip()] = {v.strip() for v in value.split(",") if v.strip()}
        if not blank or set(tags) != set(SELECTORS) or not all(tags.values()):
            errors.append(f"{path.name}: needs roles, rigor, deliverable and mode lines, then a blank line")
            continue
        for key, values in tags.items():
            unknown = values - set(VOCABULARY[key]) - {"any"}
            if unknown:
                errors.append(f"{path.name}: unknown {key} value {', '.join(sorted(unknown))}")
        body = body.strip()
        headings = [line for line in body.splitlines() if line.startswith("#")]
        if len(headings) != 1 or not body.startswith("## "):
            errors.append(f"{path.name}: body must open with its only heading, a '## ' line")
        if chr(0x2014) in text:
            errors.append(f"{path.name}: contains an em dash")
        files[path.name] = (tags, body)
    if not files:
        errors.append(f"No readable guidance in {folder}")
    return files, errors


def selected(files, wanted):
    return [name for name, (tags, _) in files.items()
            if all("any" in tags[k] or wanted[k] in tags[k] for k in SELECTORS)]


def combinations():
    for values in itertools.product(*(VOCABULARY[k] for k in SELECTORS)):
        yield dict(zip(SELECTORS, values, strict=True))


def compose(files, wanted, goal, without=None):
    """The text `barline brief` prints for this combination, optionally minus one file."""
    header = (f"# Barline brief: task eval, role {wanted['roles']}\n\n"
              f"Rigor {wanted['rigor']}, deliverable {wanted['deliverable']}, mode {wanted['mode']}. "
              f"Goal: {goal}")
    return "\n\n".join([header] + [files[n][1] for n in selected(files, wanted) if n != without]) + "\n"


# Grading

def flags(rule):
    return re.MULTILINE | (re.DOTALL if rule.get("dotall") else 0) | re.IGNORECASE


def json_objects(text):
    decoder = json.JSONDecoder()
    index = text.find("{")
    while index >= 0:
        try:
            value, end = decoder.raw_decode(text, index)
        except ValueError:
            index = text.find("{", index + 1)
            continue
        yield value
        index = text.find("{", end)


def passes(rule, response):
    kind = rule["type"]
    if kind == "regex":
        return re.search(rule["pattern"], response, flags(rule)) is not None
    if kind == "not_regex":
        return re.search(rule["pattern"], response, flags(rule)) is None
    if kind == "ordered":
        position = 0
        for pattern in rule["patterns"]:
            match = re.compile(pattern, flags(rule)).search(response)
            if not match or match.end() <= position:
                return False
            position = match.end()
        return True
    if kind == "json_check":
        # A contract in the reply must declare a check whose name or argv matches. Models often
        # write `checks` as a list, which is graded too: the question is what gets checked.
        for value in json_objects(response):
            checks = value.get("checks") if isinstance(value, dict) else None
            named = checks.items() if isinstance(checks, dict) else (
                ("", c) for c in checks) if isinstance(checks, list) else ()
            for name, check in named:
                argv = check.get("argv") if isinstance(check, dict) else None
                if isinstance(argv, list) and re.search(
                        rule["pattern"], " ".join([name] + [str(a) for a in argv]), flags(rule)):
                    return True
        return False
    raise ValueError(f"Unknown rubric type {kind}")


def grade(scenario, response):
    return {rule["name"]: passes(rule, response) for rule in scenario["rubric"]}


def wanted_for(scenario):
    return {k: scenario[k] for k in SELECTORS}


# Audit

def sentences(body):
    for line in body.splitlines():
        if line and not line.startswith("#"):
            yield from filter(None, (s.strip() for s in re.split(r"(?<=[.!?])\s+", line)))


def content_words(sentence):
    return {w for w in re.findall(r"[a-z0-9_-]+", sentence.lower()) if w not in STOPWORDS}


def overlaps(files, agent_guide):
    items = [(name, s) for name, (_, body) in files.items() for s in sentences(body)]
    agent = [("AGENT.md", s) for s in sentences(agent_guide)]
    pairs = itertools.chain(itertools.combinations(items, 2), itertools.product(items, agent))
    for (a_name, a), (b_name, b) in pairs:
        left, right = content_words(a), content_words(b)
        if min(len(left), len(right)) < 4:
            continue
        score = len(left & right) / len(left | right)
        if score >= OVERLAP_THRESHOLD:
            yield round(score, 2), a_name, a, b_name, b


def audit(files, errors, scenarios, folder):
    print(f"Guidance audit: {folder}\n")
    print(f"{'file':26} {'words':>5} {'~tokens':>7} {'briefs':>7} {'scenarios':>9}")
    covered = {s["target"] for s in scenarios}
    for name, (_, body) in files.items():
        reach = sum(name in selected(files, w) for w in combinations())
        count = sum(s["target"] == name for s in scenarios)
        print(f"{name:26} {len(body.split()):>5} {tokens(body):>7} {reach:>4}/36 {count:>9}")
        if not reach:
            errors.append(f"{name}: no role, rigor, deliverable and mode combination selects it")
        if name not in covered:
            errors.append(f"{name}: no A/B scenario targets it")

    print(f"\n{'role':9} {'rigor':9} {'deliverable':11} {'mode':5} {'files':>5} {'words':>5} {'~tokens':>7}")
    for wanted in combinations():
        text = compose(files, wanted, "")
        print(f"{wanted['roles']:9} {wanted['rigor']:9} {wanted['deliverable']:11} {wanted['mode']:5} "
              f"{len(selected(files, wanted)):>5} {len(text.split()):>5} {tokens(text):>7}")

    agent_path = ROOT / "AGENT.md"
    found = sorted(overlaps(files, agent_path.read_text(encoding="utf-8")), reverse=True)
    print(f"\nOverlapping sentences (word overlap >= {OVERLAP_THRESHOLD}): {len(found)}")
    for score, a_name, a, b_name, b in found:
        print(f"  {score:.2f} {a_name}: {a}\n       {b_name}: {b}")
        if score == 1 and b_name != "AGENT.md":
            errors.append(f"{a_name} and {b_name} repeat a sentence: {a}")

    seen = set()
    for scenario in scenarios:
        ident = scenario["id"]
        if ident in seen:
            errors.append(f"Duplicate scenario id {ident}")
        seen.add(ident)
        if scenario["target"] not in selected(files, wanted_for(scenario)):
            errors.append(f"Scenario {ident}: its brief does not include {scenario['target']}")
        if not all(grade(scenario, scenario["sample_pass"]).values()):
            errors.append(f"Scenario {ident}: rubric rejects sample_pass")
        if all(grade(scenario, scenario["sample_fail"]).values()):
            errors.append(f"Scenario {ident}: rubric accepts sample_fail")
    print(f"\nScenarios: {len(scenarios)}, each rubric run against its pass and fail samples")

    for error in errors:
        print(f"ERROR {error}")
    print("Audit FAILED" if errors else "Audit OK")
    return 1 if errors else 0


# Live A/B

def run_process(argv, stdin, cwd, timeout):
    child = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = child.communicate(stdin, timeout=timeout)
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.communicate()
    if child.returncode != 0:
        raise RuntimeError(f"runner exit {child.returncode}: {(err or out).strip()[-300:]}")
    return out


def call_model(args, system, prompt, cwd):
    if args.runner_cmd:
        argv = shlex.split(args.runner_cmd)
        if "{system}" in argv:
            argv = [system if a == "{system}" else a for a in argv]
        else:
            prompt = f"{system}\n\n---\n\n{prompt}"
        return {"response": run_process(argv, prompt, cwd, args.timeout)}
    # Safe mode, no tools and an empty cwd keep local instruction files out of both arms.
    argv = [args.claude_bin, "-p", "--model", args.claude_model, "--safe-mode", "--tools", "",
            "--strict-mcp-config", "--no-session-persistence", "--output-format", "json",
            "--system-prompt", system]
    data = json.loads(run_process(argv, prompt, cwd, args.timeout))
    if data.get("is_error"):
        raise RuntimeError(f"claude error: {str(data.get('result'))[:300]}")
    usage = data.get("usage", {})
    return {"response": data["result"], "cost_usd": data.get("total_cost_usd"),
            "input_tokens": sum(usage.get(k) or 0 for k in
                                ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))}


def trial(args, files, scenario, arm, number, cwd):
    system = ("You are a coding agent. Follow the brief below. This is a written exercise with no tools "
              "and no files: do not inspect or ask for a repository or directory, treat the facts in the "
              "message as true and complete, and answer it directly.\n\n")
    if args.with_agent_guide:
        system += (ROOT / "AGENT.md").read_text(encoding="utf-8") + "\n"
    system += compose(files, wanted_for(scenario), scenario["goal"],
                      without=scenario["target"] if arm == "without" else None)
    result = {"scenario": scenario["id"], "arm": arm, "trial": number}
    try:
        result.update(call_model(args, system, scenario["prompt"], cwd))
        result["rubric"] = grade(scenario, result["response"])
        result["passed"] = all(result["rubric"].values())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as exc:
        result["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    return result


def mean(values):
    return sum(values) / len(values) if values else None


def ab(args, files, scenarios):
    runnable = []
    for scenario in scenarios:
        if scenario["target"] in selected(files, wanted_for(scenario)):
            runnable.append(scenario)
        else:
            print(f"Skipping {scenario['id']}: {scenario['target']} is not in its brief here")
    if not runnable:
        print("No runnable scenarios")
        return 1
    jobs = [(s, arm, n) for s in runnable for n in range(1, args.trials + 1) for arm in ("with", "without")]
    runner = args.runner_cmd or f"{args.claude_bin} -p --model {args.claude_model}"
    print(f"A/B: {len(runnable)} scenarios x 2 arms x {args.trials} trials = {len(jobs)} calls via {runner}\n")
    with tempfile.TemporaryDirectory(prefix="barline-eval-") as cwd:
        # An empty repository stops a client from telling the model it has no checkout.
        subprocess.run(["git", "init", "-q", cwd], check=True)
        with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
            results = list(pool.map(lambda job: trial(args, files, *job, cwd), jobs))

    summary = []
    print(f"{'scenario':24} {'guidance file':24} {'with':>5} {'without':>7} {'lift':>5} {'~tok':>5} {'+input':>6}")
    for scenario in runnable:
        row = {"scenario": scenario["id"], "file": scenario["target"],
               "est_tokens": tokens(files[scenario["target"]][1])}
        measured = {}
        for arm in ("with", "without"):
            mine = [r for r in results if r["scenario"] == scenario["id"] and r["arm"] == arm]
            graded = [r for r in mine if "passed" in r]
            row[arm] = [sum(r["passed"] for r in graded), len(graded)]
            measured[arm] = mean([r["input_tokens"] for r in graded if r.get("input_tokens")])
        rates = [row[a][0] / row[a][1] if row[a][1] else None for a in ("with", "without")]
        row["lift"] = None if None in rates else round(rates[0] - rates[1], 2)
        row["added_input_tokens"] = None if None in measured.values() else round(
            measured["with"] - measured["without"])
        summary.append(row)
        lift = "n/a" if row["lift"] is None else f"{row['lift']:+.2f}"
        added = "n/a" if row["added_input_tokens"] is None else row["added_input_tokens"]
        with_score = f"{row['with'][0]}/{row['with'][1]}"
        without_score = f"{row['without'][0]}/{row['without'][1]}"
        print(f"{row['scenario']:24} {row['file']:24} {with_score:>5} "
              f"{without_score:>7} {lift:>5} {row['est_tokens']:>5} {added:>6}")

    errors = [r for r in results if "error" in r]
    cost = sum(r.get("cost_usd") or 0 for r in results)
    print(f"\nRunner errors: {len(errors)}; reported cost: ${cost:.3f}")
    for r in errors:
        print(f"  {r['scenario']} {r['arm']} #{r['trial']}: {r['error']}")
    if args.out:
        args.out.write_text(json.dumps({"runner": runner, "trials": args.trials,
                                        "with_agent_guide": args.with_agent_guide,
                                        "summary": summary, "results": results}, indent=1) + "\n")
        print(f"Wrote {args.out}")
    return 1 if errors else 0


def positive(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mode", choices=("audit", "ab"), default="audit")
    p.add_argument("--guidance-dir", type=Path, default=ROOT / "barline" / "guidance",
                   help="Evaluate another copy of the guidance, such as an earlier revision")
    p.add_argument("--scenarios", type=Path, default=ROOT / "evals" / "scenarios.json")
    p.add_argument("--only", action="append", help="ab: run this scenario id or guidance file; repeatable")
    p.add_argument("--runner-cmd", help="ab: command that reads the prompt on stdin and prints the reply; "
                                        "an argument that is exactly {system} receives the system prompt")
    p.add_argument("--claude-bin", default=shutil.which("claude") or "/usr/local/bin/claude")
    p.add_argument("--claude-model", default="claude-haiku-4-5")
    p.add_argument("--with-agent-guide", action="store_true",
                   help="ab: put AGENT.md in both arms, to measure lift on top of it")
    p.add_argument("--trials", type=positive, default=1)
    p.add_argument("--jobs", type=positive, default=4)
    p.add_argument("--timeout", type=positive, default=120, help="ab: seconds per call")
    p.add_argument("--out", type=Path, help="ab: write results, including replies, as JSON")
    args = p.parse_args()

    files, errors = load_guidance(args.guidance_dir)
    scenarios = json.loads(args.scenarios.read_text(encoding="utf-8"))
    if args.mode == "audit":
        return audit(files, errors, scenarios, args.guidance_dir)
    if errors:
        print("\n".join(f"ERROR {e}" for e in errors))
        return 1
    if args.only:
        scenarios = [s for s in scenarios if s["id"] in args.only or s["target"] in args.only]
    return ab(args, files, scenarios)


if __name__ == "__main__":
    sys.exit(main())
