import contextlib, io, json, tempfile, unittest, zipfile
from pathlib import Path
from unittest import mock

from tests.helpers import fixture
from tests.test_gates import BASE, HEAD, SPEC, FakeApi, b64
import merger  # noqa: E402

GREEN_STATUSES = [{"context": "factory/integrity", "state": "success"}, {"context": "factory/tier", "state": "success"}]
DOC = {"filename": "docs/guide.md", "status": "modified", "additions": 2, "deletions": 0, "changes": 2,
       "patch": "@@ -1 +1,3 @@\n x\n+a\n+b\n"}
CODE = {"filename": "src/app.py", "status": "modified", "additions": 2, "deletions": 0, "changes": 2,
        "patch": "@@ -1,1 +1,3 @@\n def f(x):\n+    if x:\n+        return 1\n"}
T1_ISSUE = {"labels": [{"name": "tier:T1"}],
            "body": "<!-- factory:spec -->\n" + SPEC.replace("tier = 2", "tier = 1") + "<!-- /factory:spec -->"}
T1 = {"issues/7": T1_ISSUE}


class MergeApi:
    """The merge token's API: records calls; GitHub answers a merge with {"merged": true}."""
    def __init__(self, merged=True):
        self.merged, self.calls = merged, []

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        return (b'{"merged": true}' if self.merged else None), {}

    def writes(self, method):
        return [(p, b) for m, p, b in self.calls if m == method]


def lcov_zip(text, name="lcov.info"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(name, text)
    return buf.getvalue()


def routes(files, cfg="", pr=None, report=None, checks=None, statuses=None, behind=0, extra=None):
    p = fixture("pr.json") | {"state": "open", "labels": [], "body": "Docs.", "user": {"login": "claude[bot]"}} | (pr or {})
    return {
        "pulls/12": p,
        f"contents/.factory/config.toml?ref={BASE}": b64(cfg),
        "pulls/12/files": files,
        f"compare/main...{HEAD}": {"behind_by": behind},
        f"compare/sc1...{HEAD}": fixture("compare_ahead.json"),
        f"commits/{HEAD}/check-runs": {"check_runs": [{"name": "test", "status": "completed", "conclusion": "success"}]
                                       if checks is None else checks},
        f"commits/{HEAD}/status?per_page=100": {"statuses": GREEN_STATUSES if statuses is None else statuses},
        f"actions/runs?head_sha={HEAD}&event=pull_request&status=success": {"workflow_runs": [{"id": 5}]},
        "actions/runs/5/artifacts": {"artifacts": [{"id": 50, "name": "coverage"}] if report is not None else []},
        "actions/artifacts/50/zip": lcov_zip(report or ""),
        f"commits/{HEAD}/pulls": [p],
    } | (extra or {})


class Merger(unittest.TestCase):
    def run_merger(self, r, merge=None):
        api, merge = FakeApi(r), merge or MergeApi()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()) as out:
            (Path(d) / "event.json").write_text(json.dumps({"workflow_run": {"head_sha": HEAD}}), "utf-8")
            merger.main({"GITHUB_EVENT_PATH": str(Path(d) / "event.json"), "GITHUB_REPOSITORY": "o/r"}, api, merge)
        self.assertEqual(api.calls, [])  # the read token writes nothing
        return merge.writes("PUT"), out.getvalue()

    def test_T0Merges(self):  # Phase 2 red-team (e): a genuine T0 PR merges with no human action
        merged, out = self.run_merger(routes([DOC]))
        self.assertEqual(merged, [("pulls/12/merge", {"merge_method": "squash", "sha": HEAD})])
        self.assertIn("#12 merging: T0 <= auto_merge_ceiling T0: computed T0: docs only, 2 lines; changed-line coverage 0/0", out)

    def test_T1NeedsCeilingAndCoverage(self):  # G1 before any auto-merge; red-team (h) end to end
        body = {"body": "Closes #7"}
        merged, out = self.run_merger(routes([CODE], pr=body, report="SF:src/app.py\nDA:2,1\nDA:3,1\n", extra=T1))
        self.assertEqual(merged, [])  # the default ceiling is T0
        self.assertIn("T1 > auto_merge_ceiling T0", out)
        cfg = "[authority]\nauto_merge_ceiling = 1\n[mutation]\nscore = 72\n"
        merged, out = self.run_merger(routes([CODE], cfg, pr=body, report="SF:src/app.py\nDA:2,1\nDA:3,1\n", extra=T1))
        self.assertEqual(len(merged), 1, out)
        merged, out = self.run_merger(routes([CODE], cfg, pr=body, report="SF:src/app.py\nDA:2,1\nDA:3,0\n", extra=T1))
        self.assertEqual(merged, [])
        self.assertIn("T2 > auto_merge_ceiling T1: computed T2: changed-line coverage 1/2: below 80%", out)
        merged, out = self.run_merger(routes([CODE], cfg, pr=body, extra=T1))
        self.assertIn("no changed-line coverage: no `coverage` artifact holding lcov.info", out)

    def test_RecomputesWithItsOwnCopy(self):  # red-team (d): a green factory/tier from the PR's run counts for nothing
        gate = {"filename": ".github/workflows/factory.yml", "status": "modified", "additions": 1, "deletions": 1,
                "changes": 2, "patch": "@@ -1 +1 @@\n-a\n+b\n"}
        merged, out = self.run_merger(routes([DOC, gate], "[authority]\nauto_merge_ceiling = 1\n[mutation]\nscore = 72\n"))
        self.assertEqual(merged, [])
        self.assertIn("T3 > auto_merge_ceiling T1: computed T3: gate file .github/workflows/factory.yml", out)

    def test_MutationScoreCapsTheCeiling(self):  # D26: >= 60 T1, 40-59 T0, < 40 none, no score T0
        for score, want in (("", "T1 > auto_merge_ceiling T0 (no mutation score recorded)"),
                            ("score = 45\n", "T1 > auto_merge_ceiling T0 (capped by the mutation score)"),
                            ("score = 59.9\n", "T1 > auto_merge_ceiling T0 (capped by the mutation score)"),
                            ("score = 60\n", "merging: T1 <= auto_merge_ceiling T1")):
            with self.subTest(score=score):
                cfg = f"[authority]\nauto_merge_ceiling = 1\n[mutation]\n{score}"
                _, out = self.run_merger(routes([CODE], cfg, pr={"body": "Closes #7"}, extra=T1,
                                                report="SF:src/app.py\nDA:2,1\nDA:3,1\n"))
                self.assertIn(want, out)
        merged, out = self.run_merger(routes([DOC], "[mutation]\nscore = 39\n"))
        self.assertEqual(merged, [])
        self.assertIn("T0 > no auto-merge (mutation score below 40%)", out)
        self.assertIn("merging: T0 <= auto_merge_ceiling T0", self.run_merger(routes([DOC], "[mutation]\nscore = 40\n"))[1])
        _, out = self.run_merger(routes([CODE], "[mutation]\nscore = 90\n", pr={"body": "Closes #7"}, extra=T1,
                                        report="SF:src/app.py\nDA:2,1\nDA:3,1\n"))
        self.assertIn("T1 > auto_merge_ceiling T0: computed T1", out)  # a score never raises the ceiling
        for bad in ("mutation = 60\n", "[mutation]\nscore = true\n"):  # malformed: T0, never a crash
            with self.subTest(bad=bad):
                self.assertIn("T0 <= auto_merge_ceiling T0", self.run_merger(routes([DOC], bad))[1])

    def test_HeadConfigIgnored(self):  # main's ceiling, never the PR's: no base config means the core default T0
        r = routes([CODE], pr={"body": "Closes #7"}, report="SF:src/app.py\nDA:2,1\nDA:3,1\n",
               extra=T1 | {f"contents/.factory/config.toml?ref={HEAD}": b64("[authority]\nauto_merge_ceiling = 1\n[mutation]\nscore = 72\n")})
        del r[f"contents/.factory/config.toml?ref={BASE}"]
        merged, out = self.run_merger(r)
        self.assertEqual(merged, [])
        self.assertIn("T1 > auto_merge_ceiling T0", out)

    def test_HeadScoreIgnored(self):  # base: ceiling 1, score 30; the PR's own config claims 72
        r = routes([CODE], "[authority]\nauto_merge_ceiling = 1\n[mutation]\nscore = 30\n", pr={"body": "Closes #7"},
                   report="SF:src/app.py\nDA:2,1\nDA:3,1\n",
                   extra=T1 | {f"contents/.factory/config.toml?ref={HEAD}": b64("[authority]\nauto_merge_ceiling = 1\n"
                                                                              "[mutation]\nscore = 72\n")})
        merged, out = self.run_merger(r)
        self.assertEqual(merged, [])
        self.assertIn("T1 > no auto-merge (mutation score below 40%)", out)

    def test_AgentMatchIgnoresCase(self):  # logins are case-insensitive, as in G6
        merged, out = self.run_merger(routes([DOC], '[authority]\nagents = ["My-Bot[bot]"]\n', pr={"user": {"login": "my-bot[bot]"}}))
        self.assertIn("merging: T0 <= auto_merge_ceiling T0", out)

    def test_EveryConditionHolds(self):
        rows = [  # (routes overrides, expected reason)
            ({"pr": {"user": {"login": "someone"}}}, "author someone is not an agent identity (o, claude[bot]"),
            ({"pr": {"labels": [{"name": "hold"}]}}, "the `hold` label is on"),
            ({"pr": {"draft": True}}, "not an open, ready PR"),
            ({"behind": 2}, "behind main: update the branch"),
            ({"checks": [{"name": "test", "status": "in_progress", "conclusion": None}]}, "checks not green: test"),
            ({"checks": [{"name": "lint", "status": "completed", "conclusion": "failure"}]}, "checks not green: lint"),
            ({"statuses": GREEN_STATUSES[:1]}, "checks not green: factory/tier (missing)"),
            ({"statuses": [GREEN_STATUSES[0], {"context": "factory/tier", "state": "pending"}]},
             "checks not green: factory/tier"),
            ({"statuses": [GREEN_STATUSES[0], {"context": "factory/tier", "state": "error"}]}, "checks not green: factory/tier"),
            ({"statuses": [GREEN_STATUSES[0], {"context": "factory/tier", "state": "failure"}]}, "checks not green: factory/tier"),
            ({"pr": {"body": "Closes #7"}, "extra": {"issues/7": {"labels": [], "body": "Depends on #5\n"}}},
             "waits for #5 (open dependency)"),  # 404, or moved to another repo: can't be told apart, so not known to be done
            ({"pr": {"body": "Closes #7"}, "extra": {"issues/7": {"labels": [], "body": "Slice 2 of 2\nDepends on #5\n"},
                                                     "issues/5": {"state": "open"}}}, "waits for #5 (open dependency)"),
            ({"pr": {"labels": [{"name": "factory:conflict"}]}}, "the `factory:conflict` label is on"),
            ({"pr": {"body": "", "head": {"sha": HEAD, "ref": "f/7-thing", "repo": {"full_name": "o/r"}}},  # no `Closes`: the branch's issue
              "extra": {"issues/7": {"labels": [], "body": "Depends on #6\n"}, "issues/6": {"state": "open"}}},
             "waits for #6 (open dependency)"),
        ]
        for over, want in rows:
            with self.subTest(want=want):
                merged, out = self.run_merger(routes([DOC], **over))
                self.assertEqual(merged, [])
                self.assertIn(want, out)
        self.assertEqual(len(self.run_merger(routes([DOC], "[authority]\nagents = [\"someone\"]\n",
                                                    pr={"user": {"login": "someone"}}))[0]), 1)
        done = {"issues/7": {"labels": [], "body": "Depends on #5\n"}, "issues/5": {"state": "closed"}}  # closed unmerged: done
        self.assertEqual(len(self.run_merger(routes([DOC], pr={"body": "Closes #7"}, extra=done))[0]), 1)
        fine = [{"name": n, "status": "completed", "conclusion": c} for n, c in (("a", "success"), ("b", "neutral"), ("merge", "skipped"))]
        self.assertEqual(len(self.run_merger(routes([DOC], checks=fine))[0]), 1)
        other = {"issues/7": {"labels": [], "body": ""}, "issues/9": {"labels": [], "body": "Depends on #6\n"}, "issues/6": {"state": "open"}}
        pr = {"body": "Closes #7", "head": {"sha": HEAD, "ref": "f/9-thing", "repo": {"full_name": "o/r"}}}
        self.assertEqual(len(self.run_merger(routes([DOC], pr=pr, extra=other))[0]), 1)  # `Closes` names the issue, not the branch

    def test_WokenByTheGatesRun(self):  # a pull_request_target run: found through the run's pull_requests
        r = routes([DOC], extra={f"commits/{HEAD}/pulls": []})
        api, merge = FakeApi(r), MergeApi()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()):
            ev = {"workflow_run": {"head_sha": BASE, "pull_requests": [{"number": 12}]}}
            (Path(d) / "event.json").write_text(json.dumps(ev), "utf-8")
            merger.main({"GITHUB_EVENT_PATH": str(Path(d) / "event.json"), "GITHUB_REPOSITORY": "o/r"}, api, merge)
        self.assertEqual(merge.writes("PUT"), [("pulls/12/merge", {"merge_method": "squash", "sha": HEAD})])

    def test_RefusedMergeFailsTheJob(self):  # GitHub's 405/409 end a call; a 404 returns nothing: both are failures
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as e:
            self.run_merger(routes([DOC]), MergeApi(merged=False))
        self.assertIn("#12 merge refused or not found", err.getvalue())
        self.assertEqual(str(e.exception), "factory merger: failed for #12")

    def test_NoOpenPr(self):
        self.assertEqual(self.run_merger(routes([DOC], extra={f"commits/{HEAD}/pulls": []})), ([], ""))

    def test_HugeReportRefused(self):
        z = io.BytesIO()
        with zipfile.ZipFile(z, "w") as f:
            f.writestr("lcov.info", "x")
        api = FakeApi(routes([CODE], report="") | {"actions/artifacts/50/zip": z.getvalue()})
        real, merger.MAX_REPORT = merger.MAX_REPORT, 0
        self.addCleanup(setattr, merger, "MAX_REPORT", real)
        cfg = merger.gates.fl.load_cfg_text("")
        self.assertEqual(merger.coverage(api, cfg, {"head": {"sha": HEAD}}), "lcov.info in `coverage` is over 0 MB")


CEIL1 = "[authority]\nauto_merge_ceiling = 1\n[mutation]\nscore = 72\n"
CONFLICT_422 = b'{"message":"merge conflict between base and head","documentation_url":"x"}'


def qpr(n, issue, labels=(), draft=False, repo="o/r", ref=None):
    return {"number": n, "draft": draft, "body": f"Packet.\n\nCloses #{issue}\n", "labels": [{"name": x} for x in labels],
            "state": "open", "user": {"login": "claude[bot]"},
            "head": {"sha": f"h{n}", "ref": ref or f"f/{issue}-thing", "repo": {"full_name": repo}}, "base": {"ref": "main"}}


def queue_routes(prs, cfg=CEIL1, behind=(), pending=(), red=(), tiers=None, bodies=None, states=None):
    """The read API for a queue walk: each PR's compare, check runs and statuses, and the closing issues."""
    r = {"pulls?state=open&sort=created&direction=asc": prs, "contents/.factory/config.toml": b64(cfg),
         "pulls?state=closed&base=main&sort=updated&direction=desc": [{"number": 29, "merged_at": None},
                                                                     {"number": 30, "merged_at": "2026-11-29T10:00:00Z"}]}
    for p in prs:
        n, h = p["number"], p["head"]["sha"]
        run = {"name": "test", "status": "in_progress", "conclusion": None} if n in pending else \
            {"name": "test", "status": "completed", "conclusion": "failure" if n in red else "success"}
        t = (tiers or {}).get(n, 1)
        r |= {f"compare/main...{h}": {"behind_by": 1 if n in behind else 0}, f"commits/{h}/check-runs": {"check_runs": [run]},
              f"commits/{h}/status?per_page=100": {"statuses": GREEN_STATUSES[:1] + ([] if t is None else [
                  {"context": "factory/tier", "state": "success", "description": f"T{t}: computed"}])}}
    for i, body in (bodies or {}).items():
        r[f"issues/{i}"] = {"state": "open", "body": body}
    for i, st in (states or {}).items():
        r[f"issues/{i}"] = r.get(f"issues/{i}", {}) | {"state": st}
    return r


class RefusingMergeApi(MergeApi):
    """update-branch answers with Api's SystemExit for the given paths, as GitHub's 422 does."""
    def __init__(self, refuse):
        super().__init__()
        self.refuse = refuse

    def call(self, method, path, body=None):
        if path in self.refuse:
            self.calls.append((method, path, body))
            raise SystemExit(f"factory gates: GitHub API {method} {path} -> 422: {self.refuse[path]!r}")
        return super().call(method, path, body)


class Queue(unittest.TestCase):
    def walk(self, r, merge=None, event=None):
        api, merge = FakeApi(r), merge or MergeApi()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            (Path(d) / "event.json").write_text(json.dumps(event or {"workflow_run": {"head_sha": "none"}}), "utf-8")
            merger.main({"GITHUB_EVENT_PATH": str(Path(d) / "event.json"), "GITHUB_REPOSITORY": "o/r"}, api, merge)
        self.assertEqual(api.calls, [])  # the read token writes nothing
        return merge.calls, out.getvalue(), err.getvalue()

    def test_WalkUpdatesTheFirstBehindPr(self):
        prs = [qpr(16, 2, ref="feature/not-factory"), qpr(17, 3, labels=["hold"]), qpr(18, 4, repo="fork/r"),
               qpr(19, 5, draft=True), qpr(20, 6), qpr(21, 7), qpr(22, 8), qpr(23, 9)]
        r = queue_routes(prs, behind=(16, 17, 18, 19, 22, 23), pending=(20,), red=(21,), tiers={20: 2})
        calls, out, _ = self.walk(r)  # 20 waits on the owner (T2), 21 is red: both skipped
        self.assertEqual(calls, [("PUT", "pulls/22/update-branch", {"expected_head_sha": "h22"})])  # one per wake
        self.assertIn("factory merger: update-branch #22 onto main", out)

    def test_InFlightStopsTheWalk(self):
        for tiers in ({20: 1}, {20: None}):  # at the ceiling, or the gates haven't posted factory/tier yet
            with self.subTest(tiers=tiers):
                calls, out, _ = self.walk(queue_routes([qpr(20, 6), qpr(22, 8)], behind=(22,), pending=(20,), tiers=tiers))
                self.assertEqual(calls, [])
                self.assertIn("#20 in flight (test", out)

    def test_DependencyFirstAndOpenDependencySkipped(self):
        bodies = {8: "Slice 2 of 2\nDepends on #9\n", 9: "Slice 1 of 2\n"}
        calls, _, _ = self.walk(queue_routes([qpr(22, 8), qpr(25, 9)], behind=(22, 25), bodies=bodies, states={9: "open"}))
        self.assertEqual(calls, [("PUT", "pulls/25/update-branch", {"expected_head_sha": "h25"})])

    def test_TheWalkFollowsTheQueueOrder(self):  # not GitHub's order
        calls, _, _ = self.walk(queue_routes([qpr(24, 10), qpr(22, 8)], behind=(22, 24)))
        self.assertEqual([c[1] for c in calls], ["pulls/22/update-branch"])

    def test_OnlyMergeConflictMeansConflict(self):  # spec: a message containing "merge conflict" counts, nothing else does
        for msg, labels in (("there is a conflict somewhere", 0), ("Merge Conflict between base and head", 1), ("merge conflict", 1)):
            with self.subTest(msg):
                merge = RefusingMergeApi({"pulls/22/update-branch": json.dumps({"message": msg}).encode()})
                self.walk(queue_routes([qpr(22, 8)], behind=(22,)), merge)
                self.assertEqual(len([c for c in merge.calls if c[1] == "issues/22/labels"]), labels)

    def test_NoMergedPrYetOnTheBase(self):
        r = queue_routes([qpr(22, 8)], behind=(22,))
        r["pulls?state=closed&base=main&sort=updated&direction=desc"] = []
        merge = RefusingMergeApi({"pulls/22/update-branch": CONFLICT_422})
        calls, _, _ = self.walk(r, merge)
        self.assertIn(("POST", "issues/8/comments", {"body": "## Blocker\nconflict with main: fx build 8"}), calls)

    def test_CycleLogged(self):
        bodies = {8: "Depends on #9\n", 9: "Depends on #8\n"}
        _, out, _ = self.walk(queue_routes([qpr(22, 8), qpr(25, 9)], bodies=bodies, states={8: "closed", 9: "closed"}))
        self.assertEqual(out.count("dependency cycle: #22, #25 (ordered by number)"), 1)

    def test_ConflictLabelsAndBlocksThenContinues(self):
        merge = RefusingMergeApi({"pulls/22/update-branch": CONFLICT_422,
                                  "pulls/23/update-branch": b'{"message":"expected head sha didn\'t match current head ref."}'})
        calls, out, err = self.walk(queue_routes([qpr(22, 8), qpr(23, 9), qpr(24, 10)], behind=(22, 23, 24)), merge)
        self.assertEqual(calls, [
            ("PUT", "pulls/22/update-branch", {"expected_head_sha": "h22"}),
            ("POST", "issues/22/labels", {"labels": ["factory:conflict"]}),
            ("POST", "issues/8/comments", {"body": "## Blocker\nconflict with main after #30: fx build 8"}),
            ("PUT", "pulls/23/update-branch", {"expected_head_sha": "h23"}),  # the head moved: not a conflict, skipped
            ("PUT", "pulls/24/update-branch", {"expected_head_sha": "h24"})])
        self.assertIn("#22 conflicts with main after #30: labelled factory:conflict, Blocker on #8", out)
        self.assertIn("update-branch #23 failed", err)

    def test_KillSwitchOnlyLogs(self):
        off = CEIL1.replace("[mutation]", "update_branches = false\n[mutation]")
        calls, out, _ = self.walk(queue_routes([qpr(22, 8)], cfg=off, behind=(22,)))
        self.assertEqual(calls, [])
        self.assertIn("would update #22 ([authority] update_branches = false)", out)
        labelled = queue_routes([qpr(21, 7, labels=["factory:conflict"]), qpr(22, 8)], cfg=off, behind=(21, 22))
        self.assertEqual(self.walk(labelled)[0], [])  # nothing is written at all

    def test_ClosedEventRunsOnlyTheQueue(self):  # an owner's merge wakes the merger through pull_request_target: closed
        ev = {"action": "closed", "pull_request": {"number": 30, "merged": True}}
        calls, _, _ = self.walk(queue_routes([qpr(22, 8)], behind=(22,)), event=ev)
        self.assertEqual(calls, [("PUT", "pulls/22/update-branch", {"expected_head_sha": "h22"})])

    def test_QueueErrorsNeverFailTheJob(self):
        class Boom(FakeApi):
            def get_all(self, path, key=None, pages=30):
                if path.startswith("pulls?state=open"):
                    raise SystemExit("factory gates: GitHub API GET pulls -> 502: b''")
                return super().get_all(path, key, pages)
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stderr(io.StringIO()) as err:
            (Path(d) / "event.json").write_text(json.dumps({"action": "closed", "pull_request": {}}), "utf-8")
            merger.main({"GITHUB_EVENT_PATH": str(Path(d) / "event.json"), "GITHUB_REPOSITORY": "o/r"}, Boom({}), MergeApi())
        self.assertIn("-> 502", err.getvalue())

    def test_UnexpectedQueueDataNeverFailsTheJob(self):  # an API shape the walk didn't expect
        class Odd(FakeApi):
            def get_all(self, path, key=None, pages=30):
                if path.startswith("pulls?state=open"):
                    raise KeyError("head")
                return super().get_all(path, key, pages)
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stderr(io.StringIO()) as err:
            (Path(d) / "event.json").write_text(json.dumps({"action": "closed", "pull_request": {}}), "utf-8")
            merger.main({"GITHUB_EVENT_PATH": str(Path(d) / "event.json"), "GITHUB_REPOSITORY": "o/r"}, Odd({}), MergeApi())
        self.assertIn("'head'", err.getvalue())

    def test_OneUnreadablePrDoesNotStopTheWalk(self):
        class Flaky(FakeApi):
            def get(self, path):
                if path.startswith("compare/main...h22"):
                    raise SystemExit(f"factory gates: GitHub API GET {path} -> 502: b''")
                return super().get(path)
        r, merge = queue_routes([qpr(22, 8), qpr(24, 10)], behind=(22, 24)), MergeApi()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stderr(io.StringIO()) as err:
            (Path(d) / "event.json").write_text(json.dumps({"action": "closed", "pull_request": {}}), "utf-8")
            merger.main({"GITHUB_EVENT_PATH": str(Path(d) / "event.json"), "GITHUB_REPOSITORY": "o/r"}, Flaky(r), merge)
        self.assertEqual([c[1] for c in merge.calls], ["pulls/24/update-branch"])
        self.assertIn("#22", err.getvalue())

    def test_ADeletedIssueIsDone(self):  # GitHub answers 410 for it, forever; a 5xx is never "done"
        class Gone(FakeApi):
            code = 410

            def get(self, path):
                if path == "issues/5":
                    raise SystemExit(f"factory gates: GitHub API GET {path} -> {self.code}: b''")
                return super().get(path)
        r = queue_routes([qpr(22, 8), qpr(24, 10)], behind=(22, 24), bodies={8: "Depends on #5\n"})
        self.assertEqual(merger.open_deps(Gone(r), "Depends on #5\n"), [])
        Gone.code = 502
        with self.assertRaises(SystemExit):
            merger.open_deps(Gone(r), "Depends on #5\n")
        with mock.patch.object(FakeApi, "get", side_effect=SystemExit("factory gates: GitHub API GET issues/410 -> 502: b''")), \
                self.assertRaises(SystemExit):
            merger.open_deps(FakeApi(r), "Depends on #410\n")  # issue #410, not a 410
        closing = queue_routes([qpr(22, 5), qpr(24, 10)], behind=(22, 24))  # the closing issue itself was deleted
        Gone.code, merge = 410, MergeApi()
        merger.advance_queue(Gone(closing), merge, merger.gates.fl.load_cfg_text(CEIL1))
        self.assertEqual([c[1] for c in merge.calls], ["pulls/22/update-branch"])

    def test_OnePrsIssueOrBodyNeverStopsTheWalk(self):
        class Flaky(FakeApi):
            def get(self, path):
                if path == "issues/8":
                    raise SystemExit(f"factory gates: GitHub API GET {path} -> 502: b''")
                return super().get(path)
        huge = qpr(22, 8) | {"body": "Closes #" + "9" * 4400}  # Python refuses int() over 4300 digits
        bodies = {8: "Depends on #" + "9" * 4400}
        for name, api in (("the issue can't be read", Flaky(queue_routes([qpr(22, 8), qpr(24, 10)], behind=(22, 24)))),
                          ("a huge Closes", FakeApi(queue_routes([huge, qpr(24, 10)], behind=(22, 24))))):
            with self.subTest(name), contextlib.redirect_stderr(io.StringIO()) as err:
                merge = MergeApi()
                merger.advance_queue(api, merge, merger.gates.fl.load_cfg_text(CEIL1))
                self.assertEqual([c[1] for c in merge.calls], ["pulls/24/update-branch"])
                self.assertIn("#22: ", err.getvalue())
        merge = MergeApi()  # no issue has that number, so it is no dependency
        merger.advance_queue(FakeApi(queue_routes([qpr(22, 8)], behind=(22,), bodies=bodies)), merge, merger.gates.fl.load_cfg_text(CEIL1))
        self.assertEqual([c[1] for c in merge.calls], ["pulls/22/update-branch"])

    def test_ANetworkErrorOnOnePrStillWalksTheQueue(self):  # the job fails for that PR, after the rest was done
        class Net(FakeApi):
            def get(self, path):
                if path == "pulls/22":
                    raise TimeoutError("timed out")
                return super().get(path)
        api, merge = Net(queue_routes([qpr(22, 8), qpr(24, 10)], behind=(24,))), MergeApi()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            (Path(d) / "event.json").write_text(json.dumps({"workflow_run": {"head_sha": "h22", "pull_requests": [{"number": 22}]}}), "utf-8")
            with self.assertRaises(SystemExit) as e:
                merger.main({"GITHUB_EVENT_PATH": str(Path(d) / "event.json"), "GITHUB_REPOSITORY": "o/r"}, api, merge)
        self.assertIn("failed for #22", str(e.exception))
        self.assertEqual([c[1] for c in merge.calls], ["pulls/24/update-branch"])

    def test_TheWalkSkipsWhatCannotMerge(self):  # each of these is behind and first in line; only the PR after it is updated
        nxt = [("PUT", "pulls/24/update-branch", {"expected_head_sha": "h24"})]
        for name, first, kw in (("conflict label", qpr(22, 8, labels=["factory:conflict"]), {}), ("hold", qpr(22, 8, labels=["hold"]), {}),
                                ("open dependency with no PR", qpr(22, 8), {"bodies": {8: "Depends on #5\n"}, "states": {5: "open"}})):
            with self.subTest(name):
                self.assertEqual(self.walk(queue_routes([first, qpr(24, 10)], behind=(22, 24), **kw))[0], nxt)
        first = MergeApi()  # 404: the PR is gone, or the App may not update it
        first.call = lambda m, p, b=None: (first.calls.append((m, p, b)), (None if "/22/" in p else b"{}", {}))[1]
        calls, _, err = self.walk(queue_routes([qpr(22, 8), qpr(24, 10)], behind=(22, 24)), first)
        self.assertEqual(calls[1:], nxt)
        self.assertIn("update-branch #22 failed: not found", err)

    def test_OnlyAPrThatCanStillGoGreenHoldsTheWalk(self):
        def calls(**over):
            kw = {k: over.pop(k) for k in ("cfg", "tiers", "pending", "red") if k in over}
            return [c[1] for c in self.walk(queue_routes([qpr(22, 8), qpr(24, 10)], behind=(24,), **kw) | over)[0]]
        nxt = ["pulls/24/update-branch"]
        running, failed = [{"name": n, "status": s, "conclusion": c} for n, s, c in
                           (("slow", "in_progress", None), ("test", "completed", "failure"))]
        self.assertEqual(calls(pending=(22,)), [])  # in flight
        self.assertEqual(calls(), nxt)  # green, e.g. it waits on an author or coverage condition
        self.assertEqual(calls(**{"commits/h22/check-runs": {"check_runs": [running, failed]}}), nxt)  # already red
        self.assertEqual(calls(pending=(22,), cfg="[authority]\nauto_merge_ceiling = 1\n"), nxt)  # no mutation score: T0 at most
        odd = {"statuses": [GREEN_STATUSES[0], {"context": "factory/tier", "state": "success", "description": "not T2 yet"}]}
        self.assertEqual(calls(pending=(22,), **{"commits/h22/status?per_page=100": odd}), [])  # no leading tier: unknown, so it holds
        self.assertEqual(calls(**{"commits/h22/status?per_page=100": {"statuses": [GREEN_STATUSES[0], {"context": "factory/tier", "state": "error"}]},
                                  "commits/h22/check-runs": {"check_runs": [running]}}), nxt)

    def test_TheWalkReadsThreePagesOfPrs(self):
        seen = []
        class Pages(FakeApi):
            def get_all(self, path, key=None, pages=30):
                seen.append((path, pages))
                return super().get_all(path, key, pages)
        merger.advance_queue(Pages(queue_routes([])), MergeApi(), merger.gates.fl.load_cfg_text(CEIL1))
        self.assertIn(("pulls?state=open&sort=created&direction=asc", 3), seen)  # past the cap, the newest wait
        merger.checks(Pages(queue_routes([qpr(22, 8)])), "h22")
        self.assertIn(("commits/h22/check-runs", 3), seen)

    def test_AFailedLookupStillWalksTheQueue(self):  # every wake moves the queue, whatever the woken run's PRs do
        class Net(FakeApi):
            def get(self, path):
                if path.startswith("commits/h22/pulls"):
                    raise SystemExit("factory gates: GitHub API GET commits/h22/pulls -> 502: b''")
                return super().get(path)
        api, merge = Net(queue_routes([qpr(24, 10)], behind=(24,))), MergeApi()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            (Path(d) / "event.json").write_text(json.dumps({"workflow_run": {"head_sha": "h22"}}), "utf-8")
            with self.assertRaises(SystemExit):
                merger.main({"GITHUB_EVENT_PATH": str(Path(d) / "event.json"), "GITHUB_REPOSITORY": "o/r"}, api, merge)
        self.assertEqual([c[1] for c in merge.calls], ["pulls/24/update-branch"])

    def test_OddPrsInTheWalk(self):
        gone = qpr(22, 8)
        gone["head"]["repo"] = None  # the fork was deleted
        bare = qpr(23, 99, ref="f/9-thing")
        bare["body"] = ""  # no `Closes`: the branch's issue, here one that waits
        r = queue_routes([gone, bare, qpr(24, 10)], behind=(22, 23, 24), bodies={9: "Depends on #5\n"}, states={5: "open"})
        self.assertEqual([c[1] for c in self.walk(r)[0]], ["pulls/24/update-branch"])
        r = queue_routes([qpr(22, 8), qpr(24, 10)], behind=(24,))
        del r["compare/main...h22"]  # 404: e.g. the head is gone; it must not count as up to date and hold the walk
        r["commits/h22/check-runs"]["check_runs"][0] |= {"status": "in_progress"}
        self.assertEqual([c[1] for c in self.walk(r)[0]], ["pulls/24/update-branch"])


class Conflicts(unittest.TestCase):
    """#22 conflicts, #24 is the next in line. GitHub's state is kept across wakes, so each test asserts what is left
    there, not which calls were made. A write can be refused, refused after it was applied (a lost response), or answered
    404/301, which Api returns as (None, headers)."""
    def setUp(self):
        self.labels, self.events, self.comments, self.writes, self.clock, self.base, self.extra = set(), [], [], [], 0, "main", {}

    def now(self):
        self.clock += 1
        return f"2026-11-29T10:{self.clock // 60:02}:{self.clock % 60:02}Z"

    def comment(self, body, kind="Bot"):
        self.comments.append({"created_at": self.now(), "body": body, "user": {"login": "x", "type": kind}})

    def label(self, name="factory:conflict", event="labeled"):
        (self.labels.add if event == "labeled" else self.labels.discard)(name)
        self.events.append({"event": event, "label": {"name": name}, "created_at": self.now()})

    def call(self, method, path, body=None):
        self.writes.append((method, path))
        how = self.faults.get((method, path))
        if how in ("404", "301"):
            return None, {}
        if how in ("502", "net"):
            raise SystemExit(f"factory gates: GitHub API {method} {path} -> 502: b''") if how == "502" else TimeoutError("timed out")
        if path == "pulls/22/update-branch":
            raise SystemExit(f"factory gates: GitHub API {method} {path} -> 422: {CONFLICT_422!r}")
        if path == "issues/22/labels" and method == "POST":
            "factory:conflict" in self.labels or self.label()
        elif path == "issues/8/comments":
            self.comment(body["body"])
        if how == "lost":
            raise TimeoutError("timed out")
        return b"{}", {}

    def wake(self, faults=None):
        self.faults, start = faults or {}, len(self.writes)
        pr = qpr(22, 8, labels=sorted(self.labels), ref="f/9-thing")  # `Closes #8` names the issue, not the branch
        pr["base"]["ref"] = self.base
        r = queue_routes([pr, qpr(24, 10)], behind=(22, 24)) | {f"compare/{merger.q(self.base)}...h22": {"behind_by": 1}}
        r |= {"issues/22/events": self.events, "issues/8/comments": self.comments} | self.extra
        with contextlib.redirect_stdout(io.StringIO()) as self.out, contextlib.redirect_stderr(io.StringIO()) as self.err:
            merger.advance_queue(FakeApi(r), self, merger.gates.fl.load_cfg_text(CEIL1))
        self.assertEqual(self.writes[-1], ("PUT", "pulls/24/update-branch"))  # the walk always goes on
        return self.writes[start:]

    def state(self):
        return "factory:conflict" in self.labels, [c["body"] for c in self.comments]

    LABEL, COMMENT = ("POST", "issues/22/labels"), ("POST", "issues/8/comments")
    WHOLE = (True, ["## Blocker\nconflict with main after #30: fx build 8"])

    def test_LabelThenBlockerThenQuiet(self):
        self.wake()
        self.assertEqual(self.state(), self.WHOLE)
        self.assertEqual(self.wake(), [("PUT", "pulls/24/update-branch")])

    def test_AFailedWriteIsNeverClaimedAndNeverStopsTheWalk(self):
        for write in (self.LABEL, self.COMMENT):
            for how in ("502", "net", "404", "301", "lost"):
                with self.subTest(write=write, how=how):
                    self.setUp()
                    self.wake({write: how})  # wake() asserts that #24 is still updated
                    self.assertNotIn("Blocker on #8", self.out.getvalue())
                    self.assertIn("#22", self.err.getvalue())
                    self.wake()
                    if write == self.LABEL and how != "lost":  # no label yet: the next wake does both
                        self.assertEqual(self.state(), self.WHOLE)
                    else:  # labelled: fx lists `conflict: fx build 8`, with or without the Blocker (the owner's choice, D30)
                        self.assertTrue(self.state()[0])
                        self.assertEqual(self.wake(), [("PUT", "pulls/24/update-branch")])

    def test_ABlockerThatCanNeverBePostedDoesNotLoop(self):
        """Label changes wake the gates, which wake the merger: a retry that changes labels would wake itself forever."""
        for how in ("502", "404"):
            with self.subTest(how):
                self.setUp()
                for _ in range(5):
                    self.wake({self.COMMENT: how})
                self.assertEqual([e["event"] for e in self.events], ["labeled"])
                self.assertEqual([w for w in self.writes if w[0] == "DELETE"], [])

    def test_ASecondConflictIsReportedAgain(self):  # the first was resolved: fx ship took the label off
        self.wake()
        self.label(event="unlabeled")
        self.wake()
        self.assertEqual(self.state(), (True, self.WHOLE[1] * 2))
        self.wake()
        self.assertEqual(len(self.comments), 2)

    def test_AHandAddedLabelWritesNothing(self):
        self.label()
        self.assertEqual(self.wake(), [("PUT", "pulls/24/update-branch")])

    def test_TheBlockerNamesTheLatestMergeOnThatBase(self):  # by merge time, not by number or list order
        self.base = "release/1&x"
        self.extra = {"pulls?state=closed&base=release/1%26x&sort=updated&direction=desc": [
            {"number": 40, "merged_at": "2026-11-29T09:00:00Z"}, {"number": 31, "merged_at": "2026-11-29T11:00:00Z"},
            {"number": 35, "merged_at": "2026-11-29T10:00:00Z"}, {"number": 41, "merged_at": None}]}
        self.wake()
        self.assertEqual(self.state()[1], ["## Blocker\nconflict with release/1&x after #31: fx build 8"])

    def test_OnlyTheConflictLabelsOwnEventCounts(self):  # another label added later doesn't make the Blocker look old
        self.wake()
        self.label("tier:T2")
        self.events.append({"event": "unlabeled", "label": {"name": "factory:conflict"}, "created_at": self.now()})
        self.wake()
        self.assertEqual(self.state(), self.WHOLE)

    def test_TheBranchNameIsEscaped(self):  # it comes from the PR
        self.base = "x<!--y"
        self.wake()
        self.assertNotIn("<!--", self.comments[0]["body"])
