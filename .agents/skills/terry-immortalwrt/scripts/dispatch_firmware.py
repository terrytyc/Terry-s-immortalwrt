"""Dispatch one pinned generic build or an explicitly requested offline preflight."""
import json
import os
import re
import subprocess
import sys


REPO = "terrytyc/Terry-s-immortalwrt"


def gh_environment():
    # Keep gh's login and transport settings, never SSH, debugging or provisioning variables.
    keep = ("PATH", "HOME", "GH_CONFIG_DIR", "XDG_CONFIG_HOME", "GH_TOKEN", "GITHUB_TOKEN",
            "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "SSL_CERT_FILE")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    env.update(GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
    return env


def dispatch(sha, *, check=False):
    workflow, field = ("check-fixes.yml", "preflight_sha") if check else ("build-router.yml", "expected_sha")
    endpoint = f"repos/{REPO}/actions/workflows/{workflow}/dispatches"
    env = gh_environment()
    body = {"ref": "main", "inputs": {field: sha}}
    raw = subprocess.check_output(
        ["gh", "api", "--hostname", "github.com", "--method", "POST", endpoint,
         "-H", "X-GitHub-Api-Version: 2026-03-10", "--input", "-"],
        input=json.dumps(body).encode(), env=env, stderr=subprocess.DEVNULL, timeout=60)
    response = json.loads(raw)
    run = response.get("workflow_run_id") if isinstance(response, dict) else None
    if type(run) is not int or run <= 0:
        raise ValueError
    return run


if __name__ == "__main__":
    check = sys.argv[1:2] == ["--check"]
    if len(sys.argv) != (3 if check else 2) or not re.fullmatch("[0-9a-f]{40}", sys.argv[-1]):
        sys.exit("只接受已核实的 main 完整提交 SHA。")
    try:
        run_id = dispatch(sys.argv[-1], check=check)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError, KeyboardInterrupt):
        sys.exit("无法确认是否已调度。请先核对 GitHub Actions 运行记录，不要自动重试。")
    print(f"https://github.com/{REPO}/actions/runs/{run_id}")
