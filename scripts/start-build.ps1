#requires -Version 5.1

function Get-BuildSecretJson([string]$Username, [string]$Password) {
    foreach ($value in @($Username, $Password)) {
        if (!$value.Length -or [Text.Encoding]::UTF8.GetByteCount($value) -gt 255 -or $value -match '[\x00-\x1f\x7f]') {
            throw '账号和密码各需 1 至 255 个 UTF-8 字节，且不能含控制字符。'
        }
    }
    $json = ConvertTo-Json -InputObject @{ username = $Username; password = $Password } -Compress
    # Windows PowerShell writes native stdin as ASCII by default. Escape UTF-16 code units in JSON.
    return [regex]::Replace($json, '[^\x00-\x7f]', { param($m) '\u{0:x4}' -f [int][char]$m.Value })
}

function Remove-ExpiredBuildSecrets($Gh, $Repo) {
    $listing = & $Gh secret list --repo $Repo --json name,updatedAt 2>$null
    if ($LASTEXITCODE) { throw '无法读取仓库 Actions Secrets。请检查仓库的 Secrets 读写权限。' }
    $cutoff = [DateTimeOffset]::UtcNow.AddDays(-7)
    $old = @((ConvertFrom-Json -InputObject ($listing -join ' ')) | Where-Object {
        $_.name -cmatch '^PPPOE_BUILD_[0-9A-F]{32}$' -and [DateTimeOffset]$_.updatedAt -lt $cutoff
    })
    if (!$old.Count) { return }
    $history = @(& $Gh api --paginate "repos/$Repo/actions/workflows/build.yml/runs?per_page=100" --jq '.workflow_runs[] | [.status,.display_title] | @tsv' 2>$null)
    if ($LASTEXITCODE) { return } # Keep all credentials until active runs can be identified.
    $active = @($history | Where-Object { $_ -notmatch '^completed\t' })
    foreach ($item in $old) {
        $id = $item.name.Substring('PPPOE_BUILD_'.Length)
        if ($active -like "*$id*") { continue }
        & $Gh secret delete $item.name --repo $Repo 2>$null | Out-Null
    }
}

function Start-FirmwareBuild([string]$Username, [string]$Password) {
    $secretJson = Get-BuildSecretJson $Username $Password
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
        $private = & $gh api "repos/$repo" --jq '.private' 2>$null
        if ($LASTEXITCODE -or $private -cne 'true') { throw '请确认当前账号可以访问 Terry-s-immortalwrt 私有仓库。' }

        Remove-ExpiredBuildSecrets $gh $repo
        $requestId = [guid]::NewGuid().ToString('N').ToUpperInvariant()
        $secretJson | & $gh secret set "PPPOE_BUILD_$requestId" --repo $repo 2>$null | Out-Null
        if ($LASTEXITCODE) { throw '写入本次构建专用的 Actions Secret 失败。请检查网络和仓库 Secrets 写入权限。' }

        $endpoint = "repos/$repo/actions/workflows/build.yml"
        $body = ConvertTo-Json -InputObject @{ ref = 'main'; inputs = @{ request_id = $requestId } } -Compress
        # This API version returns the exact run ID. Send the dispatch only once.
        $response = $body | & $gh api --method POST "$endpoint/dispatches" -H 'X-GitHub-Api-Version: 2026-03-10' --input - 2>$null
        if (!$LASTEXITCODE -and $response) {
            try { $detail = ConvertFrom-Json -InputObject ($response -join ' ') -ErrorAction Stop } catch { $detail = $null }
            if ("$($detail.workflow_run_id)" -match '^[1-9]\d*$') {
                return "https://github.com/$repo/actions/runs/$($detail.workflow_run_id)"
            }
        }
        # Also reconcile ambiguous network failures: a received request may already have started.
        for ($attempt = 0; $attempt -lt 8; $attempt++) {
            if ($attempt) { Start-Sleep -Seconds 3 }
            $response = & $gh api "$endpoint/runs?branch=main&event=workflow_dispatch&per_page=100" 2>$null
            if ($LASTEXITCODE) { continue }
            $runs = (ConvertFrom-Json -InputObject ($response -join ' ')).workflow_runs
            $match = $runs | Where-Object { $_.display_title -ceq "Build ImmortalWrt · $requestId" } | Select-Object -First 1
            if ("$($match.id)" -match '^[1-9]\d*$') { return "https://github.com/$repo/actions/runs/$($match.id)" }
        }
        throw "GitHub 尚未确认提交结果。请在仓库 Actions 中核对请求 $requestId，再决定是否重新提交。"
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
$button.Text = '更新源码并编译'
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
        $url = [string]($script:worker.EndInvoke($script:job) | Select-Object -Last 1)
        if ($url -notmatch '^https://github\.com/terrytyc/Terry-s-immortalwrt/actions/runs/\d+$') {
            throw '未收到运行链接，请在仓库 Actions 中核对提交结果。'
        }
        $status.Tag = $url
        $status.Text = '已提交，查看本次编译进度'
        [void]$status.Links.Add(0, $status.Text.Length)
    } catch {
        $reason = $_.Exception.GetBaseException().Message
        [void][Windows.Forms.MessageBox]::Show($form, $reason, '编译提交结果')
        $status.Text = '请按提示检查后重试。'
    } finally {
        $script:worker.Dispose()
        $script:job = $null
        $button.Enabled = $true
    }
})
$script:entry = $PSCommandPath
$button.Add_Click({
    try { [void](Get-BuildSecretJson $fields[0].Text $fields[1].Text) } catch {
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
