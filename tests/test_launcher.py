"""Offline unit tests for start_researchflow.py and 启动ResearchFlow.command."""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import start_researchflow as launcher  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _make_fake_repo(base: Path, *, with_n8n: bool = True, with_workflow: bool = True) -> Path:
    (base / "workbench").mkdir(parents=True, exist_ok=True)
    (base / "workbench/server.py").write_text("# fake server\n", encoding="utf-8")
    if with_n8n:
        n8n_bin = base / ".n8n-runtime/node_modules/.bin/n8n"
        n8n_bin.parent.mkdir(parents=True, exist_ok=True)
        n8n_bin.write_text("#!/bin/sh\necho 2.50.18\n", encoding="utf-8")
        os.chmod(n8n_bin, 0o755)
    if with_workflow:
        wf = base / "workflows/01b-screening-webhook.json"
        wf.parent.mkdir(parents=True, exist_ok=True)
        wf.write_text(json.dumps({"name": "fake", "nodes": []}), encoding="utf-8")
    return base


class TestWebhookToken(unittest.TestCase):
    def test_creates_reuses_and_sets_0600_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            n8n_dir = Path(tmp) / "n8n-data"
            token1 = launcher.load_or_create_webhook_token(n8n_dir, env={})
            token_path = n8n_dir / ".webhook-token"
            self.assertTrue(token_path.is_file())
            self.assertGreaterEqual(len(token1), 32)
            self.assertEqual(stat.S_IMODE(token_path.stat().st_mode), 0o600)

            # Reuse existing token even if permissions drifted.
            os.chmod(token_path, 0o644)
            token2 = launcher.load_or_create_webhook_token(n8n_dir, env={})
            self.assertEqual(token1, token2)
            self.assertEqual(stat.S_IMODE(token_path.stat().st_mode), 0o600)

    def test_env_token_takes_precedence_without_writing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            n8n_dir = Path(tmp) / "n8n-data"
            env_token = "env-override-token-value-123456"
            token = launcher.load_or_create_webhook_token(
                n8n_dir, env={"RESEARCHFLOW_WEBHOOK_TOKEN": env_token}
            )
            self.assertEqual(token, env_token)
            self.assertFalse((n8n_dir / ".webhook-token").exists())


class TestEnvBuilders(unittest.TestCase):
    def test_n8n_and_workbench_envs_share_token_and_bind_loopback(self):
        token = "shared-loopback-token-xyz"
        fake_llm_key = "sk-fake-secret-do-not-leak-to-n8n"
        base_env = {
            "PATH": "/usr/bin:/bin",
            "LANG": "en_US.UTF-8",
            "RESEARCH_LLM_API_KEY": fake_llm_key,
            "RESEARCH_LLM_BASE_URL": "https://api.example.invalid/v1",
        }
        n8n_env = launcher.build_n8n_env("/tmp/test-n8n-dir", 5679, token, base_env=base_env)
        wb_env = launcher.build_workbench_env(5679, token, base_env=base_env)

        self.assertEqual(n8n_env["N8N_HOST"], "127.0.0.1")
        self.assertEqual(n8n_env["N8N_LISTEN_ADDRESS"], "127.0.0.1")
        self.assertEqual(n8n_env["N8N_PORT"], "5679")
        self.assertEqual(n8n_env["N8N_BLOCK_ENV_ACCESS_IN_NODE"], "false")
        self.assertEqual(n8n_env["N8N_DIAGNOSTICS_ENABLED"], "false")
        self.assertEqual(n8n_env["N8N_VERSION_NOTIFICATIONS_ENABLED"], "false")
        self.assertEqual(n8n_env["RESEARCHFLOW_WEBHOOK_TOKEN"], token)
        self.assertNotIn("RESEARCH_LLM_API_KEY", n8n_env)
        self.assertNotIn("RESEARCH_LLM_BASE_URL", n8n_env)

        self.assertEqual(wb_env["N8N_BASE_URL"], "http://127.0.0.1:5679")
        self.assertEqual(
            wb_env["N8N_WEBHOOK_URL"],
            "http://127.0.0.1:5679/webhook/researchflow-screen",
        )
        self.assertEqual(wb_env["RESEARCHFLOW_WEBHOOK_TOKEN"], token)
        self.assertEqual(n8n_env["RESEARCHFLOW_WEBHOOK_TOKEN"], wb_env["RESEARCHFLOW_WEBHOOK_TOKEN"])


class TestInspectEnv(unittest.TestCase):
    def test_configured_fake_dotenv_redacts_secret_and_extracts_host(self):
        fake_secret = "sk-fake-secret-9876543210-abcdef"
        fake_token = "tok-fake-webhook-secret-value"
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_fake_repo(Path(tmp))
            dotenv = repo / ".env"
            dotenv.write_text(
                "\n".join(
                    [
                        "# comment",
                        "RESEARCH_LLM_BASE_URL=https://llm.example.test:8443/v1",
                        "RESEARCH_LLM_MODEL=demo-model-x",
                        f"RESEARCH_LLM_API_KEY={fake_secret}",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            report = launcher.inspect_env(
                root=repo,
                wb_port=_free_port(),
                n8n_port=_free_port(),
                data_dir=repo / "data",
                n8n_dir=repo / "n8n-data",
                env={"RESEARCHFLOW_WEBHOOK_TOKEN": fake_token},
                env_file=dotenv,
            )
            text = launcher.format_env_report(report)
            serialized = json.dumps(report, ensure_ascii=False)

            self.assertTrue(report["ok"])
            self.assertTrue(report["llm"]["configured"])
            self.assertEqual(report["llm"]["model"], "demo-model-x")
            self.assertEqual(report["llm"]["endpointHost"], "llm.example.test")
            self.assertEqual(report["llm"]["source"], "dotenv")
            self.assertEqual(report["n8n"]["version"], "2.50.18")
            self.assertTrue(report["token"]["envSet"])

            for forbidden in (fake_secret, fake_token, "https://llm.example.test:8443/v1"):
                self.assertNotIn(forbidden, text)
                self.assertNotIn(forbidden, serialized)

    def test_unconfigured_llm_and_missing_workflow_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_fake_repo(Path(tmp), with_workflow=False)
            dotenv = repo / ".env"
            report = launcher.inspect_env(
                root=repo,
                wb_port=_free_port(),
                n8n_port=_free_port(),
                data_dir=repo / "data",
                n8n_dir=repo / "n8n-data",
                env={},
                env_file=dotenv,
            )
            self.assertFalse(report["ok"])
            self.assertFalse(report["llm"]["configured"])
            self.assertIsNone(report["llm"]["endpointHost"])
            self.assertFalse(report["workflow"]["exists"])

            skipped = launcher.inspect_env(
                root=repo,
                wb_port=_free_port(),
                n8n_port=_free_port(),
                data_dir=repo / "data",
                n8n_dir=repo / "n8n-data",
                env={},
                env_file=dotenv,
                skip_n8n=True,
            )
            self.assertTrue(skipped["ok"])
            self.assertIn("n8n 未启动，一键工作流不可用", launcher.format_env_report(skipped))

    def test_dotenv_sk_secret_never_leaks_even_when_partially_configured(self):
        fake_secret = "sk-fake-secret-partial-only-1111"
        with tempfile.TemporaryDirectory() as tmp:
            repo = _make_fake_repo(Path(tmp))
            dotenv = repo / ".env"
            dotenv.write_text(f"RESEARCH_LLM_API_KEY={fake_secret}\n", encoding="utf-8")
            report = launcher.inspect_env(
                root=repo,
                wb_port=_free_port(),
                n8n_port=_free_port(),
                data_dir=repo / "data",
                n8n_dir=repo / "n8n-data",
                env={},
                env_file=dotenv,
            )
            self.assertFalse(report["llm"]["configured"])
            self.assertNotIn(fake_secret, launcher.format_env_report(report))
            self.assertNotIn(fake_secret, json.dumps(report, ensure_ascii=False))


class TestCheckOnlySubprocess(unittest.TestCase):
    def test_check_only_skip_n8n_exits_zero_and_redacts_secrets(self):
        fake_secret = "sk-fake-secret-cli-check-2222"
        fake_token = "tok-fake-cli-check-3333"
        env = dict(os.environ)
        env["RESEARCH_LLM_API_KEY"] = fake_secret
        env["RESEARCHFLOW_WEBHOOK_TOKEN"] = fake_token
        completed = subprocess.run(
            [
                sys.executable,
                "-B",
                str(ROOT / "start_researchflow.py"),
                "--check-only",
                "--skip-n8n",
                "--wb-port",
                str(_free_port()),
                "--n8n-port",
                str(_free_port()),
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        combined = completed.stdout + completed.stderr
        self.assertEqual(completed.returncode, 0, msg=combined)
        self.assertIn("ResearchFlow 环境检查", combined)
        self.assertIn("n8n 未启动，一键工作流不可用", combined)
        self.assertNotIn(fake_secret, combined)
        self.assertNotIn(fake_token, combined)


class TestWorkflowActivationHelper(unittest.TestCase):
    def test_import_publish_and_verify_with_injected_stable_id(self):
        calls: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[1] == "import:workflow":
                input_arg = next(a for a in cmd if a.startswith("--input="))
                staged_path = Path(input_arg.split("=", 1)[1])
                staged_data = json.loads(staged_path.read_text(encoding="utf-8"))
                self.assertEqual(staged_data["id"], launcher.DEFAULT_WORKFLOW_ID)
                return subprocess.CompletedProcess(cmd, 0, "ok\n", "")
            if cmd[1] == "publish:workflow":
                self.assertIn(f"--id={launcher.DEFAULT_WORKFLOW_ID}", cmd)
                return subprocess.CompletedProcess(cmd, 0, "ok\n", "")
            if cmd[1] == "list:workflow":
                return subprocess.CompletedProcess(cmd, 0, f"{launcher.DEFAULT_WORKFLOW_ID}\n", "")
            raise AssertionError(f"unexpected cmd: {cmd}")

        with tempfile.TemporaryDirectory() as tmp:
            wf_path = Path(tmp) / "01b-screening-webhook.json"
            wf_path.write_text(json.dumps({"name": "screening webhook", "nodes": []}), encoding="utf-8")
            wf_id = launcher.import_and_activate_workflow(
                Path("/fake/n8n"),
                wf_path,
                Path(tmp) / "n8n-dir",
                {"RESEARCHFLOW_WEBHOOK_TOKEN": "tok"},
                runner=fake_runner,
            )
            self.assertEqual(wf_id, launcher.DEFAULT_WORKFLOW_ID)
            # Original workflow JSON must remain untouched.
            self.assertNotIn("id", json.loads(wf_path.read_text(encoding="utf-8")))
            self.assertEqual([c[1] for c in calls], ["import:workflow", "publish:workflow", "list:workflow"])


class TestCommandLaunchers(unittest.TestCase):
    def test_old_command_unchanged_and_new_command_executable(self):
        old_cmd = ROOT / "启动科研工作台.command"
        new_cmd = ROOT / "启动ResearchFlow.command"

        self.assertTrue(old_cmd.is_file())
        self.assertTrue(os.access(old_cmd, os.X_OK))
        self.assertEqual(
            old_cmd.read_text(encoding="utf-8"),
            "#!/bin/zsh\n"
            "set -eu\n"
            'cd -- "$(dirname -- "$0")"\n'
            "if [[ -x /opt/homebrew/bin/python3 ]]; then\n"
            "  exec /opt/homebrew/bin/python3 workbench/server.py --open\n"
            "fi\n"
            "exec python3 workbench/server.py --open\n",
        )

        self.assertTrue(new_cmd.is_file())
        self.assertTrue(os.access(new_cmd, os.X_OK))
        new_text = new_cmd.read_text(encoding="utf-8")
        self.assertTrue(new_text.startswith("#!/bin/zsh\n"))
        self.assertIn('cd -- "$(dirname -- "$0")"', new_text)
        self.assertIn("/opt/homebrew/bin/python3", new_text)
        self.assertIn("start_researchflow.py --open", new_text)


if __name__ == "__main__":
    unittest.main()
