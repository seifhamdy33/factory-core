"""fx_flow: the queue, parallel sessions, conflict repair and slices behind `fx advance` (spec: merge order, parallel
sessions, long-horizon slices; D30). Every step is safe to rerun: state is in queue.json, state.json and marker comments."""
import argparse, json, os, re, shutil, subprocess, sys, time
from pathlib import Path

import factory_lib as fl

class _Fx:  # bin/fx's live globals (fx sets `g`), so a test's mock.patch.object(fx, "run") reaches this module too
    g: dict = {}

    def __getattr__(self, k):
        return self.g[k]

fx = _Fx()
DONE, RED = {"finished", "stopped", "exited", "done", "completed"}, {"FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE"}
CONFLICT = "factory:conflict"

def queue_file(r):
    return fx.main_root(r["root"]) / ".factory" / "work" / "queue.json"

def load_queue(r):
    return fl.load_json(queue_file(r), []) or []

def save_queue(r, entries):  # the save_state pattern: one tmp file per writer, then an atomic replace
    (p := queue_file(r)).parent.mkdir(parents=True, exist_ok=True)
    (tmp := p.with_name(f"queue.json.{os.getpid()}.tmp")).write_text(json.dumps(entries, indent=2), "utf-8")
    for wait in [0.05] * 40 + [0]:
        try: return os.replace(tmp, p)  # noqa: E701
        except PermissionError if wait else (): time.sleep(wait)  # noqa: E701

def running(r):
    """Worktrees with a live session (stored ids against `claude agents --json`), else those mid shape or build."""
    if not any(w["state"].get("sessions") for w in r["wts"].values()):
        return 0
    try:
        out = subprocess.run([shutil.which("claude") or "claude", "agents", "--json"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=60).stdout
        live = {a["sessionId"] for a in json.loads(out[out.index("["):]) if str(a.get("status") or a.get("state")).lower() not in DONE}
        return sum(bool(live & set(w["state"].get("sessions", []))) for w in r["wts"].values())
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):  # a preview schema
        return sum(w["state"].get("phase") in ("shape", "build") and w["state"].get("ship") != "ok" for w in r["wts"].values())

def files_of(r, n, tracked):
    """Files issue n may touch: tracked files its spec `scope` matches (none or empty: all, until R1), plus files its
    branch changed. A spec comes from its worktree, else the issue's factory:spec block; without one, changed files only."""
    w, main, out = r["wts"].get(str(n)), fx.main_root(r["root"]), set()
    sp = w and w["state"].get("spec_path") and Path(w["path"]) / w["state"]["spec_path"]
    try:
        text = sp.read_text("utf-8") if sp and sp.is_file() else fl.extract_block(fx.gh_json("issue", "view", n, "-R", r["repo"], "--json", "body")["body"])
        if text is not None:
            scope = fl.load_spec(text=text)[0].get("scope") or ["**"]
            out = {f for f in tracked if fl.any_match(scope, f)}
    except (ValueError, TypeError, fx.Refused):  # bad TOML or no such issue: no spec
        pass
    pr = next((p for p in r["prs"] if p["state"] == "OPEN" and fl.parse_issue(r["cfg"]["branch"], p["headRefName"]) == str(n)), None)
    if w and w["state"].get("branch"):
        out |= set((fl.git(main, "diff", "--name-only", f"origin/HEAD...{w['state']['branch']}") or "").split())
    elif pr:
        out |= set(fx.run(["gh", "pr", "diff", pr["number"], "-R", r["repo"], "--name-only"]).split())
    return out

def open_issues(r):  # issue numbers with an open factory PR, an unmerged worktree, or a queue entry
    done = {p["url"] for p in r["prs"] if p["state"] != "OPEN"}
    out = {int(i) for i, w in r["wts"].items() if w["state"].get("pr") not in done}
    out |= {int(i) for p in r["prs"] if p["state"] == "OPEN" and (i := fl.parse_issue(r["cfg"]["branch"], p["headRefName"]))}
    return out | {int(e["issue"]) for e in load_queue(r)}

def overlap(r, n):  # -> (m, file) for the earliest open factory issue below n sharing a file with n, or None
    if not (earlier := sorted(m for m in open_issues(r) if m < int(n))):
        return None
    tracked = set((fl.git(fx.main_root(r["root"]), "ls-tree", "-r", "--name-only", "origin/HEAD") or "").split())
    mine = files_of(r, n, tracked)
    return next(((m, min(c)) for m in earlier if (c := mine & files_of(r, m, tracked))), None) if mine else None

def why_wait(r, n, k=None):
    if (k := running(r) if k is None else k) >= (cap := r["cfg"]["authority"]["max_parallel_sessions"]):
        return f"{k} sessions running (max_parallel_sessions = {cap})"
    return f"waits for #{hit[0]} (overlap: {hit[1]})" if (hit := overlap(r, n)) else None

def start(ctx, n, force):
    """fx shape's gate: -> True to launch now; else queue n (queue.json) and print why. --force skips both checks."""
    r = fx.entry(ctx)
    if force or not (why := why_wait(r, n)):
        return True
    q = load_queue(r)
    if not (e := next((x for x in q if str(x["issue"]) == str(n)), None)):  # queued again: keeps its place
        q.append(e := {"issue": str(n), "phase": "shape", "queued_at": fl.now(), "force": False})
    e["reason"] = why
    save_queue(r, q)
    print(f"queued: {why}\nNext: fx advance (or fx watch) starts it when it can")
    return False

def start_queued(r, acts):  # queue order; closed issues drop out; a refused start keeps its entry and says why
    if not (q := load_queue(r)):
        return
    k = running(r)
    for e in list(q):
        iss = fx.gh_json("issue", "view", e["issue"], "-R", r["repo"], "--json", "state")
        if iss["state"] != "OPEN":
            q.remove(e)
        elif not (why := why_wait(r, e["issue"], k)):
            try:
                fx.cmd_shape(argparse.Namespace(ref=fx.ref_of(r, e["issue"]), force=True))
                q.remove(e)
                save_queue(r, q)  # at once: a rerun must never start it twice
                k, acts["started"] = k + 1, acts["started"] + 1
            except fx.Refused as err:
                e["reason"] = f"start refused: {str(err).splitlines()[0]}"
        else:
            e["reason"] = why
    save_queue(r, q)
    acts["queued"] += len(q)

def clean_merged(r):  # bare fx's old step: clean merged worktrees with a clean tree; dirty ones stay listed
    merged = {p["url"] for p in r["prs"] if p["state"] == "MERGED"}
    for i, w in list(r["wts"].items()):
        if w["state"].get("pr") in merged and fl.git(w["path"], "status", "--porcelain") == "":
            try:
                fx.clean(fl.repo_ctx(w["path"]), i, w["state"]["pr"])
                del r["wts"][i]
            except fx.Refused as e:
                print(f"fx: could not clean {fx.ref_of(r, i)}: {e}", file=sys.stderr)

def repair(r, acts):
    """A PR with factory:conflict, or red after a base update: merge origin/HEAD in its worktree, at most max_rebuilds
    times per base. A clean merge ships; conflicts or red checks get one build session. Local only (not on Actions)."""
    au, main, k, fetched = r["cfg"]["authority"], fx.main_root(r["root"]), None, False
    for i, w in r["wts"].items():
        p, st, path = next((p for p in r["prs"] if p["state"] == "OPEN" and p["url"] == w["state"].get("pr")), None), w["state"], Path(w["path"])
        conflict, red = p and CONFLICT in {lb["name"] for lb in p["labels"]}, p and r.get("red", {}).get(p["url"])
        if not (conflict or red) or os.environ.get("FACTORY_NEXT"):
            continue
        if not fetched:
            fetched = fx.run(["git", "fetch", "origin"], main) is not None
        b = st.get("branch")
        updated = bool(red) and fl.git(path, "rev-parse", "HEAD") != fl.git(path, "rev-parse", f"origin/{b}") \
            and fl.git(path, "merge-base", "--is-ancestor", "HEAD", f"origin/{b}") is not None  # someone else pushed: the merger
        if not (conflict or updated):
            continue
        base, rb, ctx = fl.git(main, "rev-parse", "origin/HEAD"), dict(st.get("rebuilds") or {}), fl.repo_ctx(path)
        if rb.get(base, 0) >= au["max_rebuilds"]:
            continue  # the Blocker stays the owner's: `conflict: fx build <n>`
        if fl.git(path, "status", "--porcelain", "-uno"):
            fl.save_state(ctx, conflict_dirty=str(path))
            continue
        if (k := running(r) if k is None else k) >= au["max_parallel_sessions"]:
            print(f"fx advance: repair of {fx.ref_of(r, i)} waits: {k} sessions running")
            continue
        if updated:
            fl.git(path, "merge", "--ff-only", f"origin/{b}")
        clean = fl.git(path, "merge", "--no-edit", "origin/HEAD") is not None
        fl.save_state(ctx, rebuilds=rb | {base: rb.get(base, 0) + 1}, conflict_dirty=None, repair=conflict)
        acts["repaired"] += 1
        if clean and not red:
            try:
                fx.cmd_ship(argparse.Namespace(id=fx.ref_of(r, i)))
            except fx.Refused as e:
                print(f"fx advance: shipping the merge of {fx.ref_of(r, i)} failed: {e}", file=sys.stderr)
            continue
        files = ", ".join((fl.git(path, "diff", "--name-only", "--diff-filter=U") or "").split()) or "none"
        fl.save_state(ctx, phase="build", stop={})  # H4 caps the repair session
        fx.launch(fl.repo_ctx(path), f"Resolve the merge with `{fl.git(main, 'rev-parse', '--abbrev-ref', 'origin/HEAD')}` (conflicted"
                  f" files: {files}; failing checks: {', '.join(map(str, red or [])) or 'none'}). Keep the spec and the locked"
                  " acceptance tests unchanged. Then run `fx ship`.", "build")
        k += 1

def advance(cwd="."):
    """One idempotent pass per repo: clean, repair, slices, queued starts. -> counts, or None if another pass holds
    the machine lock (watch plus bare fx)."""
    (d := fl.home() / "locks").mkdir(parents=True, exist_ok=True)
    if (fd := fl._try_lock(d / "advance.lock")) is None:  # noqa: SLF001 (the verify-slot lock)
        print("fx advance: another fx advance is running; skipped this pass")
        return None
    try:
        acts = {"started": 0, "queued": 0, "repaired": 0}
        for r in fx.collect(cwd, more=True):
            clean_merged(r)
            repair(r, acts)
            start_queued(r, acts)
        return acts
    finally:
        fl._lk(fd, False)  # noqa: SLF001
        os.close(fd)

def enrich(r):
    """For collect(): queue.json, and the open factory PRs' queue positions, red checks (C2) and merge state."""
    r["queued"] = load_queue(r)
    if not r["repo"]:
        return
    got = fx.gh_json("pr", "list", "-R", r["repo"], "--state", "open", "--json",
                     "number,url,headRefName,body,isDraft,mergeStateStatus,statusCheckRollup") or []
    prs = [p | {"issue": fx.gates.issue_of(p) or int(i)} for p in got
           if not p.get("isDraft") and (i := fl.parse_issue(r["cfg"]["branch"], p["headRefName"]))]
    bodies = {p["issue"]: (fx.gh_json("issue", "view", p["issue"], "-R", r["repo"], "--json", "body") or {}).get("body")
              for p in prs} if len(prs) > 1 else {}
    order, cycle = fl.queue_order(prs, bodies)
    if cycle:
        print(f"fx: dependency cycle: {', '.join(f'#{n}' for n in cycle)} (ordered by number)", file=sys.stderr)
    r["queue_pos"] = {p["url"]: k for k, p in enumerate(order, 1)}
    r["merge_state"] = {p["url"]: p.get("mergeStateStatus") for p in prs}
    r["red"] = {p["url"]: [c.get("name") or c.get("context") for c in p.get("statusCheckRollup") or []
                           if (c.get("conclusion") or c.get("state") or "").upper() in RED] for p in prs}

def pr_line(r, p, st, ref):
    """bare fx's line for an open factory PR: conflict, CI red (C2), behind, merge queue position, else review/merge."""
    url, labels = p["url"], {lb["name"] for lb in p["labels"]}
    if CONFLICT in labels:  # no local worktree (GitHub, another machine) or out of rebuilds: the Blocker is the owner's
        if dirty := st.get("conflict_dirty"):
            return f"conflict: commit or stash in {dirty}"
        spent = not st or max([0, *(st.get("rebuilds") or {}).values()]) >= r["cfg"]["authority"]["max_rebuilds"]
        return f"conflict: fx build {ref}" if spent else f"conflict: fx advance repairs {ref}"
    if red := r.get("red", {}).get(url):
        return f"CI red: fx build {ref} ({', '.join(map(str, red))})"
    if r.get("merge_state", {}).get(url) == "BEHIND" and not r["cfg"]["authority"]["update_branches"]:
        return f"behind: update the branch: {url}"
    return f"merge queue: {url} (position {k})" if (k := r.get("queue_pos", {}).get(url)) else f"review/merge: {url}"

def cmd_advance(a):
    acts = advance()
    print("fx advance: " + (", ".join(f"{k} {v}" for k, v in acts.items()) if acts else "skipped"))

def cmd_watch(a):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", a.every.strip())
    every = float(m[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[m[2]] if m else fx.refuse(f"bad --every {a.every!r}", "use e.g. 5m, 90s or 1h")
    try:
        while True:
            try:
                acts = advance()
                w = len(fx.waiting(fx.collect())) if acts else 0
                print(time.strftime("%H:%M ") + (", ".join(f"{k} {v}" for k, v in acts.items()) + f", waiting {w}" if acts else "skipped"), flush=True)
            except Exception as e:  # noqa: BLE001 (a failing pass never stops the loop)
                print(time.strftime("%H:%M ") + f"pass failed: {type(e).__name__}: {e}", flush=True)
            time.sleep(every)
    except KeyboardInterrupt:
        return 0
