import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

import reflop_training as training


ENTRY = Path(training.__file__)
JOB_ARGS = ["--backend", "reflop", "--server", "gpu-lab"]
SERVER_LIST = (
    "* default-other    ssh  alice@example.invalid              as me  key public-fingerprint\n"
    "  gpu-lab          tls  192.0.2.10:7460                    as me  key public-fingerprint\n"
)


def _torch_loads():
    # A present but broken install (for example a missing CUDA library) should skip,
    # not error, so guard on the import itself rather than on find_spec.
    try:
        import torch  # noqa: F401
    except Exception:
        return False
    return True


TORCH_LOADS = _torch_loads()


class TrainingEntryTests(unittest.TestCase):
    def setUp(self):
        self.device = SimpleNamespace(type="reflop")
        self.client = SimpleNamespace(
            device=Mock(return_value=self.device),
            close=Mock(),
            UnsupportedOperatorError=type("UnsupportedOperatorError", (RuntimeError,), {}),
            OutOfMemoryError=type("OutOfMemoryError", (RuntimeError,), {}),
        )
        self.torch = object()
        self.list_servers = self.enter(
            patch.object(subprocess, "run", return_value=SimpleNamespace(stdout=SERVER_LIST))
        )
        self.enter(patch.object(sys, "platform", "linux"))
        self.enter(patch.dict(training.os.environ, {"REFLOP_LOCAL": ""}))
        self.version = self.enter(patch.object(training.metadata, "version", return_value="0.6.1"))
        self.load = self.enter(
            patch.object(training, "load_training_client", return_value=(self.client, self.torch))
        )
        self.train = self.enter(
            patch.object(training, "train_synthetic_lora", return_value={"steps": 16, "final_loss": 0.01})
        )

    def enter(self, manager):
        # TestCase.enterContext needs Python 3.11+; this keeps the suite on 3.10.
        value = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return value

    def invoke(self, args=JOB_ARGS):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = training.main(args)
        return code, out.getvalue(), err.getvalue()

    def assert_preflight_error(self, error, args=JOB_ARGS):
        code, out, err = self.invoke(args)
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err.startswith(error + ":"), err)
        self.client.device.assert_not_called()
        self.train.assert_not_called()

    def test_requires_opt_in_and_rejects_url_or_command_arguments(self):
        self.assert_preflight_error("BACKEND_DISABLED", [])
        self.assert_preflight_error("PAIRING_ALIAS_REQUIRED", JOB_ARGS[:2])
        for alias in ["https://example.invalid", "my host", "x;whoami"]:
            self.assert_preflight_error("PAIRING_ALIAS_REQUIRED", [*JOB_ARGS[:3], alias])
        self.version.assert_not_called()
        self.list_servers.assert_not_called()

    def test_platform_environment_and_version_checks_precede_pairing(self):
        with patch.object(sys, "platform", "win32"):
            self.assert_preflight_error("UNSUPPORTED_PLATFORM")
        with patch.dict(training.os.environ, {"REFLOP_LOCAL": "cuda"}):
            self.assert_preflight_error("LOCAL_OVERRIDE")
        self.version.side_effect = training.metadata.PackageNotFoundError("reflop")
        self.assert_preflight_error("CLIENT_MISSING")
        self.version.side_effect = None
        self.version.return_value = "0.6.0"
        self.assert_preflight_error("CLIENT_VERSION")
        self.list_servers.assert_not_called()
        self.load.assert_not_called()

    def test_pairing_must_exist_and_identify_unique_tls_transport(self):
        for listing, error in [
            ("* gpu-lab-other     tls  address  as owner  key fingerprint\n", "PAIRING_NOT_FOUND"),
            ("* gpu-lab           ssh  address  as owner  key fingerprint\n", "TLS_PAIRING_REQUIRED"),
            (SERVER_LIST * 2, "TLS_PAIRING_REQUIRED"),
        ]:
            with self.subTest(error=error, listing=listing):
                self.list_servers.return_value.stdout = listing
                self.assert_preflight_error(error)
        self.load.assert_not_called()

    def test_pairing_listing_errors_are_redacted(self):
        self.list_servers.side_effect = subprocess.CalledProcessError(1, "reflop", stderr="private")
        self.assert_preflight_error("PAIRING_CHECK_FAILED")
        self.list_servers.side_effect = subprocess.TimeoutExpired("reflop", 15)
        self.assert_preflight_error("PAIRING_CHECK_TIMEOUT")
        self.load.assert_not_called()

    def test_preflight_uses_only_the_selected_remote_gpu_without_training(self):
        code, out, err = self.invoke([*JOB_ARGS, "--preflight"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["status"], "preflight-ok")
        self.list_servers.assert_called_once_with(
            [sys.executable, "-I", "-c", training.LIST_SERVERS, "servers"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=15, check=True,
        )
        self.client.device.assert_called_once_with(
            server="gpu-lab", kind="cuda", allow_local_fallback=False,
        )
        self.train.assert_not_called()
        self.client.close.assert_called_once_with()

    def test_open_failure_does_not_retry_or_report_upstream_details(self):
        self.client.device.side_effect = RuntimeError("private endpoint details")
        code, out, err = self.invoke()
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err.startswith("GPU_UNAVAILABLE:"))
        self.assertNotIn("private", err)
        self.client.device.assert_called_once()
        self.client.close.assert_called_once()
        self.train.assert_not_called()

    def test_unexpected_device_fails_closed(self):
        self.device.type = "cuda"
        code, out, err = self.invoke()
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err.startswith("REMOTE_DEVICE_REQUIRED:"))
        self.client.close.assert_called_once()
        self.train.assert_not_called()

    def test_training_runs_once_and_returns_result_after_closing(self):
        code, out, err = self.invoke()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), {
            "backend": "reflop", "workload": "synthetic-lora", "status": "completed",
            "steps": 16, "final_loss": 0.01,
        })
        self.train.assert_called_once_with(self.torch, self.device)
        self.client.close.assert_called_once_with()

    def test_remote_operator_or_capacity_error_has_no_retry(self):
        for error, prefix in [
            (self.client.UnsupportedOperatorError("internal"), "OPERATOR_UNAVAILABLE:"),
            (self.client.OutOfMemoryError("internal"), "GPU_OUT_OF_MEMORY:"),
            (EOFError("internal"), "TRAINING_FAILED:"),
        ]:
            with self.subTest(prefix=prefix):
                self.train.reset_mock(side_effect=True)
                self.client.close.reset_mock()
                self.train.side_effect = error
                code, out, err = self.invoke()
                self.assertEqual((code, out), (1, ""))
                self.assertTrue(err.startswith(prefix))
                self.assertNotIn("internal", err)
                self.train.assert_called_once()
                self.client.close.assert_called_once()

    def test_interrupt_attempts_close_and_preserves_cancel_status_on_cleanup_error(self):
        self.train.side_effect = KeyboardInterrupt
        self.client.close.side_effect = RuntimeError("private")
        code, out, err = self.invoke()
        self.assertEqual((code, out), (130, ""))
        self.assertIn("CANCELLED:", err)
        self.assertIn("CLOSE_FAILED:", err)
        self.assertNotIn("private", err)
        self.client.close.assert_called_once_with()

    def test_cleanup_failure_does_not_report_a_completed_job(self):
        self.client.close.side_effect = RuntimeError("private")
        code, out, err = self.invoke()
        self.assertEqual((code, out), (1, ""))
        self.assertTrue(err.startswith("CLOSE_FAILED:"))


class TrainingIntegrationTests(unittest.TestCase):
    def test_script_entry_point_defaults_off_and_rejects_dataset_and_script_flags(self):
        for args, code, match in [
            ([], 1, "BACKEND_DISABLED:"),
            (["--dataset", "private.json"], 2, "unrecognized arguments"),
            (["--script", "another.py"], 2, "unrecognized arguments"),
        ]:
            with self.subTest(args=args):
                completed = subprocess.run(
                    [sys.executable, "-I", "-B", str(ENTRY), *args], capture_output=True,
                    text=True, timeout=10,
                )
                self.assertEqual((completed.returncode, completed.stdout), (code, ""))
                self.assertIn(match, completed.stderr)

    @unittest.skipUnless(TORCH_LOADS, "Optional local PyTorch is unavailable or cannot load")
    def test_script_trains_synthetic_lora_with_a_local_device_double(self):
        import torch

        device = SimpleNamespace(type="reflop")
        client = SimpleNamespace(device=Mock(return_value=device), close=Mock())
        out, err = io.StringIO(), io.StringIO()
        # Run the actual script and PyTorch math, translating the remote tensor placement
        # to CPU in the double. No reFLOP installation, network, or GPU is needed.
        original_to = torch.Tensor.to

        def to_cpu(tensor, destination):
            self.assertIs(destination, device)
            return original_to(tensor, "cpu")

        with (
            patch.object(sys, "platform", "linux"),
            patch.object(sys, "argv", [str(ENTRY), *JOB_ARGS]),
            patch.object(training.signal, "signal"),
            patch.dict(training.os.environ, {"REFLOP_LOCAL": ""}),
            patch.dict(sys.modules, {"reflop": client}),
            patch.object(training.metadata, "version", return_value="0.6.1"),
            patch.object(subprocess, "run", return_value=SimpleNamespace(stdout=SERVER_LIST)),
            patch.object(torch.Tensor, "to", to_cpu),
            redirect_stdout(out),
            redirect_stderr(err),
            self.assertRaises(SystemExit) as exit_status,
        ):
            runpy.run_path(str(ENTRY), run_name="__main__")
        self.assertEqual((exit_status.exception.code, err.getvalue()), (0, ""))
        summary = json.loads(out.getvalue())
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["steps"], 16)
        self.assertAlmostEqual(summary["initial_loss"], 0.125)
        self.assertLess(summary["final_loss"], 0.01)
        client.device.assert_called_once_with(server="gpu-lab", kind="cuda", allow_local_fallback=False)
        client.close.assert_called_once()
