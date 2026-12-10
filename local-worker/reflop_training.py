"""Opt-in local proof for a fixed synthetic LoRA workload on reFLOP."""

import argparse
from contextlib import contextmanager
from importlib import metadata
import json
import math
import os
import re
import signal
import subprocess
import sys


REFLOP_VERSION = "0.6.1"
STEPS = 16
SERVER_ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
# Invoke the public console command from the same installation as the library.
# 'servers' lists existing pairing metadata locally. 'status' would dial it.
LIST_SERVERS = """
from importlib.metadata import distribution
entry, = (e for e in distribution("reflop").entry_points
          if e.group == "console_scripts" and e.name == "reflop")
raise SystemExit(entry.load()())
"""


class JobError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def check_client():
    if sys.platform not in {"darwin", "linux"}:
        raise JobError("UNSUPPORTED_PLATFORM", "Use the reFLOP client on macOS or Linux.")
    if os.environ.get("REFLOP_LOCAL"):
        raise JobError("LOCAL_OVERRIDE", "Unset REFLOP_LOCAL before requesting a remote GPU.")
    try:
        version = metadata.version("reflop")
    except metadata.PackageNotFoundError:
        raise JobError("CLIENT_MISSING", f"reFLOP {REFLOP_VERSION} is required.") from None
    if version != REFLOP_VERSION:
        raise JobError("CLIENT_VERSION", f"This entry point requires reFLOP {REFLOP_VERSION}.")


def check_tls_pairing(server):
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", LIST_SERVERS, "servers"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=True,
        )
    except subprocess.TimeoutExpired:
        raise JobError("PAIRING_CHECK_TIMEOUT", "The local reFLOP pairing listing timed out.") from None
    except (OSError, subprocess.CalledProcessError):
        raise JobError("PAIRING_CHECK_FAILED", "The reFLOP client could not list local pairings.") from None

    # v0.6.1 prints each row as: default marker, alias, transport, then metadata.
    # Keep only the selected alias's transport. Never relay the listing.
    transports = []
    for line in result.stdout.splitlines():
        row = re.fullmatch(r"[ *] (\S+) +(\S+) +.+", line)
        if row and row[1] == server:
            transports.append(row[2])
    if not transports:
        raise JobError("PAIRING_NOT_FOUND", "The requested reFLOP pairing does not exist.")
    if transports != ["tls"]:
        raise JobError("TLS_PAIRING_REQUIRED", "The requested alias must identify one existing TLS pairing.")


def load_training_client():
    try:
        import reflop
        import torch
    except (ImportError, OSError, RuntimeError):
        raise JobError(
            "CLIENT_LOAD_FAILED", "The reFLOP client or its PyTorch dependencies could not load."
        ) from None
    return reflop, torch


@contextmanager
def close_session(reflop):
    try:
        yield
    finally:
        job_failed = sys.exc_info()[0] is not None
        try:
            reflop.close()
        except Exception:
            error = JobError("CLOSE_FAILED", "The client could not confirm reFLOP session closure.")
            if not job_failed:
                raise error from None
            print(f"{error.code}: {error}", file=sys.stderr)


def train_synthetic_lora(torch, device):
    # Learn a fixed rank-two offset to a frozen 4x4 identity projection.
    inputs = torch.eye(4).to(device)
    target = torch.diag(torch.tensor([2.0, 2.0, 1.0, 1.0])).to(device)
    down = torch.tensor([[1., 0.], [0., 1.], [0., 0.], [0., 0.]]).to(device).requires_grad_()
    up = torch.zeros(2, 4).to(device).requires_grad_()

    def loss():
        delta = inputs + (inputs @ down) @ up - target
        return (delta * delta).mean()

    initial_loss = loss().item()
    for _ in range(STEPS):
        loss().backward()
        with torch.no_grad():
            down.add_(down.grad, alpha=-0.5)
            up.add_(up.grad, alpha=-0.5)
        down.grad = up.grad = None

    final_loss = loss().item()
    if not math.isfinite(initial_loss) or not 0 <= final_loss < initial_loss:
        raise JobError("TRAINING_CHECK_FAILED", "The synthetic LoRA fit did not reduce its loss.")
    return {"steps": STEPS, "initial_loss": initial_loss, "final_loss": final_loss}


def run_job(server, preflight):
    check_client()
    check_tls_pairing(server)
    reflop, torch = load_training_client()
    with close_session(reflop):
        try:
            device = reflop.device(server=server, kind="cuda", allow_local_fallback=False)
        except (OSError, EOFError, RuntimeError, ValueError):
            raise JobError(
                "GPU_UNAVAILABLE",
                "Could not open the paired TLS CUDA session. Check the pairing, reachability, and GPU with the owner.",
            ) from None
        if device.type != "reflop":
            raise JobError("REMOTE_DEVICE_REQUIRED", "The client did not return a reFLOP device.")
        result = {"backend": "reflop", "workload": "synthetic-lora", "status": "preflight-ok"}
        if preflight:
            return result
        try:
            result.update(train_synthetic_lora(torch, device))
        except reflop.UnsupportedOperatorError:
            raise JobError("OPERATOR_UNAVAILABLE", "The remote training operator set is incompatible.") from None
        except reflop.OutOfMemoryError:
            raise JobError("GPU_OUT_OF_MEMORY", "The remote GPU could not fit the proof workload.") from None
        except (OSError, EOFError, RuntimeError, ValueError):
            raise JobError("TRAINING_FAILED", "The reFLOP training session failed.") from None
        result["status"] = "completed"
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--backend", choices=["reflop"], help="Explicitly enable remote training for this job.")
    parser.add_argument("--server", help="Existing, trusted TLS pairing alias.")
    parser.add_argument("--preflight", action="store_true", help="Open and close a CUDA session without training.")
    args = parser.parse_args(argv)
    try:
        if args.backend is None:
            raise JobError("BACKEND_DISABLED", "Select --backend reflop to opt in for this job.")
        if not args.server or not SERVER_ALIAS.fullmatch(args.server):
            raise JobError("PAIRING_ALIAS_REQUIRED", "Pass a local pairing alias with --server.")
        result = run_job(args.server, args.preflight)
    except KeyboardInterrupt:
        print("CANCELLED: reFLOP training cancelled locally.", file=sys.stderr)
        return 130
    except JobError as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    sys.exit(main())
