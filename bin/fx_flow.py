"""fx_flow: the queue, parallel sessions, conflict repair and slices behind `fx advance` (spec: merge order, parallel
sessions, long-horizon slices; D30). Every step is safe to rerun: state is in queue.json, state.json and marker comments."""
import argparse, contextlib, json, os, re, shutil, subprocess, sys, time
from pathlib import Path

import factory_lib as fl

class _Fx:  # bin/fx's live globals (fx sets `g`), so a test's mock.patch.object(fx, "run") reaches this module too
    g: dict = {}

    def __getattr__(self, k):
        return self.g[k]

fx = _Fx()
DONE = {"finished", "stopped", "exited", "done", "completed"}
RED = {"FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE", "CANCELLED", "ACTION_REQUIRED", "STALE"}  # as the merger
CONFLICT, LOCK_WAIT = "factory:conflict", 120

@contextlib.contextmanager
def lock(nxt=None):
    """The machine lock every start, filing and pass holds (spec: two fx processes). A command (nxt) waits for it, then
    refuses; a pass gets False at once if another process holds it."""
    (d := fl.home() / "locks").mkdir(parents=True, exist_ok=True)
    end = time.monotonic() + (LOCK_WAIT if nxt else 0)
    while (fd := fl._try_lock(d / "advance.lock")) is None and time.monotonic() < end:  # noqa: SLF001 (the verify-slot lock)
        time.sleep(0.2)
    if fd is None and nxt:
        fx.refuse("another fx advance is running", nxt)
    try:
        yield fd is not None
    finally:
        if fd is not None:
            fl._lk(fd, False)  # noqa: SLF001
            os.close(fd)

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
    """The issues whose worktree has a live session (stored ids in `claude agents --json`), else those mid shape or build."""
    if not any(w["state"].get("sessions") for w in r["wts"].values()):
        return set()
    try:
        out = subprocess.run([shutil.which("claude") or "claude", "agents", "--json"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=60).stdout
        live = {s for a in json.loads(out[out.index("["):]) if str(a.get("state") or a.get("status")).lower() not in DONE
                for s in (a.get("id"), a["sessionId"])}  # --bg prints the short id; a done session stays listed, status idle
        return {i for i, w in r["wts"].items() if live & set(w["state"].get("sessions", []))}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):  # a preview schema
        return {i for i, w in r["wts"].items() if w["state"].get("phase") in ("shape", "build") and w["state"].get("ship") != "ok"}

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

def holds(r, m):  # closed, or a sliced parent whose worktree was kept: holds nothing
    iss = fx.gh_json("issue", "view", m, "-R", r["repo"], "--json", "state,labels") or {}
    return iss.get("state") != "CLOSED" and "factory:parent" not in {x["name"] for x in iss.get("labels") or []}

def overlap(r, n):  # -> (m, file) for the earliest open factory issue below n sharing a file with n, or None
    if not (earlier := sorted(m for m in open_issues(r) if m < int(n))):
        return None
    tracked = set((fl.git(fx.main_root(r["root"]), "ls-tree", "-r", "--name-only", "origin/HEAD") or "").split())
    mine = files_of(r, n, tracked)
    for m in earlier if mine else []:
        if (both := mine & files_of(r, m, tracked)) and holds(r, m):
            return m, min(both)
    return None

def why_wait(r, n, k=None):
    if (k := len(running(r)) if k is None else k) >= (cap := r["cfg"]["authority"]["max_parallel_sessions"]):
        return f"{k} sessions running (max_parallel_sessions = {cap})"
    return f"waits for #{hit[0]} (overlap: {hit[1]})" if (hit := overlap(r, n)) else None

def start(ctx, n, force):
    """fx shape's gate: -> True to launch now; else queue n (queue.json) and print why. --force skips both checks."""
    if force or os.environ.get("FACTORY_NEXT"):  # on Actions nothing would ever start a queued issue
        return True
    r = fx.entry(ctx)
    if str(n) in r["wts"] or not (why := why_wait(r, n)):  # a rerun on its own worktree resumes it
        return True
    q = load_queue(r)
    if not (e := next((x for x in q if str(x["issue"]) == str(n)), None)):  # queued again: keeps its place
        q.append(e := {"issue": str(n), "phase": "shape", "queued_at": fl.now(), "force": False})
    e["reason"] = why
    save_queue(r, q)
    print(f"queued: {why}\nNext: fx advance (or fx watch) starts it when it can")
    return False

def is_open(r, n):
    return fx.gh_json("issue", "view", n, "-R", r["repo"], "--json", "state")["state"] == "OPEN"

def has_pr(r, n):  # an open PR for issue n, from here or from another machine
    return any(p["state"] == "OPEN" and fl.parse_issue(r["cfg"]["branch"], p["headRefName"]) == str(n) for p in r["prs"])

def start_queued(r, acts):  # queue order; closed issues drop out; a refused start keeps its entry and says why
    if not (q := load_queue(r)):
        return
    k = len(running(r))
    for e in list(q):
        n = str(e["issue"])
        # started already (fx shape --force): it has a session. A worktree alone is a start whose setup or launch failed.
        started = (r["wts"].get(n) or {"state": {}})["state"].get("sessions") or has_pr(r, n)
        if started or not is_open(r, n) or e.get("parent") and not is_open(r, e["parent"]):
            q.remove(e)
        elif not (why := why_wait(r, e["issue"], k)):
            try:
                fx.shape(argparse.Namespace(ref=fx.ref_of(r, e["issue"]), force=True))
                q.remove(e)
                save_queue(r, q)  # at once: a rerun must never start it twice
                r["wts"] = fx.entry(r)["wts"]  # so the next entry's overlap check sees this one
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
    au, main, k = r["cfg"]["authority"], fx.main_root(r["root"]), None
    for i, w in r["wts"].items():
        p, st, path = next((p for p in r["prs"] if p["state"] == "OPEN" and p["url"] == w["state"].get("pr")), None), w["state"], Path(w["path"])
        conflict, red = p and CONFLICT in {lb["name"] for lb in p["labels"]}, p and r.get("red", {}).get(p["url"])
        if not (conflict or red):
            continue
        b = st.get("branch")
        head = fl.git(path, "rev-parse", "HEAD")
        behind = head != fl.git(path, "rev-parse", f"origin/{b}") \
            and fl.git(path, "merge-base", "--is-ancestor", "HEAD", f"origin/{b}") is not None  # someone else pushed: the merger
        if not (conflict or red and behind):
            continue
        base, rb, ctx = fl.git(main, "rev-parse", "origin/HEAD"), dict(st.get("rebuilds") or {}), fl.repo_ctx(path)
        if rb.get(base, 0) >= au["max_rebuilds"]:
            fl.save_state(ctx, conflict_dirty=None)
            continue  # the Blocker stays the owner's: `conflict: fx build <n>`
        k = running(r) if k is None else k
        if i in k or len(k) >= au["max_parallel_sessions"]:  # before the dirty check: a live session may be editing
            why = "its session is running" if i in k else f"{len(k)} sessions running"
            print(f"fx advance: repair of {fx.ref_of(r, i)} waits: {why}")
            continue
        if fl.git(path, "status", "--porcelain", "-uno"):
            fl.save_state(ctx, conflict_dirty=str(path))
            continue
        fl.git(path, "merge", "--ff-only", f"origin/{b}")  # the App's update, or the push below is rejected
        clean = fl.git(path, "merge", "--no-edit", "origin/HEAD") is not None
        spent = rb | {base: rb.get(base, 0) + 1}
        if clean and not red:
            try:
                fx.cmd_ship(argparse.Namespace(id=fx.ref_of(r, i), advance=False))  # this pass goes on
            except fx.Refused as e:
                print(f"fx advance: shipping the merge of {fx.ref_of(r, i)} failed: {e}", file=sys.stderr)
            at = ((fl.load_json(path / ".factory" / "work" / i / "state.json") or {}).get("ship") or "ok").removeprefix("failed:")
            if at in ("ok", "packet", "push"):  # shipped, or nothing a build would fix
                fl.save_state(ctx, rebuilds=spent, conflict_dirty=None)
                acts["repaired"] += 1
                continue
            red, head = at.split(","), None  # red verify: a build session goes on from the merge
        files = ", ".join((fl.git(path, "diff", "--name-only", "--diff-filter=U") or "").split()) or "none"
        fl.save_state(ctx, phase="build", ship=None, conflict_dirty=None,
                      stop={"blocker_consumed": (st.get("stop") or {}).get("blocker_consumed")})  # as fx build
        prompt = (f"Resolve the merge with `{fl.git(main, 'rev-parse', '--abbrev-ref', 'origin/HEAD')}` (conflicted"
                  f" files: {files}; failing checks: {', '.join(map(str, red or [])) or 'none'}). Keep the spec and the locked"
                  " acceptance tests unchanged. Then run `fx ship`.")
        try:
            fx.launch(fl.repo_ctx(path), prompt, "build")
        except fx.Refused as e:  # no session: undo the merge, so the next pass tries again
            print(f"fx advance: repair of {fx.ref_of(r, i)} did not start: {e}", file=sys.stderr)
            fl.git(path, "merge", "--abort")
            if head:
                fl.git(path, "reset", "--keep", head)
            continue
        fl.save_state(ctx, rebuilds=spent)
        acts["repaired"] += 1
        k.add(i)

SLICE, MARK = re.compile(r"^\d+\. \[T([0-3])\] (.+?): (.+)$"), "<!-- factory-slices: "

def slice_list(text):  # the spec's `## Slices` (that exact heading) -> ([(tier, title, done when)], bad lines); no TOML parse,
    parts = re.split(r"^## +(.+?)\s*$", fl.extract_block(t := (text or "").replace("\r\n", "\n")) or t, flags=re.M)  # so a half-written header can't fail a pass
    rows = [ln.strip() for ln in dict(zip(parts[1::2], parts[2::2])).get("Slices", "").splitlines() if ln.strip()]
    return [m.groups() for ln in rows if (m := SLICE.match(ln))], [ln for ln in rows if not SLICE.match(ln)]

def owners(r):
    return {x.lower() for x in (os.environ.get("FACTORY_OWNER") or fx.run(["gh", "api", "user", "--jq", ".login"]),
                                r["cfg"]["authority"]["approver"]) if x}

def parent_state(r, p):
    """-> (marker comment id, marker, asked, answered). Only the owner's marker counts. asked: a Blocker after the
    marker (any, before one exists); answered: an owner comment after the last of them (D28's rule)."""
    cs, who = [json.loads(x) for x in fx.run(["gh", "api", "--paginate", f"repos/{r['repo']}/issues/{p}/comments", "--jq",
               '.[] | [.id, .user.login // "ghost", (.body // "" | gsub("\\r"; ""))] | tojson']).split("\n") if x], owners(r)
    at, cid, m = next(((i, c[0], json.loads(c[2][len(MARK):-4])) for i, c in enumerate(cs)
                       if c[1].lower() in who and c[2].startswith(MARK)), (-1, None, None))
    asks = [i for i, c in enumerate(cs) if i > at and c[2].lstrip().startswith("## Block") and (c[1].lower() in who or c[1].endswith("[bot]"))]
    return cid, m, bool(asks), bool(asks) and any(c[1].lower() in who and not c[2].lstrip().startswith(("## Block", MARK))
                                                  for c in cs[asks[-1] + 1:])

def save_marker(r, p, cid, m):  # the parent's state, in one comment edited in place: any machine can advance it
    body = f"{MARK}{json.dumps(m)} -->"
    if cid:
        fx.run(["gh", "api", f"repos/{r['repo']}/issues/comments/{cid}", "-X", "PATCH", "-f", f"body={body}"])
        return cid
    return json.loads(fx.run(["gh", "api", f"repos/{r['repo']}/issues/{p}/comments", "-f", f"body={body}"]))["id"]

def spec_text(r, n, iss):  # a T2/T3 parent's spec file in its worktree, else the issue body (its factory:spec block)
    w = r["wts"].get(str(n))
    return (Path(w["path"]) / sf).read_text("utf-8") if w and (sf := fx.spec_file(Path(w["path"]), r["cfg"], n)) else iss["body"]

def file_slices(r, p, iss, text):
    """fx slices: file each slice as a sub-issue, recorded in the marker at once (a rerun never files twice); clean the parent."""
    good, bad, au = *slice_list(text), r["cfg"]["authority"]
    if not good and not bad:  # never a parent with no slices: the next advance would close it
        fx.refuse(f"#{p} has no `## Slices` list", f"fx shape {p}")
    why = f"bad slice line: {bad[0]}" if bad else None
    if len(good) > au["max_slices"] and not why:
        why = f"{len(good)} slices > max_slices {au['max_slices']}"
    if why:
        msg = f"## Blocker\n{why}. Fix `## Slices` (one line per slice: `1. [T1] <title>: <done when>`), then reply."
        if msg not in fx.run(["gh", "api", "--paginate", f"repos/{r['repo']}/issues/{p}/comments", "--jq", ".[].body"]):  # once, not every pass
            fx.run(["gh", "issue", "comment", p, "-R", r["repo"], "--body", msg])
        fx.refuse(f"#{p}: {why}", f"fix ## Slices, then fx slices {p}")
    cid, m, _, _ = parent_state(r, p)
    m = m or {"slices": [], "n": len(good), "auto": 0, "told": []}
    for lb in ("factory:parent", *sorted({f"tier:T{t}" for t, _, _ in good})):
        fx.run(["gh", "label", "create", lb, "-R", r["repo"], "--force"])
    fx.run(["gh", "api", f"repos/{r['repo']}/issues/{p}/labels", "-f", "labels[]=factory:parent"])  # REST: `gh issue edit` times out
    for k, (t, title, done) in list(enumerate(good[:m["n"]], 1))[len(m["slices"]):]:
        body = f"Parent: #{p}\nSlice {k} of {m['n']}\n" + (f"Depends on #{m['slices'][-1]}\n" if m["slices"] else "") + f"Done when: {done}\n"
        url = fx.run(["gh", "issue", "create", "-R", r["repo"], "--title", f"{iss['title']}: {title}", "--label", f"tier:T{t}", "--body", body])
        m["slices"].append(s := int(url.strip().rsplit("/", 1)[1]))
        cid = save_marker(r, p, cid, m)  # recorded before the link, so a failed link never files it twice
        sid = fx.run(["gh", "api", f"repos/{r['repo']}/issues/{s}", "--jq", ".id"])
        fx.run(["gh", "api", f"repos/{r['repo']}/issues/{p}/sub_issues", "-X", "POST", "-F", f"sub_issue_id={sid}"])
    print(f"fx slices: #{p} has slices {', '.join(f'#{s}' for s in m['slices'])}" + (
        f"; {len(good) - m['n']} more listed, not filed (the marker wins)" if len(good) > m["n"] else ""))
    if w := r["wts"].pop(str(p), None):  # the parent's shape session and worktree are done
        if fl.git(w["path"], "log", "-1", "--format=%h", "HEAD", "--not", "--remotes") != "":  # also when git can't tell
            print(f"fx slices: kept #{p}'s worktree: it has unpushed commits", file=sys.stderr)
            return
        try:
            fx.clean(fl.repo_ctx(w["path"]), str(p), None)
        except fx.Refused as e:
            print(f"fx slices: could not clean #{p}'s worktree: {e}", file=sys.stderr)

def approvals(r):  # a shape worktree whose spec lists slices: file them once approved after its Blocker (D28, D30)
    for i, w in list(r["wts"].items()):
        iss = w["state"].get("phase") == "shape" and fx.gh_json("issue", "view", i, "-R", r["repo"], "--json", "title,body,labels")
        if not iss or not any(slice_list(text := spec_text(r, i, iss))):
            continue
        _, m, _, answered = parent_state(r, i)
        if m and len(m["slices"]) >= m["n"]:  # all filed (a failed cleanup left the worktree); part filed: approved, resume
            continue
        by = fx.run(["gh", "api", "--paginate", f"repos/{r['repo']}/issues/{i}/events", "--jq", '.[] | select(.event == "labeled"'
                     ' and .label.name == "slices-approved") | .actor.login']).lower().split()
        labelled = "slices-approved" in {x["name"] for x in iss["labels"]} and set(by) & owners(r)
        if m or labelled or (answered and all(int(t) < 2 for t, _, _ in slice_list(text)[0])):
            try:
                file_slices(r, i, iss, text)
            except fx.Refused as e:  # a bad list: its Blocker is on the issue
                print(f"fx advance: {e}", file=sys.stderr)

def chain(r):  # each open factory:parent: its progress, a close when done, else its next slice queued or one stop
    au, q, merged = r["cfg"]["authority"], load_queue(r), {fl.parse_issue(r["cfg"]["branch"], x["headRefName"]): x
                                                           for x in r["prs"] if x["state"] == "MERGED"}
    for par in [x for x in fx.gh_json("api", f"repos/{r['repo']}/issues?labels=factory:parent&state=open&per_page=100") or [] if "pull_request" not in x]:
        p, body = par["number"], (par["body"] or "").replace("\r\n", "\n")
        cid, m, asked, answered = parent_state(r, p)
        if not m or len(m["slices"]) < m["n"]:  # filing stopped part way: approvals resumes it
            continue
        ss = [fx.gh_json("issue", "view", s, "-R", r["repo"], "--json", "number,title,state,labels,body") for s in m["slices"]]
        lines = "\n".join(f"- [{' ' if s['state'] == 'OPEN' else 'x'}] #{s['number']} {s['title']}" for s in ss)
        new = re.sub(r"\s*<!-- factory:progress -->.*<!-- /factory:progress -->", "", body, flags=re.S).rstrip()
        if (new := f"{new}\n\n<!-- factory:progress -->\n{lines}\n<!-- /factory:progress -->") != body.rstrip():
            fx.run(["gh", "api", f"repos/{r['repo']}/issues/{p}", "-X", "PATCH", "-f", f"body={new}"])
        if not (todo := [(k, s) for k, s in enumerate(ss, 1) if s["state"] == "OPEN"]):
            fx.run(["gh", "issue", "comment", p, "-R", r["repo"], "--body", f"## Slices done\n{lines}"])
            fx.run(["gh", "issue", "close", p, "-R", r["repo"], "--reason", "completed"])
            continue
        (k, nxt), n = todo[0], str(todo[0][1]["number"])
        if asked and not answered or n in r["wts"] or has_pr(r, n) or any(str(e["issue"]) == n for e in q):
            continue
        if answered and "cap" in m["told"]:  # the owner replied to `continue?`
            m["auto"], m["told"] = 0, [x for x in m["told"] if x != "cap"]
        rose = [f"slice {j} computed T{t}" for j, s in enumerate(ss, 1)
                if (x := merged.get(str(s["number"]))) and (t := fx.label_tier(x["labels"], 0)) > fx.label_tier(s["labels"], 0)]
        stop = (f"slice {k} is T3: run its interview" if fx.label_tier(nxt["labels"], 1) >= 3 else next((x for x in rose if x not in m["told"]), None)
                or (f"continue? {m['auto']} slices ran unattended" if m["auto"] >= au["max_auto_slices"] else None))
        if stop:
            if (key := "cap" if stop.startswith("continue") else stop) not in m["told"]:
                fx.run(["gh", "issue", "comment", p, "-R", r["repo"], "--body", f"## Blocker\n{stop}. fx advance stopped the slices of #{p}; reply to go on."])
                m["told"].append(key)
                save_marker(r, p, cid, m)
            continue
        if any(is_open(r, d) for d in fl.deps(nxt["body"])):
            continue  # an extra `Depends on` the owner added
        q.append({"issue": n, "phase": "shape", "reason": f"slice {k} of {len(ss)} of #{p}", "queued_at": fl.now(), "force": False, "parent": p})
        save_queue(r, q)
        m["auto"] += 1
        save_marker(r, p, cid, m)

def cmd_slices(a):
    ctx, n, _ = fx.resolve(a.ref)
    with lock(f"rerun fx slices {a.ref}"):  # a pass may be filing the same parent
        r, iss = fx.entry(ctx), fx.gh_json("issue", "view", n, "-R", ctx["repo"], "--json", "title,body,labels")
        file_slices(r, n, iss, spec_text(r, n, iss))
    advance()  # queues and starts slice 1

def advance(cwd="."):
    """One idempotent pass per repo: clean, repair, slices, queued starts. -> counts, or None if another pass holds
    the machine lock (watch plus bare fx)."""
    acts = {"started": 0, "queued": 0, "repaired": 0}
    if os.environ.get("FACTORY_NEXT"):  # GitHub Actions: one issue at a time, in the checkout a build is using
        return acts
    with lock() as ok:
        if not ok:
            print("fx advance: another fx advance is running; skipped this pass")
            return None
        for r in fx.collect(cwd, more=True):
            if r.get("cycle"):  # once per pass (bare fx's status table doesn't repeat it)
                print(f"fx: dependency cycle: {', '.join(f'#{n}' for n in r['cycle'])} (ordered by number)", file=sys.stderr)
            if r["wts"] or load_queue(r):  # repair merges origin/HEAD, overlap reads it
                fx.run(["git", "fetch", "origin"], fx.main_root(r["root"]))
            clean_merged(r)
            repair(r, acts)
            approvals(r)
            chain(r)
            start_queued(r, acts)
    return acts

def enrich(r):
    """For collect(): queue.json, and the open factory PRs' queue positions, red checks (C2) and merge state."""
    r["queued"] = load_queue(r)
    if not r["repo"]:
        return
    try:
        got = fx.gh_json("pr", "list", "-R", r["repo"], "--state", "open", "--json",
                         "number,url,headRefName,body,isDraft,isCrossRepository,mergeStateStatus,statusCheckRollup") or []
        prs = [p | {"issue": fx.gates.issue_of(p) or int(i)} for p in got
               if not (p.get("isDraft") or p.get("isCrossRepository")) and (i := fl.parse_issue(r["cfg"]["branch"], p["headRefName"]))]
        bodies = {p["issue"]: (fx.gh_json("issue", "view", p["issue"], "-R", r["repo"], "--json", "body") or {}).get("body")
                  for p in prs} if len(prs) > 1 else {}
    except fx.Refused as e:  # GitHub times this call out about 1 time in 5
        print(f"fx: checks and queue positions are missing: {str(e).splitlines()[0]}", file=sys.stderr)
        return
    order, r["cycle"] = fl.queue_order(prs, bodies)
    r["queue_pos"] = {p["url"]: k for k, p in enumerate(order, 1)}
    r["merge_state"] = {p["url"]: p.get("mergeStateStatus") for p in prs}
    r["red"] = {p["url"]: [c.get("name") or c.get("context") for c in p.get("statusCheckRollup") or []
                           if (c.get("conclusion") or c.get("state") or "").upper() in RED] for p in prs}

def pr_line(r, p, st, ref):
    """bare fx's line for an open factory PR: conflict, CI red (C2), behind, merge queue position, else review/merge."""
    url, labels = p["url"], {lb["name"] for lb in p["labels"]}
    red = r.get("red", {}).get(url)
    if (dirty := st.get("conflict_dirty")) and (CONFLICT in labels or red):  # a repair waits for a clean tree
        return f"conflict: commit or stash in {dirty}"
    if CONFLICT in labels:  # no local worktree (GitHub, another machine) or out of rebuilds: the Blocker is the owner's
        base = fl.git(fx.main_root(r["root"]), "rev-parse", "origin/HEAD")  # per base, as repair counts
        spent = not st or (st.get("rebuilds") or {}).get(base, 0) >= r["cfg"]["authority"]["max_rebuilds"]
        return f"conflict: fx build {ref}" if spent else f"conflict: fx advance repairs {ref}"
    if red:
        return f"CI red: fx build {ref} ({', '.join(map(str, red))})"
    if r.get("merge_state", {}).get(url) == "BEHIND" and not r["cfg"]["authority"]["update_branches"]:
        return f"behind: update the branch: {url}"
    return f"merge queue: {url} (position {k})" if (k := r.get("queue_pos", {}).get(url)) else f"review/merge: {url}"

def cmd_advance(a):
    acts = advance()
    print("fx advance: " + (", ".join(f"{k} {v}" for k, v in acts.items()) if acts else "skipped"))

def cmd_watch(a):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", a.every.strip())
    every = float(m[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[m[2]] if m else 0
    if every < 10:  # 0 would spin
        fx.refuse(f"bad --every {a.every!r}", "use e.g. 5m, 90s or 1h")
    try:
        while True:
            try:
                acts = advance()
                w = len(fx.waiting(fx.collect(more=True))) if acts else 0
                print(time.strftime("%H:%M ") + (", ".join(f"{k} {v}" for k, v in acts.items()) + f", waiting {w}" if acts else "skipped"), flush=True)
            except Exception as e:  # noqa: BLE001 (a failing pass never stops the loop)
                print(time.strftime("%H:%M ") + f"pass failed: {type(e).__name__}: {e}", flush=True)
            time.sleep(every)
    except KeyboardInterrupt:
        return 0
