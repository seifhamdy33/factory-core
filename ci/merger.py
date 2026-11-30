"""factory merger (brief 3.11, D24): runs from the default branch's `workflow_run` workflow, never from the PR.
It doesn't trust the PR's own factory/tier: it recomputes the tier with this pinned core and the base branch's config
(gates.assess, allow_head=False), adds changed-line coverage from the repo's CI artifact (G1), and squash-merges with
the merger App's token only if every condition holds. It never checks out or runs PR code."""
import io, json, os, re, sys, zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gates, tier  # noqa: E402
from gates import fl, q  # noqa: E402

GREEN, MAX_REPORT = {"success", "neutral", "skipped"}, 50 << 20
FACTORY, CONFLICT = ("factory/integrity", "factory/tier"), "factory:conflict"

def coverage(api, cfg, pr):
    """An LCOV report from a successful `pull_request` run at the PR head, or why there is none. The report comes
    from PR code: it only counts at T0/T1, where the PR touches no gate or threshold file (D24)."""
    c, head = cfg["coverage"], pr["head"]["sha"]
    for run in api.get_all(f"actions/runs?head_sha={head}&event=pull_request&status=success", key="workflow_runs", pages=2):
        for a in api.get_all(f"actions/runs/{run['id']}/artifacts", key="artifacts", pages=1):
            if a.get("name") != c["artifact"] or a.get("expired"):
                continue
            if int(a.get("size_in_bytes") or 0) > MAX_REPORT:
                return f"artifact `{c['artifact']}` is over {MAX_REPORT >> 20} MB"
            try:
                z = zipfile.ZipFile(io.BytesIO(api.download(f"actions/artifacts/{a['id']}/zip")))
                info = z.getinfo(c["path"])
                if info.file_size > MAX_REPORT:
                    return f"{c['path']} in `{c['artifact']}` is over {MAX_REPORT >> 20} MB"
                return tier.parse_lcov(z.read(info).decode("utf-8", "replace"))
            except (TypeError, KeyError, zipfile.BadZipFile, OSError, SystemExit):  # Api ends a call with SystemExit
                continue
    return f"no `{c['artifact']}` artifact holding {c['path']} from a successful pull_request run at {head[:12]}"

def mutation_score(cfg):
    m = cfg.get("mutation")
    s = m.get("score") if isinstance(m, dict) else None
    return s if isinstance(s, (int, float)) and not isinstance(s, bool) else None

def mutation_ceiling(cfg):
    """D26: the recorded mutation score caps the ceiling. >= 60% T1, 40-59% T0, below 40% no auto-merge (-1).
    No score recorded (no /factory:onboard sample yet): T0, which needs no tests."""
    score = mutation_score(cfg)
    return 0 if score is None else 1 if score >= 60 else 0 if score >= 40 else -1

def checks_red(api, head):
    """Every check run and commit status on the head must be green, and both factory statuses present."""
    bad = [c.get("name") for c in api.get_all(f"commits/{head}/check-runs", key="check_runs", pages=3)
           if c.get("status") != "completed" or c.get("conclusion") not in GREEN]
    st = {s["context"]: s["state"] for s in (api.get(f"commits/{head}/status") or {}).get("statuses", [])}
    return bad + [c for c, s in st.items() if s != "success"] + [f"{c} (missing)" for c in FACTORY if c not in st]

def open_deps(api, body):
    """The `Depends on #m` issues (or PRs) that are still open. One the owner closed without a merge counts as done."""
    return [d for d in fl.deps(body) if (api.get(f"issues/{d}") or {}).get("state") == "open"]

def decide(api, n, owner):
    """-> (merge?, reasons, head). Always the PR's current head, whichever run woke the merger."""
    pr, cfg, t, reasons, flags, _ = gates.assess(api, n, coverage=lambda c, p: coverage(api, c, p), allow_head=False)
    au, login, why, head = cfg["authority"], (pr.get("user") or {}).get("login"), [], pr["head"]["sha"]
    agents, ceiling = au["agents"] or [owner, "claude[bot]", "factory-agent[bot]"], au["auto_merge_ceiling"]
    if capped := (cap := mutation_ceiling(cfg)) < ceiling:
        ceiling = cap
    ceil = ("no auto-merge (mutation score below 40%)" if ceiling < 0 else
            f"auto_merge_ceiling T{ceiling}" + ("" if not capped else " (capped by the mutation score)"
                                                 if mutation_score(cfg) is not None else " (no mutation score recorded)"))
    if pr.get("state") != "open" or pr.get("draft"):
        why.append("not an open, ready PR")
    if login not in agents:
        why.append(f"author {login} is not an agent identity ({', '.join(agents)})")
    if "hold" in (labels := {lb["name"] for lb in pr.get("labels", [])}):
        why.append("the `hold` label is on")
    if waits := open_deps(api, (api.get(f"issues/{i}") or {}).get("body") if (i := gates.issue_of(pr) or fl.parse_issue(cfg["branch"], pr["head"]["ref"])) else None):
        why.append(f"waits for {', '.join(f'#{d}' for d in waits)} (open dependency)")
    if CONFLICT in labels:
        why.append(f"the `{CONFLICT}` label is on")
    if t > ceiling:
        why.append(f"T{t} > {ceil}: {reasons[0]}")
    if fails := [f.code for f in flags if f.kind == "fail"]:
        why.append(f"integrity fails: {', '.join(fails)}")
    if (api.get(f"compare/{q(pr['base']['ref'])}...{head}") or {}).get("behind_by", 1):
        why.append(f"behind {pr['base']['ref']}: update the branch")
    if red := checks_red(api, head):
        why.append(f"checks not green: {', '.join(map(str, red))}")
    return not why, why or [f"T{t} <= {ceil}: {reasons[0]}; {reasons[-1]}"], head

def walk_checks(api, head):
    """-> (pending, red, the gates' T from the factory/tier status or None). Only routes the walk: a merge recomputes."""
    runs = api.get_all(f"commits/{head}/check-runs", key="check_runs", pages=3)
    st = {s["context"]: s for s in (api.get(f"commits/{head}/status") or {}).get("statuses", [])}
    pending = [c.get("name") for c in runs if c.get("status") != "completed"]
    pending += [c for c, s in st.items() if s.get("state") == "pending"] + [c for c in FACTORY if c not in st]
    red = [c.get("name") for c in runs if c.get("status") == "completed" and c.get("conclusion") not in GREEN]
    red += [c for c, s in st.items() if s.get("state") in ("failure", "error")]
    m = re.match(r"T(\d)\b", (st.get("factory/tier") or {}).get("description") or "")
    return pending, red, int(m[1]) if m else None

def conflict(api, merge_api, p):
    """update-branch found a merge conflict: label the PR and post a Blocker on its closing issue."""
    base, n, i = p["base"]["ref"], p["number"], p["issue"]
    merged = [x for x in api.get_all(f"pulls?state=closed&base={q(base)}&sort=updated&direction=desc", pages=1) if x.get("merged_at")]
    last = max(merged, key=lambda x: x["merged_at"], default=None)
    merge_api.call("POST", f"issues/{n}/labels", {"labels": [CONFLICT]})
    after = f" after #{last['number']}" if last else ""
    merge_api.call("POST", f"issues/{i}/comments", {"body": gates.esc(f"## Blocker\nconflict with {base}{after}: fx build {i}")})
    print(f"factory merger: #{n} conflicts with {base}{after}: labelled {CONFLICT}, Blocker on #{i}")

def advance_queue(api, merge_api, cfg):
    """Keep the factory PR queue moving (spec: merge order): walk it in order and update at most one behind PR.
    A factory PR: open, ready, from this repo, on a branch matching `branch`. Writes go through merge_api only."""
    au, top = cfg["authority"], min(cfg["authority"]["auto_merge_ceiling"], mutation_ceiling(cfg))
    prs = [p | {"issue": gates.issue_of(p) or int(i)} for p in api.get_all("pulls?state=open", pages=3) if not p.get("draft")
           and (p["head"].get("repo") or {}).get("full_name") == api.repo and (i := fl.parse_issue(cfg["branch"], p["head"]["ref"]))]
    issues = {p["issue"]: api.get(f"issues/{p['issue']}") or {} for p in prs}
    queue, cycle = fl.queue_order(prs, {i: x.get("body") for i, x in issues.items()})
    if cycle:
        print(f"factory merger: dependency cycle: {', '.join(f'#{n}' for n in cycle)} (ordered by number)")
    for p in queue:
        n, head = p["number"], p["head"]["sha"]
        if {"hold", CONFLICT} & {lb["name"] for lb in p.get("labels", [])} or open_deps(api, issues[p["issue"]].get("body")):
            continue
        if not (cmp := api.get(f"compare/{q(p['base']['ref'])}...{head}")):
            continue
        if cmp.get("behind_by"):
            if not au["update_branches"]:
                return print(f"factory merger: would update #{n} ([authority] update_branches = false)")
            try:
                if merge_api.call("PUT", f"pulls/{n}/update-branch", {"expected_head_sha": head})[0]:
                    return print(f"factory merger: update-branch #{n} onto {p['base']['ref']}")
                print(f"factory merger: update-branch #{n}: not found", file=sys.stderr)
            except SystemExit as e:  # 422: a conflict, or the head moved (the next wake retries)
                if "merge conflict" in str(e).lower():
                    conflict(api, merge_api, p)
                else:
                    print(f"factory merger: update-branch #{n} failed: {e}", file=sys.stderr)
            continue
        pending, red, t = walk_checks(api, head)
        if pending and not red and (t is None or t <= top):
            return print(f"factory merger: #{n} in flight ({', '.join(map(str, pending))}): the queue waits")

def main(env=os.environ, api=None, merge_api=None):
    ev = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text("utf-8"))
    run = ev.get("workflow_run") or {}  # a `closed` (merged) pull_request_target event: no run, so only the queue
    repo, sha = env["GITHUB_REPOSITORY"], run.get("head_sha")
    api = api or gates.Api(repo, env["GH_TOKEN"])
    merge_api = merge_api or gates.Api(repo, env["MERGE_TOKEN"])
    found = [p["number"] for p in run.get("pull_requests") or []]  # CI and the gates finish in either order
    found += [p["number"] for p in (api.get(f"commits/{sha}/pulls") or []) if p.get("state") == "open"] if sha else []
    failed = []
    for n in dict.fromkeys(found):
        try:
            ok, why, head = decide(api, n, repo.split("/")[0])
            print(f"factory merger: #{n} {'merging' if ok else 'not merging'}: " + "; ".join(why))
            if ok:  # `sha` makes GitHub refuse if the head moved since the checks above
                body, _ = merge_api.call("PUT", f"pulls/{n}/merge", {"merge_method": "squash", "sha": head})
                if not json.loads(body or b"{}").get("merged"):
                    raise SystemExit(f"factory merger: #{n} merge refused or not found")
        except SystemExit as e:
            print(e, file=sys.stderr)
            failed.append(n)
    try:  # the base branch's config, as for the ceiling
        advance_queue(api, merge_api, fl.load_cfg_text(gates.text_of(api.get("contents/.factory/config.toml")) or ""))
    except (SystemExit, Exception) as e:  # noqa: BLE001 (a queue error never fails the job on its own)
        print(e, file=sys.stderr)
    if failed:
        raise SystemExit(f"factory merger: failed for {', '.join(f'#{n}' for n in failed)}")

if __name__ == "__main__":
    main()
