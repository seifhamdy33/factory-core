"""bin/fx_flow.py (D30): the parallel cap and queue, overlap, fx advance, the waiting lines, repair and slices."""
import contextlib, json, os, re
from pathlib import Path
from unittest import mock

from tests.helpers import FactoryTest, fl, git, write
from tests import test_fx as tfx
from tests.test_fx import FakeRun, fx, pr, repo_entry

flow = fx.flow
BLOCK = "Intro.\n<!-- factory:spec -->\n+++\nid = {n}\ntier = 1\nscope = {scope}\n+++\n## Goal\nx\n<!-- /factory:spec -->\n"


def issue(n, scope=None, state="OPEN", **kw):  # `gh issue view <n>` as the owner filed it
    body = BLOCK.format(n=n, scope=json.dumps(scope)) if scope is not None else "No spec yet."
    return {"title": f"Thing {n}", "labels": [{"name": "tier:T1"}], "author": {"login": "owner"}, "body": body,
            "state": state, **kw}


def agents(*pairs):  # [(stored id, status)] as `claude agents --json` really lists them (2.1.332): fx stores the short id,
    # `sessionId` is the full one, and a finished session stays listed as status idle, state done
    live = {"busy": ("busy", "working"), "idle": ("idle", "working")}  # idle but unfinished: still running
    return json.dumps([{"id": s, "sessionId": f"{s}-53b1-4204-a560-bb9e1b1af7b1", "kind": "background"}
                       | dict(zip(("status", "state"), live.get(st, ("idle", "done")))) for s, st in pairs])


class FlowTest(FactoryTest):
    main_repo, fx_in, remote_head, OK = tfx.Flows.main_repo, tfx.Flows.fx_in, tfx.Flows.remote_head, tfx.Flows.OK

    def setup_main(self, cfg='project = "demo"\n'):
        main = self.main_repo(cfg=cfg)
        write(main / "textkit" / "words.py", "def words(t):\n    return t.split()\n")
        write(main / "README.md", "# demo\n")
        git(main, "add", "-A")
        git(main, "commit", "-q", "-m", "code")
        self.remote_head(main)
        self.main = main
        return main

    def add_wt(self, n, changes=None, **state):  # a worktree on f/<n>-thing as fx shape leaves it, with committed changes
        wt = self.tmp / "wts" / f"{n}-thing"
        git(self.main, "worktree", "add", "-q", "-b", f"f/{n}-thing", str(wt), "origin/HEAD")
        for rel, text in (changes or {}).items():
            write(wt / rel, text)
        if changes:
            git(wt, "add", "-A")
            git(wt, "commit", "-q", "-m", "work")
        fl.save_state(fl.repo_ctx(wt), issue=str(n), branch=f"f/{n}-thing", **({"phase": "build", "tier": 1} | state))
        return wt

    def claude(self, listing):
        """Patch subprocess.run for `claude agents --json` only; git and the rest run for real."""
        real = fx.subprocess.run
        def run(cmd, *a, **k):
            if "claude" in Path(cmd[0]).name.lower() and cmd[1:] == ["agents", "--json"]:
                return mock.Mock(returncode=0, stdout=listing, stderr="")
            return real(cmd, *a, **k)
        return mock.patch.object(flow.subprocess, "run", run)

    def queue(self):
        return fl.load_json(self.main / ".factory" / "work" / "queue.json", [])


class Queue(FlowTest):
    def test_CapQueuesAndForceBypasses(self):
        self.setup_main()
        self.add_wt(3, sessions=["s3"])
        self.add_wt(4, sessions=["s4a", "s4b"])
        fake = FakeRun({"gh issue view": issue(7)})
        with self.claude(agents(("s3", "busy"), ("s4b", "idle"), ("s9", "busy"))):
            code, out, err, launch = self.fx_in(self.main, fake, "shape", "7")
        self.assertEqual(code, 0, err)
        launch.assert_not_called()
        self.assertIn("queued: 2 sessions running (max_parallel_sessions = 2)\nNext: fx advance", out)
        self.assertEqual([(e["issue"], e["phase"], e["force"]) for e in self.queue()], [("7", "shape", False)])
        first = self.queue()[0]["queued_at"]
        with self.claude(agents(("s3", "busy"), ("s4b", "busy"))):
            self.fx_in(self.main, fake, "shape", "7")  # queued again: one entry, its place kept
        self.assertEqual([(e["issue"], e["queued_at"]) for e in self.queue()], [("7", first)])
        with self.claude(agents(("s3", "busy"), ("s4b", "busy"))):  # a rerun on its own worktree (a Blocker answered)
            _, out, _, _ = self.fx_in(self.main, FakeRun({"gh issue view": issue(3)}), "shape", "3")
        self.assertNotIn("queued:", out)
        self.assertEqual([e["issue"] for e in self.queue()], ["7"])
        with self.claude(agents(("s3", "busy"), ("s4b", "busy"))):
            code, _, err, launch = self.fx_in(self.main, fake, "shape", "--force", "7")
        self.assertEqual(code, 0, err)
        self.assertEqual(launch.call_args.args[1:], ("/factory:shape 7", "shape"))
        self.add_wt(7, sessions=["s7"])  # what that start left
        with self.claude(agents(("s3", "finished"), ("s4b", "stopped"), ("s7", "busy"))):
            _, _, err, launch = self.fx_in(self.main, fake, "advance")
        launch.assert_not_called()  # already started: its queue entry goes, never a second launch
        self.assertEqual(self.queue(), [], err)
        with self.claude(agents(("s3", "finished"), ("s4b", "stopped"))):
            self.assertEqual(self.fx_in(self.main, fake, "shape", "8")[3].call_count, 1)  # nothing live: starts

    def test_CapFallsBackToStateWhenAgentsFails(self):  # the preview schema changed or claude is missing
        self.setup_main('project = "demo"\n[authority]\nmax_parallel_sessions = 1\n')
        self.add_wt(3, sessions=["s3"], phase="shape")
        self.add_wt(4, sessions=["s4"], ship="ok")  # shipped: not counted
        fake = FakeRun({"gh issue view": issue(7)})
        with self.claude("warning: no agents\nnot json"):
            code, out, _, launch = self.fx_in(self.main, fake, "shape", "7")
        self.assertIn("queued: 1 sessions running (max_parallel_sessions = 1)", out)
        launch.assert_not_called()

    def test_OverlapQueuesBehindTheEarlierIssue(self):
        self.setup_main()
        spec3 = write(self.tmp / "spec3.md", "+++\nid = 3\ntier = 1\nscope = [\"textkit/**\"]\n+++\n## Goal\nx\n")
        wt3 = self.add_wt(3)
        write(wt3 / ".factory" / "work" / "3" / "spec.md", spec3.read_text("utf-8"))
        fl.save_state(fl.repo_ctx(wt3), spec_path=".factory/work/3/spec.md")
        self.add_wt(5, changes={"README.md": "# changed\n"})  # no spec anywhere: only its changed files count
        cases = [  # (issue 7's scope, queued line or None)
            (["textkit/words.py"], "queued: waits for #3 (overlap: textkit/words.py)"),
            (["README.md"], "queued: waits for #5 (overlap: README.md)"),
            ([], "queued: waits for #3 (overlap: textkit/words.py)"),  # empty scope: every tracked file (until R1)
            (["src/**"], None),
        ]
        for scope, want in cases:
            with self.subTest(scope=scope):
                (self.main / ".factory" / "work" / "queue.json").unlink(missing_ok=True)
                fake = FakeRun({"gh issue view 5": issue(5), "gh issue view": issue(7, scope)})
                code, out, err, launch = self.fx_in(self.main, fake, "shape", "7")
                self.assertEqual(code, 0, err)
                if want:
                    self.assertIn(want, out)
                    launch.assert_not_called()
                else:
                    launch.assert_called_once()
                    self.assertNotIn("queued", out)
        fake = FakeRun({"gh issue view": issue(2, ["textkit/words.py"])})  # only earlier issues hold a later one back
        self.assertEqual(self.fx_in(self.main, fake, "shape", "2")[3].call_count, 1)

    def test_OverlapWithAPrFromElsewhere(self):  # no local worktree: its PR's changed files
        self.setup_main()
        fake = FakeRun({"gh pr list": [pr(40, "f/4-other", repo="r")], "gh pr diff 40": "textkit/words.py\n",
                        "gh issue view 4": issue(4), "gh issue view": issue(7, ["textkit/*.py"])})
        code, out, _, launch = self.fx_in(self.main, fake, "shape", "7")
        self.assertIn("queued: waits for #4 (overlap: textkit/words.py)", out)

    def test_AdvanceStartsQueuedInOrder(self):
        self.setup_main('project = "demo"\n[authority]\nmax_parallel_sessions = 1\n')
        flow.save_queue({"root": self.main}, [{"issue": i, "phase": "shape", "reason": "x", "queued_at": "t", "force": False}
                                              for i in ("8", "7", "9")])
        fake = FakeRun({"gh issue view 8": issue(8, state="CLOSED"), "gh issue view 9": issue(9), "gh issue view": issue(7)})
        code, out, err, launch = self.fx_in(self.main, fake, "advance")
        self.assertEqual(code, 0, err)
        self.assertEqual([c.args[1] for c in launch.call_args_list], ["/factory:shape 7"])  # 8 is closed: dropped
        self.assertEqual([(e["issue"], e["reason"]) for e in self.queue()],
                         [("9", "1 sessions running (max_parallel_sessions = 1)")])
        self.assertIn("fx advance: started 1, queued 1, repaired 0", out)

    def test_AdvanceKeepsARefusedStart(self):
        self.setup_main()
        flow.save_queue({"root": self.main}, [{"issue": "7", "phase": "shape", "reason": "x", "queued_at": "t", "force": False}])
        fake = FakeRun({"gh issue view": issue(7, author={"login": "stranger"})})
        self.fx_in(self.main, fake, "advance")
        self.assertEqual([e["reason"] for e in self.queue()], ["start refused: #7 was opened by stranger, and the owner "
                                                                "hasn't marked it ready (G6)"])

    def test_LockSkipsAConcurrentPass(self):
        self.setup_main()
        (d := self.home / "locks").mkdir(parents=True)
        fd = fl._try_lock(d / "advance.lock")  # noqa: SLF001 (another fx holds the pass)
        assert fd is not None
        try:
            code, out, _, _ = self.fx_in(self.main, FakeRun(), "advance")
        finally:
            fl._lk(fd, False)  # noqa: SLF001
            os.close(fd)
        self.assertEqual(code, 0)
        self.assertIn("another fx advance is running; skipped this pass", out)
        self.assertIn("fx advance: started 0", self.fx_in(self.main, FakeRun(), "advance")[1])


class Waiting(FlowTest):
    def wt(self, issue, **state):
        path = self.tmp / f"wt{issue}"
        (path / ".factory" / "work" / issue).mkdir(parents=True, exist_ok=True)
        return {"path": path, "state": state}

    def test_Lines(self):
        u = lambda n: f"https://github.com/o/api/pull/{n}"  # noqa: E731
        r = repo_entry(None, [pr(n, f"f/{n}-x", labels=lb) for n, lb in
                              ((1, []), (2, []), (3, ["factory:conflict"]), (4, ["factory:conflict"]), (5, ["factory:conflict"]),
                               (6, ["factory:conflict"]), (7, []), (8, []))],
                       {"4": self.wt("4", branch="f/4-x", rebuilds={"abc": 1}), "5": self.wt("5", branch="f/5-x", conflict_dirty="/w/5"),
                        "6": self.wt("6", branch="f/6-x", rebuilds={"old": 1})})  # a repair on an older base
        r |= {"red": {u(2): ["test", "factory/integrity"]}, "queue_pos": {u(1): 1, u(2): 2, u(7): 3},
              "queued": [{"issue": "9", "reason": "waits for #1 (overlap: a.py)"}], "merge_state": {u(7): "BEHIND"}, "root": "/w"}
        base = mock.patch.object(flow.fl, "git", return_value="abc")  # origin/HEAD
        with mock.patch.object(fx, "main_root", return_value="/w"), base:
            lines = fx.waiting([r])
        self.assertEqual(lines, [
            f"merge queue: {u(1)} (position 1)",
            "CI red: fx build 2 (test, factory/integrity)",  # C2: red checks are a Blocker, not review/merge
            "conflict: fx build 3",  # no local worktree (GitHub, another machine): the Blocker is the owner's
            "conflict: fx build 4",  # max_rebuilds reached
            "conflict: commit or stash in /w/5",
            "conflict: fx advance repairs 6",
            f"merge queue: {u(7)} (position 3)",  # behind, but the merger updates it
            f"review/merge: {u(8)}",  # not in the queue data (e.g. a test entry): as before
            "queued: #9 (waits for #1 (overlap: a.py))"])
        r["cfg"]["authority"]["update_branches"] = False  # the kill switch: fx says what the merger won't do
        with mock.patch.object(fx, "main_root", return_value="/w"), mock.patch.object(flow.fl, "git", return_value="abc"):
            self.assertIn(f"behind: update the branch: {u(7)}", fx.waiting([r]))

    def test_EnrichReadsChecksAndOrder(self):  # one `gh pr list` for checks and merge state; issue bodies for the order
        self.setup_main()
        rollup = [{"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "FAILURE"},
                  {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
                  {"__typename": "StatusContext", "context": "factory/integrity", "state": "ERROR"},
                  {"__typename": "CheckRun", "name": "slow", "status": "IN_PROGRESS", "conclusion": ""},
                  {"__typename": "CheckRun", "name": "e2e", "status": "COMPLETED", "conclusion": "CANCELLED"}]  # the merger's red too
        opn = [{"number": 20, "url": "u20", "headRefName": "f/5-a", "body": "Closes #5", "isDraft": False,
                "mergeStateStatus": "BLOCKED", "statusCheckRollup": rollup},
               {"number": 21, "url": "u21", "headRefName": "f/6-b", "body": "Closes #6", "isDraft": False,
                "mergeStateStatus": "BEHIND", "statusCheckRollup": []},
               {"number": 22, "url": "u22", "headRefName": "f/7-c", "body": "", "isDraft": True},
               {"number": 23, "url": "u23", "headRefName": "feature/x", "body": "", "isDraft": False}]
        fake = FakeRun({"gh pr list -R o/r --state open": opn, "gh issue view 5": {"body": "Depends on #6"},
                        "gh issue view 6": {"body": ""}})
        with mock.patch.object(fx, "run", fake), contextlib.chdir(self.main):
            r = fx.collect(more=True)[0]
        self.assertEqual(r["queue_pos"], {"u21": 1, "u20": 2})  # #5 depends on #6: its PR goes after #6's
        self.assertEqual(r["red"], {"u20": ["test", "factory/integrity", "e2e"], "u21": []})
        self.assertEqual(r["merge_state"], {"u20": "BLOCKED", "u21": "BEHIND"})

    def test_CycleReportedOncePerPass(self):  # bare fx: the advance pass reports it; the status table doesn't repeat it
        self.setup_main()
        opn = [{"number": 20, "url": "u20", "headRefName": "f/5-a", "body": "Closes #5", "isDraft": False,
                "mergeStateStatus": "CLEAN", "statusCheckRollup": []},
               {"number": 21, "url": "u21", "headRefName": "f/6-b", "body": "Closes #6", "isDraft": False,
                "mergeStateStatus": "CLEAN", "statusCheckRollup": []}]
        fake = FakeRun({"gh pr list -R o/r --state open": opn, "gh pr list": [], "gh issue view 5": {"body": "Depends on #6"},
                        "gh issue view 6": {"body": "Depends on #5"}})
        code, _, err, _ = self.fx_in(self.main, fake)
        self.assertEqual(code, 0, err)
        self.assertEqual(err.count("fx: dependency cycle: #20, #21 (ordered by number)"), 1, err)

    def test_BareFxAndShipRunAdvance(self):
        main = self.setup_main()
        wt = self.add_wt(7)
        write(wt / ".factory" / "work" / "7" / "packet.md", tfx.PACKET)
        fake = FakeRun({"gh pr list": [], "gh issue view": {"title": "T"}, "gh pr create": "https://github.com/o/r/pull/12"})
        with mock.patch.object(flow, "advance") as adv:
            self.fx_in(main, fake, "status")
            adv.assert_not_called()  # `fx status` only reads
            self.fx_in(main, fake)
            adv.assert_called_once_with()
            code, _, err, _ = self.fx_in(wt, fake, "ship", "7", verify=self.OK)
        self.assertEqual(code, 0, err)
        self.assertEqual(adv.call_args.args, (wt,))
        with mock.patch.object(flow, "advance", side_effect=RuntimeError("gh down")):
            code, _, err, _ = self.fx_in(wt, fake, "ship", "7", verify=self.OK)
            self.assertEqual(code, 0)  # the ship itself succeeded
            self.assertIn("fx ship: fx advance failed afterwards: RuntimeError: gh down", err)
            code, out, err, _ = self.fx_in(main, fake)
        self.assertEqual(code, 0, err)  # bare fx still shows the status
        self.assertIn("fx: fx advance failed: RuntimeError: gh down", err)
        self.assertIn("Waiting on you:", out)


IDENT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
         "GIT_COMMITTER_EMAIL": "t@example.invalid"}


@mock.patch.dict(os.environ, IDENT)  # the repair merges with plain git: an identity, as on a user's machine (not on CI)
class Repair(FlowTest):
    U = "https://github.com/o/r/pull/12"

    def setup_pr(self, labels=("factory:conflict",), rollup=(), **kw):
        main = self.setup_main(**kw)
        wt = self.add_wt(7, changes={"src/app.py": "x = 7\n"}, pr=self.U, ship="ok")
        write(wt / ".factory" / "work" / "7" / "packet.md", tfx.PACKET)
        git(wt, "update-ref", "refs/remotes/origin/f/7-thing", "HEAD")  # pushed
        listed = pr(12, "f/7-thing", labels=labels, repo="r")
        opn = [{"number": 12, "url": self.U, "headRefName": "f/7-thing", "body": "Closes #7", "isDraft": False,
                "mergeStateStatus": "DIRTY", "statusCheckRollup": list(rollup)}]
        self.fake = FakeRun({"gh pr list -R o/r --state open": opn, "gh pr list": [listed], "gh issue view": issue(7)})
        return main, wt

    def move_base(self, rel, text):  # another PR merged into main: origin/HEAD moves
        write(self.main / rel, text)
        git(self.main, "commit", "-qam", "sibling")
        git(self.main, "update-ref", "refs/remotes/origin/main", "HEAD")
        return fl.git(self.main, "rev-parse", "HEAD")

    def state(self, wt):
        return fl.load_json(wt / ".factory" / "work" / "7" / "state.json")

    def test_CleanMergeShipsAndDropsTheLabel(self):
        main, wt = self.setup_pr()
        base = self.move_base("README.md", "# moved\n")
        code, out, err, launch = self.fx_in(main, self.fake, "advance", verify=self.OK)
        self.assertEqual(code, 0, err)
        launch.assert_not_called()
        self.assertEqual(fl.git(wt, "rev-parse", "HEAD^2"), base)  # the base merged in
        self.assertTrue(self.fake.has("git", "push", "-u", "origin", "f/7-thing"))
        self.assertTrue(self.fake.has("gh", "pr", "edit", self.U, "-R", "o/r", "--remove-label", "factory:conflict"))
        st = self.state(wt)
        self.assertEqual((st["rebuilds"], st["ship"]), ({base: 1}, "ok"))
        self.assertIn("repaired 1", out)
        self.assertNotIn("another fx advance is running", out + err)  # the repair's ship runs no nested pass

    def test_OfflineSessionDoesNotRepair(self):  # FACTORY_NEXT (an Actions run): the conflict Blocker is the owner's
        main, wt = self.setup_pr()
        self.move_base("src/app.py", "x = 99\n")
        with mock.patch.dict(os.environ, {"FACTORY_NEXT": "1"}):
            code, out, err, launch = self.fx_in(main, self.fake, "advance")
        self.assertEqual(code, 0, err)
        launch.assert_not_called()
        self.assertIsNone(fl.git(wt, "rev-parse", "--verify", "--quiet", "HEAD^2"))
        self.assertNotIn("rebuilds", self.state(wt))
        self.assertIn("repaired 0", out)

    def test_DirtyTreeAfterARedUpdateIsListed(self):  # no conflict label: still `commit or stash`, not `CI red`
        main, wt = self.setup_pr(labels=(), rollup=[{"name": "test", "conclusion": "FAILURE"}])
        self.move_base("README.md", "# moved\n")
        tmp = self.tmp / "upd"
        git(main, "worktree", "add", "-q", "--detach", str(tmp), "f/7-thing")
        git(tmp, "merge", "-q", "--no-edit", "main")
        git(main, "update-ref", "refs/remotes/origin/f/7-thing", fl.git(tmp, "rev-parse", "HEAD"))
        write(wt / "src" / "app.py", "x = 8\n")  # uncommitted work
        _, _, err, launch = self.fx_in(main, self.fake, "advance")
        launch.assert_not_called()
        self.assertEqual(self.state(wt)["conflict_dirty"], str(wt), err)
        out = self.fx_in(main, self.fake, "status")[1]
        self.assertIn(f"- conflict: commit or stash in {wt}", out)
        self.assertNotIn("CI red", out)

    def test_ConflictLaunchesOneRepairThenTheCapHolds(self):
        main, wt = self.setup_pr()
        fl.save_state(fl.repo_ctx(wt), stop={"total": 5, "blocker_consumed": "h1"})  # the earlier build's
        base = self.move_base("src/app.py", "x = 99\n")
        code, out, err, launch = self.fx_in(main, self.fake, "advance")
        self.assertEqual(code, 0, err)
        w, prompt, phase = launch.call_args.args
        self.assertEqual((w["root"], phase), (wt, "build"))
        self.assertEqual(prompt, "Resolve the merge with `origin/main` (conflicted files: src/app.py; failing checks: none)."
                                 " Keep the spec and the locked acceptance tests unchanged. Then run `fx ship`.")
        for ch in '<>|&%"':
            self.assertNotIn(ch, prompt)  # claude is a .CMD on Windows
        st = self.state(wt)
        self.assertEqual((st["rebuilds"], st["phase"], st["stop"]), ({base: 1}, "build", {"blocker_consumed": "h1"}))
        code, _, _, launch = self.fx_in(main, self.fake, "advance")  # same base, max_rebuilds = 1: the Blocker stays
        launch.assert_not_called()
        self.assertEqual(self.state(wt)["rebuilds"], {base: 1})
        _, out, _, _ = self.fx_in(main, self.fake, "status")
        self.assertIn("- conflict: fx build 7", out)

    def test_NoSecondRepairWhileItsSessionLives(self):  # max_rebuilds 3; launch is mocked, so store the id it would
        main, wt = self.setup_pr(cfg='project = "demo"\n[authority]\nmax_rebuilds = 3\n')
        base = self.move_base("src/app.py", "x = 99\n")
        self.fx_in(main, self.fake, "advance")[3].assert_called_once()
        fl.save_state(fl.repo_ctx(wt), sessions=["5fc4e1fc"])
        with self.claude(agents(("5fc4e1fc", "busy"))):  # conflicted files: its work in progress, not the owner's to stash
            _, out, _, launch = self.fx_in(main, self.fake, "advance")
        launch.assert_not_called()
        self.assertIn("repair of 7 waits: its session is running", out)
        self.assertFalse(self.state(wt).get("conflict_dirty"))
        write(wt / "src" / "app.py", "x = 7\n")
        git(wt, "commit", "-qam", "resolved")  # committed, still running verify
        with self.claude(agents(("5fc4e1fc", "busy"))):
            self.fx_in(main, self.fake, "advance")[3].assert_not_called()
        self.assertEqual(self.state(wt)["rebuilds"], {base: 1})

    def test_DeadRepairIsRetriedOnANewBase(self):  # it ended without shipping: no flag may hold the PR forever
        main, wt = self.setup_pr()
        self.move_base("src/app.py", "x = 99\n")
        self.fx_in(main, self.fake, "advance")[3].assert_called_once()
        fl.save_state(fl.repo_ctx(wt), sessions=["5fc4e1fc"])
        git(wt, "merge", "--abort")
        base = self.move_base("src/app.py", "x = 100\n")
        with self.claude(agents(("5fc4e1fc", "finished"))):  # listed as idle / done
            self.fx_in(main, self.fake, "advance")[3].assert_called_once()
        self.assertEqual(self.state(wt)["rebuilds"][base], 1)

    def test_ShipByHandDropsTheLabel(self):  # the owner's `fx build` + `fx ship` (no repair, e.g. max_rebuilds 0)
        for labels in (("factory:conflict",), ()):
            with self.subTest(labels=labels):
                self.tearDown()
                self.setUp()
                main, wt = self.setup_pr(labels=labels)
                with mock.patch.object(flow, "advance"):
                    code, _, err, _ = self.fx_in(wt, self.fake, "ship", "7", verify=self.OK)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.fake.has("gh", "pr", "edit", self.U, "-R", "o/r", "--remove-label", "factory:conflict"),
                                 bool(labels))

    def test_DirtyTreeIsNotMerged(self):
        main, wt = self.setup_pr()
        self.move_base("README.md", "# moved\n")
        write(wt / "src" / "app.py", "x = 8\n")  # uncommitted work
        code, _, err, launch = self.fx_in(main, self.fake, "advance")
        self.assertEqual(code, 0, err)
        launch.assert_not_called()
        self.assertIsNone(fl.git(wt, "rev-parse", "--verify", "--quiet", "HEAD^2"))  # no merge commit
        self.assertEqual(self.state(wt)["conflict_dirty"], str(wt))
        self.assertIn(f"- conflict: commit or stash in {wt}", self.fx_in(main, self.fake, "status")[1])

    def test_RedAfterABaseUpdateRebuildsOnce(self):  # the merger updated the branch and CI went red
        main, wt = self.setup_pr(labels=(), rollup=[{"name": "test", "conclusion": "FAILURE"}])
        self.move_base("README.md", "# moved\n")
        tmp = self.tmp / "upd"
        git(main, "worktree", "add", "-q", "--detach", str(tmp), "f/7-thing")
        git(tmp, "merge", "-q", "--no-edit", "main")  # what update-branch pushes
        git(main, "update-ref", "refs/remotes/origin/f/7-thing", fl.git(tmp, "rev-parse", "HEAD"))
        code, _, err, launch = self.fx_in(main, self.fake, "advance")
        self.assertEqual(code, 0, err)
        self.assertIn("(conflicted files: none; failing checks: test)", launch.call_args.args[1])
        self.assertEqual(fl.git(wt, "rev-parse", "HEAD"), fl.git(tmp, "rev-parse", "HEAD"))  # took the merger's update
        launch.reset_mock()
        git(main, "update-ref", "refs/remotes/origin/f/7-thing", fl.git(wt, "rev-parse", "HEAD"))  # red, nobody else pushed: C2 only
        fl.save_state(fl.repo_ctx(wt), rebuilds={})
        self.fx_in(main, self.fake, "advance")
        launch.assert_not_called()


class GhSim(FakeRun):
    """A small stateful GitHub for the slice flow: issues with labels, comments, label events and sub-issues.
    Other gh calls fall back to FakeRun's table; git runs for real (fetch and push faked)."""

    def __init__(self, issues, prs=(), gh=None):
        super().__init__(gh)
        self.issues, self.prs, self.subs, self.next_id, self.fail_link = issues, list(prs), [], 100, 0
        for i in issues.values():
            for k, v in (("state", "OPEN"), ("labels", []), ("comments", []), ("events", [])):
                i.setdefault(k, v)

    def say(self, n, body, who="owner"):
        self.next_id += 1
        self.issues[int(n)]["comments"].append([self.next_id, who, body])
        return self.next_id

    @staticmethod
    def arg(cmd, flag):
        return cmd[cmd.index(flag) + 1]

    def __call__(self, cmd, cwd=None, env=None):
        c = [str(x) for x in cmd]
        if c[0] != "gh" or (c[1] == "pr" and c[2] != "list") or c[:3] == ["gh", "api", "user"]:
            return super().__call__(cmd, cwd, env)
        self.calls.append(c)
        path = next((x for x in c[2:] if x.startswith("repos/")), "")
        if c[1:3] == ["pr", "list"]:
            return json.dumps(self.prs)
        if c[1:3] == ["issue", "view"]:
            i = self.issues[int(c[3])]
            return json.dumps({"number": int(c[3]), "author": {"login": "owner"},
                               **{k: v for k, v in i.items() if k not in ("comments", "events")}})
        if c[1:3] == ["issue", "list"]:
            lb = self.arg(c, "--label")
            return json.dumps([{"number": n, "body": i["body"]} for n, i in self.issues.items()
                               if i["state"] == "OPEN" and lb in {x["name"] for x in i["labels"]}])
        if c[1:3] == ["issue", "comment"]:
            return str(self.say(c[3], self.arg(c, "--body")))
        if c[1:3] == ["issue", "create"]:
            n = max(self.issues) + 1
            self.issues[n] = {"title": self.arg(c, "--title"), "body": self.arg(c, "--body"), "state": "OPEN",
                              "labels": [{"name": self.arg(c, "--label")}], "comments": [], "events": []}
            return f"https://github.com/o/r/issues/{n}\n"
        if c[1:3] == ["issue", "close"]:
            self.issues[int(c[3])]["state"] = "CLOSED"
            return ""
        if c[1:3] == ["label", "create"]:
            return ""
        if m := re.fullmatch(r"repos/o/r/issues\?labels=([^&]+)&state=open&per_page=100", path):
            return json.dumps([{"number": n, "body": i["body"]} for n, i in self.issues.items()
                               if i["state"] == "OPEN" and m[1] in {x["name"] for x in i["labels"]}])
        if m := re.fullmatch(r"repos/o/r/issues/(\d+)/comments", path):
            if "--paginate" in c:  # parent_state's rows, or raw bodies (`--jq .[].body`)
                rows = self.issues[int(m[1])]["comments"]
                return "\n".join(x[2] if self.arg(c, "--jq") == ".[].body" else json.dumps(x) for x in rows)
            return json.dumps({"id": self.say(m[1], self.arg(c, "-f")[5:])})
        if m := re.fullmatch(r"repos/o/r/issues/comments/(\d+)", path):
            for i in self.issues.values():
                for x in i["comments"]:
                    if x[0] == int(m[1]):
                        x[2] = self.arg(c, "-f")[5:]
            return ""
        if m := re.fullmatch(r"repos/o/r/issues/(\d+)/events", path):
            return "\n".join(self.issues[int(m[1])]["events"])
        if m := re.fullmatch(r"repos/o/r/issues/(\d+)/sub_issues", path):
            if self.fail_link:
                self.fail_link -= 1
                raise fx.Refused("gh: HTTP 502")
            self.subs.append((int(m[1]), self.arg(c, "-F")))
            return ""
        if (m := re.fullmatch(r"repos/o/r/issues/(\d+)/labels", path)) and "-f" in c:
            self.issues[int(m[1])]["labels"].append({"name": self.arg(c, "-f").removeprefix("labels[]=")})
            return "[]"
        if (m := re.fullmatch(r"repos/o/r/issues/(\d+)", path)) and "PATCH" in c:
            self.issues[int(m[1])]["body"] = self.arg(c, "-f").removeprefix("body=")
            return "{}"
        if m := re.fullmatch(r"repos/o/r/issues/(\d+)", path):
            return f"id{m[1]}"
        return super().__call__(cmd, cwd, env)

    def marker(self, n):
        return next(json.loads(x[2][len(flow.MARK):-4]) for x in self.issues[n]["comments"] if x[2].startswith(flow.MARK))

    def blockers(self, n):
        return [x[2] for x in self.issues[n]["comments"] if x[2].startswith("## Blocker")]


SLICES = ("## Slices\n1. [T1] word count: words() counts words\n2. [T1] char count: chars() counts characters\n"
          "3. [T{t3}] longest word: longest() returns the longest word\n")


def parent_body(t3=1, extra=""):
    return ("Add a stats module.\n<!-- factory:spec -->\n+++\nid = 10\ntier = 1\nscope = []\n+++\n## Goal\nstats\n"
            + SLICES.format(t3=t3) + extra + "<!-- /factory:spec -->\n")


class Slices(FlowTest):
    def parent_wt(self, cfg='project = "demo"\n'):
        self.setup_main(cfg)
        return self.add_wt(10, phase="shape", sessions=[])

    def sim(self, body=None, **kw):
        return GhSim({10: {"title": "Stats", "body": body or parent_body(), "labels": [{"name": "tier:T1"}]}}, **kw)

    def test_ParseSlices(self):
        good, bad = flow.slice_list(parent_body())
        self.assertEqual((good[1], bad), (("1", "char count", "chars() counts characters"), []))
        self.assertEqual(flow.slice_list("## Slices\n1. [T1] a: b\nnot a slice\n")[1], ["not a slice"])
        self.assertEqual(flow.slice_list("## Slices (multi-day work only)\n1. [T1] a: b\n"), ([], []))  # the exact heading only
        half = "+++\nid = 10\ntier =\n+++\n## Slices\n1. [T1] a: b\n"  # a header shape is still writing: no TOML error
        self.assertEqual(flow.slice_list(half), ([("1", "a", "b")], []))

    def test_ApprovedSlicesAreFiledOnceAndTheFirstStarts(self):
        wt = self.parent_wt()
        gh = self.sim()
        self.fx_in(self.main, gh, "advance")
        self.assertEqual(len(gh.issues), 1)  # no Blocker answered yet: nothing filed
        gh.say(10, "## Blocker\nApprove the 3 slices?")
        gh.say(10, "ok")
        code, out, err, launch = self.fx_in(self.main, gh, "advance")
        self.assertEqual(code, 0, err)
        self.assertEqual([(n, i["title"], i["labels"]) for n, i in gh.issues.items() if n > 10],
                         [(11, "Stats: word count", [{"name": "tier:T1"}]), (12, "Stats: char count", [{"name": "tier:T1"}]),
                          (13, "Stats: longest word", [{"name": "tier:T1"}])])
        self.assertEqual(gh.issues[11]["body"], "Parent: #10\nSlice 1 of 3\nDone when: words() counts words\n")
        self.assertEqual(gh.issues[13]["body"], "Parent: #10\nSlice 3 of 3\nDepends on #12\n"
                                                "Done when: longest() returns the longest word\n")
        self.assertEqual(gh.subs, [(10, "sub_issue_id=id11"), (10, "sub_issue_id=id12"), (10, "sub_issue_id=id13")])
        self.assertIn({"name": "factory:parent"}, gh.issues[10]["labels"])
        self.assertEqual(gh.marker(10), {"slices": [11, 12, 13], "n": 3, "auto": 1, "told": []})
        self.assertFalse(wt.exists())  # the parent's shape worktree is cleaned
        self.assertEqual([c.args[1] for c in launch.call_args_list], ["/factory:shape 11"])  # slice 1, through the queue
        self.assertIn("<!-- factory:progress -->\n- [ ] #11 Stats: word count\n- [ ] #12 Stats: char count\n",
                      gh.issues[10]["body"])
        self.assertIn("<!-- factory:spec -->", gh.issues[10]["body"])  # the rest of the body is kept
        self.fx_in(self.main, gh, "advance")
        self.assertEqual(len(gh.issues), 4)  # a rerun files nothing
        code, _, err, _ = self.fx_in(self.main, gh, "shape", "10")
        self.assertIn("#10 is a factory:parent issue\nNext: shape its slices: fx slices 10", err)

    def test_T2SliceNeedsTheLabel(self):
        self.parent_wt()
        gh = self.sim(parent_body(t3=2))
        gh.say(10, "## Blocker\nApprove?")
        gh.say(10, "ok")
        self.fx_in(self.main, gh, "advance")
        self.assertEqual(len(gh.issues), 1)  # a reply isn't enough with a T2 slice
        gh.issues[10]["labels"].append({"name": "slices-approved"})
        gh.issues[10]["events"] = ["stranger"]
        self.fx_in(self.main, gh, "advance")
        self.assertEqual(len(gh.issues), 1)  # labelled by someone else
        gh.issues[10]["events"].append("Owner")
        self.fx_in(self.main, gh, "advance")
        self.assertEqual(gh.issues[13]["labels"], [{"name": "tier:T2"}])

    def test_NoSliceListIsRefused(self):  # never a parent with no slices (the next advance would close it)
        self.parent_wt()
        gh = self.sim("Just a small fix.\n")
        code, _, err, _ = self.fx_in(self.main, gh, "slices", "10")
        self.assertIn("#10 has no `## Slices` list\nNext: fx shape 10", err)
        self.assertEqual((gh.issues[10]["labels"], gh.issues[10]["comments"]), ([{"name": "tier:T1"}], []))

    def test_FilingStoppedPartWayResumes(self):  # gh failed after slice 1: never close the parent with slices unfiled
        self.parent_wt()
        gh = self.sim()
        gh.issues[10]["labels"].append({"name": "factory:parent"})
        gh.issues[11] = {"title": "Stats: word count", "body": "Parent: #10\nSlice 1 of 3\nDone when: x\n",
                         "labels": [{"name": "tier:T1"}], "state": "CLOSED", "comments": [], "events": []}
        gh.say(10, "## Blocker\nApprove?")
        gh.say(10, "ok")
        gh.say(10, flow.MARK + json.dumps({"slices": [11], "n": 3, "auto": 1, "told": []}) + " -->")
        with mock.patch.object(flow, "start_queued"):
            code, _, err, _ = self.fx_in(self.main, gh, "advance")
        self.assertEqual(code, 0, err)
        self.assertEqual(gh.issues[10]["state"], "OPEN")
        self.assertEqual(gh.marker(10)["slices"], [11, 12, 13])
        self.assertEqual(gh.issues[12]["body"], "Parent: #10\nSlice 2 of 3\nDepends on #11\nDone when: chars() counts characters\n")
        self.assertEqual(self.queued(), [("12", 10)])

    def test_FailedLinkNeverFilesTwice(self):  # the marker records a slice before its sub-issue link
        self.parent_wt()
        gh = self.sim()
        gh.fail_link = 1
        code, _, err, _ = self.fx_in(self.main, gh, "slices", "10")
        self.assertNotEqual(code, 0)
        self.assertEqual(gh.marker(10)["slices"], [11])
        with mock.patch.object(flow, "start_queued"):
            code, _, err, _ = self.fx_in(self.main, gh, "slices", "10")
        self.assertEqual(code, 0, err)
        self.assertEqual((sorted(gh.issues), gh.marker(10)["slices"]), ([10, 11, 12, 13], [11, 12, 13]))

    def test_ApprovedBadListGetsOneBlocker(self):  # the label holds, so every pass retries the filing
        self.parent_wt()
        gh = self.sim(parent_body(t3=2, extra="4. word count\n"))
        gh.issues[10]["labels"].append({"name": "slices-approved"})
        gh.issues[10]["events"] = ["Owner"]
        for _ in range(3):
            self.fx_in(self.main, gh, "advance")
        self.assertEqual((len(gh.issues), [b for b in gh.blockers(10) if "bad slice line" in b]),
                         (1, ["## Blocker\nbad slice line: 4. word count. Fix `## Slices` (one line per slice:"
                             " `1. [T1] <title>: <done when>`), then reply."]))

    def test_EditedListFilesNothingNew(self):  # after filing, the marker wins; extra lines are reported
        self.parent_wt()
        gh = self.sim(parent_body(extra="4. [T1] vowels: vowels() counts vowels\n"))
        for n in (11, 12, 13):
            gh.issues[n] = {"title": f"Stats: s{n}", "body": "", "labels": [{"name": "tier:T1"}], "state": "OPEN",
                            "comments": [], "events": []}
        gh.say(10, flow.MARK + json.dumps({"slices": [11, 12, 13], "n": 3, "auto": 1, "told": []}) + " -->")
        with mock.patch.object(flow, "start_queued"):
            code, out, err, _ = self.fx_in(self.main, gh, "slices", "10")
        self.assertEqual(code, 0, err)
        self.assertIn("fx slices: #10 has slices #11, #12, #13; 1 more listed, not filed (the marker wins)", out)
        self.assertEqual((sorted(gh.issues), gh.subs), ([10, 11, 12, 13], []))

    def test_BadListAndCapGetOneBlocker(self):
        for cfg, extra, want in (('project = "demo"\n', "4. word count\n", "bad slice line: 4. word count"),
                                 ('project = "demo"\n[authority]\nmax_slices = 2\n', "", "3 slices > max_slices 2")):
            with self.subTest(want=want):
                self.tearDown()
                self.setUp()
                self.parent_wt(cfg)
                gh = self.sim(parent_body(extra=extra))
                gh.say(10, "## Blocker\nApprove?")
                gh.say(10, "ok")
                for _ in range(2):
                    self.fx_in(self.main, gh, "advance")
                self.assertEqual(len(gh.issues), 1)
                self.assertEqual([b for b in gh.blockers(10) if want in b],
                                 [f"## Blocker\n{want}. Fix `## Slices` (one line per slice: `1. [T1] <title>: <done when>`),"
                                  " then reply."])
                code, _, err, _ = self.fx_in(self.main, gh, "slices", "10")
                self.assertIn(f"#10: {want}\nNext: fix ## Slices, then fx slices 10", err)

    def chain_sim(self, auto=1, t2=1, t11pr=1):
        """A filed parent: slice 1 merged (its PR computed tier:T<t11pr>), slices 2 and 3 open."""
        self.setup_main()
        mk = flow.MARK + json.dumps({"slices": [11, 12, 13], "n": 3, "auto": auto, "told": []}) + " -->"
        gh = GhSim({10: {"title": "Stats", "body": "x", "labels": [{"name": "factory:parent"}]},
                    11: {"title": "Stats: a", "body": "Parent: #10", "labels": [{"name": "tier:T1"}], "state": "CLOSED"},
                    12: {"title": "Stats: b", "body": "Depends on #11", "labels": [{"name": f"tier:T{t2}"}]},
                    13: {"title": "Stats: c", "body": "Depends on #12", "labels": [{"name": "tier:T1"}]}},
                   prs=[pr(21, "f/11-a", "MERGED", labels=[f"tier:T{t11pr}"], repo="r")])
        gh.say(10, "## Blocker\nApprove?")
        gh.say(10, "ok")
        gh.say(10, mk)
        return gh

    def queued(self):
        return [(e["issue"], e.get("parent")) for e in self.queue()]

    def advance_only(self, gh):  # one pass that queues but starts nothing
        with mock.patch.object(flow, "start_queued"):
            return self.fx_in(self.main, gh, "advance")

    def test_ChainQueuesTheNextSlice(self):
        gh = self.chain_sim()
        self.advance_only(gh)
        self.assertEqual(self.queued(), [("12", 10)])
        self.assertEqual(gh.marker(10)["auto"], 2)
        self.assertIn("- [x] #11 Stats: a\n- [ ] #12 Stats: b", gh.issues[10]["body"])
        self.advance_only(gh)
        self.assertEqual((self.queued(), gh.marker(10)["auto"]), ([("12", 10)], 2))  # already queued: once

    def test_ChainStops(self):
        cases = [  # (chain_sim args, the Blocker)
            ({"t2": 3}, "slice 2 is T3: run its interview"),
            ({"t11pr": 2}, "slice 1 computed T2"),
            ({"auto": 3}, "continue? 3 slices ran unattended"),
        ]
        for kw, want in cases:
            with self.subTest(want=want):
                self.tearDown()
                self.setUp()
                gh = self.chain_sim(**kw)
                for _ in range(2):
                    self.advance_only(gh)
                self.assertEqual(gh.blockers(10)[1:], [f"## Blocker\n{want}. fx advance stopped the slices of #10; reply to go on."])
                self.assertEqual(self.queued(), [])
                gh.say(10, "go on")
                self.advance_only(gh)
                self.assertEqual(self.queued(), [] if kw.get("t2") == 3 else [("12", 10)])  # T3 waits for its interview
                if kw.get("auto"):
                    self.assertEqual(gh.marker(10)["auto"], 1)  # the reply reset the count

    def test_UnansweredBlockerHoldsTheChain(self):
        gh = self.chain_sim()
        gh.say(10, "## Blocker\nslice 1's PR touched the deploy config: is that right?", who="claude[bot]")
        self.advance_only(gh)
        self.assertEqual(self.queued(), [])

    def test_ForgedMarkerIgnored(self):  # only the owner's marker counts
        gh = self.chain_sim()
        for x in gh.issues[10]["comments"]:
            x[1] = "stranger" if x[2].startswith(flow.MARK) else x[1]
        self.advance_only(gh)
        self.assertEqual(self.queued(), [])

    def test_LastSliceClosesTheParent(self):
        gh = self.chain_sim()
        gh.issues[12]["state"] = gh.issues[13]["state"] = "CLOSED"  # merged, or closed by the owner: done
        self.fx_in(self.main, gh, "advance")
        self.assertEqual(gh.issues[10]["state"], "CLOSED")
        self.assertEqual(gh.issues[10]["comments"][-1][2],
                         "## Slices done\n- [x] #11 Stats: a\n- [x] #12 Stats: b\n- [x] #13 Stats: c")

    def test_ClosedParentDropsQueuedSlices(self):
        gh = self.chain_sim()
        gh.issues[10]["state"] = "CLOSED"
        flow.save_queue({"root": self.main}, [{"issue": "12", "phase": "shape", "reason": "x", "queued_at": "t",
                                               "force": False, "parent": 10}])
        _, _, _, launch = self.fx_in(self.main, gh, "advance")
        launch.assert_not_called()
        self.assertEqual(self.queue(), [])


class Watch(FlowTest):
    def test_AFailedPassPrintsAndTheLoopGoesOn(self):  # never crash fx watch; Ctrl-C ends it cleanly
        self.setup_main()
        passes = [RuntimeError("gh down"), {"started": 1, "queued": 0, "repaired": 0}, None]
        with mock.patch.object(flow, "advance", side_effect=passes), mock.patch.object(fx, "collect", return_value=[]), \
                mock.patch.object(fx, "waiting", return_value=["a PR"]), \
                mock.patch.object(flow.time, "sleep", side_effect=[None, None, KeyboardInterrupt]) as sleep:
            code, out, err, _ = self.fx_in(self.main, FakeRun({}), "watch", "--every", "1.5m")
        self.assertEqual(code, 0, err)
        got = [ln[6:] for ln in out.splitlines()]
        self.assertEqual(got, ["pass failed: RuntimeError: gh down", "started 1, queued 0, repaired 0, waiting 1", "skipped"])
        self.assertEqual({c.args for c in sleep.call_args_list}, {(90.0,)})

    def test_BadIntervalRefused(self):
        self.setup_main()
        code, _, err, _ = self.fx_in(self.main, FakeRun({}), "watch", "--every", "soon")
        self.assertIn("bad --every 'soon'\nNext: use e.g. 5m, 90s or 1h", err)


class Failing(FakeRun):
    """FakeRun where chosen calls fail, and pushes go to a real bare remote if given (so a stale branch is rejected)."""

    def __init__(self, gh=None, fail=(), bare=None):
        super().__init__(gh)
        self.fail, self.bare = fail, bare

    def __call__(self, cmd, cwd=None, env=None):
        line = " ".join(str(c) for c in cmd)
        if any(f in line for f in self.fail):
            raise fx.Refused("gh: HTTP 504\nNext: rerun")
        if self.bare and line.startswith("git push"):
            return FakeRun.real(["git", "push", str(self.bare), "f/7-thing"], cwd)
        return super().__call__(cmd, cwd, env)


class RealFailures(FlowTest):
    """What the other fakes hide: a launch that fails, a rejected push, one failing call, forks, Actions, another pass."""
    BOOM = fx.Refused("claude --bg did not start: x\nNext: rerun")

    def go(self, cwd, fake, *argv, launch=None, verify=None):
        with contextlib.ExitStack() as st, contextlib.chdir(cwd):
            st.enter_context(mock.patch.object(fx, "run", fake))
            started = st.enter_context(mock.patch.object(fx, "launch", side_effect=launch, return_value=0))
            if verify:
                st.enter_context(mock.patch.object(fl, "run_verify", return_value=verify))
            code, out, err = tfx.call(*argv)
        return code, out, err, started

    def put(self, *ns):
        flow.save_queue({"root": self.main}, [{"issue": str(n), "phase": "shape", "reason": "x", "queued_at": "t", "force": False}
                                              for n in ns])

    @contextlib.contextmanager
    def other_pass(self):  # another fx process holds the machine lock
        (d := fl.home() / "locks").mkdir(parents=True, exist_ok=True)
        fd = fl._try_lock(d / "advance.lock")
        try:
            yield
        finally:
            fl._lk(fd, False)
            os.close(fd)

    def test_AStartWhoseLaunchFailedIsRetried(self):  # the worktree exists by then; it must not count as started
        self.setup_main()
        self.put(7)
        fake = FakeRun({"gh issue view": issue(7)})
        self.go(self.main, fake, "advance", launch=self.BOOM)
        self.assertIn("start refused", self.queue()[0]["reason"])
        self.go(self.main, fake, "advance")[3].assert_called_once()
        self.assertEqual(self.queue(), [])

    def test_OverlappingIssuesNeverStartInOnePass(self):
        self.setup_main('project = "demo"\n[authority]\nmax_parallel_sessions = 4\n')
        self.put(5, 6)
        fake = FakeRun({f"gh issue view {n}": issue(n, ["README.md"]) for n in (5, 6)})
        self.assertEqual([c.args[1] for c in self.go(self.main, fake, "advance")[3].call_args_list], ["/factory:shape 5"])
        self.assertEqual([(e["issue"], e["reason"]) for e in self.queue()], [("6", "waits for #5 (overlap: README.md)")])

    def test_AClosedIssueHoldsNothing(self):
        self.setup_main()
        self.add_wt(3, changes={"README.md": "z\n"})
        fake = FakeRun({"gh issue view 3": issue(3, ["README.md"], state="CLOSED"), "gh issue view": issue(7, ["README.md"])})
        self.go(self.main, fake, "shape", "7")[3].assert_called_once()

    def test_AnOpenPrElsewhereIsNotStartedAgain(self):  # another machine shipped it: no worktree here
        self.setup_main()
        self.put(7)
        fake = FakeRun({"gh pr list": [pr(40, "f/7-thing", repo="r")], "gh issue view": issue(7)})
        self.go(self.main, fake, "advance")[3].assert_not_called()
        self.assertEqual(self.queue(), [])

    def test_ForkPrsAreNotFactoryPrs(self):  # a stranger's branch named like ours
        self.setup_main()
        fork = pr(40, "f/4-other", repo="r") | {"isCrossRepository": True}
        opn = {"number": 40, "url": fork["url"], "headRefName": "f/4-other", "body": "", "isDraft": False, "isCrossRepository": True,
               "mergeStateStatus": "CLEAN", "statusCheckRollup": []}
        fake = FakeRun({"gh pr list -R o/r --state open": [opn], "gh pr list": [fork], "gh pr diff 40": "textkit/words.py\n",
                        "gh issue view 4": issue(4), "gh issue view": issue(7, ["textkit/*.py"])})
        self.go(self.main, fake, "shape", "7")[3].assert_called_once()
        with mock.patch.object(fx, "run", fake), contextlib.chdir(self.main):
            r = fx.collect(more=True)[0]
        self.assertEqual((r["prs"], r["queue_pos"]), ([], {}))

    def test_StatusSurvivesAFailingChecksCall(self):  # GitHub times it out about 1 time in 5
        self.setup_main()
        self.put(9)
        for argv in ((), ("status",)):
            fake = Failing({"gh issue view": issue(9, state="OPEN")}, fail=("statusCheckRollup",))
            with mock.patch.object(flow, "start_queued"):
                code, out, err, _ = self.go(self.main, fake, *argv)
            self.assertEqual(code, 0, err)
            self.assertIn("- queued: #9 (x)", out)
            self.assertIn("checks and queue positions are missing: gh: HTTP 504", err)

    def test_ActionsShapesAtOnceAndNeverAdvances(self):  # FACTORY_NEXT: the runner's queue and branch are thrown away
        self.setup_main()
        fake = FakeRun({"gh pr list": [pr(40, "f/4-other", repo="r")], "gh pr diff 40": "textkit/words.py\n",
                        "gh issue view 4": issue(4), "gh issue view": issue(7, ["textkit/*.py"])})
        with mock.patch.dict(os.environ, {"FACTORY_NEXT": str(self.tmp / "next"), "FACTORY_OWNER": "owner"}):
            self.go(self.main, fake, "shape", "7")[3].assert_called_once()
            self.put(8)
            git(self.main, "checkout", "-q", "-b", "f/99-build")
            self.go(self.main, FakeRun({"gh issue view": issue(8)}), "advance")[3].assert_not_called()
        self.assertEqual(fl.git(self.main, "branch", "--show-current"), "f/99-build")
        self.assertEqual(len(self.queue()), 1)

    def test_StartsAndFilingWaitForTheMachineLock(self):
        self.setup_main()
        fake = FakeRun({"gh issue view": issue(7)})
        with mock.patch.object(flow, "LOCK_WAIT", 0), self.other_pass():
            for argv in (("shape", "7"), ("shape", "7", "--force"), ("slices", "7")):
                code, _, err, launch = self.go(self.main, fake, *argv)
                launch.assert_not_called()
                self.assertNotEqual(code, 0)
                self.assertIn("another fx advance is running", err)
        self.assertFalse(fake.has("gh", "issue", "create"))
        self.go(self.main, fake, "shape", "7")[3].assert_called_once()

    def test_WorkspaceQueuedLineIsAUsableRef(self):
        r = repo_entry("api", []) | {"queued": [{"issue": "5", "reason": "x"}]}
        self.assertIn("queued: api#5 (x)", fx.waiting([r]))

    def test_WatchRefusesABusyLoop(self):
        self.setup_main()
        with mock.patch.object(flow, "advance", side_effect=KeyboardInterrupt):
            code, _, err, _ = self.go(self.main, FakeRun(), "watch", "--every", "0")
        self.assertNotEqual(code, 0)
        self.assertIn("bad --every '0'", err)


@mock.patch.dict(os.environ, IDENT)
class RealRepairs(FlowTest):
    BOOM, go = RealFailures.BOOM, RealFailures.go
    U, setup_pr, move_base, state = Repair.U, Repair.setup_pr, Repair.move_base, Repair.state

    def test_DirtyLineGoesOnceShipped(self):
        main, wt = self.setup_pr()
        self.move_base("README.md", "m\n")
        write(wt / "src" / "app.py", "x = 8\n")
        self.go(main, self.fake, "advance")
        self.assertTrue(self.state(wt)["conflict_dirty"])
        git(wt, "commit", "-qam", "w")
        with mock.patch.object(flow, "advance"):
            self.go(wt, self.fake, "ship", "7", verify=self.OK)
        self.assertFalse(self.state(wt).get("conflict_dirty"))

    def test_DirtyLineNeedsAConflictOrRed(self):  # e.g. the owner resolved it on GitHub
        st = {"conflict_dirty": "/w/7", "branch": "f/7-x"}
        r = repo_entry(None, [pr(7, "f/7-x")], {"7": {"path": ".", "state": st}})
        self.assertIn("review/merge: ", flow.pr_line(r, r["prs"][0], st, "7"))

    def test_AConflictAfterTheAppsUpdateShips(self):  # origin/<branch> holds the App's merge commit; local doesn't
        main, wt = self.setup_pr()
        git(self.tmp, "init", "-q", "--bare", str(bare := self.tmp / "bare.git"))
        self.move_base("README.md", "one\n")
        upd = self.tmp / "upd"
        git(main, "worktree", "add", "-q", "--detach", str(upd), "f/7-thing")
        git(upd, "merge", "-q", "--no-edit", "main")
        head = fl.git(upd, "rev-parse", "HEAD")
        git(main, "push", "-q", str(bare), f"{head}:refs/heads/f/7-thing")
        git(main, "update-ref", "refs/remotes/origin/f/7-thing", head)
        self.move_base("README.md", "two\n")
        code, _, err, _ = self.go(main, Failing(self.fake.gh, bare=bare), "advance", verify=self.OK)
        self.assertEqual((code, self.state(wt)["ship"]), (0, "ok"), err)

    def test_AFailedRepairLaunchCostsNothing(self):
        main, wt = self.setup_pr()
        base, head = self.move_base("src/app.py", "x = 99\n"), fl.git(wt, "rev-parse", "HEAD")
        with mock.patch.object(flow, "start_queued") as later:
            code, _, err, _ = self.go(main, self.fake, "advance", launch=self.BOOM)
        self.assertEqual(code, 0, err)
        later.assert_called_once()  # the rest of the pass still runs
        self.assertFalse(self.state(wt).get("rebuilds"))
        self.assertEqual((fl.git(wt, "rev-parse", "HEAD"), fl.git(wt, "status", "--porcelain", "-uno")), (head, ""))
        self.go(main, self.fake, "advance")[3].assert_called_once()
        self.assertEqual(self.state(wt)["rebuilds"], {base: 1})

    def test_AFailedLaunchAfterARedUpdateIsRetried(self):  # the fast-forward is undone, so the trigger still holds
        main, wt = self.setup_pr(labels=(), rollup=[{"name": "test", "conclusion": "FAILURE"}])
        self.move_base("README.md", "# moved\n")
        upd = self.tmp / "upd"
        git(main, "worktree", "add", "-q", "--detach", str(upd), "f/7-thing")
        git(upd, "merge", "-q", "--no-edit", "main")
        git(main, "update-ref", "refs/remotes/origin/f/7-thing", fl.git(upd, "rev-parse", "HEAD"))
        self.go(main, self.fake, "advance", launch=self.BOOM)
        self.go(main, self.fake, "advance")[3].assert_called_once()

    def test_ACleanMergeThatFailsVerifyGetsABuild(self):  # owner 2026-11-30: red checks, as the spec says
        main, wt = self.setup_pr()
        base = self.move_base("README.md", "m\n")
        red = self.OK | {"ok": False, "failed": ["unit"], "reason": "fail"}
        launch = self.go(main, self.fake, "advance", verify=red)[3]
        launch.assert_called_once()
        self.assertIn("(conflicted files: none; failing checks: unit)", launch.call_args.args[1])
        self.assertEqual(self.state(wt)["rebuilds"], {base: 1})

    def test_AFailedLaunchAfterARedVerifyIsRetried(self):
        main, wt = self.setup_pr()
        base = self.move_base("README.md", "m\n")
        red = self.OK | {"ok": False, "failed": ["unit"], "reason": "fail"}
        self.go(main, self.fake, "advance", launch=self.BOOM, verify=red)
        self.assertFalse(self.state(wt).get("rebuilds"))
        self.go(main, self.fake, "advance", verify=red)[3].assert_called_once()
        self.assertEqual(self.state(wt)["rebuilds"], {base: 1})

    def test_AShipThatFailsToPushGetsNoBuild(self):  # nothing for a session to fix
        main, wt = self.setup_pr()
        self.move_base("README.md", "m\n")
        self.go(main, Failing(self.fake.gh, fail=("git push",)), "advance", verify=self.OK)[3].assert_not_called()
        self.assertEqual(self.state(wt)["ship"], "failed:push")

    def test_TheFallbackCountsARepairSession(self):
        main, wt = self.setup_pr()
        self.move_base("src/app.py", "x = 99\n")
        self.go(main, self.fake, "advance")[3].assert_called_once()
        fl.save_state(fl.repo_ctx(wt), sessions=["5fc4e1fc"])
        with self.claude("not json"):
            self.assertEqual(flow.running({"wts": {"7": {"path": wt, "state": self.state(wt)}}}), {"7"})


class RealSlices(FlowTest):
    parent_wt, sim = Slices.parent_wt, Slices.sim

    def test_UnpushedParentCommitsAreKept(self):  # owner 2026-11-30: filing never deletes an unpushed spec commit
        wt = self.parent_wt()
        git(wt, "commit", "-q", "--allow-empty", "-m", "spec")
        gh = self.sim()
        with mock.patch.object(flow, "advance"):
            code, _, err, _ = self.fx_in(self.main, gh, "slices", "10")
        self.assertEqual(code, 0, err)
        self.assertTrue(wt.exists())
        self.assertIn("kept #10's worktree: it has unpushed commits", err)
        gh.issues[11]["body"] += BLOCK.format(n=11, scope='["README.md"]')  # shaped: it shares files with the kept parent
        with mock.patch.object(fx, "run", gh), contextlib.chdir(self.main):
            r = fx.collect()[0]
            self.assertIsNone(flow.overlap(r, 11))  # nor does it hold its own slices
            gh.issues[10]["labels"] = []
            self.assertEqual(flow.overlap(r, 11), (10, "README.md"))  # the label is why: else it would
