# Elevated Windows PowerShell, from the independently verified rehearsal ZIP.
param(
    [ValidateSet('Check','Apply','Resume','Rollback')][string]$Action='Check',
    [string]$Candidate,
    [string]$Sha256
)
$ErrorActionPreference='Stop'
$env:PSModulePath=[IO.Path]::Combine($PSHOME,'Modules')
$root=Join-Path $env:ProgramFiles 'DDN WMS Ensaio'
$data=Join-Path ([Environment]::GetFolderPath('CommonApplicationData')) 'DDNWMS-Ensaio'
$tls=Join-Path $data 'tls'
$public=Join-Path $tls 'public-crl'
$crl=Join-Path $public 'ddn.crl'
$registry=Join-Path $root 'DDN_SERVICES.json'
$journal=Join-Path $root 'DDN_CRL_ROTATION.json'
$management=Join-Path $PSScriptRoot 'gestao.ps1'
$helper=Join-Path (Split-Path -Parent $PSScriptRoot) 'iberbag\windows_crl.py'
$shell=[IO.Path]::Combine([Environment]::SystemDirectory,'WindowsPowerShell\v1.0\powershell.exe')
$encoding=[Text.UTF8Encoding]::new($false,$true)
$aclSections=[Security.AccessControl.AccessControlSections]'Owner,Group,Access'

function Get-DDNHash([byte[]]$Bytes) {
    $hasher=[Security.Cryptography.SHA256]::Create()
    try { [BitConverter]::ToString($hasher.ComputeHash($Bytes)).Replace('-','') }
    finally { $hasher.Dispose() }
}

function Set-DDNRotationFile([string]$Path,[byte[]]$Bytes,[string]$AclSource,[string]$StageDirectory) {
    $staging=Join-Path $StageDirectory ('.ddn-crl-'+[Guid]::NewGuid().ToString('N')+'.tmp')
    $sddl=(Get-Acl -LiteralPath $AclSource).GetSecurityDescriptorSddlForm($aclSections)
    $acl=[Security.AccessControl.FileSecurity]::new()
    $acl.SetSecurityDescriptorSddlForm($sddl,$aclSections)
    try {
        $stream=[IO.File]::Open($staging,'CreateNew','Write','None')
        try { $stream.Write($Bytes,0,$Bytes.Length); $stream.Flush($true) }
        finally { $stream.Dispose() }
        Set-Acl -LiteralPath $staging -AclObject $acl
        Assert-Protected $staging
        if(Test-Path -LiteralPath $Path){
            [IO.File]::Replace($staging,$Path,[NullString]::Value,$false)
        }else{
            [IO.File]::Move($staging,$Path)
        }
        Assert-Protected $Path
        if((Get-Acl -LiteralPath $Path).GetSecurityDescriptorSddlForm($aclSections) -cne $sddl){
            throw 'ACL DDN diferente apos substituicao'
        }
    }finally{
        if(Test-Path -LiteralPath $staging){Remove-Item -LiteralPath $staging}
    }
}

function Assert-DDNStatus([bool]$RequireHealth) {
    $result=& $shell -NoProfile -NonInteractive -File $management -Action Status -Configuration $registry
    if($LASTEXITCODE -ne 0){throw 'Identidade SCM DDN recusada'}
    if($RequireHealth -and ($result -join "`n") -notmatch '(?m)^DDN_READY_LOCAL_HTTPS_VALIDATED'){
        throw 'Falha ao validar a CRL publicada e o HTTPS com revogacao ativa'
    }
}

function Assert-DDNRotation($Pair,[bool]$Rollback) {
    $arguments=@('--tls-directory',$tls,'--path',$url.AbsolutePath)
    if($Rollback){$arguments+='--rollback'}
    @{before=$Pair.before.crl;after=$Pair.after.crl} | ConvertTo-Json -Compress |
        & $python -I -B $helper @arguments
    if($LASTEXITCODE -ne 0){throw 'Renovacao CRL recusada'}
}

function Set-DDNRotationPair($Target) {
    $crlBytes=[Convert]::FromBase64String($Target.crl)
    $registryBytes=[Convert]::FromBase64String($Target.registry)
    if((Get-FileHash -LiteralPath $crl -Algorithm SHA256).Hash -ne (Get-DDNHash $crlBytes)){
        Set-DDNRotationFile $crl $crlBytes $crl $tls
    }
    if((Get-FileHash -LiteralPath $registry -Algorithm SHA256).Hash -ne (Get-DDNHash $registryBytes)){
        Set-DDNRotationFile $registry $registryBytes $registry $root
    }
    if((Get-FileHash -LiteralPath $crl -Algorithm SHA256).Hash -ne (Get-DDNHash $crlBytes) -or
       (Get-FileHash -LiteralPath $registry -Algorithm SHA256).Hash -ne (Get-DDNHash $registryBytes)){
        throw 'Estado CRL/SCM divergente'
    }
    Assert-DDNStatus $true
}

try {
    $principal=[Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
    if(-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){throw 'UAC DDN obrigatorio'}
    if(($Action -eq 'Apply') -ne [bool]$Candidate -or ($Action -eq 'Apply') -ne [bool]$Sha256){
        throw 'Apply exige Candidate e Sha256'
    }
    $mutex=[Threading.Mutex]::new($false,'Global\DDNWMS-Ensaio-CRL')
    $locked=$false
    try { $locked=$mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $locked=$true }
    if(-not $locked){throw 'Outra renovacao DDN em curso'}

    $tokens=$null; $errors=$null
    $ast=[Management.Automation.Language.Parser]::ParseFile($management,[ref]$tokens,[ref]$errors)
    if($errors.Count){throw 'Gestao DDN invalida'}
    $guard=$ast.Find({param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Assert-Protected'},$true)
    Invoke-Expression $guard.Extent.Text

    foreach($path in @($root,$data,$tls,$public,$registry,$crl)){Assert-Protected $path}
    $contents=@(Get-ChildItem -LiteralPath $public -Force)
    if($contents.Count -ne 1 -or $contents[0].FullName -cne $crl){throw 'Diretorio publico CRL inesperado'}
    $registryBytes=[IO.File]::ReadAllBytes($registry)
    $config=$encoding.GetString($registryBytes) | ConvertFrom-Json
    $url=[Uri]$config.crl.url
    if($config.mode -cne 'homologacao' -or
       $config.ports.database -cnotmatch '^ddn_wms_(?:ensaio|restore_pr[0-9]{1,20})_test$' -or
       $config.ports.postgres -ne 55433 -or
       $config.ports.http -ne 8100 -or $config.ports.https -ne 8447 -or $config.crl.file -cne $crl -or
       $url.AbsoluteUri -cnotmatch '^http://127\.0\.0\.1:8480/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.crl$'){
        throw 'Instalacao SCM DDN Clevo com CRL local requerida'
    }
    Assert-DDNStatus $false
    $settings=Join-Path $root 'DDN_LOCAL.json'
    if(-not (Test-Path -LiteralPath $settings)){$settings=Join-Path $root 'DDN_ENSAIO.json'}
    Assert-Protected $settings
    if((Get-FileHash -LiteralPath $settings -Algorithm SHA256).Hash -ne $config.settingsHash){
        throw 'Hash das definicoes DDN diferente'
    }
    $profile=Join-Path $root 'DDN_WMS_SERVICE.json'
    foreach($path in @($profile,(Join-Path $tls 'server.crt'),(Join-Path $tls 'issuer.crt'),(Join-Path $root 'DDN_Caddyfile'),$crl)){
        if(-not $config.files.PSObject.Properties[$path]){throw 'Falta hash obrigatorio SCM'}
    }
    foreach($entry in $config.files.PSObject.Properties){
        Assert-Protected $entry.Name
        if($entry.Name -ine $crl -and (Get-FileHash -LiteralPath $entry.Name -Algorithm SHA256).Hash -ne $entry.Value){
            throw 'Hash SCM diferente fora da CRL'
        }
    }
    $python=(Get-Content -Raw -LiteralPath $profile | ConvertFrom-Json).python
    if(-not [IO.Path]::GetFullPath($python).StartsWith($root+'\',[StringComparison]::OrdinalIgnoreCase)){
        throw 'Python fora da instalacao DDN'
    }
    Assert-Protected $python
    $signature=Get-AuthenticodeSignature -LiteralPath $python
    if($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'Python Software Foundation'){
        throw 'Python DDN sem assinatura esperada'
    }

    $crlBytes=[IO.File]::ReadAllBytes($crl)
    $live=@{registry=[Convert]::ToBase64String($registryBytes);crl=[Convert]::ToBase64String($crlBytes)}
    $pair=$null
    $wholePair=$true
    if(Test-Path -LiteralPath $journal){
        Assert-Protected $journal
        $pair=Get-Content -Raw -LiteralPath $journal | ConvertFrom-Json
        $wholePair=($live.crl -ceq $pair.before.crl -and $live.registry -ceq $pair.before.registry) -or
                   ($live.crl -ceq $pair.after.crl -and $live.registry -ceq $pair.after.registry)
        if($live.crl -cnotin @($pair.before.crl,$pair.after.crl) -or
           $live.registry -cnotin @($pair.before.registry,$pair.after.registry)){
            throw 'Ficheiros DDN fora dos estados registados'
        }
    }
    if($Action -in @('Check','Apply')){
        if(-not $wholePair -or (Get-DDNHash $crlBytes) -ne $config.files.PSObject.Properties[$crl].Value){
            throw 'Par CRL/SCM incompleto. Usar Resume ou Rollback com o diario protegido'
        }
        if($Action -eq 'Check'){
            Assert-DDNRotation @{before=$live;after=$live} $false
            Assert-DDNStatus $true
            Write-Host 'DDN_CRL_OK'
            exit 0
        }
        if($Sha256 -notmatch '^[A-Fa-f0-9]{64}$' -or (Get-Item -LiteralPath $Candidate).Length -gt 1MB){
            throw 'Esperada CRL DER e SHA-256 independente'
        }
        $candidateBytes=[IO.File]::ReadAllBytes((Resolve-Path -LiteralPath $Candidate).Path)
        if((Get-DDNHash $candidateBytes) -ne $Sha256){throw 'SHA-256 da candidata diferente'}
        $candidate64=[Convert]::ToBase64String($candidateBytes)
        if($candidate64 -ceq $live.crl){
            Assert-DDNRotation @{before=$live;after=$live} $false
            Assert-DDNStatus $true
            Write-Host 'DDN_CRL_UNCHANGED'
            exit 0
        }
        $config.files.PSObject.Properties[$crl].Value=$Sha256.ToUpperInvariant()
        $pair=@{before=$live;after=@{
            crl=$candidate64
            registry=[Convert]::ToBase64String($encoding.GetBytes(($config | ConvertTo-Json -Depth 10)))
        }}
        Assert-DDNRotation $pair $false
        Set-DDNRotationFile $journal ($encoding.GetBytes(($pair | ConvertTo-Json -Compress -Depth 4))) $registry $root
    }
    if(-not $pair){throw 'Sem diario DDN para recuperar'}
    if($Action -eq 'Rollback'){
        Assert-DDNRotation $pair $true
        Set-DDNRotationPair $pair.before
        Write-Host 'DDN_CRL_ROLLBACK_OK'
    }else{
        Assert-DDNRotation $pair $false
        try {
            Set-DDNRotationPair $pair.after
        } catch {
            $failure=$_
            try {
                Assert-DDNRotation $pair $true
                Set-DDNRotationPair $pair.before
                Write-Host 'DDN_CRL_ROLLBACK_OK'
            }catch{
                Write-Host 'DDN_CRL_RECOVERY_REQUIRED. Diario preservado. Rever e executar Resume.'
            }
            throw $failure
        }
        Write-Host 'DDN_CRL_RENEWED'
    }
}catch{
    Write-Error -ErrorAction Continue $_.Exception.Message
    exit 1
}finally{
    if($locked){$mutex.ReleaseMutex()}
    if($mutex){$mutex.Dispose()}
}
