param([Parameter(Mandatory=$true)][ValidateSet('Upload','Download')][string]$Action)
$ErrorActionPreference = 'Stop'
$expectedScriptHash = '30634a245f56e532294f19411bf45e8239722635ded1fd1f864d9c9e76d1067e'
$scriptPath = Join-Path $PSScriptRoot 'zernio_recovery.py'
$localDirectory = Join-Path $env:USERPROFILE 'Downloads\SMU-Zernio-Recovery'
$remoteDirectory = '/tmp/smu-zernio-recovery'

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw 'Transfer/check failed. Stop; do not run recovery.' }
}

if (-not (Test-Path -LiteralPath $localDirectory)) {
    New-Item -ItemType Directory -Path $localDirectory | Out-Null
}
if ((Get-Item -LiteralPath $localDirectory).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'The local backup directory is a link/junction; stop.'
}
$userSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$acl = [System.Security.AccessControl.DirectorySecurity]::new()
$acl.SetOwner($userSid)
$acl.SetAccessRuleProtection($true, $false)
$rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
    $userSid, [System.Security.AccessControl.FileSystemRights]::FullControl,
    [System.Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit',
    [System.Security.AccessControl.PropagationFlags]::None,
    [System.Security.AccessControl.AccessControlType]::Allow)
$acl.AddAccessRule($rule)
Set-Acl -LiteralPath $localDirectory -AclObject $acl
$targetFile = Join-Path $localDirectory 'render-ssh-target.txt'
$sshOptions = @('-o','StrictHostKeyChecking=yes')

if ($Action -eq 'Upload') {
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $scriptPath).Hash.ToLowerInvariant() -ne $expectedScriptHash) {
        throw 'Local script differs from reviewed checksum.'
    }
    $inputTarget = (Read-Host 'Paste the instance-specific Render SSH command or user@host (no keys/tokens)').Trim()
    $target = $inputTarget -replace '^ssh\s+', ''
    if ($target -notmatch '^[A-Za-z0-9._-]+@ssh\.[A-Za-z0-9.-]+\.render\.com$') {
        throw 'Expected only ssh user@ssh.region.render.com, without options. Stop for review.'
    }
    # Fail closed on unknown host keys. Establish trust separately using Render's official fingerprints.
    $prepare = @'
import hashlib, importlib.metadata as metadata, os, pathlib, shutil, stat, subprocess, sys
assert sys.version_info[:3] == (3,14,3), 'Unexpected Python runtime'
assert os.getenv('RENDER_GIT_COMMIT')=='b84ce74b94d280fd24a1bd3512fdae414f668873', 'Live revision changed; stop'
assert metadata.version('requests')=='2.33.0' and metadata.version('psycopg2-binary')=='2.9.12', 'Dependency versions differ'
assert shutil.which('openssl'), 'OpenSSL missing'
version=subprocess.check_output([shutil.which('openssl'),'version'],text=True,timeout=5).strip()
assert version.startswith('OpenSSL '), 'Unexpected crypto runtime'
p=pathlib.Path('/tmp/smu-zernio-recovery')
if not p.exists(): p.mkdir(mode=0o700)
s=p.lstat()
assert stat.S_ISDIR(s.st_mode) and s.st_uid==os.getuid() and stat.S_IMODE(s.st_mode)==0o700, 'Unsafe directory'
f=p/'operator.py'
if f.exists() or f.is_symlink():
    s=f.lstat()
    assert stat.S_ISREG(s.st_mode) and s.st_uid==os.getuid(), 'Unsafe operator file'
    assert hashlib.sha256(f.read_bytes()).hexdigest()=='EXPECTED_HASH', 'Existing operator differs; stop'
print('Private transfer directory, revision and dependencies verified; '+version)
'@
    $prepare = $prepare.Replace('EXPECTED_HASH',$expectedScriptHash)
    $encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($prepare))
    $remoteCommand = ('python -c ''import base64; exec(base64.b64decode("{0}"))''' -f $encoded)
    Invoke-Checked 'ssh.exe' ($sshOptions + @($target,$remoteCommand))
    # -s selects SFTP; Render recommends this rather than the legacy SCP protocol.
    Invoke-Checked 'scp.exe' (@('-s') + $sshOptions + @($scriptPath, ('{0}:{1}/operator.py' -f $target,$remoteDirectory)))
    $check = & ssh.exe @sshOptions $target 'sha256sum /tmp/smu-zernio-recovery/operator.py'
    if ($LASTEXITCODE -ne 0 -or (($check -join "`n") -notmatch ('^'+$expectedScriptHash+'\s'))) {
        throw 'Remote script checksum verification failed.'
    }
    Set-Content -LiteralPath $targetFile -Value $target -Encoding ascii
    Write-Host 'Uploaded and checksum-verified. No operator action or database operation was executed.'
    Write-Host 'Render Shell read-only command: python /tmp/smu-zernio-recovery/operator.py inspect'
} else {
    if (-not (Test-Path -LiteralPath $targetFile)) { throw 'Upload target record missing; stop.' }
    $target = (Get-Content -LiteralPath $targetFile -Raw).Trim()
    if ($target -notmatch '^[A-Za-z0-9._-]+@ssh\.[A-Za-z0-9.-]+\.render\.com$') { throw 'Invalid saved target.' }
    foreach ($name in @('user1.enc','user1.enc.sha256')) {
        $destination = Join-Path $localDirectory $name
        if (Test-Path -LiteralPath $destination) { throw 'A local backup already exists; preserve it and stop.' }
    }
    foreach ($name in @('user1.enc','user1.enc.sha256')) {
        Invoke-Checked 'scp.exe' (@('-s') + $sshOptions + @(('{0}:{1}/{2}' -f $target,$remoteDirectory,$name), (Join-Path $localDirectory $name)))
    }
    $actualHash = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $localDirectory 'user1.enc')).Hash.ToLowerInvariant()
    $savedHash = (Get-Content -LiteralPath (Join-Path $localDirectory 'user1.enc.sha256') -Raw).Trim()
    if ($savedHash -notmatch '^[0-9a-f]{64}$' -or $actualHash -ne $savedHash) { throw 'Downloaded backup checksum differs; stop.' }
    Set-Clipboard -Value $actualHash
    Write-Host ('Encrypted backup downloaded and verified in {0}' -f $localDirectory)
    Write-Host ('Backup SHA256: {0}' -f $actualHash)
    Write-Host 'Checksum copied to clipboard for the hidden Render prompt. Keep the passphrase separately.'
    Write-Host 'No recovery operation was executed.'
}
