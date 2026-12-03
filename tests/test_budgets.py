"""Size budgets (spec: Size budgets; D16) and the stdlib-only rule (D2). Lines are physical lines."""
import ast, re, subprocess, sys, unittest

from tests.helpers import CORE

BUDGETS = {
    "plugins/factory/hooks/stop_verify.py": 150,
    "plugins/factory/hooks/test_lock.py": 80,
    "plugins/factory/hooks/reinject.py": 60,
    "plugins/factory/lib/factory_lib.py": 284,  # owner 2026-11-27: raised from 200 (Windows Job Object tree kill); 2026-11-28: to 260 (G6, Phase 1c); D27: to 265 (audit A1); D30: to 280 (queue order, flow keys); 2026-12-02: to 282 (empty or malformed packet headings, G5; owner); 2026-12-03: to 283 (two keys on one heading, G5; owner); 2026-12-03: to 284 (the refusal says why the defaults apply; owner)
    "plugins/factory/skills/idea/SKILL.md": 51,  # D23: it now holds the interview; 2026-12-03: 51 (slices CLI-only; owner)
    "plugins/factory/skills/shape/SKILL.md": 60,
    "plugins/factory/skills/onboard/SKILL.md": 70,  # new in Phase 3 (D26), stated to the owner
    "bin/fx": 440,  # owner 2026-11-27: raised from 220 to 340 (waiting list, pin check, ship), then to 345 (setup); 2026-11-28: to 375 (G6, Phase 1c); D27: to 385 (audit A4, B3, B4); D28: to 392 (audit C, Blocker answers); D30: to 410 (fx_flow wiring), then 420, 425, 430 (all owner); 2026-12-02: to 438 (fx shape keeps the issue's branch, fx ship's F4 check; owner); 2026-12-03: to 440 (a worktree off its branch after a retitle; owner)
    "bin/fx.cmd": 1,
    "bin/fx_flow.py": 835,  # new (D30); owner: 260 -> 360 (slices) -> 430 (review round 3) -> 510 (conflict repair) -> 530 (its review fixes) -> 835 (slices)
    "ci/gates.py": 215,  # D27: raised from 200 (audit A2, A3: tier history, acceptance lock)
    "ci/tier.py": 200,
    "ci/integrity.py": 200,
    "ci/merger.py": 196,  # new in Phase 2 (D24), stated to the owner; D30: to 170 (the merge queue), then 196 by the owner
    "metrics/ledger.py": 151,  # 2026-12-02: to 151 (headerless weekly.csv; owner)
    "metrics/report.py": 180,  # new in Phase 3 (D26), stated to the owner
}
CODE_DIRS = ("ci", "plugins/factory", "bin", "metrics", "user")
LOCAL_MODULES = {"factory_lib", "gates", "tier", "integrity", "merger", "ledger", "fx_flow"}
PILOT_NAMES = re.compile(r"livlyte|seif-livlyte|seifhamdy")


def code_files():
    out = []
    for d in CODE_DIRS:
        out += [p for p in (CORE / d).rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    return out


class Budgets(unittest.TestCase):
    def test_WithinBudget(self):
        for rel, limit in BUDGETS.items():
            with self.subTest(rel):
                n = len((CORE / rel).read_bytes().splitlines())
                self.assertLessEqual(n, limit, f"{rel}: {n} lines > budget {limit}. Ask the owner; don't raise it silently.")

    def test_StdlibOnly(self):
        allowed = set(sys.stdlib_module_names) | LOCAL_MODULES
        for p in code_files():
            if p.suffix != ".py" and p.name != "fx":
                continue
            with self.subTest(str(p.relative_to(CORE))):
                tree = ast.parse(p.read_text("utf-8"))
                mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
                mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module and not n.level}
                self.assertEqual(mods - allowed, set())

    def test_NoPilotNamesInCore(self):  # D11: pilot specifics live in overlays, never in core code
        for p in code_files():
            with self.subTest(str(p.relative_to(CORE))):
                self.assertIsNone(PILOT_NAMES.search(p.read_text("utf-8", errors="replace")))

    def test_FilesAreLf(self):
        tracked = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", *CODE_DIRS, "tests"], cwd=CORE,
                                 capture_output=True, text=True, check=True).stdout.split()
        for rel in tracked:
            with self.subTest(rel):
                self.assertNotIn(b"\r\n", (CORE / rel).read_bytes())


if __name__ == "__main__":
    unittest.main()
