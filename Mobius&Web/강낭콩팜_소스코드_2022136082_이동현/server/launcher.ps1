param([ValidateSet('start','stop','share','status')][string]$Action, [switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
$web = $PSScriptRoot
# 제출용 사본에서는 개발 PC에 한정된 설치 경로를 환경 변수로 받는다.
$node = $env:BEAN_NODE
$python = $env:BEAN_PYTHON
$mob = $env:BEAN_MOBIUS_DIR
$lanPython = $env:BEAN_LAN_PYTHON
if (!$node -or !$python -or !$mob -or ($Action -eq 'share' -and !$lanPython)) {
    throw 'README.md의 Windows 실행 환경 변수를 먼저 설정하세요.'
}
$lanScript = Join-Path $web 'lan_share.py'
$url = 'http://127.0.0.1:7580/'
function Enable-FarmDiscovery {
    $ruleName = 'BeanFarm-WiFi-Discovery-37579'
    if (Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue | Where-Object Enabled -eq 'True') { return }
    Write-Host '최초 설정 시 같은 Wi-Fi의 UDP 37579 탐색 요청을 허용하려면 Windows 관리자 승인이 필요합니다.'
    $command = "New-NetFirewallRule -Name '$ruleName' -DisplayName 'Bean Farm Wi-Fi discovery' -Direction Inbound -Action Allow -Protocol UDP -LocalPort 37579 -InterfaceAlias 'Wi-Fi' -RemoteAddress LocalSubnet -Profile Any -ErrorAction Stop"
    try {
        $admin = Start-Process powershell.exe -Verb RunAs -WindowStyle Hidden -Wait -PassThru -ArgumentList "-NoProfile -Command `"$command`""
        if ($admin.ExitCode -ne 0) { throw 'Firewall setup failed' }
    } catch {
        Write-Warning 'UDP 방화벽 설정 미완료. Wi-Fi 웹 공유는 계속 실행합니다.'
    }
}
function Stop-FarmSharing($processes) {
    foreach ($process in $processes) {
        Stop-Process -Id $process.ProcessId -ErrorAction SilentlyContinue
    }
}
function Get-FarmOwner($port, $exe, $file) {
    $listener = Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalAddress -in @('127.0.0.1','0.0.0.0','::') } | Select-Object -First 1
    if (!$listener) { return }
    $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
    if ($proc.ExecutablePath -ne $exe -or $proc.CommandLine -notmatch ('\s"?'+[regex]::Escape($file)+'"?$')) {
        throw "Port $port is in use by another program."
    }
    return $proc
}
function Wait-FarmResponse($uri) {
    $headers = @{'X-M2M-Origin'='SOrigin';Accept='application/json'}
    for ($i=0; $i -lt 10; $i++) {
        $headers['X-M2M-RI']=[guid]::NewGuid().ToString()
        try {
            $result = Invoke-WebRequest -UseBasicParsing -Uri $uri -Headers $headers -TimeoutSec 3
            if ($result.StatusCode -eq 200) { return }
        } catch { Start-Sleep -Milliseconds 600 }
    }
    throw "No response from $uri"
}
$lock = New-Object System.Threading.Mutex($false,'Local\BeanFarmLauncher')
if (!$lock.WaitOne(0)) { throw 'Another Bean Farm operation is active.' }
try {
    $mobProc = Get-FarmOwner 7579 $node 'mobius.js'
    $webProc = Get-FarmOwner 7580 $python 'app.py'
    $sharing = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object {
        $_.CommandLine -match ('\s"?' + [regex]::Escape($lanScript) + '"?\s+\d+\s*$')
    })
    if ($Action -eq 'stop') {
        Stop-FarmSharing $sharing
        if ($webProc) { Stop-Process -Id $webProc.ProcessId }
        if ($mobProc) {
            & taskkill.exe /PID $mobProc.ProcessId /T /F | Out-Null
            if ($LASTEXITCODE -ne 0) { throw 'Mobius shutdown failed.' }
        }
        Write-Host '강낭콩팜 서버와 Wi-Fi 공유를 종료했습니다.'
        return
    }
    if ($Action -eq 'status') {
        Write-Host "Mobius PID $($mobProc.ProcessId) / Dashboard PID $($webProc.ProcessId) / Wi-Fi processes $($sharing.Count)"
        if (!$mobProc -or !$webProc) { return }
    }
    if (!$mobProc) {
        Write-Host 'Mobius 시작 중...'
        Start-Process -WindowStyle Hidden -FilePath $node -WorkingDirectory $mob -ArgumentList 'mobius.js'
    }
    Wait-FarmResponse 'http://127.0.0.1:7579/Mobius/bean-farm'
    if (!$webProc) {
        Start-Process -WindowStyle Hidden -FilePath $python -WorkingDirectory $web -ArgumentList 'app.py' -RedirectStandardOutput "$env:TEMP\bean-dashboard.out" -RedirectStandardError "$env:TEMP\bean-dashboard.err"
    }
    Wait-FarmResponse ($url+'api/state')
    Write-Host "대시보드 접속 가능  $url"
    if ($Action -eq 'share') {
        $adapter = Get-NetAdapter -Name 'Wi-Fi'
        $ip = (Get-NetIPAddress -InterfaceIndex $adapter.ifIndex -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike '169.254.*' } | Select-Object -First 1).IPAddress
        if (!$ip) { throw 'Wi-Fi 연결을 확인하세요.' }
        Enable-FarmDiscovery
        $linkScript = Join-Path $web 'dashboard_link.py'
        $shareFiles = @($lanScript, $linkScript, (Join-Path $web 'registry_publish.py'), (Join-Path $web 'bean_address.py'), (Join-Path $web 'root_link.py'))
        $updated = (Get-Item -LiteralPath $shareFiles | Sort-Object LastWriteTime -Descending | Select-Object -First 1).LastWriteTime
        if ($sharing | Where-Object { $_.CreationDate -lt $updated -or $_.CommandLine.TrimEnd() -notlike "* $($adapter.ifIndex)" }) {
            Stop-FarmSharing $sharing
            $sharing = @()
        }
        if (!$sharing.Count) {
            Start-Process -WindowStyle Hidden -FilePath $lanPython -WorkingDirectory $web -ArgumentList ('"'+$lanScript+'" '+$adapter.ifIndex) -RedirectStandardOutput "$env:TEMP\bean-share.log" -RedirectStandardError "$env:TEMP\bean-share.err"
        }
        Wait-FarmResponse "http://${ip}:7580/"
        $online = Get-Content "$env:TEMP\bean-share.log" -ErrorAction SilentlyContinue -Tail 100 |
            Where-Object { $_ -like 'Online address*' } | Select-Object -Last 1
        if ($online -like "Online address registered: $ip *") {
            Write-Host '온라인 주소 등록 응답 확인 (암호화 및 서명 적용)'
        } else {
            Write-Host '온라인 주소 등록 상태는 %TEMP%\bean-share.log 에서 확인하세요.'
        }
        $udp = Get-NetUDPEndpoint -LocalPort 37579 -ErrorAction SilentlyContinue
        if ($udp -and (Get-CimInstance Win32_Process -Filter "ProcessId=$($udp.OwningProcess)" | Where-Object { $_.CommandLine -like "*$lanScript*" })) {
            Write-Host 'Pi 자동 탐색 수신 중 (UDP 37579)'
        } else {
            Write-Warning 'UDP 37579 수신 상태를 확인하세요. 로그 위치는 %TEMP%\bean-share.log 입니다.'
        }
        $fixedLink = & $lanPython $linkScript link
        if ($LASTEXITCODE -eq 0 -and $fixedLink) {
            Write-Host "조원용 고정 링크  $fixedLink"
            Write-Host '주소가 바뀌면 처음 받은 고정 링크를 다시 여세요. 최종 숫자 IP는 바뀔 수 있습니다.'
        }
        Write-Host "현재 Wi-Fi 직접 접속  http://${ip}:7580/  또는  http://bean-farm.local:7580/"
    }
    if ($Action -ne 'status') { Start-Process $url }
} finally {
    $lock.ReleaseMutex()
    $lock.Dispose()
}
