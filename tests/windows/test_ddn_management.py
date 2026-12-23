"""Native PowerShell parsing/ACL checks and a fail-closed management invocation."""
import os
from pathlib import Path
import shutil
import subprocess
import pytest

ROOT=Path(__file__).resolve().parents[2]


def run_ps(code):
    result=subprocess.run([shutil.which('powershell'),'-NoProfile','-NonInteractive','-Command',"$env:PSModulePath=[IO.Path]::Combine($PSHOME,'Modules');"+code],capture_output=True,timeout=30)
    if result.returncode:
        import re,sys
        for label in re.findall(r'DDN_DIAGNOSTIC:([A-Za-z ]+)',result.stdout.decode(errors='replace')):
            print('\n::notice title=DDN native guard::'+label, file=sys.__stdout__,flush=True)
    return result


def quote(path):return "'"+str(path).replace("'","''")+"'"


def load_ps_functions(script, *names):
    return (
        '$ErrorActionPreference="Stop";$t=$null;$e=$null;'
        '$ast=[Management.Automation.Language.Parser]::ParseFile('
        +quote(ROOT/'windows'/script)+',[ref]$t,[ref]$e);if($e.Count){throw "Parse error"};'
        +''.join(
            '$f=$ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst]'
            ' -and $n.Name -eq '+quote(name)+'},$true);Invoke-Expression $f.Extent.Text;'
            for name in names
        )
    )


def test_scm_postgres_cluster_marker_is_read_only(tmp_path):
    cluster = tmp_path/'postgres'
    cluster.mkdir()
    marker = cluster/'DDN_CLUSTER.json'
    marker.write_bytes(b'{"mode":"homologacao"}')
    (cluster/'PG_VERSION').write_bytes(b'17')
    code = load_ps_functions('provisionar_servicos.ps1', 'Set-DDNPostgresDataAcl')
    code += load_ps_functions('gestao.ps1', 'Assert-Protected')
    code += '. '+quote(ROOT/'windows/segredo_servico.ps1')+';'
    code += '$cluster='+quote(cluster)+';$marker='+quote(marker)+';'
    code += r'''
$postgres='S-1-5-21-120-340-560-1001'
$original=(Get-FileHash -LiteralPath $marker -Algorithm SHA256).Hash
Set-DDNPostgresDataAcl $cluster $marker $postgres
$rights=[Security.AccessControl.FileSystemRights]
foreach($path in @($cluster,$marker,(Join-Path $cluster 'PG_VERSION'))){
    $acl=Get-Acl -LiteralPath $path
    $rules=@($acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]) |
        Where-Object { $_.IdentityReference.Value -eq $postgres })
    $expected=if($path -eq $marker){$rights::Read}else{$rights::Modify}
    if(-not $acl.AreAccessRulesProtected -or $rules.Count -ne 1 -or
       $rules[0].AccessControlType -ne 'Allow' -or
       $rules[0].FileSystemRights -ne ($expected -bor $rights::Synchronize)){
        throw 'Unexpected PostgreSQL data ACL'
    }
    if($path -eq $cluster -and ($rules[0].FileSystemRights -band $rights::DeleteSubdirectoriesAndFiles)){
        throw 'PostgreSQL can delete the marker via its parent'
    }
}
if((Get-FileHash -LiteralPath $marker -Algorithm SHA256).Hash -ne $original){
    throw 'Unexpected cluster marker change'
}
'''
    result = run_ps(code)
    assert result.returncode == 0, result


def test_crl_rotation_keeps_acl_and_recovers_partial_pair(tmp_path):
    root = tmp_path/'release'
    tls = tmp_path/'tls'
    public = tls/'public-crl'
    for path in (root, tls, public):
        path.mkdir()
    code = load_ps_functions('renovar_crl.ps1', 'Get-DDNHash', 'Set-DDNRotationFile', 'Set-DDNRotationPair')
    code += load_ps_functions('gestao.ps1', 'Assert-Protected')
    code += '. '+quote(ROOT/'windows/segredo_servico.ps1')+';'
    code += '$root='+quote(root)+';$tls='+quote(tls)+';$public='+quote(public)+';'
    code += r'''
$aclSections=[Security.AccessControl.AccessControlSections]'Owner,Group,Access'
$crl=Join-Path $public 'ddn.crl'
$registry=Join-Path $root 'DDN_SERVICES.json'
$journal=Join-Path $root 'DDN_CRL_ROTATION.json'
$https='S-1-5-21-120-340-560-1001'
$utf8=[Text.Encoding]::UTF8
[IO.File]::WriteAllText($crl,'old CRL')
[IO.File]::WriteAllText($registry,'old registry')
Set-DDNPrivateAcl $crl $https 'Read'
Set-DDNPrivateAcl $registry 'S-1-5-32-544' 'FullControl'
$crlAcl=(Get-Acl -LiteralPath $crl).GetSecurityDescriptorSddlForm($aclSections)
$registryAcl=(Get-Acl -LiteralPath $registry).GetSecurityDescriptorSddlForm($aclSections)
$old=@{crl=[Convert]::ToBase64String($utf8.GetBytes('old CRL'));registry=[Convert]::ToBase64String($utf8.GetBytes('old registry'))}
$new=@{crl=[Convert]::ToBase64String($utf8.GetBytes('new CRL'));registry=[Convert]::ToBase64String($utf8.GetBytes('new registry'))}
function Assert-DDNStatus([bool]$RequireHealth){if(-not $RequireHealth){throw 'Expected strict health check'}}
Set-DDNRotationFile $journal ($utf8.GetBytes('journal')) $registry $root
Set-DDNRotationFile $crl ($utf8.GetBytes('new CRL')) $crl $tls
if([IO.File]::ReadAllText($registry) -cne 'old registry'){throw 'Expected interrupted transaction'}
Set-DDNRotationPair $old
if([IO.File]::ReadAllText($crl) -cne 'old CRL'){throw 'Rollback failed'}
Set-DDNRotationPair $new
$stamp=(Get-Item -LiteralPath $crl).LastWriteTimeUtc
Set-DDNRotationPair $new
if([IO.File]::ReadAllText($crl) -cne 'new CRL' -or [IO.File]::ReadAllText($registry) -cne 'new registry' -or
   (Get-Item -LiteralPath $crl).LastWriteTimeUtc -ne $stamp){throw 'Inconsistent or repeated write'}
if((Get-Acl -LiteralPath $crl).GetSecurityDescriptorSddlForm($aclSections) -cne $crlAcl -or
   (Get-Acl -LiteralPath $registry).GetSecurityDescriptorSddlForm($aclSections) -cne $registryAcl){
   throw 'ACL changed'
}
if(@(Get-ChildItem -LiteralPath $public -Force).Count -ne 1 -or
   (Get-ChildItem -Path $root,$tls -Filter '*.tmp' -Force)){throw 'Unexpected staged file'}
'''
    result = run_ps(code)
    assert result.returncode == 0, result


@pytest.mark.parametrize('case', [
    'approved', 'other_writer', 'manual_full', 'shared_inheritance', 'inherited_root',
    'manual_owner', 'system_sid',
])
def test_manual_restore_acl_is_limited_to_approval(tmp_path, case):
    manual = 'S-1-5-21-120-340-560-1001'
    cluster = tmp_path/'DDNWMS-Ensaio'
    cluster.mkdir()
    code = load_ps_functions('provisionar_servicos.ps1', 'Stop-DDNInstall', 'Assert-DDNManualPostgresSid', 'Assert-DDNManualAcl')
    code += load_ps_functions('gestao.ps1', 'Assert-Protected')
    code += '$path='+quote(cluster)+';$manual='+quote(manual)+';$case='+quote(case)+';'
    code += r'''
$admin=[Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
$system=[Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$acl=[Security.AccessControl.DirectorySecurity]::new()
$acl.SetOwner($admin)
$acl.SetAccessRuleProtection(($case -ne 'inherited_root'),$false)
foreach($trusted in @($admin,$system)){
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($trusted,'FullControl','Allow'))
}
$rights='Modify';$inherit='None'
if($case -eq 'manual_full'){$rights='FullControl'}
if($case -eq 'shared_inheritance'){$inherit='ContainerInherit,ObjectInherit'}
$manualIdentity=[Security.Principal.SecurityIdentifier]::new($manual)
$acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($manualIdentity,$rights,$inherit,'None','Allow'))
if($case -eq 'other_writer'){
    $everyone=[Security.Principal.SecurityIdentifier]::new('S-1-1-0')
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($everyone,'Modify','Allow'))
}
try { Set-Acl -LiteralPath $path -AclObject $acl } catch {
    Write-Output 'DDN_DIAGNOSTIC:ACL fixture failed'
    throw
}
$sid=$manual
if($case -eq 'system_sid'){$sid=$system.Value}
'''
    if case == 'manual_owner':
        # A foreign owner can rewrite a DACL even with a narrow allow ACE.
        code += '$fixtureAcl=Get-Acl $path;$fixtureAcl.SetOwner([Security.Principal.SecurityIdentifier]::new($sid));function Get-Acl($LiteralPath){$fixtureAcl};'
    code += '''
try { Assert-Protected $path; $strict=$true } catch { $strict=$false }
if($strict){exit 2}
try {
    Assert-DDNManualPostgresSid $sid
    Assert-DDNManualAcl $path $sid -SharedRoot $true
    exit 0
} catch { Write-Output $_.Exception.Message; exit 1 }
'''
    result = run_ps(code)
    expected = {
        'other_writer': 'DDN_MANUAL_ACL_RIGHTS', 'manual_full': 'DDN_MANUAL_ACL_RIGHTS',
        'shared_inheritance': 'DDN_MANUAL_ACL_RIGHTS', 'inherited_root': 'DDN_MANUAL_ACL_OWNER',
        'manual_owner': 'DDN_MANUAL_ACL_OWNER', 'system_sid': 'DDN_MANUAL_SID',
    }.get(case)
    assert result.returncode == int(expected is not None), result
    if expected:
        assert expected in result.stdout.decode()


@pytest.mark.parametrize('case', [
    'approved', 'bad_sid', 'owner_query_failed', 'bad_binary', 'bad_pid',
    'wrong_directory', 'wrong_port', 'lan_listener', 'extra_listener', 'pid_reused',
])
def test_manual_restore_requires_exact_postmaster_identity(tmp_path, case):
    binary = tmp_path/'postgres.exe'
    binary.write_bytes(b'fictitious binary')
    directory = tmp_path if case != 'wrong_directory' else tmp_path/'GVA'
    (tmp_path/'postmaster.pid').write_text(f'123\n{directory}\n0\n{5432 if case == "wrong_port" else 55433}\n')
    code = load_ps_functions('provisionar_servicos.ps1', 'Stop-DDNInstall', 'Get-DDNManualPostmaster')
    code += '$dir='+quote(tmp_path)+';$binary='+quote(binary)+';$case='+quote(case)+';'
    code += r'''
$sid='S-1-5-21-120-340-560-1001'
$hash=(Get-FileHash -LiteralPath $binary -Algorithm SHA256).Hash
if($case -eq 'bad_binary'){$hash='WRONG'}
$created=[DateTime]::UtcNow
function Assert-DDNManualAcl($Path,$Sid,[bool]$ClusterChild) {
    if($Path -ne (Join-Path $dir 'postmaster.pid') -or -not $ClusterChild -or $Sid -ne 'S-1-5-21-120-340-560-1001'){throw 'Wrong PID ACL'}
}
function Get-NetTCPConnection($LocalPort,$State) {
    if($LocalPort -ne 55433 -or $State -ne 'Listen'){throw 'Wrong listener query'}
    $addr='127.0.0.1';$processId=123
    if($case -eq 'lan_listener'){$addr='0.0.0.0'}
    if($case -eq 'bad_pid'){$processId=321}
    [pscustomobject]@{LocalAddress=$addr;OwningProcess=$processId}
    if($case -eq 'extra_listener'){[pscustomobject]@{LocalAddress='::';OwningProcess=123}}
}
function Get-CimInstance($ClassName,$Filter) {
    if($ClassName -ne 'Win32_Process' -or $Filter -ne 'ProcessId=123'){throw 'Wrong process query'}
    [pscustomobject]@{ExecutablePath=$binary;CreationDate=$created}
}
function Invoke-CimMethod($InputObject,$MethodName) {
    if($InputObject.ExecutablePath -ne $binary -or $MethodName -ne 'GetOwnerSid'){throw 'Wrong owner query'}
    $code=0;$reported=$sid
    if($case -eq 'bad_sid'){$reported='S-1-5-21-120-340-560-1002'}
    if($case -eq 'owner_query_failed'){$code=2}
    [pscustomobject]@{ReturnValue=$code;Sid=$reported}
}
try {
    $first=Get-DDNManualPostmaster $dir 55433 $sid $hash
    if($case -eq 'pid_reused'){$created=$created.AddSeconds(1)}
    $second=Get-DDNManualPostmaster $dir 55433 $sid $hash
    if($first -cne $second){throw 'DDN_MANUAL_IDENTITY_CHANGED'}
    exit 0
} catch { Write-Output $_.Exception.Message; exit 1 }
'''
    result = run_ps(code)
    expected = {
        'bad_sid': 'DDN_MANUAL_PROCESS_OWNER', 'owner_query_failed': 'DDN_MANUAL_PROCESS_OWNER',
        'bad_binary': 'DDN_MANUAL_BINARY', 'pid_reused': 'DDN_MANUAL_IDENTITY_CHANGED',
    }.get(case, None if case == 'approved' else 'DDN_MANUAL_CLUSTER_IDENTITY')
    assert result.returncode == int(expected is not None), result
    if expected:
        assert expected in result.stdout.decode()


@pytest.mark.parametrize('case', ['clean', 'pid_file', 'listener', 'dirty', 'other_cluster', 'manual_acl'])
def test_restored_scm_requires_clean_shutdown_and_definitive_acl(tmp_path, case):
    cluster = tmp_path/'postgres'
    cluster.mkdir()
    (cluster/('postmaster.pid' if case == 'pid_file' else 'PG_VERSION')).write_text('17')
    control = tmp_path/'control.ps1'
    state = 'in production' if case == 'dirty' else 'shut down'
    identifier = '321' if case == 'other_cluster' else '123'
    control.write_text(f"param([string]$D)\n$global:LASTEXITCODE=0\n'Database cluster state: {state}'\n"
                       f"'Database system identifier: {identifier}'\n")
    code = load_ps_functions('provisionar_servicos.ps1', 'Stop-DDNInstall', 'Assert-DDNRestoredClusterStopped')
    code += '$dir='+quote(cluster)+';$control='+quote(control)+';$case='+quote(case)+';'
    code += r'''
function Assert-Protected($Path){
    if($case -eq 'manual_acl' -and (Split-Path -Leaf $Path) -eq 'PG_VERSION'){
        throw 'Writable by another identity'
    }
}
function Get-NetTCPConnection($LocalPort,$State,$ErrorAction){
    if($case -eq 'listener'){[pscustomobject]@{LocalAddress='127.0.0.1'}}
}
try { Assert-DDNRestoredClusterStopped $dir 55433 '123' $control; exit 0 }
catch { Write-Output $_.Exception.Message; exit 1 }
'''
    expected = {
        'pid_file': 'DDN_CLUSTER_MUST_BE_STOPPED', 'listener': 'DDN_CLUSTER_MUST_BE_STOPPED',
        'dirty': 'DDN_CLUSTER_CLEAN_SHUTDOWN_REQUIRED', 'other_cluster': 'DDN_CLUSTER_CLEAN_SHUTDOWN_REQUIRED',
        'manual_acl': 'Writable by another identity',
    }.get(case)
    result = run_ps(code)
    assert result.returncode == int(expected is not None), result
    if expected:
        assert expected in result.stdout.decode()


def test_management_scripts_parse_and_missing_ownership_proof_refuses_actions(tmp_path):
    for name in (p.name for p in (ROOT/'windows').glob('*.ps1')):
        script=ROOT/'windows'/name
        result=run_ps('$tokens=$null;$errors=$null;[Management.Automation.Language.Parser]::ParseFile('+quote(script)+',[ref]$tokens,[ref]$errors)|Out-Null;if($errors.Count){exit 1}')
        assert result.returncode==0,result.stderr.decode(errors='replace')
    # A fictitious GVA resource is never written or removed, including an attempted Stop.
    gva=tmp_path/'GVA';gva.mkdir();sentinel=gva/'unchanged';sentinel.write_bytes(b'FICTITIOUS')
    result=run_ps('& '+quote(ROOT/'windows/gestao.ps1')+' -Action Stop -Configuration '+quote(tmp_path/'absent.json'))
    assert result.returncode==1 and sentinel.read_bytes()==b'FICTITIOUS'


@pytest.mark.parametrize('unsafe',[False,True])
def test_management_native_acl_refuses_user_writable_control_files(tmp_path,unsafe):
    file=tmp_path/'control.json';file.write_text('{}')
    for args in [('/inheritance:r',),('/grant:r','*S-1-5-32-544:(F)','*S-1-5-18:(F)'),('/setowner','*S-1-5-32-544')]:
        assert subprocess.run(['icacls',str(file),*args],capture_output=True).returncode==0
    if not unsafe:assert subprocess.run(['icacls',str(file),'/grant','*S-1-1-0:(R)'],capture_output=True).returncode==0
    if unsafe:assert subprocess.run(['icacls',str(file),'/grant','*S-1-1-0:(M)'],capture_output=True).returncode==0
    # Extract and run the real guard, not a copy. No service operation is executed.
    code='$t=$null;$e=$null;$ast=[Management.Automation.Language.Parser]::ParseFile('+quote(ROOT/'windows/gestao.ps1')+',[ref]$t,[ref]$e);$f=$ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq "Assert-Protected"},$true);Invoke-Expression $f.Extent.Text;try{Assert-Protected '+quote(file)+';exit 0}catch{Write-Output ("DDN_DIAGNOSTIC:"+$_.Exception.Message);exit 1}'
    result=run_ps(code)
    assert result.returncode==(1 if unsafe else 0)


@pytest.mark.parametrize('case',['approved','source_tampered','source_writable','destination_collision'])
def test_provisioner_copies_protected_winsw_pair_without_installing(tmp_path,case):
    from scripts.windows_component_integrity import load_lock,verify_winsw_bundle
    pin=load_lock()['winsw']
    approved=verify_winsw_bundle(Path(os.environ['DDN_WINSW_CANDIDATE_DIR']),commit=os.environ['GITHUB_SHA'])
    source_dir=tmp_path/'components';source_dir.mkdir()
    target_dir=tmp_path/'services';target_dir.mkdir()
    source=source_dir/pin['file'];source.write_bytes(approved[pin['file']])
    companion=source_dir/pin['config_file'];companion.write_bytes(approved[pin['config_file']])
    target=target_dir/'DDNWMS-Test-WMS.exe';target_config=Path(str(target)+'.config')
    if case=='source_tampered':companion.write_bytes(b'ALTERED')
    if case=='destination_collision':target_config.write_bytes(b'EXISTING')
    for path in [source_dir,target_dir,source,companion]+([target_config] if target_config.exists() else []):
        for args in [('/inheritance:r',),('/grant:r','*S-1-5-32-544:(F)','*S-1-5-18:(F)'),('/setowner','*S-1-5-32-544')]:
            assert subprocess.run(['icacls',str(path),*args],capture_output=True).returncode==0
    if case=='source_writable':
        assert subprocess.run(['icacls',str(companion),'/grant','*S-1-1-0:(M)'],capture_output=True).returncode==0
    code=load_ps_functions('gestao.ps1','Assert-Protected','Get-DDNWinSWPins','Assert-DDNWinSWPair')
    code+=load_ps_functions('provisionar_servicos.ps1','Stop-DDNInstall','Copy-DDNWinSWPair')
    code+='. '+quote(ROOT/'windows/segredo_servico.ps1')+';'
    code+='Copy-DDNWinSWPair '+quote(source)+' '+quote(target)+';Assert-DDNWinSWPair '+quote(target)+';'
    result=run_ps(code)
    assert result.returncode==(0 if case=='approved' else 1),result.stderr.decode(errors='replace')
    if case=='approved':
        assert target.read_bytes()==approved[pin['file']] and target_config.read_bytes()==approved[pin['config_file']]
    else:
        assert not target.exists()
        if case=='destination_collision':assert target_config.read_bytes()==b'EXISTING'
        else:assert not target_config.exists()


@pytest.mark.parametrize('case',['status','start','stop','restart','forged_gva','gva_dependency','path_mismatch','firewall','existing_rule','health_wrong','certificate_failure',
                                  'tampered_exe','tampered_config','missing_config','writable_config','writable_exe','registry_config_hash','original_config','original_exe','config_link','wrong_copy'])
def test_management_simulated_scm_only_starts_verified_ddn_services(tmp_path,case):
    import hashlib,json
    from scripts.windows_component_integrity import load_lock,verify_winsw_bundle
    pin=load_lock()['winsw']
    checked=verify_winsw_bundle(Path(os.environ['DDN_WINSW_CANDIDATE_DIR']),commit=os.environ['GITHUB_SHA'])
    deployment=tmp_path/'DDN';deployment.mkdir()
    components=deployment/'components';components.mkdir()
    services=deployment/'services';services.mkdir()
    source=components/pin['file'];source.write_bytes(checked[pin['file']])
    source_config=components/pin['config_file'];source_config.write_bytes(checked[pin['config_file']])
    names=['DDNWMS-Test-Postgres','DDNWMS-Test-WMS','DDNWMS-Test-HTTPS']
    entries=[];files={str(source):pin['sha256'],str(source_config):pin['config_sha256']}
    paths=[deployment,components,services,source,source_config]
    for name in names:
        binary=services/(name+'.exe');binary.write_bytes(checked[pin['file']])
        sidecar=Path(str(binary)+'.config');sidecar.write_bytes(checked[pin['config_file']])
        paths.extend([binary,sidecar]);files[str(binary)]=pin['sha256'];files[str(sidecar)]=pin['config_sha256']
        entries.append(dict(name=name,binary=str(binary),sha256=pin['sha256'],config=str(sidecar),config_sha256=pin['config_sha256'],
                        imagePath=('"C:\\GVA\\host.exe"' if case=='path_mismatch' else '"'+str(binary)+'"'),account='NT SERVICE\\'+name))
    binary=services/(names[-1]+'.exe')
    sidecar=Path(str(binary)+'.config')
    if case=='registry_config_hash':entries[-1]['config_sha256']='a'*64
    if case=='wrong_copy':entries[-1]['binary']=entries[0]['binary'];entries[-1]['config']=entries[0]['config']
    config=deployment/'DDN_SERVICES.json'
    config.write_text(json.dumps(dict(mode='homologacao',httpsUrl='https://ddn.invalid:8447',services=entries,files=files)))
    paths.append(config)
    # Mutations are made before ACL hardening, except explicit permissive ACL/link cases.
    if case=='tampered_exe':binary.write_bytes(b'FICTITIOUS-NOT-EXECUTABLE')
    if case=='tampered_config':sidecar.write_bytes(b'ALTERED')
    if case=='original_config':source_config.write_bytes(b'ALTERED')
    if case=='original_exe':source.write_bytes(b'ALTERED')
    if case=='missing_config':sidecar.unlink();paths.remove(sidecar)
    for path in paths:
        for args in [('/inheritance:r',),('/grant:r','*S-1-5-32-544:(F)','*S-1-5-18:(F)'),('/setowner','*S-1-5-32-544')]:
            assert subprocess.run(['icacls',str(path),*args],capture_output=True).returncode==0
    if case in ('writable_config','writable_exe'):
        target=sidecar if case=='writable_config' else binary
        assert subprocess.run(['icacls',str(target),'/grant','*S-1-1-0:(M)'],capture_output=True).returncode==0
    if case=='config_link':
        # The approved same-byte hardlink is still not an independent protected copy.
        sidecar.unlink();os.link(source_config,sidecar)
    log=tmp_path/'called.txt'
    prefix='$fixture=Get-Content -Raw '+quote(config)+'|ConvertFrom-Json;$log='+quote(log)+';$forged='+('$true' if case=='forged_gva' else '$false')+';$external='+('$true' if case=='gva_dependency' else '$false')+';'
    prefix+='$mode='+quote(case)+';'
    mocks=r'''
function Get-CimInstance($ClassName,$Filter) {
    $name=[regex]::Match($Filter,"Name='([^']+)'").Groups[1].Value
    $entry=@($fixture.services | Where-Object name -eq $name)[0]
    $image=$entry.imagePath;if($forged){$image='GVA - NEVER TOUCH'}
    return [pscustomobject]@{State='Running';StartMode='Auto';PathName=$image;StartName=$entry.account}
}
function Read-Host($Prompt){return 'DDN ENSAIO'}
function Start-Service($Name){Add-Content -LiteralPath $log -Value $Name}
function Stop-Service($Name){Add-Content -LiteralPath $log -Value ("Stop "+$Name)}
function Get-Service($Name){$dependencies=@();if($external){$dependencies=@([pscustomobject]@{Name='GVA-SERVICE'})};$s=[pscustomobject]@{RequiredServices=$dependencies};$s|Add-Member ScriptMethod WaitForStatus {param($state,$timeout)};return $s}
function Invoke-RestMethod($Uri,$TimeoutSec) {
    if($Uri -ne 'https://ddn.invalid:8447/health' -or $TimeoutSec -ne 10){throw 'Unexpected request'}
    if($mode -eq 'certificate_failure'){throw 'Fictitious certificate failure'}
    $app='DDN WMS';if($mode -eq 'health_wrong'){$app='GVA'}
    return [pscustomobject]@{status='ok';application=$app}
}
function Get-NetFirewallRule($Name) {if($mode -eq 'existing_rule'){return [pscustomobject]@{Name=$Name}}}
function New-NetFirewallRule($Name,$DisplayName,$Direction,$Action,$Protocol,$LocalPort,$RemoteAddress,$Profile,$Program) {
    @{name=$Name;direction=$Direction;action=$Action;protocol=$Protocol;port=$LocalPort;remote=$RemoteAddress;profile=$Profile;program=$Program}|ConvertTo-Json -Compress|Set-Content -Encoding UTF8 -LiteralPath $log
}

'''
    action='Firewall' if case in ('firewall','existing_rule','health_wrong','certificate_failure') else (case.capitalize() if case in ('status','start','stop','restart') else 'Start')
    result=run_ps(prefix+mocks+';$env:PSModulePath='+quote(tmp_path/'untrusted-modules')+';& '+quote(ROOT/'windows/gestao.ps1')+' -Action '+action+' -Configuration '+quote(config))
    assert result.returncode==(1 if case in ('forged_gva','gva_dependency','path_mismatch','existing_rule','health_wrong','certificate_failure','tampered_exe','tampered_config','missing_config','writable_config','writable_exe','registry_config_hash','original_config','original_exe','config_link','wrong_copy') else 0),result.stderr.decode(errors='replace')
    if case=='firewall':
        assert json.loads(log.read_text(encoding='utf-8-sig'))==dict(name='DDNWMS-Test-HTTPS',direction='Inbound',action='Allow',protocol='TCP',port=8447,remote='LocalSubnet',profile='Private',program=str(binary))
    else:
        stopped = ['Stop '+name for name in reversed(names)] if case in ('stop','restart') else []
        started = names if case in ('start','restart') else []
        assert (log.read_text().splitlines() if log.exists() else []) == stopped + started


def test_assistant_shortcut_native_creation_and_repeat_preserves_file(tmp_path):
    deployment=tmp_path/'DDN espaço á';(deployment/'windows').mkdir(parents=True)
    (deployment/'INSTALAR_DDN_ENSAIO.bat').write_text('@echo off\nexit /b 0\n')
    script=deployment/'windows/atalho_assistente.ps1'
    shutil.copyfile(ROOT/'windows/atalho_assistente.ps1',script)
    desktop=tmp_path/'desktop';desktop.mkdir()
    code="function Read-Host($p){return 'CRIAR ATALHO'};& "+quote(script)+' -Destination '+quote(desktop)
    assert run_ps(code).returncode==0
    link=desktop/'DDN WMS - Assistente de ensaio.lnk';original=link.read_bytes()
    assert run_ps(code).returncode==1 and link.read_bytes()==original

def test_partial_cleanup_refuses_foreign_identity_and_stops_in_dependency_order(tmp_path):
    log = tmp_path / 'cleanup.txt'
    prefix = r"""
function Get-CimInstance($ClassName,$Filter) {
    $name=[regex]::Match($Filter,"Name='([^']+)'").Groups[1].Value
    $path='DDN '+$name
    if($name -eq 'DDNWMS-Test-WMS'){$path='GVA - NEVER TOUCH'}
    [pscustomobject]@{Name=$name;PathName=$path;StartName='DDN virtual'}
}
function Invoke-CimMethod($InputObject,$MethodName,$Arguments) {
    if($Arguments.StartMode -ne 'Manual'){throw 'Unexpected start mode'}
}
function Stop-Service($Name,$ErrorAction) {
    Add-Content -LiteralPath $log -Value $Name
}
"""
    script = ROOT / 'windows/provisionar_servicos.ps1'
    code = prefix+";$log="+quote(log)+";$t=$null;$e=$null;"
    code += "$ast=[Management.Automation.Language.Parser]::ParseFile("+quote(script)+",[ref]$t,[ref]$e);"
    code += r"""
if($e.Count){exit 9}
$f=$ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Stop-DDNCreatedServices'},$true)
Invoke-Expression $f.Extent.Text
$entries=@('DDNWMS-Test-Postgres','DDNWMS-Test-WMS','DDNWMS-Test-HTTPS') | ForEach-Object {
    @{name=$_;imagePath=('DDN '+$_);account='DDN virtual'}
}
Stop-DDNCreatedServices $entries
"""
    result = run_ps(code)
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    assert log.read_text().splitlines() == ['DDNWMS-Test-HTTPS', 'DDNWMS-Test-Postgres']
