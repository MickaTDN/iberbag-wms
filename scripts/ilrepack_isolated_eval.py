"""One-off isolated evaluation. Never installs the DDN package or changes its pins."""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import urllib.parse
import urllib.request
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
RECIPE = ROOT / 'windows/winsw-candidate'
SRC = '944f999ca21ead4f0268f2934c6a704701565bba'
SDK = '10.0.405'
PACKAGE = '8b63229b4ce30b949fb9cb082039bd8ef61e2059a8fafbfb0bfe93f41234143c'
PATCH = '84082c52ef2e8148266bd706b30926c33754df16e54ad0fc38b56152bba5d622'
ARTIFACT = 'WinSW.DDN.SELF-BUILT.NET48.exe'
FILES = ('WinSW.exe', 'WinSW.Core.dll', 'WinSW.Plugins.dll', 'log4net.dll', 'YamlDotNet.dll')
PROJECTS = ('WinSW', 'WinSW.Core', 'WinSW.Plugins', 'WinSW.Tests')
CHECKS = (
    ('ILRepack','2.0.49'), ('dotnet-ilrepack','2.0.49'),
    ('Mono.Cecil','0.11.5'), ('Mono.Cecil.Mdb','0.11.5'), ('Mono.Cecil.Pdb','0.11.5'),
    ('BamlParser','1.0.1'), ('fasterflect','3.0.0'), ('SourceLink','1.1.0'),
    ('Microsoft.SourceLink.GitHub','1.0.0'), ('Microsoft.SourceLink.Common','1.0.0'),
    ('Microsoft.Build.Tasks.Git','1.0.0'),
    ('System.Reflection.Emit.ILGeneration','4.7.0'), ('System.Reflection.Emit.Lightweight','4.7.0'),
    ('Microsoft.NETFramework.ReferenceAssemblies','1.0.3'),
    ('Microsoft.NETFramework.ReferenceAssemblies.net40','1.0.3'),
    ('YamlDotNet','18.1.2'), ('log4net','3.6.0'),
)


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def write(p, data):
    Path(p).write_text(json.dumps(data, indent=2, sort_keys=True)+'\n', encoding='utf-8')


def run(args, cwd, env=None, log=None):
    if log is None:
        return subprocess.check_output(args, cwd=cwd, env=env, text=True).strip()
    with Path(log).open('w', encoding='utf-8') as stream:
        return subprocess.run(args, cwd=cwd, env=env, stdout=stream, stderr=subprocess.STDOUT, check=True)


def audit(work, evidence):
    # Existing direct-package and embedded-source audit was reviewed before this run.
    # Recheck exact versions without exemptions.
    headers = {'Accept':'application/vnd.github+json','User-Agent':'DDN-isolated-review'}
    if os.getenv('GH_TOKEN'):
        headers['Authorization']='Bearer '+os.environ['GH_TOKEN']
    records=[]
    for name,version in CHECKS:
        q=urllib.parse.urlencode(dict(ecosystem='nuget',affects=f'{name}@{version}',per_page=100))
        with urllib.request.urlopen(urllib.request.Request('https://api.github.com/advisories?'+q,headers=headers),timeout=30) as r:
            rows=json.load(r)
        if not isinstance(rows,list) or len(rows)>=100:
            raise RuntimeError('Incomplete vulnerability evidence')
        records.append(dict(name=name,version=version,advisories=[x['ghsa_id'] for x in rows]))
    write(evidence/'advisories.json',records)
    os.environ.pop('GH_TOKEN', None)  # Do not expose read-only CI token to the external build tool.
    if any(x['advisories'] for x in records):
        raise RuntimeError('Applicable advisory; no merger execution')
    package=work/'dotnet-ilrepack.2.0.49.nupkg'
    url='https://api.nuget.org/v3-flatcontainer/dotnet-ilrepack/2.0.49/dotnet-ilrepack.2.0.49.nupkg'
    with urllib.request.urlopen(url,timeout=60) as response:
        package.write_bytes(response.read(10*1024*1024))
    if sha(package)!=PACKAGE:
        raise RuntimeError('Pinned NuGet package differs')
    run(['dotnet','nuget','verify',str(package),'--all'],work,log=evidence/'nuget-signature.txt')
    tool=work/'tool'; tool.mkdir()
    with zipfile.ZipFile(package) as z:
        spec=z.read('dotnet-ilrepack.nuspec')
        if b'490dbf971ccbaa9e4e29f71176f690a2a2cb926d' not in spec:
            raise RuntimeError('Unexpected tool repository commit')
        for n in z.namelist():
            if n.startswith('tools/net10.0/any/') and not n.endswith('/'):
                name=Path(n).name
                target=tool/name
                if target.exists():
                    raise RuntimeError('Duplicate tool path')
                target.write_bytes(z.read(n))
    write(evidence/'tool-payload-hashes.json',{'package_sha256':PACKAGE,'tool_files':{p.name:sha(p) for p in sorted(tool.iterdir())}})
    return tool


def build(work, name, evidence):
    base=work/name; base.mkdir()
    src=base/'source'
    env=dict(os.environ,NUGET_PACKAGES=str(base/'nuget')+os.sep,
             DOTNET_CLI_TELEMETRY_OPTOUT='1',DOTNET_NOLOGO='1')
    (base/'global.json').write_text(json.dumps({'sdk':{'version':SDK,'rollForward':'disable'}}),encoding='utf-8')
    if run(['dotnet','--version'],base,env)!=SDK:
        raise RuntimeError('Unexpected SDK')
    run(['git','-c','core.autocrlf=false','clone','--config','core.autocrlf=false','--depth','1','--branch','v2.15.0','https://github.com/winsw/winsw.git',str(src)],base,log=evidence/f'clone-{name}.txt')
    if run(['git','rev-parse','HEAD'],src)!=SRC or run(['git','status','--porcelain'],src):
        raise RuntimeError('Source mismatch')
    patch=base/'upstream.patch';patch.write_bytes((RECIPE/'upstream.patch').read_bytes().replace(b'\r\n',b'\n'))
    if sha(patch)!=PATCH:
        raise RuntimeError('Unexpected upstream patch')
    run(['git','-c','core.autocrlf=false','apply','--check',str(patch)],src)
    run(['git','-c','core.autocrlf=false','apply',str(patch)],src)
    for project in PROJECTS:
        shutil.copyfile(RECIPE/'locks'/(project+'.json'),src/'src'/project/'packages.lock.json')
    # Never run or patch ILMerge. Only suppress the merge target of this throwaway clone.
    proj=src/'src/WinSW/WinSW.csproj'
    text=proj.read_text(encoding='utf-8-sig')
    old='<Target Name="Merge" BeforeTargets="AfterBuild" Condition="\'$(TargetFramework)\' != \'net8.0-windows\'">'
    if text.count(old)!=1:
        raise RuntimeError('Unexpected merge target')
    proj.write_text(text.replace(old,'<Target Name="Merge" BeforeTargets="AfterBuild" Condition="false">'),encoding='utf-8-sig',newline='\n')
    opts=['-p:TargetFrameworks=net48','-p:RuntimeIdentifier=win-x64','-p:PlatformTarget=x64','-p:AutomaticallyUseReferenceAssemblyPackages=false','-m:1']
    run(['dotnet','restore',str(proj),'--locked-mode','-p:NuGetAudit=true','-p:NuGetAuditMode=all',*opts],src,env,evidence/f'restore-{name}.txt')
    run(['dotnet','build',str(proj),'-c','Release','--no-restore','-p:ContinuousIntegrationBuild=true','-p:Deterministic=true','-p:DebugType=portable',f'-p:PathMap={src}=/_/winsw',*opts],src,env,evidence/f'build-{name}.txt')
    output=src/'artifacts/bin/WinSW/Release/net48/win-x64'
    stage=base/'merge';stage.mkdir()
    for f in (*FILES,'WinSW.exe.config'):
        shutil.copyfile(output/f,stage/f)
    proof={'assemblies':{f:sha(stage/f) for f in FILES},'config':sha(stage/'WinSW.exe.config'),
           'symbols':{f.name:sha(f) for f in sorted(output.glob('*.pdb'))}}
    write(evidence/f'inputs-{name}.json',proof)
    return base, stage, proof


def pe_metadata(path):
    # Read PE and CLI metadata without loading or running the binary.
    b=Path(path).read_bytes()
    u16=lambda at: struct.unpack_from('<H',b,at)[0]
    u32=lambda at: struct.unpack_from('<I',b,at)[0]
    pe=u32(0x3c);assert b[pe:pe+4]==b'PE\0\0'
    coff=pe+4;opt=coff+20;magic=u16(opt);dirs=opt+(112 if magic==0x20b else 96)
    sections=opt+u16(coff+16)
    def offset(rva):
        for i in range(u16(coff+2)):
            at=sections+i*40;size=max(u32(at+8),u32(at+16));start=u32(at+12)
            if start<=rva<start+size:return u32(at+20)+rva-start
        raise ValueError('Unmapped RVA')
    cli=offset(u32(dirs+14*8));md=offset(u32(cli+8));assert b[md:md+4]==b'BSJB'
    cursor=md+16+((u32(md+12)+3)&~3);count=u16(cursor+2);cursor+=4;streams={}
    for _ in range(count):
        off=u32(cursor);length=u32(cursor+4);end=b.index(0,cursor+8)
        name=b[cursor+8:end].decode('ascii');streams[name]=(md+off,length)
        cursor=(end+4)&~3
    table=streams.get('#~',streams.get('#-'))[0];heaps=b[table+6]
    valid=struct.unpack_from('<Q',b,table+8)[0]
    assert valid&1
    row=table+24+4*valid.bit_count()
    idx_off=row+2+(4 if heaps&1 else 2)
    index=u32(idx_off) if heaps&2 else u16(idx_off)
    guid=streams['#GUID'][0]+16*(index-1)
    return {'machine':hex(u16(coff)),'coff_timestamp':u32(coff+4),'mvid':str(uuid.UUID(bytes_le=b[guid:guid+16])),
            'cli_flags':hex(u32(cli+16)),'entrypoint_token':hex(u32(cli+20)),
            'debug_directory_size':u32(dirs+6*8+4),'sha256':sha(path)}


def merge_pair(work, evidence, tool):
    a=build(work,'a',evidence); b=build(work,'b',evidence)
    if a[2]['assemblies']!=b[2]['assemblies'] or a[2]['config']!=b[2]['config']:
        # No fusion if the executable/library inputs or runtime configuration differ.
        raise RuntimeError('Assembly inputs or config differ; stopped before fusion')
    for base,stage,proof in (a,b):
        # No PDBs available to the merger and no wildcard, random reordering or relaxed flags.
        ref=base/'nuget/microsoft.netframework.referenceassemblies.net48/1.0.3/build/.NETFramework/v4.8'
        log=evidence/f'merge-{base.name}.txt'
        run(['dotnet',str(tool/'ILRepackTool.dll'),'/ndebug','/target:exe',f'/targetplatform:v4,{ref}','/verbose',f'/out:{ARTIFACT}',*FILES],stage,log=log)
        if any('collision found' in line.lower() and 'random name' in line.lower() for line in log.read_text(encoding='utf-8',errors='replace').splitlines()):
            raise RuntimeError('ILRepack random-name fallback invoked; adoption blocked')
    first,second=a[1],b[1]
    result={'input_hashes':a[2]['assemblies'],'symbols_identical':a[2]['symbols']==b[2]['symbols'],
            'a':pe_metadata(first/ARTIFACT),'b':pe_metadata(second/ARTIFACT),
            'config_a':sha(first/(ARTIFACT+'.config')),'config_b':sha(second/(ARTIFACT+'.config')),
            'package_sha256':PACKAGE,'ddn_commit':os.environ.get('GITHUB_SHA')}
    write(evidence/'reproduction.json',result)
    if result['a']['sha256']!=result['b']['sha256'] or result['config_a']!=result['config_b'] or result['a']['machine']!='0x8664':
        raise RuntimeError('Independent outputs differ or wrong architecture; no SCM tests')
    return first,result


def native_scm(stage, result, evidence):
    # Adapt ONLY a temporary copy of the exact four SCM tests. Do not invent
    # a YAML test result or use the old official binary/fallback.
    original=ROOT/'tests/windows/test_scm_credentials.py'
    s=original.read_text(encoding='utf-8')
    begin=s.index("    candidate = os.environ.get('DDN_WINSW_CANDIDATE_DIR')")
    end=s.index("    module=root/'segredo_servico.ps1'",begin)
    replacement="""    path = Path(os.environ['DDN_ILREPACK_STAGE'])
    proof = json.loads(Path(os.environ['DDN_ILREPACK_PROOF']).read_text(encoding='utf-8'))
    assert os.environ.get('GITHUB_ACTIONS') == 'true'
    assert proof['ddn_commit'] == os.environ.get('GITHUB_SHA')
    assert proof['a']['sha256'] == proof['b']['sha256']
    assert proof['config_a'] == proof['config_b']
    binary = (path/'WinSW.DDN.SELF-BUILT.NET48.exe').read_bytes()
    config = (path/'WinSW.DDN.SELF-BUILT.NET48.exe.config').read_bytes()
    assert 0 < len(binary) <= 2*1024*1024
    assert hashlib.sha256(binary).hexdigest() == proof['a']['sha256']
    assert hashlib.sha256(config).hexdigest() == proof['config_a']
"""
    s=s[:begin]+replacement+s[end:]
    marker="            exe=root/(name+'.exe');exe.write_bytes(binary)"
    if s.count(marker)!=1:
        raise RuntimeError('Unexpected SCM fixture')
    s=s.replace(marker,marker+"\n            (root/(name+'.exe.config')).write_bytes(config)")
    fixture=original.parent/'test_scm_ilrepack_isolated.py'
    if fixture.exists():raise RuntimeError('Unexpected preexisting fixture')
    fixture.write_text(s,encoding='utf-8')
    env=dict(os.environ,DDN_ILREPACK_STAGE=str(stage),DDN_ILREPACK_PROOF=str(evidence/'reproduction.json'))
    try:
        # The same four credential/security and SCM tests; no Valmet/pypdf/other functional tests.
        run([sys.executable,'-m','pytest','-q',str(fixture)],ROOT,env,evidence/'scm-result.txt')
    finally:
        fixture.unlink()


if __name__=='__main__':
    if sys.platform!='win32' or os.environ.get('GITHUB_ACTIONS')!='true':
        raise RuntimeError('Requires disposable Windows CI, never run on installed workstation')
    work=Path(os.environ['RUNNER_TEMP'])/'ddn-ilrepack-isolated';work.mkdir()
    evidence=ROOT/'ilrepack-evidence';evidence.mkdir()
    tool=audit(work,evidence)
    stage, result=merge_pair(work,evidence,tool)
    print('Independent identical outputs:',result['a']['sha256'],flush=True)
    native_scm(stage,result,evidence)
    print('SCM tests completed; candidate is not distributed',flush=True)
