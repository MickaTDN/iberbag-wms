param([Parameter(Mandatory=$true)][string]$Deployment,
      [Parameter(Mandatory=$true)][string]$Work)
$ErrorActionPreference='Stop'
$tokens=$null;$errors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile((Join-Path $Deployment 'windows/provisionar_servicos.ps1'),[ref]$tokens,[ref]$errors)
if($errors.Count){throw ('Provisioner parse failed: '+$errors[0].ErrorId)}
$render=$ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'New-DDNCaddyfile'},$true)
Invoke-Expression $render.Extent.Text
$tls=Join-Path $Work 'tls'
$public=Join-Path $tls 'public-crl'
New-Item -ItemType Directory -Path $public -Force|Out-Null
[IO.File]::WriteAllText((Join-Path $public 'ddn.crl'),'FICTITIOUS CRL TRANSPORT TEST')
[IO.File]::WriteAllText((Join-Path $tls 'server.key'),'FICTITIOUS PRIVATE SENTINEL')
$caddy=Join-Path $Deployment 'components/caddy.exe'
$file=Join-Path $Work 'Caddyfile'
[IO.File]::WriteAllText($file,(New-DDNCaddyfile 'ddn.invalid' 8447 8100 $tls ''))
$normal=& $caddy adapt --config $file --adapter caddyfile
if($LASTEXITCODE -ne 0 -or ($normal -join '') -match '8480'){throw 'Normal HTTPS fixture differs'}
[IO.File]::WriteAllText($file,(New-DDNCaddyfile 'ddn.invalid' 8447 8100 $tls '/pki/ddn.crl'))
$adapted=& $caddy adapt --config $file --adapter caddyfile
if($LASTEXITCODE -ne 0){throw 'Caddyfile adaptation failed'}
$config=$adapted|ConvertFrom-Json
$servers=$config.apps.http.servers
$crl=@($servers.PSObject.Properties|Where-Object {$_.Value.listen -contains '127.0.0.1:8480'})
if($crl.Count -ne 1 -or $crl[0].Value.listen.Count -ne 1){throw 'CRL is not strictly loopback'}
if(Get-NetTCPConnection -LocalPort 8480 -State Listen -ErrorAction SilentlyContinue){throw 'CRL test port in use'}
# Exercise the exact CRL routes in Caddy, without a test CA or HTTPS trust changes.
foreach($server in @($servers.PSObject.Properties)){
    if($server.Name -ne $crl[0].Name){$servers.PSObject.Properties.Remove($server.Name)}
}
$config.apps.PSObject.Properties.Remove('tls')
$path=Join-Path $Work 'crl-fixture.json'
[IO.File]::WriteAllText($path,($config|ConvertTo-Json -Depth 60))
$process=Start-Process -FilePath $caddy -ArgumentList @('run','--config',('"'+$path+'"')) -PassThru
try {
    for($i=0;$i -lt 30;$i++){
        if($process.HasExited){throw 'Caddy did not start'}
        $listener=@(Get-NetTCPConnection -LocalPort 8480 -State Listen -ErrorAction SilentlyContinue)
        if($listener.Count){break}
        Start-Sleep -Milliseconds 200
    }
    if($listener.Count -ne 1 -or $listener[0].LocalAddress -ne '127.0.0.1' -or $listener[0].OwningProcess -ne $process.Id){throw 'Unexpected CRL listener'}
    $http=New-Object Net.Http.HttpClient
    try {
        $served=$http.GetAsync('http://127.0.0.1:8480/pki/ddn.crl').GetAwaiter().GetResult()
        if([int]$served.StatusCode -ne 200 -or $served.Content.Headers.ContentType.MediaType -ne 'application/pkix-crl' -or
           $served.Content.ReadAsStringAsync().GetAwaiter().GetResult() -cne 'FICTITIOUS CRL TRANSPORT TEST'){throw 'CRL bytes or MIME differ'}
        foreach($other in @('/server.key','/ddn.crl','/')){
            if([int]$http.GetAsync('http://127.0.0.1:8480'+$other).GetAwaiter().GetResult().StatusCode -ne 404){throw 'Unexpected published path'}
        }
    } finally { $http.Dispose() }
} finally {
    if(-not $process.HasExited){Stop-Process -Id $process.Id; $process.WaitForExit()}
}
