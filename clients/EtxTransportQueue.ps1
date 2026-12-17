# Consumer-side scheduling only. This module never accesses the clipboard or ETX.

function Write-EtxQueueJson {
    param([string]$Path, [object]$Value)
    if (Test-Path -LiteralPath $Path) {
        $item = Get-Item -LiteralPath $Path -Force
        if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'Invalid queue metadata path'
        }
    }
    $pending = $Path + '.pending-' + [guid]::NewGuid().ToString('N')
    try {
        [IO.File]::WriteAllText($pending, ($Value | ConvertTo-Json -Depth 8 -Compress), [Text.UTF8Encoding]::new($false))
        if (Test-Path -LiteralPath $Path) { [IO.File]::Replace($pending, $Path, [NullString]::Value) }
        else { [IO.File]::Move($pending, $Path) }
    }
    finally { if (Test-Path -LiteralPath $pending) { Remove-Item -LiteralPath $pending } }
}

function Get-EtxQueueProfile {
    param([string]$Root, [string]$Kind)
    $samples = @()
    try {
        $path = Join-Path $Root ($Kind + '.json')
        if (Test-Path -LiteralPath $path) {
            $item = Get-Item -LiteralPath $path -Force
            if (-not $item.PSIsContainer -and -not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -and $item.Length -le 8192) {
                $saved = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
                if ($saved.version -eq 1) {
                    $samples = @($saved.samples | Where-Object {
                        $_ -is [ValueType] -and [double]$_ -gt 0 -and [double]$_ -le 3600 -and
                        -not [double]::IsNaN([double]$_) -and -not [double]::IsInfinity([double]$_)
                    } | Select-Object -Last 20)
                }
            }
        }
    }
    catch { $samples = @() }
    $mean = 3.0
    if ($samples.Count) { $mean = [double](($samples | Measure-Object -Average).Average) }
    return [pscustomobject]@{Samples=$samples; MeanSeconds=$mean; CheckSeconds=[Math]::Max(0.5, [Math]::Min(2.0, $mean / 3.0))}
}

function Set-EtxQueueState {
    param([object]$Lease, [string]$Phase, [string]$ErrorCode = '')
    $Lease.Phase = $Phase
    try {
        Write-EtxQueueJson $Lease.StatePath @{version=1; pid=$PID; kind=$Lease.Kind;
            phase=$Phase; not_sent=($Phase -in @('waiting_queue','waiting_cooldown','waiting_active_transfer','ready','not_sent'));
            error=$ErrorCode; retry_after_seconds=$Lease.RetryAfterSeconds; queue_wait_seconds=[Math]::Round($Lease.WaitSeconds,6);
            elapsed_seconds=[Math]::Round($Lease.Watch.Elapsed.TotalSeconds,6);
            check_seconds=$Lease.CheckSeconds; mean_service_seconds=$Lease.MeanSeconds;
            recovery_probe=$Lease.RecoveryProbe;
            checks=$Lease.Checks; not_sent_retries=$Lease.NotSentRetries;
            updated_at=[DateTime]::UtcNow.ToString('o')}
    }
    catch { Write-Verbose ('Queue telemetry unavailable: ' + $_.Exception.GetType().Name) }
}

function Get-EtxDesktopQueueRoot {
    param([string]$Root)
    # The shared folder contains no requests, credentials, or clipboard text.
    $link = Join-Path $Root '.private\x11\session\desktop.json'
    if (-not (Test-Path -LiteralPath $link)) { return (Join-Path $Root '.work\x11\transport-queue') }
    $item = Get-Item -LiteralPath $link -Force
    if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $item.Length -gt 1024) {
        throw 'ETX_DESKTOP_CONFIG_INVALID'
    }
    $config = Get-Content -LiteralPath $link -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($config.version -ne 1 -or $config.owner -isnot [string] -or
        $config.owner -cnotmatch '^[A-Za-z0-9_-]{1,64}$') { throw 'ETX_DESKTOP_CONFIG_INVALID' }
    $parent = [IO.Path]::GetDirectoryName($Root)
    $target = Join-Path (Join-Path $parent $config.owner) '.work\x11\transport-queue'
    for ($p=$target; $p.Length -gt $parent.Length; $p=[IO.Path]::GetDirectoryName($p)) {
        $dir = Get-Item -LiteralPath $p -Force -ErrorAction Stop
        if (-not $dir.PSIsContainer -or ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'ETX_DESKTOP_CONFIG_INVALID'
        }
    }
    return $target
}

function Get-EtxPriorityFile {
    param([string]$Folder)
    # Isolate different Windows users and interactive sessions.
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    try {
        $session = [Diagnostics.Process]::GetCurrentProcess().SessionId
        return (Join-Path $Folder ('priority-' + $identity.User.Value + '-' + $session + '.json'))
    }
    finally { $identity.Dispose() }
}

function Wait-EtxChannelReady {
    param([object]$Lease)
    $path = Join-Path $Lease.DesktopRoot 'channel-health.json'
    $segment = [Diagnostics.Stopwatch]::StartNew()
    $baseWait = $Lease.WaitSeconds
    try {
        while (Test-Path -LiteralPath $path) {
            $item = Get-Item -LiteralPath $path -Force
            if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $item.Length -gt 4096) {
                throw 'ETX_CHANNEL_HEALTH_INVALID'
            }
            $saved = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($saved.version -ne 1) { throw 'ETX_CHANNEL_HEALTH_INVALID' }
            $now = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0
            $cooldown = $saved.not_before-$now
            $Lease.RetryAfterSeconds = [Math]::Max(0,[Math]::Ceiling($cooldown))
            $open = $saved.PSObject.Properties['consecutive_hello_timeouts'] -and
                $saved.consecutive_hello_timeouts -ge 2
            if ($cooldown -le 0) {
                # Only the next real request probes, under the queue mutex.
                $Lease.RecoveryProbe = [bool]$open
                return
            }
            if ($open) { throw 'ETX_CHANNEL_COOLDOWN' }
            $remaining = $Lease.TimeoutSeconds-$Lease.Watch.Elapsed.TotalSeconds
            if ($cooldown -ge $remaining) { throw 'ETX_CHANNEL_COOLDOWN' }
            $Lease.WaitSeconds = $baseWait + $segment.Elapsed.TotalSeconds
            $Lease.Checks++
            Set-EtxQueueState $Lease 'waiting_cooldown'
            $sleepMs = [Math]::Ceiling(1000*[Math]::Min($cooldown, $Lease.CheckSeconds))
            Start-Sleep -Milliseconds ([int][Math]::Max(1,$sleepMs))
        }
        $Lease.RetryAfterSeconds = 0
    }
    finally { $Lease.WaitSeconds = $baseWait + $segment.Elapsed.TotalSeconds }
}

function Update-EtxChannelHealth {
    param([object]$Lease, [object]$Reply)
    if ($null -eq $Reply) { return }
    $code = if ($Reply.PSObject.Properties['error']) { [string]$Reply.error } else { '' }
    $Lease.LastError = $code
    $calls = @()
    if ($Reply.PSObject.Properties['timings'] -and $Reply.timings.PSObject.Properties['rpc']) {
        $calls = @($Reply.timings.rpc)
    }
    $ioTimeout = $Reply.PSObject.Properties['clipboard_io'] -and $Reply.clipboard_io -and
        $Reply.clipboard_io.PSObject.Properties['timeout'] -and $Reply.clipboard_io.timeout -eq $true
    $failure = $ioTimeout -or $code -in @('RPC_TIMEOUT_QUERY_SAME_ID','CLIPBOARD_IO_TIMEOUT',
        'CLIPBOARD_IO_PROCESS_EXITED','CLIPBOARD_OPEN_BUSY')
    $authenticated = @($calls | Where-Object {
        $_ -and $_.PSObject.Properties['authenticated_reply'] -and $_.authenticated_reply -eq $true
    }).Count -gt 0
    $healthy = $authenticated -or ($Reply.PSObject.Properties['ok'] -and $Reply.ok -eq $true)
    if (-not ($failure -or $healthy)) { return }

    $path = Join-Path $Lease.DesktopRoot 'channel-health.json'
    $count = 0
    if (-not $healthy -and (Test-Path -LiteralPath $path)) {
        $prev = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($prev.PSObject.Properties['consecutive_hello_timeouts']) {
            $count = [Math]::Max(0,[int]$prev.consecutive_hello_timeouts)
        }
    }
    if ($code -ceq 'RPC_TIMEOUT_QUERY_SAME_ID' -and $calls.Count -gt 0 -and
        $calls[-1].op -ceq 'hello' -and $calls[-1].response_reads -ge 20 -and
        $Reply.PSObject.Properties['clipboard_io'] -and $Reply.clipboard_io -and
        $Reply.clipboard_io.PSObject.Properties['timeout'] -and $Reply.clipboard_io.timeout -eq $false) {
        $count++
    }
    # Fail fast while open. Back off further on a failed recovery handshake.
    $delay = if ($count -ge 3) {300} elseif ($count -ge 2) {120} elseif ($failure) {30} else {0}
    $now = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0
    Write-EtxQueueJson $path @{
        version=1; not_before=$(if ($delay) {$now+$delay} else {0});
        error=$(if ($failure) {$code} else {''});
        consecutive_hello_timeouts=$count; suspected_proxy_deadlock=($count -ge 2);
        updated_at=$now}
}

function Wait-EtxQueueMutex {
    param([object]$Lease, [Threading.Mutex]$Mutex, [string]$Phase)
    $segment = [Diagnostics.Stopwatch]::StartNew()
    $baseWait = $Lease.WaitSeconds
    $nextCheck = 0.0
    try {
        $milliseconds = 0
        while ($true) {
            if ($Lease.Watch.Elapsed.TotalSeconds -ge $Lease.TimeoutSeconds) { throw 'ETX_QUEUE_WAIT_TIMEOUT' }
            $acquired = $false
            try { $acquired = $Mutex.WaitOne($milliseconds) }
            catch [Threading.AbandonedMutexException] { $acquired = $true }
            if ($acquired) { return }
            $Lease.WaitSeconds = $baseWait + $segment.Elapsed.TotalSeconds
            if ($segment.Elapsed.TotalSeconds -ge $nextCheck) {
                $profile = Get-EtxQueueProfile $Lease.StatsRoot $Lease.Kind
                $Lease.CheckSeconds = $profile.CheckSeconds; $Lease.MeanSeconds = $profile.MeanSeconds
                $Lease.Checks++
                Set-EtxQueueState $Lease $Phase
                $nextCheck = $segment.Elapsed.TotalSeconds + $Lease.CheckSeconds
            }
            $remaining = $Lease.TimeoutSeconds - $Lease.Watch.Elapsed.TotalSeconds
            $untilCheck = $nextCheck - $segment.Elapsed.TotalSeconds
            $milliseconds = [int][Math]::Max(1, [Math]::Min(250, [Math]::Min($remaining*1000, $untilCheck*1000)))
        }
    }
    finally { $Lease.WaitSeconds = $baseWait + $segment.Elapsed.TotalSeconds }
}

function Wait-EtxPacketIdle {
    param([object]$Lease)
    # Probe availability, then RELEASE the core mutex before launching its child.
    # Holding it across child startup would deadlock the existing core.
    $packet = [Threading.Mutex]::new($false, $Lease.PacketName)
    $acquired = $false
    try {
        Wait-EtxQueueMutex $Lease $packet 'waiting_active_transfer'
        $acquired = $true
    }
    finally {
        if ($acquired) { $packet.ReleaseMutex() }
        $packet.Dispose()
    }
}

function Enter-EtxQueue {
    param([string]$Root, [string]$Kind, [string]$StatePath, [double]$TimeoutSeconds=600,
        [string]$QueueName='Local\ETX_X11_ConsumerQueueV1',
        [string]$PacketName='Local\ETX_X11_WindowsPacket')
    if ($Kind -notmatch '^[a-zA-Z0-9_-]{1,80}$') { throw 'Invalid queue operation kind' }
    $folder = Join-Path $Root '.work\x11\transport-queue'
    $pausePath = Join-Path $folder 'paused.json'
    if (Test-Path -LiteralPath $pausePath) {
        throw 'ETX_CHANNEL_PAUSED_FOR_RECOVERY'
    }
    $check = $folder
    while ($check -and $check.Length -ge $Root.Length) {
        if (Test-Path -LiteralPath $check) {
            if ((Get-Item -LiteralPath $check -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Invalid queue directory' }
        }
        $check = [IO.Path]::GetDirectoryName($check)
    }
    New-Item -ItemType Directory -Path $folder -Force | Out-Null
    if (-not $StatePath) { $StatePath = Join-Path $folder ('last-' + $PID + '.json') }
    $profile = Get-EtxQueueProfile $folder $Kind
    $lease = [pscustomobject]@{Mutex=[Threading.Mutex]::new($false,$QueueName); Held=$false;
        DesktopRoot=$folder; RecoveryProbe=$false; PriorityFile='';
        StatsRoot=$folder; Kind=$Kind; StatePath=$StatePath; TimeoutSeconds=$TimeoutSeconds;
        PacketName=$PacketName; Watch=[Diagnostics.Stopwatch]::StartNew(); WaitSeconds=0.0;
        CheckSeconds=$profile.CheckSeconds; MeanSeconds=$profile.MeanSeconds; Checks=0;
        NotSentRetries=0; Phase='waiting_queue'; LastError=''; RetryAfterSeconds=0}
    try {
        Set-EtxQueueState $lease 'waiting_queue'
        Wait-EtxQueueMutex $lease $lease.Mutex 'waiting_queue'
        $lease.Held = $true
        $lease.DesktopRoot = Get-EtxDesktopQueueRoot $Root
        if ($lease.DesktopRoot -ne $folder -and (Test-Path -LiteralPath (Join-Path $lease.DesktopRoot 'paused.json'))) {
            throw 'ETX_CHANNEL_PAUSED_FOR_RECOVERY'
        }
        $lease.PriorityFile = Get-EtxPriorityFile $lease.DesktopRoot
        Wait-EtxChannelReady $lease
        Wait-EtxPacketIdle $lease
        Set-EtxQueueState $lease 'ready'
        return $lease
    }
    catch {
        Set-EtxQueueState $lease 'not_sent' $_.Exception.Message
        if ($lease.Held) { $lease.Mutex.ReleaseMutex() }
        $lease.Mutex.Dispose()
        throw
    }
}

function Exit-EtxQueue {
    param([object]$Lease, [bool]$Success=$false, [double]$ServiceSeconds=0, [bool]$Interrupted=$false)
    if ($null -eq $Lease) { return }
    try {
        # Queue time and user-copy pauses are never service-duration samples.
        if ($Success -and -not $Interrupted -and $ServiceSeconds -gt 0 -and $ServiceSeconds -le 3600) {
            try {
                $profile = Get-EtxQueueProfile $Lease.StatsRoot $Lease.Kind
                $samples = @(@($profile.Samples) + $ServiceSeconds | Select-Object -Last 20)
                Write-EtxQueueJson (Join-Path $Lease.StatsRoot ($Lease.Kind+'.json')) @{version=1; samples=$samples}
            }
            catch { Write-Verbose 'Queue duration sample could not be saved' }
        }
        if ($Lease.Phase -ne 'not_sent') {
            Set-EtxQueueState $Lease $(if ($Success) {'complete'} else {'finished'}) $Lease.LastError
        }
    }
    finally {
        if ($Lease.Held) { $Lease.Mutex.ReleaseMutex(); $Lease.Held=$false }
        $Lease.Mutex.Dispose()
    }
}
