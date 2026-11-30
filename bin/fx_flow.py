"""fx_flow: the merge queue as fx shows it (spec: merge order; D30): red checks (C2), conflicts and queue positions."""
import sys
from urllib.parse import quote

import factory_lib as fl

class _Fx:  # bin/fx's live globals (fx sets `g`), so a test's mock.patch.object(fx, "run") reaches this module too
    g: dict = {}

    def __getattr__(self, k):
        return self.g[k]

fx = _Fx()
RED = {"FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE", "CANCELLED", "ACTION_REQUIRED", "STALE"}  # as the merger
CONFLICT = "factory:conflict"

def ask(what, *args):
    """A gh read that only informs the owner: one that fails is reported, and costs no more than its own line."""
    try:
        return fx.gh_json(*args)
    except (fx.Refused, ValueError) as e:  # ValueError: not JSON
        print(f"fx: {what} unknown: {str(e).splitlines()[0]}", file=sys.stderr)
        return None

def enrich(r):
    """Add to a collect() entry: every open PR (gh lists 30 unless told), the factory PRs' queue positions, red checks and
    whether they are behind. One small call per factory PR: the same data in one list call times out about 1 time in 5."""
    if not r["repo"]:
        return
    repo = ("-R", r["repo"])
    opened = ask("merge queue", "pr", "list", *repo, "--state", "open", "--limit", "1000", "--json", f"{fx.PR_FIELDS},body,isDraft")
    if opened is None:
        return
    opened = [p for p in opened if not p.get("isCrossRepository")]  # a fork's PR is not a factory PR
    r["prs"] = opened + [p for p in r["prs"] if p["state"] != "OPEN"]
    prs = []
    for p in opened:
        if not p.get("isDraft") and (i := fl.parse_issue(r["cfg"]["branch"], p["headRefName"])):
            try:
                prs.append(p | {"issue": fx.gates.issue_of(p) or int(i)})
            except ValueError as e:  # a number too long to be one
                print(f"fx: #{p['number']}: {e}", file=sys.stderr)
    bodies = {p["issue"]: (ask(f"#{p['issue']}'s dependencies", "issue", "view", p["issue"], *repo, "--json", "body") or {}).get("body")
              for p in prs} if len(prs) > 1 else {}
    order, cycle = fl.queue_order(prs, bodies)
    if cycle:
        print(f"fx: dependency cycle: {', '.join(f'#{n}' for n in cycle)} (ordered by number)", file=sys.stderr)
    for k, p in enumerate(order, 1):
        got = ask(f"checks of #{p['number']}", "pr", "view", p["number"], *repo, "--json", "baseRefName,headRefOid,statusCheckRollup") or {}
        red = [c.get("name") or c.get("context") for c in got.get("statusCheckRollup") or []
               if (c.get("conclusion") or c.get("state") or "").upper() in RED]
        behind = None  # only the kill switch asks; GitHub's own mergeStateStatus says BEHIND only with branch protection (D25)
        if got and not r["cfg"]["authority"]["update_branches"]:
            cmp = f"repos/{r['repo']}/compare/{quote(got['baseRefName'], safe='')}...{got['headRefOid']}"
            behind = (ask(f"base of #{p['number']}", "api", cmp) or {}).get("behind_by")
        r.setdefault("flow", {})[p["url"]] = {"pos": k, "red": red, "behind": behind}

def pr_line(r, p, ref, expected=frozenset()):  # expected: red for a reason the owner already sees
    """bare fx's line for an open factory PR: a conflict, red CI (C2), behind, its place in the queue, else review/merge."""
    url, f = p["url"], r.get("flow", {}).get(p["url"])
    if CONFLICT in {lb["name"] for lb in p["labels"]}:
        return f"conflict: fx build {ref}"
    if not f:  # a draft, or the queue is unknown
        return f"review/merge: {url}"
    if red := [c for c in f["red"] if c not in expected]:
        return f"CI red: fx build {ref} ({', '.join(map(str, red))})"
    if f["behind"]:
        return f"behind: update the branch: {url}"
    return f"merge queue: {url} (position {f['pos']})"
