# Read-only by default. Elevation is requested visibly by GESTAO_DDN.bat.
param([ValidateSet('Status','Start','Stop','Restart','Firewall','Shortcuts')][string]$Action='Status',
      [string]$Configuration=(Join-Path $env:ProgramFiles 'DDN WMS Ensaio\DDN_SERVICES.json'))
$ErrorActionPreference='Stop'
# Use OS modules only; do not inherit a PowerShell 7/GVA/user module search path.
$env:PSModulePath=[IO.Path]::Combine($PSHOME,'Modules')
function Assert-Protected([string]$Path) {
    $item=Get-Item -LiteralPath $Path
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse point' }
    $acl=Get-Acl -LiteralPath $Path
    if (-not $acl.AreAccessRulesProtected) { throw 'Inherited ACL' }
    $owner=$acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
    if ($owner -notin @('S-1-5-18','S-1-5-32-544')) { throw 'Untrusted owner' }
    foreach($rule in $acl.Access) {
        $sid=$rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value
        $write=[Security.AccessControl.FileSystemRights]::Write -bor [Security.AccessControl.FileSystemRights]::Delete -bor [Security.AccessControl.FileSystemRights]::DeleteSubdirectoriesAndFiles -bor [Security.AccessControl.FileSystemRights]::ChangePermissions -bor [Security.AccessControl.FileSystemRights]::TakeOwnership
        if ($rule.AccessControlType -eq 'Allow' -and ($rule.FileSystemRights -band $write) -and $sid -notin @('S-1-5-18','S-1-5-32-544')) { throw 'Writable by another identity' }
    }
}
function Get-DDNWinSWPins {
    return @{file='WinSW.DDN.SELF-BUILT.NET48.exe';sha256='3e61664e8351883df59f4d1ffa36885dc3a09bee37f5038f4c3cb8562b896627';configSha256='44c1c7db40a19c6dfe9fd9e7b13f33921e1aa4d62f48b4eae5a0b1df6eee8d90'}
}
function Assert-DDNWinSWPair([string]$Binary) {
    $pins=Get-DDNWinSWPins
    Assert-Protected (Split-Path -Parent $Binary)
    foreach($path in @($Binary,($Binary+'.config'))){
        Assert-Protected $path
        $item=Get-Item -LiteralPath $path -Force
        if($item.PSIsContainer -or $item.LinkType){throw 'WinSW file type'}
    }
    if((Get-FileHash -Algorithm SHA256 -LiteralPath $Binary).Hash -ine $pins.sha256){throw 'WinSW binary changed'}
    if((Get-FileHash -Algorithm SHA256 -LiteralPath ($Binary+'.config')).Hash -ine $pins.configSha256){throw 'WinSW config changed'}
}
function Assert-DDNTrackedWinSWPair([string]$Binary,$Files) {
    $pins=Get-DDNWinSWPins
    Assert-DDNWinSWPair $Binary
    if(-not $Files -or -not $Files.PSObject.Properties[$Binary] -or -not $Files.PSObject.Properties[($Binary+'.config')] -or
       $Files.PSObject.Properties[$Binary].Value -ine $pins.sha256 -or
       $Files.PSObject.Properties[($Binary+'.config')].Value -ine $pins.configSha256){throw 'WinSW registration hashes differ'}
}
function Invoke-DDNHttps([Uri]$Uri,[bool]$CheckRevocation) {
    $old=[Net.ServicePointManager]::CheckCertificateRevocationList
    try {
        if($CheckRevocation){[Net.ServicePointManager]::CheckCertificateRevocationList=$true}
        Invoke-RestMethod -Uri ($Uri.GetLeftPart([UriPartial]::Authority)+'/health') -TimeoutSec 10
    } finally { [Net.ServicePointManager]::CheckCertificateRevocationList=$old }
}
function Assert-DDNLocalCrl($Config,[string]$Deployment) {
    $uri=[Uri]$Config.crl.url
    if($uri.AbsoluteUri -cnotmatch '^http://127\.0\.0\.1:8480/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.crl$'){
        throw 'Invalid local CRL URL'
    }
    $listeners=@(Get-NetTCPConnection -LocalPort 8480 -State Listen)
    $https=@(Get-NetTCPConnection -LocalPort $Config.ports.https -State Listen)
    if($listeners.Count -ne 1 -or $listeners[0].LocalAddress -ne '127.0.0.1' -or
       -not $https.Count -or @($https | Where-Object OwningProcess -ne $listeners[0].OwningProcess).Count){
        throw 'CRL and HTTPS listener identity differs'
    }
    $process=Get-CimInstance Win32_Process -Filter ('ProcessId='+$listeners[0].OwningProcess)
    if($process.ExecutablePath -ine (Join-Path $Deployment 'components\caddy.exe')){
        throw 'CRL and HTTPS listener identity differs'
    }
    Assert-Protected $Config.crl.file
    $download=Invoke-WebRequest -UseBasicParsing -Uri $uri -TimeoutSec 10 -MaximumRedirection 0
    $sha=[Security.Cryptography.SHA256]::Create()
    try {
        $served=[BitConverter]::ToString($sha.ComputeHash($download.RawContentStream.ToArray())).Replace('-','')
        if($download.Headers['Content-Type'] -ne 'application/pkix-crl' -or
           $served -ne (Get-FileHash -Algorithm SHA256 -LiteralPath $Config.crl.file).Hash){
            throw 'Unexpected CRL payload'
        }
    } finally { $sha.Dispose() }
}

try {
    Assert-Protected (Split-Path $Configuration)
    Assert-Protected $Configuration
    $config=Get-Content -Raw -LiteralPath $Configuration | ConvertFrom-Json
    $deployment=(Split-Path (Resolve-Path -LiteralPath $Configuration).Path)
    $production=$config.mode -ceq 'production-office'
    if($production){
        if($deployment -cne (Join-Path $env:ProgramFiles 'DDN WMS Producao') -or
           $config.ports.database -cne 'ddn_wms_producao' -or $config.ports.postgres -ne 55434 -or
           $config.ports.http -ne 8101 -or $config.ports.https -ne 8448 -or $config.crl){
            throw 'Invalid production identity'
        }
        if($Action -in @('Firewall','Shortcuts')){throw 'Production network policy is separately administered'}
        $required=@('DDNWMS-Prod-Postgres','DDNWMS-Prod-WMS','DDNWMS-Prod-HTTPS')
    }elseif($config.mode -ceq 'homologacao'){
        $required=@('DDNWMS-Test-Postgres','DDNWMS-Test-WMS','DDNWMS-Test-HTTPS')
    }else{
        throw 'Only rehearsal'
    }
    if (@($config.services).Count -ne 3) { throw 'Three dedicated services required' }
    $pins=Get-DDNWinSWPins
    $sourceHost=Join-Path (Join-Path $deployment 'components') $pins.file
    Assert-DDNTrackedWinSWPair $sourceHost $config.files
    $seen=@()
    foreach($entry in $config.services) {
        if ($entry.name -notin $required -or $entry.name -in $seen) { throw 'Unknown/duplicate service' }
        $seen+=$entry.name
        $binary=[IO.Path]::GetFullPath($entry.binary)
        $expected=Join-Path (Join-Path $deployment 'services') ($entry.name+'.exe')
        if($binary -ine $expected -or $entry.binary -ine $binary){throw 'Binary outside DDN deployment'}
        $prefix='"'+$binary+'"'
        if($entry.imagePath -cne $prefix){throw 'Unquoted or different executable'}
        if($entry.sha256 -ine $pins.sha256 -or $entry.config -ine ($binary+'.config') -or
           $entry.config_sha256 -ine $pins.configSha256){throw 'WinSW registration hashes differ'}
        Assert-DDNTrackedWinSWPair $binary $config.files
        $service=Get-CimInstance Win32_Service -Filter "Name='$($entry.name)'"
        if (-not $service -or $service.StartMode -ne 'Auto' -or $service.PathName -cne $entry.imagePath -or $service.StartName -cne $entry.account) { throw 'Service identity differs' }
        if ($entry.account -cne "NT SERVICE\$($entry.name)" -and ($production -or $entry.account -cne 'NT AUTHORITY\LocalService')) { throw 'Privileged service account refused' }
        foreach($dependency in (Get-Service -Name $entry.name).RequiredServices) { if ($dependency.Name -notin $required) { throw 'External service dependency' } }
        Write-Host ($entry.name+': '+$service.State+' (estado SCM; nao prova saude da aplicacao)')
    }
    if ($Action -eq 'Status') {
        if($config.ports){
            try {
                foreach($entry in $config.services){if((Get-Service -Name $entry.name).Status -ne 'Running'){throw 'Not running'}}
                foreach($port in @($config.ports.postgres,$config.ports.http)){
                    $listeners=@(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction Stop)
                    if(-not $listeners.Count -or @($listeners|Where-Object LocalAddress -notin @('127.0.0.1','::1')).Count){throw 'Nonlocal listener'}
                }
                $local=Invoke-RestMethod -Uri ('http://127.0.0.1:'+$config.ports.http+'/health') -TimeoutSec 10
                $uri=[Uri]$config.httpsUrl
                if($uri.Scheme -ne 'https' -or $uri.UserInfo -or $uri.Port -ne $config.ports.https){throw 'Wrong endpoint'}
                $addresses=@('127.0.0.1','::1')+@((Get-NetIPAddress -ErrorAction Stop).IPAddress)
                foreach($ip in [Net.Dns]::GetHostAddresses($uri.Host)){if($ip.ToString() -notin $addresses){throw 'DNS differs'}}
                if($config.crl){Assert-DDNLocalCrl $config $deployment}
                $remote=Invoke-DDNHttps $uri ($production -or [bool]$config.crl)
                if($local.status -ne 'ok' -or $remote.status -ne 'ok' -or $local.application -cne 'DDN WMS' -or $remote.application -cne 'DDN WMS'){throw 'Unhealthy'}
                Write-Host 'DDN_READY_LOCAL_HTTPS_VALIDATED (ensaio remoto e reboot ainda exigem prova)'
            } catch {Write-Host 'DDN_NOT_READY: verificar servicos, bind local, DNS, TLS e base.'}
        } else {Write-Host 'DDN_HEALTH_NOT_CONFIGURED: estado SCM nao e prova de saude.'}
        exit 0
    }
    $confirmation=if($production){'DDN PRODUCAO'}else{'DDN ENSAIO'}
    if ((Read-Host "Confirme $Action apenas DDN. Escreva $confirmation") -cne $confirmation) { exit 0 }
    # Revalidate the original and every pair after interactive confirmation.
    Assert-DDNTrackedWinSWPair $sourceHost $config.files
    foreach($entry in $config.services){Assert-DDNTrackedWinSWPair $entry.binary $config.files}
    $order=$required
    if ($Action -in @('Stop','Restart')) {
        foreach($name in @($order[2],$order[1],$order[0])) {
            Stop-Service -Name $name -ErrorAction Stop
            (Get-Service $name).WaitForStatus('Stopped',[TimeSpan]::FromSeconds(30))
        }
    }
    if ($Action -in @('Start','Restart')) {
        foreach($name in $order) {
            Start-Service -Name $name -ErrorAction Stop
            (Get-Service $name).WaitForStatus('Running',[TimeSpan]::FromSeconds(30))
        }
    }
    if ($Action -in @('Firewall','Shortcuts')) {
        $url=[Uri]$config.httpsUrl
        if ($url.Scheme -ne 'https' -or $url.Port -in @(443,5432,8000,55432,8765,8443,8480) -or $url.Port -lt 1024 -or $url.UserInfo) { throw 'Unsafe URL' }
        # TLS verification stays enabled. No cookie, credential or certificate override.
        $health=Invoke-DDNHttps $url ([bool]$config.crl)
        if ($health.status -ne 'ok' -or $health.application -cne 'DDN WMS') { throw 'Unhealthy endpoint' }
        if ($Action -eq 'Firewall') {
            if (Get-NetFirewallRule -Name 'DDNWMS-Test-HTTPS' -ErrorAction SilentlyContinue) { throw 'Existing firewall rule preserved' }
            $tls=@($config.services | Where-Object name -eq 'DDNWMS-Test-HTTPS')[0]
            New-NetFirewallRule -Name 'DDNWMS-Test-HTTPS' -DisplayName 'DDN WMS ENSAIO HTTPS' -Direction Inbound -Action Allow -Protocol TCP -LocalPort $url.Port -RemoteAddress LocalSubnet -Profile Private -Program $tls.binary | Out-Null
        } else {
            $path=Join-Path ([Environment]::GetFolderPath('CommonDesktopDirectory')) 'DDN WMS Ensaio.url'
            if (Test-Path -LiteralPath $path) { throw 'Existing shortcut preserved' }
            [IO.File]::WriteAllText($path,"[InternetShortcut]`r`nURL=$($url.AbsoluteUri)`r`n")
        }
    }
} catch {
    $reason=$_.Exception.Message
    $known=@('Reparse point','Inherited ACL','Untrusted owner','Writable by another identity','Only rehearsal','Three dedicated services required','Unknown/duplicate service','Binary outside DDN deployment','Binary changed','WinSW binary changed','WinSW config changed','WinSW file type','WinSW registration hashes differ','Unquoted or different executable','Service identity differs','Privileged service account refused','External service dependency','Unsafe URL','Unhealthy endpoint','Existing firewall rule preserved','Existing shortcut preserved')
    if ($reason -notin $known) { $reason=$_.Exception.GetType().Name }
    if ($_.TargetObject -in @('Get-Acl','Get-Item','Assert-Protected','Get-CimInstance','ConvertFrom-Json')) { $reason+=' '+$_.TargetObject }
    Write-Host ('DDN_DIAGNOSTIC:'+ $reason)
    Write-Host 'Operacao DDN recusada/falhou; sem rollback automatico. Ver procedimento tecnico e estado real. Nao alterar a GVA.'
    exit 1
}
