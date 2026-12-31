#requires -Version 5.1

function Get-BuildRequestJson([string]$Username, [string]$Password) {
    if ([bool]$Username.Length -ne [bool]$Password.Length) { throw '请同时填写 PPPoE 账号和密码，或两项均留空。' }
    foreach ($value in @($Username, $Password)) {
        if ([Text.Encoding]::UTF8.GetByteCount($value) -gt 255 -or $value -match '[\x00-\x1f\x7f]') {
            throw '账号和密码各不能超过 255 个 UTF-8 字节，且不能含控制字符。'
        }
    }
    $json = ConvertTo-Json -InputObject @{
        ref = 'main'
        inputs = @{ pppoe_username = $Username; pppoe_password = $Password }
    } -Compress
    # Windows PowerShell writes native stdin as ASCII by default. Escape UTF-16 code units in JSON.
    return [regex]::Replace($json, '[^\x00-\x7f]', { param($m) '\u{0:x4}' -f [int][char]$m.Value })
}

function Test-WorkflowRunId($Value) {
    return ($Value -is [int] -or $Value -is [long]) -and $Value -gt 0
}

function Get-ActiveFirmwareBuild([string]$Gh, [string]$Endpoint) {
    $states = @('requested', 'waiting', 'pending', 'queued', 'in_progress')
    $projection = '{total_count, workflow_runs: [.workflow_runs[] | {id, path, status}]}'
    $failure = '无法确认是否有运行中或排队的正式任务，未提交。请先核对 GitHub Actions。'
    foreach ($state in $states) {
        $query = "$Endpoint/runs?branch=main&event=workflow_dispatch&status=$state&per_page=1"
        $raw = & $Gh api --method GET $query --jq $projection 2>$null
        if ($LASTEXITCODE -or !$raw) { throw $failure }
        try { $page = ConvertFrom-Json -InputObject ($raw -join ' ') -ErrorAction Stop } catch { throw $failure }
        if ($page.workflow_runs -isnot [array] -or ($page.total_count -isnot [int] -and $page.total_count -isnot [long]) -or
                $page.total_count -lt 0) { throw $failure }
        if (!$page.total_count -and !$page.workflow_runs.Count) { continue }
        if (!$page.total_count -or $page.workflow_runs.Count -ne 1) { throw $failure }
        $run = $page.workflow_runs[0]
        if ($run.path -isnot [string] -or $run.path -cne '.github/workflows/build-router.yml' -or
                $run.status -isnot [string] -or $states -cnotcontains $run.status -or
                !(Test-WorkflowRunId $run.id)) { throw $failure }
        return $run.id
    }
}

function Submit-FirmwareBuild([string]$gh, [string]$repo, [string]$body) {
    $endpoint = "repos/$repo/actions/workflows/build-router.yml"
    $runs = "https://github.com/$repo/actions/runs"
    $existing = Get-ActiveFirmwareBuild $gh $endpoint
    if ($existing) { return [pscustomobject]@{ Url = "$runs/$existing"; Submitted = $false } }
    # This API version returns the exact run ID. Send the dispatch only once.
    $response = $body | & $gh api --method POST "$endpoint/dispatches" -H 'X-GitHub-Api-Version: 2026-03-10' --input - 2>$null
    # ConvertFrom-Json unwraps a one-element array on Windows PowerShell.
    $raw = $response -join ' '
    if (!$LASTEXITCODE -and $raw.TrimStart().StartsWith('{')) {
        try { $detail = ConvertFrom-Json -InputObject $raw -ErrorAction Stop } catch { $detail = $null }
        if (Test-WorkflowRunId $detail.workflow_run_id) {
            return [pscustomobject]@{ Url = "$runs/$($detail.workflow_run_id)"; Submitted = $true }
        }
    }
    throw "GitHub 未返回本次运行编号。请先到 https://github.com/$repo/actions/workflows/build-router.yml 核对是否已开始编译，再决定是否重试。"
}

function Start-FirmwareBuild([string]$Username, [string]$Password) {
    $body = Get-BuildRequestJson $Username $Password
    $repo = 'terrytyc/Terry-s-immortalwrt'
    $gh = (Get-Command gh.exe -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    if (!$gh) { $gh = Join-Path $env:LOCALAPPDATA 'TerryImmortalWrt/bin/gh.exe' }
    if (!(Test-Path -LiteralPath $gh -PathType Leaf)) { throw '请先安装 GitHub CLI（gh），然后重新打开编译窗口。' }
    $saved = @{}
    foreach ($key in 'GH_TOKEN','GH_HOST','GH_DEBUG','GH_PROMPT_DISABLED','GCM_INTERACTIVE','GIT_TERMINAL_PROMPT') {
        $saved[$key] = [Environment]::GetEnvironmentVariable($key)
    }
    try {
        $env:GH_HOST = 'github.com'
        $env:GH_DEBUG = $null
        $env:GH_PROMPT_DISABLED = '1'
        $env:GCM_INTERACTIVE = 'never'
        $env:GIT_TERMINAL_PROMPT = '0'
        # Windows PowerShell may otherwise turn redirected native stderr into a terminating error.
        $ErrorActionPreference = 'Continue'
        & $gh auth status --hostname github.com *> $null
        if ($LASTEXITCODE) {
            $git = (Get-Command git.exe -ErrorAction SilentlyContinue | Select-Object -First 1).Source
            if (!$git) {
                # Explorer does not inherit the Git path provided by Codex desktop.
                $runtime = & "$env:SystemRoot/System32/WindowsPowerShell/v1.0/powershell.exe" -NoProfile -NonInteractive -Command "Get-AppxPackage 'OpenAI.CodexPrimaryRuntime*' | Sort-Object Version -Descending | Select-Object -First 1 -ExpandProperty InstallLocation" 2>$null
                if ($runtime) { $git = Join-Path $runtime 'dependencies/native/git/cmd/git.exe' }
            }
            if ($git -and (Test-Path -LiteralPath $git -PathType Leaf)) {
                $reply = "protocol=https`nhost=github.com`nusername=terrytyc`n" |
                    & $git -c credential.interactive=false credential fill 2>$null
                $token = @($reply | Where-Object { $_ -like 'password=*' })
                if (!$LASTEXITCODE -and $token.Count -eq 1) { $env:GH_TOKEN = $token[0].Substring(9) }
            }
            if (!$env:GH_TOKEN) { throw '请先使用 gh auth login 登录有权访问此仓库的 GitHub 账号。' }
        }
        $canBuild = & $gh api "repos/$repo" --jq '.id == 1489333502 and .permissions.push' 2>$null
        if ($LASTEXITCODE -or $canBuild -cne 'true') { throw '请使用有权在 Terry-s-immortalwrt 运行工作流的 GitHub 账号。' }

        return Submit-FirmwareBuild $gh $repo $body
    } finally {
        foreach ($key in $saved.Keys) {
            if ($null -eq $saved[$key]) { Remove-Item -LiteralPath "Env:$key" -ErrorAction SilentlyContinue }
            else { [Environment]::SetEnvironmentVariable($key, $saved[$key]) }
        }
    }
}

if ($MyInvocation.InvocationName -eq '.') { return }
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
[Windows.Forms.Application]::EnableVisualStyles()
$form = New-Object Windows.Forms.Form
$form.Text = "Terry's immortalwrt"
$form.Font = New-Object Drawing.Font('Microsoft YaHei UI', 10)
$form.ClientSize = New-Object Drawing.Size(416, 264)
$form.FormBorderStyle = 'FixedDialog'
$form.MaximizeBox = $false
$form.StartPosition = 'CenterScreen'
$form.AutoScaleMode = 'Dpi'
$fields = foreach ($item in @(@('PPPoE 账号', 18), @('PPPoE 密码', 84))) {
    $label = New-Object Windows.Forms.Label
    $label.Text = $item[0]
    $label.SetBounds(24, $item[1], 368, 22)
    $field = New-Object Windows.Forms.TextBox
    $field.SetBounds(24, ($item[1] + 25), 368, 28)
    $field.AccessibleName = $item[0]
    $form.Controls.AddRange(@($label, $field))
    $field
}
$fields[1].UseSystemPasswordChar = $true
$button = New-Object Windows.Forms.Button
$button.Text = '编译（两项可留空，填写后随固件公开）'
$button.SetBounds(24, 157, 368, 36)
$form.Controls.Add($button)
$form.AcceptButton = $button
$status = New-Object Windows.Forms.LinkLabel
$status.SetBounds(24, 204, 368, 58)
$status.Links.Clear()
$form.Controls.Add($status)
$status.Add_LinkClicked({ if ($status.Tag) { Start-Process $status.Tag } })

$timer = New-Object Windows.Forms.Timer
$timer.Interval = 200
$script:job = $null
$timer.Add_Tick({
    if (!$script:job.IsCompleted) { return }
    $timer.Stop()
    try {
        $result = $script:worker.EndInvoke($script:job) | Select-Object -Last 1
        $url = [string]$result.Url
        if ($url -notmatch '^https://github\.com/terrytyc/Terry-s-immortalwrt/actions/runs/\d+$') {
            throw '未收到运行链接，请在仓库 Actions 中核对提交结果。'
        }
        $status.Tag = $url
        $status.Text = if ($result.Submitted) {
            '已提交，查看本次编译进度'
        } else {
            '已有正式任务，本次输入未提交。查看已有进度'
        }
        [void]$status.Links.Add(0, $status.Text.Length)
    } catch {
        $reason = $_.Exception.GetBaseException().Message
        [void][Windows.Forms.MessageBox]::Show($form, $reason, '编译提交结果')
        $status.Tag = 'https://github.com/terrytyc/Terry-s-immortalwrt/actions'
        $status.Text = '打开 GitHub Actions 核对运行记录'
        [void]$status.Links.Add(0, $status.Text.Length)
    } finally {
        $script:worker.Dispose()
        $script:job = $null
        $button.Enabled = $true
    }
})
$script:entry = $PSCommandPath
$button.Add_Click({
    try { [void](Get-BuildRequestJson $fields[0].Text $fields[1].Text) } catch {
        [void][Windows.Forms.MessageBox]::Show($form, $_.Exception.Message, '请检查输入')
        return
    }
    $button.Enabled = $false
    $status.Links.Clear()
    $status.Tag = $null
    $status.Text = '正在提交到 GitHub Actions…'
    $script:worker = [PowerShell]::Create()
    [void]$script:worker.AddScript('param($path,$username,$password); . $path; Start-FirmwareBuild $username $password').AddArgument($script:entry).AddArgument($fields[0].Text).AddArgument($fields[1].Text)
    $fields[1].Clear()
    $script:job = $script:worker.BeginInvoke()
    $timer.Start()
})
$form.Add_FormClosing({ param($sender, $eventArgs) if ($script:job) { $eventArgs.Cancel = $true } })
[void]$form.ShowDialog()
$timer.Dispose()
$form.Dispose()
