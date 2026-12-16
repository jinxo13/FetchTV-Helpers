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
        return [ROOT / "fetchtv_upnp.py", *sorted((ROOT / "helpers").glob("*.py"))]

    def test_production_modules_do_not_import_test_code(self):
        offenders = []
        for path in self.production_files():
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                offenders += [f"{path.name}: {n}" for n in names if n.split(".")[0] == "tests"]
        self.assertEqual(offenders, [])

    def test_runs_with_only_the_files_the_dockerfile_copies(self):
        # Dockerfile: COPY helpers/ and fetchtv_upnp.py - no tests/ directory, run from elsewhere.
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(ROOT / "helpers", Path(tmp) / "helpers", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copy(ROOT / "fetchtv_upnp.py", tmp)
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            result = subprocess.run([sys.executable, "fetchtv_upnp.py", "--help"], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr[-800:])
        self.assertIn("--recordings", result.stdout)


if __name__ == "__main__":
    unittest.main()
