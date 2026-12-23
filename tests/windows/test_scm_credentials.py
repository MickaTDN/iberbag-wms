"""Real SCM/virtual identities on an ephemeral Windows runner, fictitious secrets.

Only the three DDN names, absent at fixture entry, may be created/deleted. No PG
cluster, existing service, certificate store or firewall is changed by this test.
"""
import base64,hashlib,json,os,secrets,shutil,subprocess,time,uuid,urllib.request
from pathlib import Path
import pytest
ROOT=Path(__file__).resolve().parents[2]
HASH='e139f9c1dec5c87a0f51a01668b6cc819286c26b8d26c21c6a2ac128993496c6'


def quote(path):return "'"+str(path).replace("'","''")+"'"


def ps(code,stdin=None):
    result=subprocess.run([shutil.which('powershell'),'-NoProfile','-NonInteractive','-Command',"$ErrorActionPreference='Stop';$env:PSModulePath=[IO.Path]::Combine($PSHOME,'Modules');"+'try{'+code+'}catch{Write-Output ("DDN_FIXTURE_EXCEPTION:"+$_.Exception.GetType().Name+":"+$_.InvocationInfo.ScriptLineNumber);if($_.Exception.Message -match "^DDN_[A-Z_]+$"){Write-Output $_.Exception.Message};exit 1}'],input=stdin,capture_output=True,text=True,timeout=90)
    return result


def expect(code,stdin=None):
    result=ps(code,stdin)
    if result.returncode:
        import re
        stage='install' if ' install;' in code else ('setup' if 'Save-DDNSecret' in code else 'native')
        hints=[label for word,label in [('account name is invalid','invalid-account'),('Access is denied','access-denied'),('already exists','name-collision')] if word.lower() in (result.stdout+result.stderr).lower()]
        hints+=re.findall(r'DDN_FIXTURE_EXCEPTION:([A-Za-z0-9:]+)|\b(DDN_SECRET_[A-Z_]+)\b',result.stdout)
        if stage=='install':
            # This invocation has no password/config credential; redact fixture paths.
            detail=re.sub(r'[A-Za-z]:[\\/][^\r\n]+', '[fixture-path]',result.stdout+' '+result.stderr)
            for line in detail.splitlines():
                if any(word in line.lower() for word in ('error','exception','fail','account')):
                    print('\n::notice title=DDN host install diagnostic::'+line[:400].replace('%','%25'),flush=True)
        print('\n::error title=DDN real SCM fixture::'+stage+' failed; exit='+str(result.returncode)+'; safe hints='+str(hints),flush=True)
    assert result.returncode==0,'Native SCM/credential fixture failed; no fallback or privilege weakening permitted.'
    return result.stdout


@pytest.fixture(scope='module', params=['Test', 'Prod'])
def scm(tmp_path_factory, request):
    prefix = f'DDNWMS-{request.param}'
    names = [f'{prefix}-{suffix}' for suffix in ('Postgres', 'WMS', 'HTTPS')]
    production = request.param == 'Prod'
    root=tmp_path_factory.mktemp('DDN-SCM-'+uuid.uuid4().hex)
    # Refuse to touch ANY resource already present, even if its name looks DDN.
    expect("foreach($n in @("+','.join(quote(n) for n in names)+")){if(Get-Service -Name $n -ErrorAction SilentlyContinue){exit 9}}")
    candidate = os.environ.get('DDN_WINSW_CANDIDATE_DIR')
    if candidate:
        from scripts.build_winsw_candidate import ARTIFACT, COMMIT, SDK, RUNTIME
        path = Path(candidate)
        proof = json.loads((path/'PROVENIENCIA.json').read_text(encoding='utf-8'))
        assert proof['kind'] == 'DDN self-built WinSW candidate; NOT RELEASE APPROVED'
        assert proof['source_commit'] == COMMIT and proof['sdk'] == SDK
        assert proof['runtime_dependencies'] == RUNTIME and proof['target'] == 'net48'
        assert proof['architecture'] == 'win-x64'
        assert proof['artifact'] == ARTIFACT and proof['config_tests'] > 0
        assert proof['ddn_commit'] == os.environ.get('GITHUB_SHA')
        assert os.environ.get('GITHUB_ACTIONS') == 'true'
        binary = (path/ARTIFACT).read_bytes()
        assert 0 < len(binary) <= 2*1024*1024
        assert hashlib.sha256(binary).hexdigest() == proof['artifact_sha256']
        # Only the disposable test fixture can consume the unapproved binary.
        # Neither the production provisioner nor the package accepts it.
    else:
        url='https://github.com/winsw/winsw/releases/download/v2.13.0/WinSW.NET462.exe_Release'
        with urllib.request.urlopen(url,timeout=45) as response:binary=response.read(2*1024*1024)
        assert hashlib.sha256(binary).hexdigest()==HASH
    module=root/'segredo_servico.ps1';shutil.copyfile(ROOT/'windows/segredo_servico.ps1',module)
    shutil.copyfile(ROOT/'iberbag/windows_credentials.py',root/'credentials_native.py')
    secret=root/'private/runtime.dpapi';secret.parent.mkdir()
    password='FICTITIOUS-'+secrets.token_urlsafe(32)
    digest=hashlib.sha256(password.encode()).hexdigest()
    created=[]
    try:
        for name in names:
            exe=root/(name+'.exe');exe.write_bytes(binary)
            child=root/(name+'.py');output=root/(name+'.result');output.write_text('')
            child.write_text("import hashlib,time,sys\nfrom pathlib import Path\nsys.path.insert(0,str(Path(__file__).parent))\nfrom credentials_native import read_secret\ntry:\n b=read_secret("+repr(str(secret))+", production="+repr(production)+");r='OK' if hashlib.sha256(b).hexdigest()=="+repr(digest)+" else 'BADHASH'\nexcept Exception:r='DENIED'\nPath("+repr(str(output))+").write_text(r)\ntime.sleep(120)\n",encoding='utf-8')
            xml=root/(name+'.xml')
            import xml.etree.ElementTree as ET
            tree=ET.Element('service')
            import os
            values={'id':name,'name':name,'description':'Fictitious DDN virtual service credential test','executable':__import__('sys').executable,'arguments':'-I -B "'+str(child)+'"','startmode':'Automatic','stoptimeout':'10 sec','logpath':str(root/(name+'-logs'))}
            for key,value in values.items():ET.SubElement(tree,key).text=value
            account=ET.SubElement(tree,'serviceaccount')
            for key,value in {'domain':'NT SERVICE','user':name,'allowservicelogon':'false'}.items():ET.SubElement(account,key).text=value
            ET.SubElement(tree,'onfailure',action='restart',delay='5 sec')
            xml.write_bytes(ET.tostring(tree))
            expect('& '+quote(exe)+' install;exit $LASTEXITCODE')
            created.append(name)
        setup=". "+quote(module)+";$sid=(New-Object Security.Principal.NTAccount('NT SERVICE',"+quote(names[1])+")).Translate([Security.Principal.SecurityIdentifier]).Value;Set-DDNPrivateAcl "+quote(root)+" $sid ReadAndExecute;"
        # Root has read access for all three identities; each output/log has only its own writer.
        setup+="$acl=Get-Acl -LiteralPath "+quote(root)+";"
        for name in (names[0],names[2]):
            setup+="$s=(New-Object Security.Principal.NTAccount('NT SERVICE',"+quote(name)+")).Translate([Security.Principal.SecurityIdentifier]);$acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($s,'ReadAndExecute','ContainerInherit,ObjectInherit','None','Allow')));"
        setup+="Set-Acl -LiteralPath "+quote(root)+" -AclObject $acl;Set-DDNPrivateAcl "+quote(secret.parent)+" $sid ReadAndExecute;"
        setup+="$p=ConvertTo-SecureString ([Console]::In.ReadLine()) -AsPlainText -Force;Save-DDNSecret "+quote(secret)+" $p $sid;"
        for name in names:
            logs=root/(name+'-logs')
            setup+="New-Item -ItemType Directory -Path "+quote(logs)+" -Force|Out-Null;$s=(New-Object Security.Principal.NTAccount('NT SERVICE',"+quote(name)+")).Translate([Security.Principal.SecurityIdentifier]).Value;Set-DDNPrivateAcl "+quote(logs)+" $s Modify;Set-DDNPrivateAcl "+quote(root/(name+'.result'))+" $s Modify;"
        expect(setup,password+'\n')
        assert password.encode() not in secret.read_bytes()
        yield root,secret,binary,names
    finally:
        # Ownership proof before every cleanup: never stop/uninstall a foreign service.
        for name in reversed(created):
            exe=root/(name+'.exe')
            code="$s=Get-CimInstance Win32_Service -Filter \"Name='"+name+"'\";if($s -and $s.PathName -ceq '\""+str(exe).replace("'","''")+"\"'){& "+quote(exe)+" stop|Out-Null;& "+quote(exe)+" uninstall|Out-Null}"
            expect(code)


def read_result(root,name,expected):
    output=root/(name+'.result')
    for _ in range(200):
        if output.read_text()==expected:return
        time.sleep(.1)
    pytest.fail('Native service did not produce the expected identity/credential result')


def test_real_virtual_services_can_decrypt_only_as_wms_and_collisions_do_not_reinstall(scm):
    root,secret,binary,names=scm
    for name in names:expect('& '+quote(root/(name+'.exe'))+' start;exit $LASTEXITCODE')
    read_result(root,names[1],'OK')
    for name in (names[0],names[2]):read_result(root,name,'DENIED')
    query = "Get-CimInstance Win32_Service|Where-Object Name -in @("+','.join(map(quote,names))+")|Select-Object Name,StartName,StartMode,State|ConvertTo-Json -Compress"
    status=expect(query)
    rows=json.loads(status)
    assert {r['Name'] for r in rows}==set(names)
    assert all(r['StartName']=='NT SERVICE\\'+r['Name'] and r['StartMode']=='Auto' and r['State']=='Running' for r in rows)
    # Kill only the Python child proven to belong to this WMS wrapper. SCM recovery
    # must restart without any interactive credential entry; never kill by image name.
    (root/(names[1]+'.result')).write_text('')
    code="$s=Get-CimInstance Win32_Service -Filter \"Name='"+names[1]+"'\";$p=@(Get-CimInstance Win32_Process -Filter (\"ParentProcessId=\"+$s.ProcessId));if($p.Count -ne 1 -or $p[0].ExecutablePath -cne "+quote(__import__('sys').executable)+"){exit 3};Stop-Process -Id $p[0].ProcessId -Force"
    expect(code);read_result(root,names[1],'OK')
    # The official host also refuses a repeated install; no account or image changes.
    assert ps('& '+quote(root/(names[1]+'.exe'))+' install;exit $LASTEXITCODE').returncode!=0
    assert json.loads(expect(query))==rows


def test_real_service_refuses_cipher_tampering_and_permissive_acl_without_new_secret(scm):
    root,secret,_,names=scm;original=secret.read_bytes();exe=root/(names[1]+'.exe')
    damaged=bytearray(original);damaged[-1]^=1;secret.write_bytes(damaged)
    (root/(names[1]+'.result')).write_text('')
    expect('& '+quote(exe)+' restart;exit $LASTEXITCODE');read_result(root,names[1],'DENIED')
    secret.write_bytes(original)
    # A hardlink cannot be used to move a credential outside its private path.
    link=root/'credential-link.dpapi';__import__('os').link(secret,link)
    (root/(names[1]+'.result')).write_text('')
    expect('& '+quote(exe)+' restart;exit $LASTEXITCODE');read_result(root,names[1],'DENIED')
    link.unlink()
    # Even the correct service is forbidden from starting with credential write rights.
    expect('. '+quote(root/'segredo_servico.ps1')+";$s=(New-Object Security.Principal.NTAccount('NT SERVICE',"+quote(names[1])+")).Translate([Security.Principal.SecurityIdentifier]).Value;Set-DDNPrivateAcl "+quote(secret)+' $s Modify')
    (root/(names[1]+'.result')).write_text('')
    expect('& '+quote(exe)+' restart;exit $LASTEXITCODE');read_result(root,names[1],'DENIED')
    expect("icacls "+quote(secret)+" /grant '*S-1-1-0:(R)'|Out-Null;if($LASTEXITCODE){exit 1}")
    (root/(names[1]+'.result')).write_text('')
    expect('& '+quote(exe)+' restart;exit $LASTEXITCODE');read_result(root,names[1],'DENIED')
    expect('. '+quote(root/'segredo_servico.ps1')+";$s=(New-Object Security.Principal.NTAccount('NT SERVICE',"+quote(names[1])+")).Translate([Security.Principal.SecurityIdentifier]).Value;Set-DDNPrivateAcl "+quote(secret)+' $s Read')
    (root/(names[1]+'.result')).write_text('')
    expect('& '+quote(exe)+' restart;exit $LASTEXITCODE');read_result(root,names[1],'OK')
    assert secret.read_bytes()==original
