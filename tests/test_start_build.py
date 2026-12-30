"""Exercise the Windows launcher offline, without dispatching a workflow."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/start-build.ps1"
TEXT = SCRIPT.read_text(encoding="utf-8-sig")


class StartBuild(unittest.TestCase):
    def test_dispatch_has_one_guard_and_no_retry(self):
        self.assertEqual(TEXT.count("--method POST"), 1)
        before = TEXT[:TEXT.index("--method POST")]
        self.assertIn("Get-ActiveFirmwareBuild $gh $repo", before)
        self.assertIn("if ($existing) { return [pscustomobject]@{ Url = $existing; Submitted = $false }", before)
        self.assertIn("branch=main&event=workflow_dispatch&status=$state", before)
        self.assertIn("'.github/workflows/build.yml', '.github/workflows/build-router.yml'", before)
        self.assertIn("'requested', 'waiting', 'pending', 'queued', 'in_progress'", before)
        self.assertIn("本次输入未提交", TEXT)
        self.assertIn("pppoe_username = $Username; pppoe_password = $Password", TEXT)

    def test_projection_omits_dispatch_inputs(self):
        query = re.search(r"\$projection = '([^']+)'", TEXT)[1]
        run = dict(path=".github/workflows/build.yml", status="pending", id=83)
        raw = json.dumps(dict(total_count=1, workflow_runs=[dict(**run, inputs={"private": "hidden"})]))
        response = subprocess.check_output(["jq", "-c", query], input=raw, text=True, timeout=5)
        self.assertEqual(json.loads(response), dict(total_count=1, workflow_runs=[run]))

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell is available on the hosted runner")
    def test_busy_paths_and_unavailable_status_with_mock_cli(self):
        commands = r"""
$ErrorActionPreference = 'Stop'
. ./start-build.ps1
function Invoke-OfflineCli {
    $global:LASTEXITCODE = 0
    if ($args[2] -eq 'POST') {
        $script:writes++
        if ($stateToTest -eq 'ambiguous') { return '{}' }
        return '{"workflow_run_id":84}'
    }
    if ($args[2] -ne 'GET' -or $args[3] -notmatch '&status=(\w+)&') { throw 'expected a filtered GET' }
    if ($stateToTest -eq 'error') { $global:LASTEXITCODE = 1; return }
    if ($stateToTest -eq 'missing') { return '{"total_count":1,"workflow_runs":[]}' }
    if ($stateToTest -eq 'malformed') { return '{' }
    if ($Matches[1] -ne $stateToTest) { return '{"total_count":0,"workflow_runs":[]}' }
    $row = @{ path = ".github/workflows/$workflow"; id = 83; status = $stateToTest }
    return ConvertTo-Json -InputObject @{ total_count = 1; workflow_runs = @($row) } -Compress
}
$script:writes = 0
$body = Get-BuildRequestJson '' ''
foreach ($workflow in 'build.yml', 'build-router.yml') {
    foreach ($stateToTest in 'requested','waiting','pending','queued','in_progress') {
        $result = Submit-FirmwareBuild Invoke-OfflineCli test/repo $body
        if ($result.Submitted -or $result.Url -ne 'https://github.com/test/repo/actions/runs/83') {
            throw 'missed existing run'
        }
    }
}
foreach ($stateToTest in 'error','missing','malformed') {
    try { Submit-FirmwareBuild Invoke-OfflineCli test/repo $body } catch { continue }
    throw 'unknown status should stop'
}
if ($script:writes -ne 0) { throw 'unexpected dispatch' }
$workflow = 'other.yml'
$stateToTest = 'in_progress'
$result = Submit-FirmwareBuild Invoke-OfflineCli test/repo $body
if (!$result.Submitted -or $result.Url -ne 'https://github.com/test/repo/actions/runs/84' -or $script:writes -ne 1) {
    throw 'unrelated run blocked dispatch'
}
$stateToTest = 'ambiguous'
try { Submit-FirmwareBuild Invoke-OfflineCli test/repo $body } catch {
    if ($script:writes -eq 2) { exit 0 }
}
throw 'ambiguous response should stop without retry'
"""
        result = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", commands],
                                cwd=SCRIPT.parent, capture_output=True, timeout=25)
        self.assertEqual(result.returncode, 0, result.stderr.decode()[:400])
