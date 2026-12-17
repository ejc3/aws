"""sandbox-bench-probe: executes standardized benchmark commands inside an AWS Lambda MicroVM."""
from __future__ import annotations

import subprocess


def lambda_handler(event, context):
    cmd = (event or {}).get("cmd")
    if not isinstance(cmd, str) or not cmd.strip():
        return {"exit_code": 2, "stdout": "", "stderr": "missing cmd"}
    timeout_s = min(int((event or {}).get("timeout_s") or 60), 110)
    try:
        proc = subprocess.run(
            ["/bin/sh", "-c", cmd],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        return {
            "exit_code": proc.returncode,
            "stdout": proc.stdout[:65536],
            "stderr": proc.stderr[:16384],
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "exit_code": 124,
            "stdout": (exc.stdout or "")[:32768] if isinstance(exc.stdout, str) else "",
            "stderr": f"timeout after {timeout_s}s",
        }
