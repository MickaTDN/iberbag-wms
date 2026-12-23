# Run only from the protected DDN root after visible UAC.
param([string]$Root=(Join-Path $env:ProgramFiles 'DDN WMS Ensaio'),
      [string]$ApproveRestoredDatabase,[string]$BackupDirectory,[string]$ManualPostgresSid,[switch]$ProductionOffice)
$ErrorActionPreference='Stop'
$env:PSModulePath=[IO.Path]::Combine($PSHOME,'Modules')
$entries=@()
function Stop-DDNInstall([string]$Code){throw $Code}
function Read-DDNJson([string]$Path){Get-Content -Raw -LiteralPath $Path | ConvertFrom-Json}
function Write-DDNNew([string]$Path,[string]$Text){
    $stream=[IO.File]::Open($Path,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
    try{$bytes=[Text.Encoding]::UTF8.GetBytes($Text);$stream.Write($bytes,0,$bytes.Length);$stream.Flush($true)}finally{$stream.Dispose()}
}
function Copy-DDNWinSWPair([string]$Source,[string]$Destination) {
    Assert-DDNWinSWPair $Source
    Assert-Protected (Split-Path -Parent $Destination)
    if((Test-Path -LiteralPath $Destination) -or (Test-Path -LiteralPath ($Destination+'.config'))){
        Stop-DDNInstall 'DDN_EXISTING_HOST_PAIR'
    }
    # Exclusive creation; never overwrite another service or its sidecar.
    [IO.File]::Copy($Source,$Destination,$false)
    Set-DDNPrivateAcl $Destination 'S-1-5-32-544' 'FullControl'
    [IO.File]::Copy(($Source+'.config'),($Destination+'.config'),$false)
    Set-DDNPrivateAcl ($Destination+'.config') 'S-1-5-32-544' 'FullControl'
    Assert-DDNWinSWPair $Destination
}
function Set-DDNPostgresDataAcl([string]$DataDirectory,[string]$MarkerPath,[string]$Sid) {
    foreach($item in @((Get-Item -LiteralPath $DataDirectory)) + @(Get-ChildItem -LiteralPath $DataDirectory -Recurse -Force)){
        $rights=if($item.FullName -ieq $MarkerPath){'Read'}else{'Modify'}
        Set-DDNPrivateAcl $item.FullName $Sid $rights
    }
    Assert-Protected $MarkerPath
}
function Assert-DDNManualPostgresSid([string]$Sid) {
    if($Sid -cnotmatch '^S-1-5-21-(?:[0-9]+-){3}[1-9][0-9]*$' -or
       [Security.Principal.SecurityIdentifier]::new($Sid).Value -cne $Sid){
        Stop-DDNInstall 'DDN_MANUAL_SID'
    }
}
function Assert-DDNManualAcl([string]$Path,[string]$Sid,[bool]$ClusterChild=$false,[bool]$SharedRoot=$false) {
    $item=Get-Item -LiteralPath $Path -Force
    if($item.Attributes -band [IO.FileAttributes]::ReparsePoint){Stop-DDNInstall 'DDN_CLUSTER_REPARSE'}
    $acl=Get-Acl -LiteralPath $Path
    $trusted=@('S-1-5-18','S-1-5-32-544')
    $owner=$acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
    if(($owner -notin $trusted -and -not ($ClusterChild -and $owner -eq $Sid)) -or
       (-not $ClusterChild -and (-not $item.PSIsContainer -or -not $acl.AreAccessRulesProtected))){
        Stop-DDNInstall 'DDN_MANUAL_ACL_OWNER'
    }
    $rights=[Security.AccessControl.FileSystemRights]
    $allowed=$rights::Modify -bor $rights::Synchronize
    $write=$rights::Write -bor $rights::Delete -bor $rights::DeleteSubdirectoriesAndFiles -bor $rights::ChangePermissions -bor $rights::TakeOwnership
    foreach($rule in $acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])){
        $id=$rule.IdentityReference.Value
        if($rule.AccessControlType -ne 'Allow' -or $id -in $trusted){continue}
        if($id -eq $Sid){
            # The shared root must not propagate manual writes to TLS or other siblings.
            if(($rule.FileSystemRights -band (-bnot $allowed)) -or
               ($SharedRoot -and ($rule.FileSystemRights -band $write) -and $rule.InheritanceFlags -ne 'None')){
                Stop-DDNInstall 'DDN_MANUAL_ACL_RIGHTS'
            }
        }elseif($rule.FileSystemRights -band $write){
            Stop-DDNInstall 'DDN_MANUAL_ACL_RIGHTS'
        }
    }
}
function Get-DDNManualPostmaster([string]$DataDirectory,[int]$Port,[string]$Sid,[string]$BinaryHash) {
    $pidPath=Join-Path $DataDirectory 'postmaster.pid'
    Assert-DDNManualAcl $pidPath $Sid -ClusterChild $true
    $pidFile=@(Get-Content -LiteralPath $pidPath)
    if($pidFile.Count -lt 4 -or $pidFile[0] -notmatch '^[1-9][0-9]{0,9}$' -or
       [IO.Path]::GetFullPath($pidFile[1]) -ine $DataDirectory -or $pidFile[3] -cne [string]$Port){
        Stop-DDNInstall 'DDN_MANUAL_CLUSTER_IDENTITY'
    }
    $processId=[uint32]$pidFile[0]
    $listeners=@(Get-NetTCPConnection -LocalPort $Port -State Listen)
    if($listeners.Count -ne 1 -or $listeners[0].LocalAddress -ne '127.0.0.1' -or $listeners[0].OwningProcess -ne $processId){
        Stop-DDNInstall 'DDN_MANUAL_CLUSTER_IDENTITY'
    }
    $process=Get-CimInstance Win32_Process -Filter ('ProcessId='+$processId)
    if(-not $process.ExecutablePath -or -not $process.CreationDate -or
       (Get-FileHash -Algorithm SHA256 -LiteralPath $process.ExecutablePath).Hash -ne $BinaryHash){
        Stop-DDNInstall 'DDN_MANUAL_BINARY'
    }
    $owner=Invoke-CimMethod -InputObject $process -MethodName GetOwnerSid
    if(-not $owner -or $null -eq $owner.ReturnValue -or $owner.ReturnValue -ne 0 -or $owner.Sid -cne $Sid){
        Stop-DDNInstall 'DDN_MANUAL_PROCESS_OWNER'
    }
    return ($processId.ToString()+':'+$process.CreationDate.ToUniversalTime().Ticks)
}
function Assert-DDNRestoredClusterStopped([string]$DataDirectory,[int]$Port,[string]$SystemIdentifier,[string]$Control) {
    Assert-Protected (Split-Path -Parent $DataDirectory)
    Assert-Protected $DataDirectory
    if((Test-Path -LiteralPath (Join-Path $DataDirectory 'postmaster.pid')) -or
       (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)){
        Stop-DDNInstall 'DDN_CLUSTER_MUST_BE_STOPPED'
    }
    foreach($item in Get-ChildItem -LiteralPath $DataDirectory -Recurse -Force){Assert-Protected $item.FullName}
    $report=& $Control -D $DataDirectory 2>&1
    $report=$report -join "`n"
    if($LASTEXITCODE -ne 0 -or $report -notmatch '(?m)^Database cluster state:\s*shut down\s*$' -or
       $report -notmatch ('(?m)^Database system identifier:\s*'+[regex]::Escape($SystemIdentifier)+'\s*$')){
        Stop-DDNInstall 'DDN_CLUSTER_CLEAN_SHUTDOWN_REQUIRED'
    }
}
function New-DDNCaddyfile([string]$Hostname,[int]$HttpsPort,[int]$HttpPort,[string]$TlsDirectory,[string]$CrlPath) {
    $caddyText="{`n admin off`n auto_https off`n servers {`n  protocols h1 h2`n }`n}`nhttps://$($Hostname):$($HttpsPort) {`n tls `"$($TlsDirectory.Replace('\','/'))/server.crt`" `"$($TlsDirectory.Replace('\','/'))/server.key`"`n reverse_proxy 127.0.0.1:$($HttpPort)`n}`n"
    if($CrlPath){
        $publicPath=(Join-Path $TlsDirectory 'public-crl').Replace('\','/')
        $caddyText+="http://127.0.0.1:8480 {`n bind 127.0.0.1`n handle $CrlPath {`n  root * `"$publicPath`"`n  rewrite * /ddn.crl`n  header Content-Type application/pkix-crl`n  file_server`n }`n handle {`n  respond 404`n }`n}`n"
    }
    return $caddyText
}

function Stop-DDNCreatedServices($CreatedEntries) {
    foreach($prefix in @('DDNWMS-Test','DDNWMS-Prod')){
      foreach($suffix in @('HTTPS','WMS','Postgres')){
        $entry=$CreatedEntries | Where-Object name -ceq "$prefix-$suffix"
        if(-not $entry){continue}
        try{
            $service=Get-CimInstance Win32_Service -Filter ("Name='"+$entry.name+"'")
            if($service -and $service.PathName -ceq $entry.imagePath -and $service.StartName -ceq $entry.account){
                Invoke-CimMethod -InputObject $service -MethodName Change -Arguments @{StartMode='Manual'}|Out-Null
                Stop-Service -Name $entry.name -ErrorAction Stop
            }
        }catch{Write-Host 'DDN_PARTIAL_SERVICE_REQUIRES_MANUAL_STATE_CHECK'}
      }
    }
}

try {
    # Load the already reviewed read-only ownership guard without running its main.
    $tokens=$null;$errors=$null
    $ast=[Management.Automation.Language.Parser]::ParseFile((Join-Path $PSScriptRoot 'gestao.ps1'),[ref]$tokens,[ref]$errors)
    if($errors.Count){Stop-DDNInstall 'DDN_GUARD_INVALID'}
    foreach($functionName in @('Assert-Protected','Get-DDNWinSWPins','Assert-DDNWinSWPair')){
        $definition=$ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $functionName},$true)
        if(-not $definition){Stop-DDNInstall 'DDN_GUARD_INVALID'}
        Invoke-Expression $definition.Extent.Text
    }
    $mode=if($ProductionOffice){'production-office'}else{'homologacao'}
    $rootName=if($ProductionOffice){'DDN WMS Producao'}else{'DDN WMS Ensaio'}
    $dataName=if($ProductionOffice){'DDNWMS-Producao'}else{'DDNWMS-Ensaio'}
    $servicePrefix=if($ProductionOffice){'DDNWMS-Prod'}else{'DDNWMS-Test'}
    $names=@("$servicePrefix-Postgres","$servicePrefix-WMS","$servicePrefix-HTTPS")
    if($ProductionOffice -and ($ApproveRestoredDatabase -or $BackupDirectory -or $ManualPostgresSid)){
        Stop-DDNInstall 'DDN_PRODUCTION_REHEARSAL_ARGUMENTS'
    }
    if([IO.Path]::GetFullPath($Root).TrimEnd('\') -cne (Join-Path $env:ProgramFiles $rootName)){Stop-DDNInstall 'DDN_EXCLUSIVE_ROOT'}
    Assert-Protected $Root
    foreach($item in @(Get-ChildItem -LiteralPath $Root -Recurse -Force)) { Assert-Protected $item.FullName }
    if($PSScriptRoot -cne (Join-Path $Root 'windows')){Stop-DDNInstall 'DDN_EXCLUSIVE_ROOT'}
    $identity=[Security.Principal.WindowsIdentity]::GetCurrent()
    $principal=[Security.Principal.WindowsPrincipal]::new($identity)
    if(-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){Stop-DDNInstall 'DDN_ADMIN_REQUIRED'}
    $python=Join-Path $Root '.ddn-venv\Scripts\python.exe'
    $active=Join-Path $Root 'DDN_ACTIVE_ENV.json'
    if(Test-Path -LiteralPath $active){$v=(Read-DDNJson $active).environment;if($v -notmatch '^\.ddn-envs/env-[a-f0-9]{32}$'){Stop-DDNInstall 'DDN_ENV'};$python=Join-Path $Root ($v+'\Scripts\python.exe')}
    Assert-Protected $python
    $signature=Get-AuthenticodeSignature -LiteralPath $python
    if($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'Python Software Foundation'){Stop-DDNInstall 'DDN_PYTHON_SIGNATURE'}
    if($ProductionOffice){
        $settingsPath=Join-Path $Root 'DDN_PRODUCAO.json'
        Assert-Protected $settingsPath
        $settings=Read-DDNJson $settingsPath
        if($settings.mode -cne $mode -or $settings.database -cne 'ddn_wms_producao' -or
           $settings.user -cne 'ddn_wms_prod_runtime' -or $settings.postgres -ne 55434 -or
           $settings.http -ne 8101 -or $settings.https -ne 8448 -or
           $settings.manifest_sha256 -cnotmatch '^[a-f0-9]{64}$'){
            Stop-DDNInstall 'DDN_PRODUCTION_PROFILE'
        }
        & $python -I -B (Join-Path $PSScriptRoot 'assistente.py') --check-production-host $settings.manifest_sha256
    }else{
        $settingsPath=Join-Path $Root 'DDN_LOCAL.json'
        if(-not(Test-Path -LiteralPath $settingsPath)){$settingsPath=Join-Path $Root 'DDN_ENSAIO.json'}
        Assert-Protected $settingsPath
        $settings=Read-DDNJson $settingsPath
        if($settings.database -cne 'ddn_wms_ensaio_test' -or $settings.user -cne 'ddn_wms_runtime'){
            Stop-DDNInstall 'DDN_TEST_ONLY'
        }
        & $python -I -B (Join-Path $PSScriptRoot 'assistente.py') --check-installation-host
    }
    if($LASTEXITCODE -ne 0){Stop-DDNInstall 'DDN_OS_OR_MANIFEST'}
    . (Join-Path $PSScriptRoot 'segredo_servico.ps1')
    $approvalOnly=-not [string]::IsNullOrEmpty($ApproveRestoredDatabase)
    if($approvalOnly -ne (-not [string]::IsNullOrEmpty($BackupDirectory)) -or
       $approvalOnly -ne (-not [string]::IsNullOrEmpty($ManualPostgresSid))){Stop-DDNInstall 'DDN_RESTORE_ARGUMENTS'}
    if($approvalOnly){Assert-DDNManualPostgresSid $ManualPostgresSid}
    $restorePath=Join-Path $Root 'DDN_RESTORE_APPROVED.json'
    $restore=$null
    if(Test-Path -LiteralPath $restorePath){
        if($ProductionOffice){Stop-DDNInstall 'DDN_PRODUCTION_REHEARSAL_PROOF'}
        if($approvalOnly){Stop-DDNInstall 'DDN_RESTORE_PROOF_EXISTS'}
        Assert-Protected $restorePath
        & $python -I -B (Join-Path $PSScriptRoot 'service_bootstrap.py') --check-restore-proof $restorePath
        if($LASTEXITCODE -ne 0){Stop-DDNInstall 'DDN_RESTORE_PROOF'}
        $restore=Read-DDNJson $restorePath
        if($restore.mode -cne 'homologacao' -or $restore.database -cnotmatch '^ddn_wms_restore_pr[0-9]{1,20}_test$' -or $restore.port -ne $settings.postgres){Stop-DDNInstall 'DDN_RESTORE_PROOF'}
        $settings.database=$restore.database
    }
    if($approvalOnly){
        if($ApproveRestoredDatabase -cnotmatch '^ddn_wms_restore_pr[0-9]{1,20}_test$' -or $settings.postgres -ne 55433){Stop-DDNInstall 'DDN_RESTORE_TARGET'}
        $settings.database=$ApproveRestoredDatabase
    }
    $ports=@($settings.postgres,$settings.http,$settings.https)
    if(@($ports | Select-Object -Unique).Count -ne 3){Stop-DDNInstall 'DDN_PORTS'}
    foreach($port in $ports){if($port -isnot [int] -and $port -isnot [long]){Stop-DDNInstall 'DDN_PORTS'};if($port -lt 1024 -or $port -gt 65535 -or $port -in @(5432,8000,55432,8765,8443,8480)){Stop-DDNInstall 'DDN_PORTS'}}
    $data=Join-Path ([Environment]::GetFolderPath('CommonApplicationData')) $dataName
    $pgdata=Join-Path $data 'postgres'
    $markerPath=Join-Path $pgdata 'DDN_CLUSTER.json'
    $registry=Join-Path $Root 'DDN_SERVICES.json'
    if(Test-Path -LiteralPath $registry){
        if($approvalOnly){Stop-DDNInstall 'DDN_ALREADY_REGISTERED'}
        $old=Read-DDNJson $registry
        if($old.ports.database -cne $settings.database){Stop-DDNInstall 'DDN_EXISTING_DATABASE_CHANGED'}
        if($old.settingsHash -ne (Get-FileHash -Algorithm SHA256 -LiteralPath $settingsPath).Hash){Stop-DDNInstall 'DDN_EXISTING_SETTINGS_CHANGED'}
        if($old.files.PSObject.Properties[$markerPath]){Assert-Protected $markerPath}
        foreach($entry in $old.files.PSObject.Properties){if((Get-FileHash -Algorithm SHA256 -LiteralPath $entry.Name).Hash -ne $entry.Value){Stop-DDNInstall 'DDN_EXISTING_FILES_CHANGED'}}
        & (Join-Path $PSScriptRoot 'gestao.ps1') -Action Status -Configuration $registry
        if($LASTEXITCODE -ne 0){Stop-DDNInstall 'DDN_EXISTING_MISMATCH'}
        Write-Host 'DDN_ALREADY_INSTALLED_UNCHANGED';exit 0
    }
    $journal=Join-Path $Root 'DDN_INSTALLATION.json'
    if(Test-Path -LiteralPath $journal){Stop-DDNInstall 'DDN_PARTIAL_PRESERVED_TECHNICAL_REVIEW'}
    foreach($name in $names){if(Get-Service -Name $name -ErrorAction SilentlyContinue){Stop-DDNInstall 'DDN_NAME_COLLISION'}}
    foreach($port in $ports){
        if($approvalOnly -and $port -eq $settings.postgres){continue}
        if(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue){Stop-DDNInstall 'DDN_PORT_OCCUPIED'}}
    $framework=[Microsoft.Win32.Registry]::LocalMachine.OpenSubKey('SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full')
    if(-not $framework -or [int]$framework.GetValue('Release') -lt 528040){Stop-DDNInstall 'DDN_FRAMEWORK_48_REQUIRED'}
    $framework.Dispose()
    $pins=Get-DDNWinSWPins
    $winsw=Join-Path (Join-Path $Root 'components') $pins.file
    Assert-DDNWinSWPair $winsw
    $bundledPath=Join-Path $Root 'components\BUNDLED.json';Assert-Protected $bundledPath
    $bundled=Read-DDNJson $bundledPath
    $winswProof=Join-Path $Root 'components\WinSW.PROVENIENCIA.json';Assert-Protected $winswProof
    if($bundled.winsw_kind -cne 'ddn-self-built-ilrepack' -or
       $bundled.winsw_file -cne $pins.file -or $bundled.winsw_sha256 -ine $pins.sha256 -or
       $bundled.winsw_config_file -cne ($pins.file+'.config') -or $bundled.winsw_config_sha256 -ine $pins.configSha256 -or
       $bundled.winsw_provenance_file -cne 'WinSW.PROVENIENCIA.json' -or
       (Get-FileHash -Algorithm SHA256 -LiteralPath $winswProof).Hash -ine $bundled.winsw_provenance_sha256){Stop-DDNInstall 'DDN_HOST_HASH'}
    $caddy=Join-Path $Root 'components\caddy.exe';Assert-Protected $caddy
    if((Get-FileHash -Algorithm SHA256 -LiteralPath $caddy).Hash -ne $bundled.caddy_sha256){Stop-DDNInstall 'DDN_CADDY_HASH'}
    # PostgreSQL binaries come from a separately reviewed official vendor bundle.
    $approvalPath=Join-Path $Root 'DDN_POSTGRES_APPROVED.json';Assert-Protected $approvalPath
    $approval=Read-DDNJson $approvalPath
    $origin=[Uri]$approval.origin
    if($origin.Scheme -ne 'https' -or $origin.Host -notin @('get.enterprisedb.com','www.enterprisedb.com','ftp.postgresql.org')){Stop-DDNInstall 'DDN_PG_ORIGIN'}
    if($approval.version -notmatch '^17\.[0-9]+$'){Stop-DDNInstall 'DDN_PG_VERSION'}
    foreach($actual in @(Get-ChildItem -LiteralPath (Join-Path $Root 'components\postgres') -Recurse -File)){
        $relative=$actual.FullName.Substring($Root.Length+1).Replace('\','/')
        if(-not $approval.files.PSObject.Properties[$relative]){Stop-DDNInstall 'DDN_UNVERIFIED_PG_FILE'}
    }
    foreach($entry in $approval.files.PSObject.Properties){
        if(-not $entry.Name.StartsWith('components/postgres/',[StringComparison]::Ordinal) -or $entry.Name -match '[<>:"\\|?*\x00-\x1f]'){Stop-DDNInstall 'DDN_PG_PATH'}
        foreach($part in $entry.Name.Split('/')){if($part -in @('','.', '..') -or $part.EndsWith('.') -or $part.EndsWith(' ')){Stop-DDNInstall 'DDN_PG_PATH'}}
        $path=Join-Path $Root $entry.Name;Assert-Protected $path
        if((Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash -ne $entry.Value){Stop-DDNInstall 'DDN_PG_HASH'}
    }
    $postgres=Join-Path $Root 'components\postgres\bin\postgres.exe'
    $pgctl=Join-Path $Root 'components\postgres\bin\pg_ctl.exe'
    foreach($file in @('components/postgres/bin/postgres.exe','components/postgres/bin/pg_ctl.exe')){if(-not $approval.files.PSObject.Properties[$file]){Stop-DDNInstall 'DDN_PG_HASH_MISSING'}}
    & $python -I -B (Join-Path $PSScriptRoot 'postgres_preflight.py') --root $Root --check-only
    if($LASTEXITCODE -ne 0){Stop-DDNInstall 'DDN_PG_PREREQUISITE'}
    if($approvalOnly){
        Assert-DDNManualAcl $data $ManualPostgresSid -SharedRoot $true
        Assert-DDNManualAcl $pgdata $ManualPostgresSid
    }else{
        Assert-Protected $data
        Assert-Protected $pgdata
    }
    $pidPath=Join-Path $pgdata 'postmaster.pid'
    if(-not $approvalOnly -and (Test-Path -LiteralPath $pidPath)){Stop-DDNInstall 'DDN_CLUSTER_MUST_BE_STOPPED'}
    Assert-Protected $markerPath
    $marker=Read-DDNJson $markerPath
    if($marker.mode -cne $mode -or $marker.database -cne $settings.database -or $marker.port -ne $settings.postgres -or $marker.system_identifier -notmatch '^[0-9]+$'){Stop-DDNInstall 'DDN_CLUSTER_PROOF'}
    if(Get-ChildItem -LiteralPath $pgdata -Recurse -Force | Where-Object {$_.Attributes -band [IO.FileAttributes]::ReparsePoint}){Stop-DDNInstall 'DDN_CLUSTER_REPARSE'}
    if($approvalOnly){
        foreach($item in Get-ChildItem -LiteralPath $pgdata -Recurse -Force){
            Assert-DDNManualAcl $item.FullName $ManualPostgresSid -ClusterChild $true
        }
        $markerHash=(Get-FileHash -Algorithm SHA256 -LiteralPath $markerPath).Hash
    }
    if((Get-Content -Raw -LiteralPath (Join-Path $pgdata 'PG_VERSION')).Trim() -ne '17'){Stop-DDNInstall 'DDN_CLUSTER_VERSION'}
    # Offline proof prevents adoption of a different cluster at the same path.
    $control=Join-Path $Root 'components\postgres\bin\pg_controldata.exe'
    if(-not $approval.files.PSObject.Properties['components/postgres/bin/pg_controldata.exe']){Stop-DDNInstall 'DDN_PG_HASH_MISSING'}
    $env:LC_MESSAGES='C';$env:LANG='C'
    foreach($key in @(Get-ChildItem Env:PG*)) {Remove-Item -LiteralPath ('Env:'+ $key.Name)}
    $controlText=& $control -D $pgdata 2>&1
    if($LASTEXITCODE -ne 0 -or ($controlText -join "`n") -notmatch ('(?m)^Database system identifier:\s*'+[regex]::Escape($marker.system_identifier)+'\s*$')){Stop-DDNInstall 'DDN_CLUSTER_ID'}
    if($restore -and $restore.system_identifier -cne $marker.system_identifier){Stop-DDNInstall 'DDN_RESTORE_CLUSTER'}
    if($approvalOnly){
        $binaryHash=$approval.files.PSObject.Properties['components/postgres/bin/postgres.exe'].Value
        $manualIdentity=Get-DDNManualPostmaster $pgdata $settings.postgres $ManualPostgresSid $binaryHash
        $pendingProof=Join-Path $Root ('DDN_RESTORE_'+[Guid]::NewGuid().ToString('N')+'.pending')
        try {
            & $python -I -B (Join-Path $PSScriptRoot 'service_bootstrap.py') --approve-restore --database $settings.database --system-identifier $marker.system_identifier --backup-directory $BackupDirectory --output $pendingProof
            if($LASTEXITCODE -ne 0){Stop-DDNInstall 'DDN_RESTORE_NOT_RECONCILED'}
            Assert-DDNManualAcl $data $ManualPostgresSid -SharedRoot $true
            Assert-DDNManualAcl $pgdata $ManualPostgresSid
            Assert-Protected $markerPath
            if((Get-FileHash -Algorithm SHA256 -LiteralPath $markerPath).Hash -ne $markerHash -or
               (Get-DDNManualPostmaster $pgdata $settings.postgres $ManualPostgresSid $binaryHash) -cne $manualIdentity){
                Stop-DDNInstall 'DDN_MANUAL_IDENTITY_CHANGED'
            }
            Set-DDNPrivateAcl $pendingProof 'S-1-5-32-544' 'FullControl'
            Assert-Protected $pendingProof
            [IO.File]::Move($pendingProof,$restorePath)
        }finally{
            if(Test-Path -LiteralPath $pendingProof){Remove-Item -LiteralPath $pendingProof}
        }
        Write-Host 'DDN_RESTORE_APPROVED. Parar o PostgreSQL manual antes de instalar os servicos.'
        exit 0
    }
    $tls=Join-Path $data 'tls'
    Assert-Protected $tls
    foreach($file in @('server.crt','server.key')){
        Assert-Protected (Join-Path $tls $file)
        foreach($rule in (Get-Acl -LiteralPath (Join-Path $tls $file)).Access){if($rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value -notin @('S-1-5-18','S-1-5-32-544')){Stop-DDNInstall 'DDN_TLS_PRIVATE'}}
    }
    $networkPath=Join-Path $Root 'DDN_HTTPS.json';Assert-Protected $networkPath
    $network=Read-DDNJson $networkPath
    if($network.hostname -notmatch '^[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?$'){Stop-DDNInstall 'DDN_DNS'}
    $crl=$null
    if($network.PSObject.Properties['crl_path']){
        if($ProductionOffice){Stop-DDNInstall 'DDN_PRODUCTION_REHEARSAL_CRL'}
        if($network.crl_path -cnotmatch '^/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.crl$'){Stop-DDNInstall 'DDN_CRL_PATH'}
        if(Get-NetTCPConnection -LocalPort 8480 -State Listen -ErrorAction SilentlyContinue){Stop-DDNInstall 'DDN_CRL_PORT_OCCUPIED'}
        foreach($item in (Get-ChildItem -LiteralPath $tls -Force)){
            if($item.Name -cnotin @('server.crt','server.key','issuer.crt','public-crl')){Stop-DDNInstall 'DDN_TLS_UNEXPECTED_RESOURCE'}
        }
        $crlDirectory=Join-Path $tls 'public-crl'
        $crlFile=Join-Path $crlDirectory 'ddn.crl'
        foreach($path in @($crlDirectory,$crlFile,(Join-Path $tls 'issuer.crt'))){
            Assert-Protected $path
            foreach($rule in (Get-Acl -LiteralPath $path).Access){
                if($rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value -notin @('S-1-5-18','S-1-5-32-544')){Stop-DDNInstall 'DDN_CRL_PRIVATE'}
            }
        }
        $contents=@(Get-ChildItem -LiteralPath $crlDirectory -Force)
        if($contents.Count -ne 1 -or $contents[0].FullName -cne $crlFile -or $contents[0].PSIsContainer){Stop-DDNInstall 'DDN_CRL_DIRECTORY'}
        & $python -I -B (Join-Path $PSScriptRoot 'service_bootstrap.py') --check-crl --tls-directory $tls --path $network.crl_path
        if($LASTEXITCODE -ne 0){Stop-DDNInstall 'DDN_CRL_INVALID'}
        $crl=@{url=('http://127.0.0.1:8480'+$network.crl_path);file=$crlFile}
    }
    $confirmation=if($ProductionOffice){'INSTALAR DDN PRODUCAO'}else{'INSTALAR SERVICOS DDN'}
    if((Read-Host "Confirmar cluster, base e certificados DDN. Escreva $confirmation") -cne $confirmation){exit 0}
    $logs=Join-Path $data $(if($restore){'scm-logs'}else{'logs'})
    $secrets=Join-Path $data $(if($restore){'scm-secrets'}else{'secrets'})
    $temporary=Join-Path $data $(if($restore){'scm-wms-tmp'}else{'wms-tmp'})
    foreach($path in @((Join-Path $Root 'services'),$secrets,$temporary,$logs)){if(Test-Path -LiteralPath $path){Stop-DDNInstall 'DDN_EXISTING_RESOURCE'}}
    if($restore -or $ProductionOffice){Assert-DDNRestoredClusterStopped $pgdata $settings.postgres $marker.system_identifier $control}
    Write-DDNNew $journal ((@{status='installing';id=[Guid]::NewGuid().ToString();created_utc=[DateTime]::UtcNow.ToString('o');names=$names})|ConvertTo-Json)
    $powershell=[IO.Path]::Combine([Environment]::SystemDirectory,'WindowsPowerShell\v1.0\powershell.exe')
    $serviceDir=Join-Path $Root 'services'
    if(Test-Path -LiteralPath $serviceDir){Stop-DDNInstall 'DDN_EXISTING_DIRECTORY'}
    New-Item -ItemType Directory -Path $serviceDir | Out-Null
    Set-DDNPrivateAcl $serviceDir 'S-1-5-32-544' 'FullControl'
    Assert-Protected $serviceDir
    $entries=@()
    foreach($name in $names){
        $exe=Join-Path $serviceDir ($name+'.exe')
        Copy-DDNWinSWPair $winsw $exe
        $xml=New-Object Xml.XmlDocument
        $xml.AppendChild($xml.CreateElement('service'))|Out-Null
        $values=@{id=$name;name=$name;description=("DDN WMS - "+$mode);workingdirectory=$Root;startmode='Manual';stoptimeout='90 sec';resetfailure='1 day'}
        if($name -eq $names[0]){$values.executable=$postgres;$values.arguments='-D "'+$pgdata+'" -h 127.0.0.1 -p '+$settings.postgres;$values.stopexecutable=$pgctl;$values.stoparguments='stop -D "'+$pgdata+'" -m fast -w'}
        elseif($name -eq $names[1]){$values.executable=$python;$values.arguments='-I -B "'+(Join-Path $Root 'windows\service_bootstrap.py')+'" --config "'+(Join-Path $Root 'DDN_WMS_SERVICE.json')+'"';$values.depend=$names[0]}
        else{$values.executable=$caddy;$values.arguments='run --config "'+(Join-Path $Root 'DDN_Caddyfile')+'" --adapter caddyfile';$values.depend=$names[1]}
        foreach($key in $values.Keys){$e=$xml.CreateElement($key);$e.InnerText=$values[$key];$xml.DocumentElement.AppendChild($e)|Out-Null}
        $account=$xml.CreateElement('serviceaccount')
        foreach($pair in @(@('domain','NT SERVICE'),@('user',$name),@('allowservicelogon','false'))){$e=$xml.CreateElement($pair[0]);$e.InnerText=$pair[1];$account.AppendChild($e)|Out-Null}
        $xml.DocumentElement.AppendChild($account)|Out-Null
        $logPath=Join-Path $logs $name;New-Item -ItemType Directory -Path $logPath -Force | Out-Null
        foreach($key in @('TEMP','TMP','XDG_CONFIG_HOME','XDG_DATA_HOME')){$ev=$xml.CreateElement('env');$ev.SetAttribute('name',$key);$ev.SetAttribute('value',$logPath);$xml.DocumentElement.AppendChild($ev)|Out-Null}
        $e=$xml.CreateElement('logpath');$e.InnerText=$logPath;$xml.DocumentElement.AppendChild($e)|Out-Null
        $log=$xml.CreateElement('log');$log.SetAttribute('mode','roll-by-size');$xml.DocumentElement.AppendChild($log)|Out-Null
        $failure=$xml.CreateElement('onfailure');$failure.SetAttribute('action','restart');$failure.SetAttribute('delay','10 sec');$xml.DocumentElement.AppendChild($failure)|Out-Null
        $xmlPath=Join-Path $serviceDir ($name+'.xml')
        Write-DDNNew $xmlPath $xml.OuterXml
        Set-DDNPrivateAcl $xmlPath 'S-1-5-32-544' 'FullControl'
        Assert-Protected $xmlPath
        Assert-DDNWinSWPair $exe
        & $exe install *> $null
        if($LASTEXITCODE -ne 0){Stop-DDNInstall 'DDN_SCM_INSTALL_FAILED'}
        $entry=@{name=$name;binary=$exe;sha256=$pins.sha256;config=($exe+'.config');config_sha256=$pins.configSha256;imagePath=('"'+$exe+'"');account=('NT SERVICE\'+$name);sid=$null}
        $entries+=$entry
        $sid=(New-Object Security.Principal.NTAccount('NT SERVICE',$name)).Translate([Security.Principal.SecurityIdentifier]).Value
        Set-DDNPrivateAcl $logPath $sid 'Modify'
        $entry.sid=$sid
    }
    # Grant only code read/execute to the three virtual identities; no code writes.
    foreach($path in @((Get-Item -LiteralPath $Root)) + @(Get-ChildItem -LiteralPath $Root -Recurse -Force)){
        if($path.Attributes -band [IO.FileAttributes]::ReparsePoint){Stop-DDNInstall 'DDN_CODE_REPARSE'}
        $acl=Get-Acl -LiteralPath $path.FullName
        $acl.SetAccessRuleProtection($true,$false)
        $acl.SetOwner((New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')))
        foreach($rule in @($acl.Access)){$acl.RemoveAccessRuleSpecific($rule)}
        foreach($sid in @('S-1-5-32-544','S-1-5-18')+@($entries.sid)){
            $rights=if($sid -in @('S-1-5-32-544','S-1-5-18')){'FullControl'}else{'ReadAndExecute'}
            $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule((New-Object Security.Principal.SecurityIdentifier($sid)),$rights,'Allow')))
        }
        Set-Acl -LiteralPath $path.FullName -AclObject $acl
    }
    foreach($shared in @($data,$logs)){
        $acl=New-Object Security.AccessControl.DirectorySecurity;$acl.SetAccessRuleProtection($true,$false)
        $acl.SetOwner((New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')))
        foreach($sid in @('S-1-5-32-544','S-1-5-18')+@($entries.sid)){
            $rights=if($sid -in @('S-1-5-32-544','S-1-5-18')){'FullControl'}else{'ReadAndExecute'}
            $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule((New-Object Security.Principal.SecurityIdentifier($sid)),$rights,'Allow')))
        }
        Set-Acl -LiteralPath $shared -AclObject $acl
    }
    # Data isolation is distinct from code. Never grant WMS access to cluster files.
    Set-DDNPostgresDataAcl $pgdata $markerPath $entries[0].sid
    Set-DDNPrivateAcl $tls $entries[2].sid 'ReadAndExecute'
    foreach($file in @('server.crt','server.key')){Set-DDNPrivateAcl (Join-Path $tls $file) $entries[2].sid 'Read'}
    if($crl){
        Set-DDNPrivateAcl $crlDirectory $entries[2].sid 'ReadAndExecute'
        Set-DDNPrivateAcl $crlFile $entries[2].sid 'Read'
    }
    if(Test-Path -LiteralPath $secrets){Stop-DDNInstall 'DDN_EXISTING_SECRET_DIRECTORY'}
    New-Item -ItemType Directory -Path $secrets | Out-Null
    Set-DDNPrivateAcl $secrets $entries[1].sid 'ReadAndExecute'
    $secret=Join-Path $secrets 'runtime.dpapi'
    Save-DDNSecret $secret (Read-Host ("Palavra-passe PostgreSQL "+$settings.user+" (nao sera mostrada)") -AsSecureString) $entries[1].sid
    if($restore){
        $sealedProof=Join-Path $secrets 'restore.dpapi'
        $proofSecret=ConvertTo-SecureString (Get-Content -Raw -LiteralPath $restorePath) -AsPlainText -Force
        try{Save-DDNSecret $sealedProof $proofSecret $entries[1].sid}finally{$proofSecret.Dispose()}
        Set-DDNPrivateAcl $restorePath 'S-1-5-32-544' 'FullControl'
    }
    New-Item -ItemType Directory -Path $temporary | Out-Null;Set-DDNPrivateAcl $temporary $entries[1].sid 'Modify'
    $profile=@{database=$settings.database;user=$settings.user;postgres=$settings.postgres;http=$settings.http;https=$settings.https;python=$python;release=$Root;temporary=$temporary;secret=$secret}
    if($ProductionOffice){
        $profile.deployment=$mode
        $profile.system_identifier=$marker.system_identifier
    }
    Write-DDNNew (Join-Path $Root 'DDN_WMS_SERVICE.json') ($profile|ConvertTo-Json)
    $caddyText=New-DDNCaddyfile $network.hostname $settings.https $settings.http $tls $network.crl_path
    Write-DDNNew (Join-Path $Root 'DDN_Caddyfile') $caddyText
    foreach($path in @('DDN_WMS_SERVICE.json','DDN_Caddyfile')){Set-DDNPrivateAcl (Join-Path $Root $path) $entries[1].sid 'Read'}
    # Caddy configuration needs only HTTPS identity read, not WMS secret access.
    Set-DDNPrivateAcl (Join-Path $Root 'DDN_Caddyfile') $entries[2].sid 'Read'
    $tracked=@($secret,$winsw,($winsw+'.config'),$winswProof,$bundledPath,(Join-Path $Root 'windows\components.lock.json'),$caddy,$postgres,$pgctl,$control,$approvalPath,(Join-Path $Root 'DDN_Caddyfile'),(Join-Path $Root 'DDN_WMS_SERVICE.json'),(Join-Path $Root 'windows\service_bootstrap.py'),(Join-Path $Root 'iberbag\windows_service.py'),(Join-Path $Root 'iberbag\windows_credentials.py'),(Join-Path $Root 'windows\segredo_servico.ps1'))+@((Get-ChildItem -LiteralPath $serviceDir -File).FullName)
    $tracked+=@($networkPath,$markerPath)
    if($restore){$tracked+=@($restorePath,$sealedProof,(Join-Path $Root 'iberbag\windows_restore.py'))}
    if($ProductionOffice){$tracked+=@((Join-Path $tls 'server.crt'),(Join-Path $tls 'server.key'))}
    if($crl){$tracked+=@($crlFile,(Join-Path $tls 'issuer.crt'),(Join-Path $tls 'server.crt'))}
    $hashes=@{};foreach($path in $tracked){$hashes[$path]=(Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash}
    # Verify both bytes and ACL after granting strictly read/execute to the services.
    Assert-DDNWinSWPair $winsw
    foreach($entry in $entries){Assert-DDNWinSWPair $entry.binary}
    # Enable automatic start only after identities, credentials and profiles exist.
    foreach($entry in $entries){
        $service=Get-CimInstance Win32_Service -Filter ("Name='"+$entry.name+"'")
        if($service.PathName -cne $entry.imagePath -or $service.StartName -cne $entry.account){Stop-DDNInstall 'DDN_SCM_IDENTITY_CHANGED'}
        $change=Invoke-CimMethod -InputObject $service -MethodName Change -Arguments @{StartMode='Automatic'}
        if($change.ReturnValue -ne 0){Stop-DDNInstall 'DDN_SCM_AUTOSTART'}
        $xmlFile=[IO.Path]::ChangeExtension($entry.binary,'.xml')
        $document=New-Object Xml.XmlDocument;$document.Load($xmlFile);$document.service.startmode='Automatic';$document.Save($xmlFile)
        $hashes[$xmlFile]=(Get-FileHash -Algorithm SHA256 -LiteralPath $xmlFile).Hash
    }
    $pending=Join-Path $Root 'DDN_SERVICES_PENDING.json'
    $registration=@{mode=$mode;ports=$settings;settingsHash=(Get-FileHash -Algorithm SHA256 -LiteralPath $settingsPath).Hash;files=$hashes;httpsUrl=('https://'+$network.hostname+':'+$settings.https);services=$entries}
    if($crl){$registration.crl=$crl}
    Write-DDNNew $pending ($registration|ConvertTo-Json -Depth 6)
    Set-DDNPrivateAcl $pending $entries[1].sid 'Read'
    Assert-DDNWinSWPair $winsw
    foreach($entry in $entries){Assert-DDNWinSWPair $entry.binary}
    foreach($entry in $entries){Start-Service -Name $entry.name -ErrorAction Stop;(Get-Service $entry.name).WaitForStatus('Running',[TimeSpan]::FromSeconds(30))}
    $ready=$false
    for($i=0;$i -lt 12;$i++){
        $result=& (Join-Path $PSScriptRoot 'gestao.ps1') -Action Status -Configuration $pending 6>&1
        if(($result -join "`n").Contains('DDN_READY_LOCAL_HTTPS_VALIDATED')){$ready=$true;break}
        Start-Sleep -Seconds 3
    }
    if(-not $ready){Stop-DDNInstall 'DDN_HEALTH_NOT_READY'}
    [IO.File]::Move($pending,$registry)
    Write-Host 'DDN_INSTALLED_RUNNING_AUTO_LOCAL_HEALTH_OK. Firewall e trust stores nao foram alterados; reboot real por homologar.'
} catch {
    # Stop/disable only resources created by this invocation, with exact ownership.
    Stop-DDNCreatedServices $entries
    Write-Host 'DDN_INSTALL_REFUSED_OR_PARTIAL. Recursos existentes preservados; consultar o procedimento e diario. Nenhum rollback destrutivo.';exit 1}
