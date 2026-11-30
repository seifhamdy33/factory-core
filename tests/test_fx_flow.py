"""bin/fx_flow.py (D30): the merge queue as bare fx shows it, and the conflict label's end in fx ship."""
import argparse, contextlib, io, json
from unittest import mock

from tests.helpers import FactoryTest, fl, git, write
from tests import test_fx as tfx
from tests.test_fx import FakeRun, fx, pr, repo_entry

flow = fx.flow


class FlowTest(FactoryTest):
    main_repo, worktree, fx_in = tfx.Flows.main_repo, tfx.Flows.worktree, tfx.Flows.fx_in
    remote_head, OK = tfx.Flows.remote_head, tfx.Flows.OK

    def setup_main(self, cfg='project = "demo"\n'):
        main = self.main_repo(cfg=cfg)
        write(main / "README.md", "# demo\n")
        git(main, "add", "-A")
        git(main, "commit", "-q", "-m", "code")
        self.remote_head(main)
        self.main = main
        return main


class Down(FakeRun):
    """FakeRun for one repo's gh; a command that starts with one of `down` fails as gh does when GitHub answers 504."""
    def __init__(self, gh, down=()):
        super().__init__(gh)
        self.down = down

    def __call__(self, cmd, *a, **k):
        line = " ".join(map(str, cmd))
        if any(line.startswith(d) for d in self.down):
            fx.refuse(f"`{line[:12]}` failed: HTTP 504", "fix the cause above, then rerun")
        return self.only(list(map(str, cmd)), super().__call__(cmd, *a, **k))

    def only(self, cmd, out):  # real gh prints the fields `--json` names and no others
        if cmd[0] != "gh" or "--json" not in cmd or not out.startswith(("{", "[")):
            return out
        fields = set(cmd[cmd.index("--json") + 1].split(",")) | {"author"}  # FakeRun's own default author stays
        try:
            got = json.loads(out)
        except ValueError:
            return out
        row = lambda d: {k: v for k, v in d.items() if k in fields}  # noqa: E731
        return json.dumps(row(got) if isinstance(got, dict) else [row(d) for d in got])


def url(n):
    return f"https://github.com/o/r/pull/{n}"


def opened(n, issue, labels=(), **kw):  # a row of the real `gh pr list --json number,url,state,headRefName,labels,...`
    return {"number": n, "url": url(n), "state": "OPEN", "headRefName": f"f/{issue}-x", "body": f"Closes #{issue}",
            "labels": [{"name": x} for x in labels], "isDraft": False, "isCrossRepository": False, **kw}


def check(name, conclusion, status="COMPLETED"):  # the two row kinds of a real statusCheckRollup
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion}


def status(context, state):
    return {"__typename": "StatusContext", "context": context, "state": state}


def view(*rollup):  # `gh pr view <n> --json baseRefName,headRefOid,statusCheckRollup`
    return {"baseRefName": "main", "headRefOid": "abc", "statusCheckRollup": list(rollup)}


class MergeQueue(FlowTest):
    def status(self, gh, down=(), cfg='project = "demo"\n', cmd=("status",)):  # -> (lines under Waiting on you, stderr)
        main = self.setup_main(cfg)
        rest = {"gh issue view": {"body": ""}, "gh pr view": view(), "gh pr list": []}  # after `gh`: the first match answers
        code, out, err, _ = self.fx_in(main, Down(gh | {k: v for k, v in rest.items() if k not in gh}, down), *cmd)
        self.assertEqual(code, 0, err)
        return [x[2:] for x in out.split("Waiting on you:")[1].split("\n\n")[0].splitlines() if x.startswith("- ")], err

    OPEN = "gh pr list -R o/r --state open"

    def test_LinesInQueueOrder(self):
        prs = [opened(21, 6), opened(20, 5), opened(22, 7, ["factory:conflict"]), opened(23, 8, isDraft=True)]
        lines, _ = self.status({self.OPEN: prs, "gh pr list": prs, "gh issue view 5": {"body": "Depends on #6"}})  # in both lists: one line each
        self.assertEqual(lines, [f"merge queue: {url(21)} (position 1)",  # #5 depends on #6: its PR goes after
                                 f"merge queue: {url(20)} (position 2)",
                                 "conflict: fx build 7", f"review/merge: {url(23)}"])

    def test_RedChecksAreABlocker(self):  # C2, with the merger's idea of red, from both kinds of row
        rollup = [check("lint", "SUCCESS"), check("skip", "SKIPPED"), check("slow", "", "IN_PROGRESS"), status("factory/tier", "PENDING"),
                  check("test", "FAILURE"), status("factory/integrity", "ERROR"), check("e2e", "CANCELLED"), check("t", "TIMED_OUT"),
                  check("boot", "STARTUP_FAILURE"), check("act", "ACTION_REQUIRED"), check("old", "STALE")]
        lines, _ = self.status({self.OPEN: [opened(20, 5)], "gh pr view 20": view(*rollup)})
        self.assertEqual(lines, ["CI red: fx build 5 (test, factory/integrity, e2e, t, boot, act, old)"])

    def test_PendingChecksAreNotRed(self):
        rollup = [check("slow", "", "IN_PROGRESS"), check("q", None, "QUEUED"), status("factory/tier", "PENDING")]
        self.assertEqual(self.status({self.OPEN: [opened(20, 5)], "gh pr view 20": view(*rollup)})[0],
                         [f"merge queue: {url(20)} (position 1)"])

    BEHIND = "gh api repos/o/r/compare/main...abc"  # GitHub's mergeStateStatus says BEHIND only with branch protection (D25)

    def test_BehindOnlyMattersWithoutTheMergersUpdates(self):
        self.assertEqual(self.status({self.OPEN: [opened(20, 5)], self.BEHIND: {"behind_by": 2}})[0],
                         [f"merge queue: {url(20)} (position 1)"])

    def test_BehindWithTheKillSwitch(self):
        cfg = 'project = "demo"\n[authority]\nupdate_branches = false\n'
        for n, want in ((2, f"behind: update the branch: {url(20)}"), (0, f"merge queue: {url(20)} (position 1)")):
            with self.subTest(n):
                got = {self.OPEN: [opened(20, 5)], self.BEHIND: {"behind_by": n}, "gh pr view 20": view()}
                with mock.patch.object(fx, "run", Down(got)):
                    r = {"key": None, "repo": "o/r", "prs": [], "wts": {}, "cfg": fl.load_cfg_text(cfg)}
                    flow.enrich(r)
                    self.assertEqual(fx.waiting([r]), [want])

    def test_TheKillSwitchWithAFailedReadOrAnOddBase(self):
        cfg = fl.load_cfg_text('project = "demo"\n[authority]\nupdate_branches = false\n')
        for down, base, want in ((("gh pr view",), "main", f"merge queue: {url(20)} (position 1)"),
                                 ((), "release/1", f"behind: update the branch: {url(20)}")):
            with self.subTest(base):
                gh = {self.OPEN: [opened(20, 5)], "gh pr view 20": view() | {"baseRefName": base},
                      "gh api repos/o/r/compare/release%2F1...abc": {"behind_by": 2}}
                with mock.patch.object(fx, "run", Down(gh, down)):
                    r = {"key": None, "repo": "o/r", "prs": [], "wts": {}, "cfg": cfg}
                    flow.enrich(r)
                    self.assertEqual(fx.waiting([r]), [want])

    def test_BrokenJsonCostsOnlyItsOwnLine(self):  # a truncated answer
        lines, err = self.status({self.OPEN: [opened(20, 5)], "gh pr view 20": '{"statusCheckRollup": ['})
        self.assertEqual(lines, [f"merge queue: {url(20)} (position 1)"])
        self.assertIn("fx: checks of #20 unknown", err)

    def test_MergedPrsStayForCleaning(self):  # the open list replaces only the open ones
        r = {"key": None, "repo": "o/r", "prs": [opened(9, 3, state="MERGED")], "wts": {}, "cfg": fl.load_cfg_text("")}
        with mock.patch.object(fx, "run", Down({self.OPEN: [opened(20, 5)], "gh pr view": view()})):
            flow.enrich(r)
        self.assertEqual(sorted(p["number"] for p in r["prs"]), [9, 20])

    def test_AWorkspaceDependencyNeverHidesABlocker(self):  # C2 and a conflict come before "merge db PR ... first"
        db = repo_entry("db", [pr(9, "f/3-x")], {"3": {"path": self.tmp, "state": {"branch": "f/3-x", "parent": "1", "pr": pr(9, "f/3-x")["url"]}}})
        for labels, red, want in ((["factory:conflict"], [], "conflict: fx build api#5"), ([], ["t"], "CI red: fx build api#5 (t)"),
                                  ([], [], f"merge db PR {db['prs'][0]['url']} first: {pr(20, 'f/5-x')['url']}")):
            with self.subTest(want):
                p = pr(20, "f/5-x", labels=labels)
                api = repo_entry("api", [p], {"5": {"path": self.tmp, "state": {"branch": "f/5-x", "parent": "1", "pr": p["url"]}}})
                api["flow"] = {p["url"]: {"pos": 1, "red": red, "behind": False}}
                self.assertIn(want, fx.waiting([db, api]))

    def test_AnOldPrPastGhsDefaultLimitIsSeen(self):  # the list is newest first: the head of the queue is its tail
        prs = [opened(100 + i, 0, headRefName=f"dependabot/{i}") for i in range(40)] + [opened(1, 5)]
        lines, _ = self.status({self.OPEN + " --limit 1000": prs, self.OPEN: prs[:30], "gh pr list -R o/r --state all": prs[:30],
                                "gh pr view 1 ": view(check("t", "FAILURE"))})
        self.assertEqual(lines, ["CI red: fx build 5 (t)"])

    def test_ForksAreNotFactoryPrs(self):  # a stranger's branch named like ours
        fork = opened(20, 5, isCrossRepository=True)
        self.assertEqual(self.status({self.OPEN: [fork], "gh pr list": [fork]})[0], [])

    def test_ForksAreNotFactoryPrsWithoutTheQueueEither(self):
        fork = opened(20, 5, isCrossRepository=True)
        self.assertEqual(self.status({"gh pr list -R o/r --state all": [fork]}, down=(self.OPEN,))[0], [])

    def test_OrderFollowsTheClosingIssue(self):  # not the number in the branch name
        prs = [opened(20, 9, body="Closes #5"), opened(21, 6)]
        lines, _ = self.status({self.OPEN: prs, "gh issue view 5": {"body": "Depends on #6"}})
        self.assertEqual(lines, [f"merge queue: {url(20)} (position 2)", f"merge queue: {url(21)} (position 1)"])

    def test_AFailedCallCostsOnlyItsOwnLine(self):
        prs = [opened(21, 6), opened(20, 5)]
        lines, err = self.status({self.OPEN: prs, "gh pr view 21": view(check("t", "FAILURE"))}, down=("gh pr view 20", "gh issue view 5"))
        self.assertEqual(lines, ["CI red: fx build 6 (t)", f"merge queue: {url(20)} (position 1)"])
        self.assertIn("fx: checks of #20 unknown", err)
        self.assertIn("fx: #5's dependencies unknown", err)

    def test_StatusSurvivesAFailingList(self):
        lines, err = self.status({"gh pr list -R o/r --state all": [opened(20, 5)]}, down=(self.OPEN,))
        self.assertEqual(lines, [f"review/merge: {url(20)}"])
        self.assertIn("fx: merge queue unknown", err)

    def test_AHugeNumberInAnIssueBodyDoesNotCrashFx(self):  # Python refuses int() over 4300 digits
        prs = [opened(21, 6), opened(20, 5)]
        lines, _ = self.status({self.OPEN: prs, "gh issue view 5": {"body": "Depends on #" + "9" * 4400}})
        self.assertEqual(lines, [f"merge queue: {url(21)} (position 2)", f"merge queue: {url(20)} (position 1)"])

    def test_AHugeNumberInAPrBodyCostsOnlyThatPr(self):
        prs = [opened(21, 6, body="Closes #" + "9" * 4400), opened(20, 5)]
        lines, err = self.status({self.OPEN: prs})
        self.assertEqual(lines, [f"review/merge: {url(21)}", f"merge queue: {url(20)} (position 1)"])
        self.assertIn("fx: #21: ", err)

    def test_EveryRepoOfAWorkspaceIsRead(self):  # and each call names its own repo: the same PR number is red in one only
        def row(key):
            return opened(20, 5, url=f"https://github.com/o/{key}/pull/20")
        two = [opened(22, 7, url="https://github.com/o/db/pull/22"), row("db")]
        fake = Down({"gh pr list -R o/db --state open": two, "gh pr list -R o/api --state open": [row("api")],
                     "gh issue view 5 -R o/db": {"body": "Depends on #7"}, "gh issue view 7 -R o/db": {"body": ""},
                     "gh pr view 20 -R o/api": view(check("t", "failure")), "gh pr view 20 -R o/db": view(), "gh pr view 22 -R o/db": view()})
        repos = [repo_entry("db", [], {}), repo_entry("api", [], {})]
        with mock.patch.object(fx, "collect", return_value=repos), mock.patch.object(fx, "run", fake), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            fx.cmd_status(argparse.Namespace(cmd="status"))
        self.assertEqual(err.getvalue(), "")
        self.assertIn("- merge queue: https://github.com/o/db/pull/22 (position 1)", out.getvalue())
        self.assertIn("- merge queue: https://github.com/o/db/pull/20 (position 2)", out.getvalue())
        self.assertIn("- CI red: fx build api#5 (t)", out.getvalue())

    def test_OnePrNeedsNoDependencies(self):  # no issue call for a queue of one
        fake = Down({self.OPEN: [opened(20, 5)], "gh pr view 20": view()})
        r = {"key": None, "repo": "o/r", "prs": [], "wts": {}, "cfg": fl.load_cfg_text("")}
        with mock.patch.object(fx, "run", fake):
            flow.enrich(r)
        self.assertEqual([c for c in fake.calls if c[:3] == ["gh", "issue", "view"]], [])

    def test_APrWithoutClosesUsesItsBranch(self):
        prs = [opened(20, 5, body="no keyword"), opened(21, 6)]
        lines, _ = self.status({self.OPEN: prs, "gh issue view 5": {"body": "Depends on #6"}})
        self.assertEqual(lines, [f"merge queue: {url(20)} (position 2)", f"merge queue: {url(21)} (position 1)"])

    def test_AnUnapprovedT3ShowsItsConflictAndCiToo(self):  # integrity alone is red until the approver labels it: not CI
        ask = f"as the-approver, add `spec-approved`: {pr(20, 'f/5-x')['url']}"
        for labels, red, want in (([], ["factory/integrity"], [ask]), ([], [], [ask]),
                                  ([], ["factory/integrity", "t"], [ask, "CI red: fx build 5 (t)"]),
                                  (["factory:conflict"], [], [ask, "conflict: fx build 5"])):
            with self.subTest(labels=labels, red=red):
                p = pr(20, "f/5-x", labels=labels)
                r = repo_entry(None, [p], {"5": {"path": self.tmp, "state": {"branch": "f/5-x", "tier": 3, "pr": p["url"]}}})
                r["flow"] = {p["url"]: {"pos": 1, "red": red, "behind": None}}
                self.assertEqual(fx.waiting([r]), want)

    def test_AnApprovedT3sRedIntegrityIsRed(self):
        p = pr(20, "f/5-x", labels=["spec-approved"])
        r = repo_entry(None, [p], {"5": {"path": self.tmp, "state": {"branch": "f/5-x", "tier": 3, "pr": p["url"]}}})
        r["flow"] = {p["url"]: {"pos": 1, "red": ["factory/integrity"], "behind": None}}
        self.assertEqual(fx.waiting([r]), ["CI red: fx build 5 (factory/integrity)"])

    def test_ACycleIsReportedOnce(self):
        gh = {self.OPEN: [opened(20, 5), opened(21, 6)], "gh issue view 5": {"body": "Depends on #6"},
              "gh issue view 6": {"body": "Depends on #5"}}
        _, err = self.status(gh, cmd=())  # bare fx
        self.assertEqual(err.count("fx: dependency cycle: #20, #21 (ordered by number)"), 1, err)

    def test_ARepoWithoutGitHubIsSkipped(self):
        r = {"repo": None, "prs": [], "cfg": fl.load_cfg_text("")}
        with mock.patch.object(fx, "run", FakeRun()) as run:
            flow.enrich(r)
        self.assertEqual((run.calls, "flow" in r), ([], False))

    def test_WorkspaceLinesCarryTheKey(self):
        r = repo_entry("api", [pr(1, "f/1-x"), pr(2, "f/2-x", labels=["factory:conflict"])], {})
        r["flow"] = {r["prs"][0]["url"]: {"pos": 1, "red": ["t"], "behind": False}}
        self.assertEqual(fx.waiting([r]), ["CI red: fx build api#1 (t)", "conflict: fx build api#2"])


class ConflictLabel(FlowTest):
    def ship(self, labels, down=()):
        _, wt, ctx = self.worktree()
        write(ctx["work"] / "packet.md", tfx.PACKET)
        fake = self.fake = Down({"gh pr list": [{"number": 12, "url": url(12), "labels": [{"name": x} for x in labels]}],
                          "git push": "", "gh pr edit": "", "gh issue view": {"title": "T"}}, down)
        code, _, err, _ = self.fx_in(wt, fake, "ship", "7", verify=self.OK)
        return code, err, (fl.load_json(ctx["work"] / "state.json") or {}).get("ship")

    REMOVE = f"gh pr edit {url(12)} -R o/r --remove-label factory:conflict"

    def test_ShipTakesItOff(self):  # fx build resolved the conflict: the PR rejoins the merger's queue
        code, err, ship = self.ship(["factory:conflict", "tier:T1"])
        self.assertEqual((code, ship), (0, "ok"), err)
        self.assertIn(self.REMOVE, [" ".join(c) for c in self.fake.calls])
        self.assertIn("labels", next(c for c in self.fake.calls if c[:3] == ["gh", "pr", "list"])[-1].split(","))  # or gh leaves them out

    def test_NoLabelNoCall(self):
        code, err, _ = self.ship(["tier:T1"])
        self.assertEqual(code, 0, err)
        self.assertFalse([c for c in self.fake.calls if "--remove-label" in c])

    def test_AFailedRemovalIsReported(self):  # the merger skips a labelled PR: never a silent ok
        code, _, ship = self.ship(["factory:conflict"], down=(self.REMOVE,))
        self.assertEqual((code, ship), (1, "failed:label"))

    def test_ALabelAddedWhileVerifyRanComesOffToo(self):  # verify --full can take an hour
        _, wt, ctx = self.worktree()
        write(ctx["work"] / "packet.md", tfx.PACKET)
        row, lists = {"number": 12, "url": url(12), "labels": [], "isCrossRepository": False}, []

        class Later(Down):
            def __call__(self, cmd, *a, **k):
                if list(map(str, cmd[:3])) == ["gh", "pr", "list"]:
                    lists.append(1)
                    self.gh["gh pr list"] = [row | {"labels": [{"name": flow.CONFLICT}] if len(lists) > 1 else []}]
                return super().__call__(cmd, *a, **k)
        fake = Later({"gh pr list": [], "git push": "", "gh pr edit": "", "gh issue view": {"title": "T"}})
        code, _, err, _ = self.fx_in(wt, fake, "ship", "7", verify=self.OK)
        self.assertEqual(code, 0, err)
        self.assertIn(self.REMOVE, [" ".join(c) for c in fake.calls])

    def test_AForksPrIsNotOurs(self):  # `gh pr list --head` ignores the owner: a stranger's f/7-... would be edited
        _, wt, ctx = self.worktree()
        write(ctx["work"] / "packet.md", tfx.PACKET)
        fork = {"number": 66, "url": url(66), "labels": [{"name": flow.CONFLICT}], "isCrossRepository": True}
        fake = Down({"gh pr list": [fork], "gh pr create": url(67), "gh pr edit": "", "gh issue view": {"title": "T"}})
        code, _, err, _ = self.fx_in(wt, fake, "ship", "7", verify=self.OK)
        self.assertEqual(code, 0, err)
        self.assertTrue(fake.has("gh", "pr", "create"))
        self.assertFalse(fake.has("gh", "pr", "edit"))
