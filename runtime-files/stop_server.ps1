param([Parameter(Mandatory=$true)][string]$Venv)
$ErrorActionPreference = 'Stop'
$Venv = [IO.Path]::GetFullPath($Venv).TrimEnd('\')
$Runtime = [IO.Path]::GetDirectoryName($Venv)
$sharedPython = Join-Path (Split-Path -Parent $Runtime) 'SharedRuntime\python'
$serverPath = Join-Path $Venv 'img2img-api.pyw'
$legacyPath = Join-Path $Runtime 'img2img-api.pyw'
$serverArgument = '(?i)(?:^|\s)(?:"(?:' + [regex]::Escape($serverPath) + '|' + [regex]::Escape($legacyPath) + ')"|(?:' + [regex]::Escape($serverPath) + '|' + [regex]::Escape($legacyPath) + '))\s*$'
function Get-Ports {
    @([Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners() | Where-Object { $_.Port -in 6380,6381 })
}
function Is-Img2img($process) {
    $process -and $process.Name -in 'python.exe','pythonw.exe' -and
    $process.ExecutablePath -and ($process.ExecutablePath.StartsWith($Runtime + '\', [StringComparison]::OrdinalIgnoreCase) -or
     $process.ExecutablePath.StartsWith($sharedPython + '\', [StringComparison]::OrdinalIgnoreCase)) -and
    $process.CommandLine -and $process.CommandLine -match $serverArgument
}
function Get-Owner {
    $listeners = @(Get-NetTCPConnection -State Listen | Where-Object { $_.LocalPort -eq 6380 })
    $owners = @($listeners | Select-Object -ExpandProperty OwningProcess -Unique)
    if ($owners.Count -ne 1 -or $listeners.Count -ne 1 -or $listeners[0].LocalAddress -ne '127.0.0.1') {
        throw 'Cannot identify the exclusive img2img helper listener on 127.0.0.1:6380.'
    }
    $process = Get-CimInstance Win32_Process -Filter ('ProcessId = ' + $owners[0])
    if (-not (Is-Img2img $process)) { throw 'TCP port 6380 belongs to another or unverified process. It will not be stopped.' }
    return $process
}
function Confirm-Owner($original) {
    $current = Get-Owner
    if ($current.ProcessId -ne $original.ProcessId -or $current.CreationDate -ne $original.CreationDate) {
        throw 'The server process changed during the check. Run the installer again.'
    }
}
function Confirm-Unlocked {
    $file = Join-Path $Venv 'server.lock'
    if (-not (Test-Path -LiteralPath $file)) { return }
    $handle = $null
    try {
        $handle = [IO.File]::Open($file, 'Open', 'ReadWrite', 'ReadWrite')
        $handle.Lock(0,1)
        $handle.Unlock(0,1)
    } catch { throw 'The img2img helper runtime is locked. No runtime files were updated.' }
    finally { if ($handle) { $handle.Dispose() } }
}
function Send-Shutdown($owner, $listener, $process) {
    Confirm-Owner $owner
    $requestId = 'installer-' + [Guid]::NewGuid().ToString('N')
    $client = New-Object Net.Sockets.TcpClient
    try {
        $client.Connect('127.0.0.1',6380)
        $client.SendTimeout = 3000
        $stream = $client.GetStream()
        $message = (@{type='shutdown'; protocol=3; request_id=$requestId; message=@{installer=$true}} | ConvertTo-Json -Compress) + "`n"
        $bytes = [Text.Encoding]::UTF8.GetBytes($message)
        $stream.Write($bytes,0,$bytes.Length)
    } finally { $client.Dispose() }
    # The existing protocol sends replies to port 6381, NOT to the sending socket.
    $deadline = [DateTime]::UtcNow.AddSeconds(12)
    while ([DateTime]::UtcNow -lt $deadline) {
        if (-not $listener.Pending()) {
            if ($process.HasExited) { throw 'Server exited without confirming shutdown. Run the installer again.' }
            Start-Sleep -Milliseconds 100
            continue
        }
        $replyClient = $listener.AcceptTcpClient()
        try {
            $replyClient.ReceiveTimeout = 3000
            $reader = [IO.StreamReader]::new($replyClient.GetStream())
            try { $line = $reader.ReadLine() } finally { $reader.Dispose() }
            if ([string]::IsNullOrEmpty($line)) { continue }
            $reply = ConvertFrom-Json -InputObject $line
            if ($reply.request_id -ne $requestId) { continue }
            if ($reply.protocol -ne 3 -or $reply.type -ne 'answer') { throw 'Unexpected shutdown response. No runtime files were updated.' }
            if ($reply.message.status -eq 'busy') { throw 'Img2img helper is busy. Finish or cancel the operation and retry.' }
            if ($reply.message.stopping -ne $true -or -not $reply.message.build_id) { throw 'Server refused shutdown.' }
            return
        } finally { $replyClient.Dispose() }
    }
    throw 'The server did not confirm shutdown. No runtime files were updated.'
}
function Wait-Stopped($process) {
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    while ([DateTime]::UtcNow -lt $deadline) {
        if ($process.HasExited -and @(Get-Ports).Count -eq 0) {
            Confirm-Unlocked
            return
        }
        Start-Sleep -Milliseconds 200
    }
    throw 'The server did not exit or a TCP port remains in use. No runtime files were updated.'
}
try {
    $ports = @(Get-Ports)
    if (@($ports | Where-Object Port -eq 6381).Count) { throw 'TCP port 6381 is in use. Finish the Photoshop operation first.' }
    if (-not @($ports | Where-Object Port -eq 6380).Count) {
        Confirm-Unlocked
        $starting = @(Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" | Where-Object { Is-Img2img $_ })
        if ($starting.Count) { throw 'Img2img helper is starting or exiting. Run the installer again.' }
        if (@(Get-Ports).Count) { throw 'A TCP port became occupied. Run the installer again.' }
        exit 0
    }
    $owner = Get-Owner
    $process = [Diagnostics.Process]::GetProcessById([int]$owner.ProcessId)
    try {
        $null = $process.Handle
        Confirm-Owner $owner
        # Reserve the reply port exclusively; never borrow Photoshop's listener.
        $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback,6381)
        try {
            $listener.Server.ExclusiveAddressUse = $true
            $listener.Start()
            Write-Host 'Requesting img2img helper server shutdown...'
            Send-Shutdown $owner $listener $process
        } finally { $listener.Stop() }
        Wait-Stopped $process
        Write-Host 'Previous img2img helper server stopped.'
    } finally { $process.Dispose() }
    exit 0
} catch {
    Write-Host ('[ERROR] ' + $_.Exception.Message)
    exit 1
}
