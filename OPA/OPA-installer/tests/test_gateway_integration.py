"""Regression tests for native Gateway integration."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class IntegrationTests(unittest.TestCase):
    def test_check_rejects_unpinned_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            gateway = Path(directory)
            subprocess.run(["git", "init", str(gateway)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(gateway), "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "baseline"], check=True, capture_output=True)
            (gateway / "agent_gateway").mkdir(parents=True)
            (gateway / "agent_gateway/app_gateway.py").touch()
            result = subprocess.run([sys.executable, str(ROOT / "scripts/integrate_gateway_opa.py"), "--gateway", str(gateway), "--check"], capture_output=True, text=True)
            self.assertIn("Expected Gateway", result.stdout)
            self.assertNotIn("patch_sha256", result.stdout)
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertIn('"incompatible_gateway"', result.stdout)
            self.assertFalse((gateway / "docs").exists())

    def test_installer_uses_paired_gateway_dependencies(self):
        for version in ("0.2.11",):
            with self.subTest(version=version):
                self.check_install(version)

    def check_install(self, version):
        module = load_script("install_gateway_opa")
        with tempfile.TemporaryDirectory() as directory:
            gateway = Path(directory)
            (gateway / "pyproject.toml").write_text('[project]\nname="agent-gateway"\n', encoding="utf-8")
            with (
                patch.object(module.host_versions, "check_host", return_value=module.host_versions.PAIRS[version]) as check_host,
                patch.object(sys, "argv", ["installer", "--gateway", str(gateway), "--dev", "--offline"]),
                patch.object(module.shutil, "which", return_value="uv"),
                patch.object(module.subprocess, "run") as run,
            ):
                run.return_value.returncode = 0
                self.assertEqual(module.main(), 0)
            check_host.assert_called_once_with("gateway", gateway.resolve())
            calls = [call.args[0] for call in run.call_args_list]
            self.assertIn("--locked", calls[0])
            self.assertIn("--group", calls[0])
            self.assertIn("--offline", calls[0])
            self.assertEqual(calls[1][1:3], ["pip", "install"])
            for project in module.layout.GATEWAY_PROJECTS:
                self.assertIn(str(project), calls[1])
            self.assertTrue(all(call.kwargs["cwd"] == gateway.resolve() for call in run.call_args_list))


if __name__ == "__main__":
    unittest.main()
