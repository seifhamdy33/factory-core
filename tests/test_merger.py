import contextlib, io, json, tempfile, unittest, zipfile
from pathlib import Path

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
        f"commits/{HEAD}/status": {"statuses": GREEN_STATUSES if statuses is None else statuses},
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
    r = {"pulls?state=open": prs, "contents/.factory/config.toml": b64(cfg),
         "pulls?state=closed&base=main&sort=updated&direction=desc": [{"number": 29, "merged_at": None},
                                                                     {"number": 30, "merged_at": "2026-11-29T10:00:00Z"}]}
    for p in prs:
        n, h = p["number"], p["head"]["sha"]
        run = {"name": "test", "status": "in_progress", "conclusion": None} if n in pending else \
            {"name": "test", "status": "completed", "conclusion": "failure" if n in red else "success"}
        t = (tiers or {}).get(n, 1)
        r |= {f"compare/main...{h}": {"behind_by": 1 if n in behind else 0}, f"commits/{h}/check-runs": {"check_runs": [run]},
              f"commits/{h}/status": {"statuses": GREEN_STATUSES[:1] + ([] if t is None else [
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

    def test_ClosedEventRunsOnlyTheQueue(self):  # an owner's merge wakes the merger through pull_request_target: closed
        ev = {"action": "closed", "pull_request": {"number": 30, "merged": True}}
        calls, _, _ = self.walk(queue_routes([qpr(22, 8)], behind=(22,)), event=ev)
        self.assertEqual(calls, [("PUT", "pulls/22/update-branch", {"expected_head_sha": "h22"})])

    def test_QueueErrorsNeverFailTheJob(self):
        class Boom(FakeApi):
            def get_all(self, path, key=None, pages=30):
                if path == "pulls?state=open":
                    raise SystemExit("factory gates: GitHub API GET pulls -> 502: b''")
                return super().get_all(path, key, pages)
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stderr(io.StringIO()) as err:
            (Path(d) / "event.json").write_text(json.dumps({"action": "closed", "pull_request": {}}), "utf-8")
            merger.main({"GITHUB_EVENT_PATH": str(Path(d) / "event.json"), "GITHUB_REPOSITORY": "o/r"}, Boom({}), MergeApi())
        self.assertIn("-> 502", err.getvalue())

    def test_UnexpectedQueueDataNeverFailsTheJob(self):  # an API shape the walk didn't expect
        class Odd(FakeApi):
            def get_all(self, path, key=None, pages=30):
                if path == "pulls?state=open":
                    raise KeyError("head")
                return super().get_all(path, key, pages)
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stderr(io.StringIO()) as err:
            (Path(d) / "event.json").write_text(json.dumps({"action": "closed", "pull_request": {}}), "utf-8")
            merger.main({"GITHUB_EVENT_PATH": str(Path(d) / "event.json"), "GITHUB_REPOSITORY": "o/r"}, Odd({}), MergeApi())
        self.assertIn("'head'", err.getvalue())
