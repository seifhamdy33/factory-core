"""bin/fx_flow.py (D30): the parallel cap and queue, overlap, fx advance, the waiting lines, repair and slices."""
import contextlib, json, os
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


def agents(*pairs):  # what `claude agents --json` prints: [(session id, status)]
    return json.dumps([{"sessionId": s, "status": st, "kind": "background"} for s, st in pairs])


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
        with self.claude(agents(("s3", "busy"), ("s4b", "busy"))):
            code, _, err, launch = self.fx_in(self.main, fake, "shape", "--force", "7")
        self.assertEqual(code, 0, err)
        self.assertEqual(launch.call_args.args[1:], ("/factory:shape 7", "shape"))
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
                        "6": self.wt("6", branch="f/6-x", rebuilds={})})
        r |= {"red": {u(2): ["test", "factory/integrity"]}, "queue_pos": {u(1): 1, u(2): 2, u(7): 3},
              "queued": [{"issue": "9", "reason": "waits for #1 (overlap: a.py)"}], "merge_state": {u(7): "BEHIND"}}
        self.assertEqual(fx.waiting([r]), [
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
        self.assertIn(f"behind: update the branch: {u(7)}", fx.waiting([r]))

    def test_EnrichReadsChecksAndOrder(self):  # one `gh pr list` for checks and merge state; issue bodies for the order
        self.setup_main()
        rollup = [{"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "FAILURE"},
                  {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
                  {"__typename": "StatusContext", "context": "factory/integrity", "state": "ERROR"},
                  {"__typename": "CheckRun", "name": "slow", "status": "IN_PROGRESS", "conclusion": ""}]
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
        self.assertEqual(r["red"], {"u20": ["test", "factory/integrity"], "u21": []})
        self.assertEqual(r["merge_state"], {"u20": "BLOCKED", "u21": "BEHIND"})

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


class Repair(FlowTest):
    U = "https://github.com/o/r/pull/12"

    def setup_pr(self, labels=("factory:conflict",), rollup=()):
        main = self.setup_main()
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
        self.assertEqual((st["rebuilds"], st["repair"], st["ship"]), ({base: 1}, False, "ok"))
        self.assertIn("repaired 1", out)

    def test_ConflictLaunchesOneRepairThenTheCapHolds(self):
        main, wt = self.setup_pr()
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
        self.assertEqual((st["rebuilds"], st["phase"], st["stop"], st["repair"]), ({base: 1}, "build", {}, True))
        code, _, _, launch = self.fx_in(main, self.fake, "advance")  # same base, max_rebuilds = 1: the Blocker stays
        launch.assert_not_called()
        self.assertEqual(self.state(wt)["rebuilds"], {base: 1})
        _, out, _, _ = self.fx_in(main, self.fake, "status")
        self.assertIn("- conflict: fx build 7", out)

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
        self.assertIs(self.state(wt)["repair"], False)  # no label to remove at ship
        launch.reset_mock()
        git(main, "update-ref", "refs/remotes/origin/f/7-thing", fl.git(wt, "rev-parse", "HEAD"))  # red, nobody else pushed: C2 only
        fl.save_state(fl.repo_ctx(wt), rebuilds={})
        self.fx_in(main, self.fake, "advance")
        launch.assert_not_called()
