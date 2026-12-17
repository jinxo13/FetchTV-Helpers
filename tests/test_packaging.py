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


class ComposeFile(unittest.TestCase):
    """.env only fills in ${...} in docker-compose.yaml; the container sees a variable only if
    `environment:` lists it. These checks keep the file in step with what the programs read."""

    NOT_FOR_DOCKER = {"FETCHTV_DISCOVERY_TIMEOUT", "FETCHTV_BIND"}  # discovery settings: compose uses --ip

    def setUp(self):
        self.compose = (ROOT / "docker-compose.yaml").read_text(encoding="utf-8")

    def test_every_setting_the_programs_read_from_the_environment_reaches_the_container(self):
        import re
        read = set(re.findall(r'env\("(FETCHTV_\w+)"\)', (ROOT / "fetchtv_upnp.py").read_text(encoding="utf-8")))
        read |= set(re.findall(r'environ\.get\("(FETCH_\w+)"', (ROOT / "fetchtv_scheduler.py").read_text(encoding="utf-8")))
        read -= self.NOT_FOR_DOCKER | {"FETCH_STATUS_FILE"}
        self.assertIn("FETCH_INTERVAL_MINUTES", read)  # the pattern above really finds the settings
        missing = sorted(n for n in read if f'{n}: "${{{n}:-' not in self.compose)
        self.assertEqual(missing, [], "listed in no `environment:`, so changing it in .env does nothing")

    def test_the_service_restarts_and_reports_its_health(self):
        self.assertIn("restart: unless-stopped", self.compose)
        self.assertIn("--healthcheck", self.compose)

    def test_the_manual_service_runs_one_download_not_the_scheduler(self):
        once = self.compose[self.compose.index("  fetch-once:"):]
        self.assertIn('entrypoint: ["python", "/app/fetchtv_upnp.py"]', once)


if __name__ == "__main__":
    unittest.main()
