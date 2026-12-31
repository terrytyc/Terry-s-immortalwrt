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
        self.assertIn("Get-ActiveFirmwareBuild $gh $endpoint", before)
        self.assertIn("branch=main&event=workflow_dispatch&status=$state&per_page=1", before)
        self.assertIn("repos/$repo/actions/workflows/build-router.yml", before)
        self.assertNotIn("/build.yml", TEXT)
        self.assertIn("'requested', 'waiting', 'pending', 'queued', 'in_progress'", before)
        self.assertIn("本次输入未提交", TEXT)
        self.assertIn("pppoe_username = $Username; pppoe_password = $Password", TEXT)

    def test_projection_omits_dispatch_inputs(self):
        query = re.search(r"\$projection = '([^']+)'", TEXT)[1]
        run = dict(path=".github/workflows/build-router.yml", status="pending", id=83)
        raw = json.dumps(dict(total_count=1, workflow_runs=[dict(**run, inputs={"private": "hidden"})]))
        response = subprocess.check_output(["jq", "-c", query], input=raw, text=True, timeout=5)
        self.assertEqual(json.loads(response), dict(total_count=1, workflow_runs=[run]))

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell is available on the hosted runner")
    def test_busy_and_unavailable_status_with_mock_cli(self):
        commands = r"""
$ErrorActionPreference = 'Stop'
. ./start-build.ps1
function Invoke-OfflineCli {
    $global:LASTEXITCODE = 0
    $endpoint = 'repos/test/repo/actions/workflows/build-router.yml'
    if ($args[2] -eq 'POST') {
        if ($args[3] -cne "$endpoint/dispatches") { throw 'wrong dispatch endpoint' }
        $script:writes++
        return $dispatchReply
    }
    if ($args[2] -ne 'GET' -or $args[3] -notmatch "^$endpoint/runs\?branch=main&event=workflow_dispatch&status=(\w+)&per_page=1$") {
        throw 'expected a filtered GET'
    }
    if ($stateToTest -eq 'error') { $global:LASTEXITCODE = 1; return }
    if ($stateToTest -eq 'missing') { return '{"total_count":1,"workflow_runs":[]}' }
    if ($stateToTest -eq 'malformed') { return '{' }
    if ($stateToTest -eq 'array-count') { return '{"total_count":[0],"workflow_runs":[]}' }
    $row = @{ path = '.github/workflows/build-router.yml'; id = 50000000001; status = $Matches[1] }
    if ($stateToTest -eq 'multiple') {
        return ConvertTo-Json -InputObject @{ total_count = 4; workflow_runs = @($row) } -Compress
    }
    if ($stateToTest -eq 'duplicate') {
        return ConvertTo-Json -InputObject @{ total_count = 2; workflow_runs = @($row, $row) } -Compress
    }
    if ($stateToTest -like 'array-*') {
        $field = $stateToTest.Substring(6)
        $row[$field] = @($row[$field])
    } elseif ($stateToTest -eq 'wrong-path') {
        $row.path = '.github/workflows/other.yml'
    } elseif ($Matches[1] -ne $stateToTest) {
        return '{"total_count":0,"workflow_runs":[]}'
    }
    return ConvertTo-Json -InputObject @{ total_count = 1; workflow_runs = @($row) } -Depth 4 -Compress
}
$script:writes = 0
$body = Get-BuildRequestJson '' ''
foreach ($stateToTest in 'requested','waiting','pending','queued','in_progress','multiple') {
    $result = Submit-FirmwareBuild Invoke-OfflineCli test/repo $body
    if ($result.Submitted -or $result.Url -ne 'https://github.com/test/repo/actions/runs/50000000001') {
        throw 'missed existing run'
    }
}
foreach ($stateToTest in 'error','missing','malformed','wrong-path','duplicate','array-path','array-id','array-status','array-count') {
    try { Submit-FirmwareBuild Invoke-OfflineCli test/repo $body } catch { continue }
    throw 'unknown status should stop'
}
if ($script:writes -ne 0) { throw 'unexpected dispatch' }
$stateToTest = 'idle'
$dispatchReply = '{"workflow_run_id":50000000002}'
$result = Submit-FirmwareBuild Invoke-OfflineCli test/repo $body
if (!$result.Submitted -or $result.Url -ne 'https://github.com/test/repo/actions/runs/50000000002' -or $script:writes -ne 1) {
    throw 'idle workflow blocked dispatch'
}
foreach ($dispatchReply in '{}','{"workflow_run_id":[84]}','{"workflow_run_id":"84"}','{"workflow_run_id":84.0}',
                          '{"workflow_run_id":0}','{"workflow_run_id":true}','[{"workflow_run_id":84}]') {
    $before = $script:writes
    try { Submit-FirmwareBuild Invoke-OfflineCli test/repo $body } catch {
        if ($script:writes -ne $before + 1 -or $_.Exception.Message -notlike 'GitHub *') { throw }
        continue
    }
    throw 'ambiguous response should stop without retry'
}
exit 0
"""
        result = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", commands],
                                cwd=SCRIPT.parent, capture_output=True, timeout=25)
        self.assertEqual(result.returncode, 0, result.stderr.decode()[:400])
