"""Guards against shipping code that only works from inside the repository checkout."""

import ast
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ProductionCodeIsSelfContained(unittest.TestCase):
    def production_files(self):
        return [ROOT / "fetchtv_upnp.py", ROOT / "fetchtv_scheduler.py", *sorted((ROOT / "helpers").glob("*.py"))]

    def test_production_modules_do_not_import_test_code(self):
        offenders = []
        for path in self.production_files():
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                offenders += [f"{path.name}: {n}" for n in names if n.split(".")[0] == "tests"]
        self.assertEqual(offenders, [])

    def test_runs_with_only_the_files_the_dockerfile_copies(self):
        # Dockerfile: COPY helpers/, fetchtv_upnp.py and fetchtv_scheduler.py - no tests/ directory.
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(ROOT / "helpers", Path(tmp) / "helpers", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copy(ROOT / "fetchtv_upnp.py", tmp)
            shutil.copy(ROOT / "fetchtv_scheduler.py", tmp)
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            result = subprocess.run([sys.executable, "fetchtv_upnp.py", "--help"], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=60)
            scheduler = subprocess.run([sys.executable, "fetchtv_scheduler.py", "--healthcheck"], cwd=tmp, env={**env, "FETCH_STATUS_FILE": f"{tmp}/none.json"},
                                       capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("--recordings", result.stdout)
        self.assertEqual(scheduler.returncode, 1, scheduler.stderr[-800:])  # unhealthy (nothing has run), but it starts
        self.assertIn("scheduler has not started", scheduler.stdout)


if __name__ == "__main__":
    unittest.main()
