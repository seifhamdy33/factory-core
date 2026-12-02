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

def checks(api, head):
    """-> (pending, red, the gates' T from the factory/tier status or None). Green: nothing pending, nothing red, both
    factory statuses there. The T only routes the walk: a merge recomputes it."""
    runs = api.get_all(f"commits/{head}/check-runs", key="check_runs", pages=3)
    st = {s["context"]: s for s in (api.get(f"commits/{head}/status?per_page=100") or {}).get("statuses", [])}
    pending = [c.get("name") for c in runs if c.get("status") != "completed"]
    pending += [c for c, s in st.items() if s.get("state") == "pending"] + [f"{c} (missing)" for c in FACTORY if c not in st]
    red = [c.get("name") for c in runs if c.get("status") == "completed" and c.get("conclusion") not in GREEN]
    red += [c for c, s in st.items() if s.get("state") not in ("success", "pending")]
    m = re.match(r"T(\d)\b", (st.get("factory/tier") or {}).get("description") or "")
    return pending, red, int(m[1]) if m else None

def issue(api, n):
    """The issue; {} if it was deleted (410, for good); None if it isn't there: never was, or moved to another repo."""
    try:
        return api.get(f"issues/{n}")
    except SystemExit as e:
        if "-> 410:" not in str(e):
            raise
        return {}

def open_deps(api, body):
    """The `Depends on #m` issues (or PRs) not known to be done. One the owner closed without a merge, or deleted, is done."""
    return [d for d in fl.deps(body) if (x := issue(api, d)) is None or x.get("state") == "open"]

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
    if (login or "").lower() not in {str(a).lower() for a in agents}:  # logins: case-insensitive
        why.append(f"author {login} is not an agent identity ({', '.join(agents)})")
    if "hold" in (labels := {lb["name"] for lb in pr.get("labels", [])}):
        why.append("the `hold` label is on")
    n_issue = gates.issue_of(pr) or fl.parse_issue(cfg["branch"], pr["head"]["ref"])
    if waits := open_deps(api, (issue(api, n_issue) or {}).get("body") if n_issue else None):
        why.append(f"waits for {', '.join(f'#{d}' for d in waits)} (open dependency)")
    if CONFLICT in labels:
        why.append(f"the `{CONFLICT}` label is on")
    if t > ceiling:
        why.append(f"T{t} > {ceil}: {reasons[0]}")
    if fails := [f.code for f in flags if f.kind == "fail"]:
        why.append(f"integrity fails: {', '.join(fails)}")
    if (api.get(f"compare/{q(pr['base']['ref'])}...{head}") or {}).get("behind_by", 1):
        why.append(f"behind {pr['base']['ref']}: update the branch")
    pending, red, _ = checks(api, head)
    if pending or red:
        why.append(f"checks not green: {', '.join(map(str, pending + red))}")
    return not why, why or [f"T{t} <= {ceil}: {reasons[0]}; {reasons[-1]}"], head

def post(merge_api, path, body):
    if merge_api.call("POST", path, body)[0] is None:  # Api answers a 404 or a redirect with None
        raise SystemExit(f"POST {path}: not found")

def blocker(api, merge_api, p):
    """The conflict's Blocker on the PR's closing issue."""
    base, n, i = p["base"]["ref"], p["number"], p["issue"]
    merged = [x for x in api.get_all(f"pulls?state=closed&base={q(base)}&sort=updated&direction=desc", pages=1) if x.get("merged_at")]
    last = max(merged, key=lambda x: x["merged_at"], default=None)
    after = f" after #{last['number']}" if last else ""
    post(merge_api, f"issues/{i}/comments", {"body": gates.esc(f"## Blocker\nconflict with {base}{after}: fx build {i}")})
    print(f"factory merger: #{n} conflicts with {base}{after}: labelled {CONFLICT}, Blocker on #{i}")

def step(api, merge_api, au, top, p, body):
    """One PR of the walk -> the line to log if the walk stops here, else None. API errors are the walk's to log."""
    n, head, base, labels = p["number"], p["head"]["sha"], p["base"]["ref"], {lb["name"] for lb in p.get("labels", [])}
    if {"hold", CONFLICT} & labels or open_deps(api, body):
        return None
    if not (cmp := api.get(f"compare/{q(base)}...{head}")):
        return None
    if not cmp.get("behind_by"):
        pending, red, t = checks(api, head)
        wait = pending and not red and (t is None or t <= top)
        return f"#{n} in flight ({', '.join(map(str, pending))}): the queue waits" if wait else None
    if not au["update_branches"]:
        return f"would update #{n} ([authority] update_branches = false)"
    try:
        if merge_api.call("PUT", f"pulls/{n}/update-branch", {"expected_head_sha": head})[0]:
            return f"update-branch #{n} onto {base}"
        raise SystemExit("not found")
    except SystemExit as e:  # 422: a conflict, or the head moved (the next wake retries)
        if "merge conflict" not in str(e).lower():
            raise SystemExit(f"update-branch #{n} failed: {e}") from None
    post(merge_api, f"issues/{n}/labels", {"labels": [CONFLICT]})
    return blocker(api, merge_api, p)

def advance_queue(api, merge_api, cfg):
    """Keep the factory PR queue moving (spec: merge order): walk it in order and update at most one behind PR.
    A factory PR: open, ready, from this repo, on a branch matching `branch`. Writes go through merge_api only."""
    au, top = cfg["authority"], min(cfg["authority"]["auto_merge_ceiling"], mutation_ceiling(cfg))
    prs, bodies = [], {}
    for p in api.get_all("pulls?state=open&sort=created&direction=asc", pages=3):
        i = fl.parse_issue(cfg["branch"], p["head"]["ref"])
        if p.get("draft") or not i or (p["head"].get("repo") or {}).get("full_name") != api.repo:
            continue
        try:
            n = gates.issue_of(p) or int(i)
            bodies[n] = (issue(api, n) or {}).get("body")
            prs.append(p | {"issue": n})
        except (SystemExit, Exception) as e:  # noqa: BLE001 (one PR's error never stops the walk)
            print(f"factory merger: #{p['number']}: {e}", file=sys.stderr)
    queue, cycle = fl.queue_order(prs, bodies)
    if cycle:
        print(f"factory merger: dependency cycle: {', '.join(f'#{n}' for n in cycle)} (ordered by number)")
    for p in queue:
        try:
            if line := step(api, merge_api, au, top, p, bodies[p["issue"]]):
                return print(f"factory merger: {line}")
        except (SystemExit, Exception) as e:  # noqa: BLE001 (one PR's error never stops the walk)
            print(f"factory merger: #{p['number']}: {e}", file=sys.stderr)

def main(env=os.environ, api=None, merge_api=None):
    ev = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text("utf-8"))
    run = ev.get("workflow_run") or {}  # a `closed` (merged) pull_request_target event: no run, so only the queue
    repo, sha = env["GITHUB_REPOSITORY"], run.get("head_sha")
    api = api or gates.Api(repo, env["GH_TOKEN"])
    merge_api = merge_api or gates.Api(repo, env["MERGE_TOKEN"])
    found, failed = [p["number"] for p in run.get("pull_requests") or []], []  # CI and the gates finish in either order
    try:
        found += [p["number"] for p in (api.get(f"commits/{sha}/pulls") or []) if p.get("state") == "open"] if sha else []
    except (SystemExit, Exception) as e:  # noqa: BLE001 (the queue still moves)
        print(e, file=sys.stderr)
        failed.append(sha)
    for n in dict.fromkeys(found):
        try:
            ok, why, head = decide(api, n, repo.split("/")[0])
            print(f"factory merger: #{n} {'merging' if ok else 'not merging'}: " + "; ".join(why))
            if ok:  # `sha` makes GitHub refuse if the head moved since the checks above
                body, _ = merge_api.call("PUT", f"pulls/{n}/merge", {"merge_method": "squash", "sha": head})
                if not json.loads(body or b"{}").get("merged"):
                    raise SystemExit(f"factory merger: #{n} merge refused or not found")
        except (SystemExit, Exception) as e:  # noqa: BLE001 (one PR's error never stops the others)
            print(e, file=sys.stderr)
            failed.append(f"#{n}")
    try:  # the base branch's config, as for the ceiling
        advance_queue(api, merge_api, fl.load_cfg_text(gates.text_of(api.get("contents/.factory/config.toml")) or ""))
    except (SystemExit, Exception) as e:  # noqa: BLE001 (a queue error never fails the job on its own)
        print(e, file=sys.stderr)
    if failed:
        raise SystemExit(f"factory merger: failed for {', '.join(failed)}")

if __name__ == "__main__":
    main()
