"""Reproduce the exact reviewed WinSW net48 x64 pair; never installs services."""
import argparse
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

try:
    from scripts.windows_component_integrity import load_lock, verify_winsw_bundle, FRAMEWORK_REFS, INTERNAL_REFS
    from scripts.audit_windows_components import audit as audit_advisories
except ModuleNotFoundError:
    from windows_component_integrity import load_lock, verify_winsw_bundle, FRAMEWORK_REFS, INTERNAL_REFS
    from audit_windows_components import audit as audit_advisories

ROOT = Path(__file__).resolve().parents[1]
RECIPE = ROOT / 'windows/winsw-candidate'
PIN = load_lock()['winsw']
SRC = PIN['source_commit']
SDK = PIN['sdk']
PACKAGE = PIN['merger']['sha256']
PATCH = PIN['patch_sha256']
ARTIFACT = PIN['file']
FILES = ('WinSW.exe','WinSW.Core.dll','WinSW.Plugins.dll','log4net.dll','YamlDotNet.dll')
PROJECTS = ('WinSW','WinSW.Core','WinSW.Plugins','WinSW.Tests')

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
    # The reviewed runtime and all selected build-only dependencies are audited
    # from the same lock used by distribution; no advisory is exempted.
    findings=sorted(audit_advisories())
    write(evidence/'advisories.json',{'dependencies':PIN['audit_dependencies'],'findings':findings})
    if findings:
        raise RuntimeError('Applicable advisory; no merger execution')
    os.environ.pop('GH_TOKEN',None)
    package=work/'dotnet-ilrepack.2.0.49.nupkg'
    with urllib.request.urlopen(PIN['merger']['url'],timeout=60) as response:
        package.write_bytes(response.read(10*1024*1024))
    if (sha(package)!=PACKAGE or base64.b64encode(hashlib.sha512(package.read_bytes()).digest()).decode()!=PIN['merger']['sha512']):
        raise RuntimeError('Pinned NuGet package differs')
    signature=evidence/'nuget-signature.txt'
    run(['dotnet','nuget','verify',str(package),'--all'],work,log=signature)
    if PIN['merger']['repository_signature_sha256'].lower() not in signature.read_text(encoding='utf-8',errors='replace').lower():
        raise RuntimeError('Unexpected NuGet repository signing certificate')
    tool=work/'tool';tool.mkdir()
    with zipfile.ZipFile(package) as z:
        if PIN['merger']['source_commit'].encode() not in z.read('dotnet-ilrepack.nuspec'):
            raise RuntimeError('Unexpected tool repository commit')
        observed={}
        for n in z.namelist():
            if n.startswith('tools/net10.0/any/') and not n.endswith('/'):
                name=Path(n).name
                target=tool/name
                if target.exists():
                    raise RuntimeError('Duplicate tool path')
                target.write_bytes(z.read(n));observed[n]=sha(target)
    if observed!=PIN['merger']['payload_sha256']:
        raise RuntimeError('ILRepack payload differs')
    write(evidence/'tool-payload-hashes.json',{'package_sha256':PACKAGE,'tool_files':observed})
    return tool


def build(work, name, evidence):
    base=work/name; base.mkdir()
    src=base/'source'
    env=dict(os.environ,NUGET_PACKAGES=str(base/'nuget')+os.sep,
             DOTNET_CLI_TELEMETRY_OPTOUT='1',DOTNET_NOLOGO='1')
    (base/'global.json').write_text(json.dumps({'sdk':{'version':SDK,'rollForward':'disable'}}),encoding='utf-8')
    if run(['dotnet','--version'],base,env)!=SDK:
        raise RuntimeError('Unexpected SDK')
    run(['git','-c','core.autocrlf=false','clone','--config','core.autocrlf=false','--depth','1','--branch',PIN['source_tag'],PIN['source_url'],str(src)],base,log=evidence/f'clone-{name}.txt')
    if run(['git','rev-parse','HEAD'],src)!=SRC or run(['git','status','--porcelain'],src):
        raise RuntimeError('Source mismatch')
    patch=base/'upstream.patch';patch.write_bytes((RECIPE/'upstream.patch').read_bytes().replace(b'\r\n',b'\n'))
    if sha(patch)!=PATCH:
        raise RuntimeError('Unexpected upstream patch')
    run(['git','-c','core.autocrlf=false','apply','--check',str(patch)],src)
    run(['git','-c','core.autocrlf=false','apply',str(patch)],src)
    for project in PROJECTS:
        lock=RECIPE/'locks'/(project+'.json')
        if hashlib.sha256(lock.read_bytes().replace(b'\r\n',b'\n')).hexdigest()!=PIN['recipe_lock_sha256'][lock.name]:
            raise RuntimeError('NuGet lock differs')
        shutil.copyfile(lock,src/'src'/project/'packages.lock.json')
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


def inspect_managed_assemblies(work, first, second, ref, evidence):
    # Microsoft's metadata reader; the Windows EXEs are never loaded/executed.
    reader=work/'metadata-reader';reader.mkdir()
    (reader/'global.json').write_text(json.dumps({'sdk':{'version':SDK,'rollForward':'disable'}}),encoding='utf-8')
    (reader/'inspect.csproj').write_text('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>',encoding='utf-8')
    (reader/'Program.cs').write_text(r"""
using System;
using System.IO;
using System.Linq;
using System.Reflection.Metadata;
using System.Reflection.PortableExecutable;
using System.Text.Json;
foreach (var p in args) {
    using var stream=File.OpenRead(p);
    using var pe=new PEReader(stream);
    var md=pe.GetMetadataReader();
    var framework="";
    foreach (var handle in md.GetAssemblyDefinition().GetCustomAttributes()) {
        var attr=md.GetCustomAttribute(handle);
        if (attr.Constructor.Kind!=HandleKind.MemberReference) continue;
        var member=md.GetMemberReference((MemberReferenceHandle)attr.Constructor);
        if (member.Parent.Kind!=HandleKind.TypeReference) continue;
        var t=md.GetTypeReference((TypeReferenceHandle)member.Parent);
        if (md.GetString(t.Namespace)!="System.Runtime.Versioning" || md.GetString(t.Name)!="TargetFrameworkAttribute") continue;
        var value=md.GetBlobReader(attr.Value);
        if (value.ReadUInt16()==1) framework=value.ReadSerializedString() ?? "";
    }
    Console.WriteLine(JsonSerializer.Serialize(new {framework, references=md.AssemblyReferences.Select(h=>md.GetString(md.GetAssemblyReference(h).Name)).OrderBy(n=>n,StringComparer.Ordinal).ToArray()}));
}
""",encoding='utf-8')
    run(['dotnet','build','-c','Release',str(reader/'inspect.csproj')],reader,log=evidence/'metadata-build.txt')
    result=run(['dotnet',str(reader/'bin/Release/net10.0/inspect.dll'),str(first),str(second),str(ref/'System.Runtime.Serialization.dll')],reader)
    a,b,framework=(json.loads(line) for line in result.splitlines() if line.startswith('{'))
    write(evidence/'windows-managed-references.json',{'a':a,'b':b,'framework_reference':framework,
        'framework_reference_sha256':sha(ref/'System.Runtime.Serialization.dll')})
    if (a!=b or a['framework']!='.NETFramework,Version=v4.8' or set(a['references'])!=FRAMEWORK_REFS
            or set(framework['references'])&INTERNAL_REFS!=INTERNAL_REFS
            or set(a['references'])&INTERNAL_REFS):
        raise RuntimeError('Windows metadata or framework reference verification failed')
    for name in a['references']:
        if not (ref/(name+'.dll')).is_file():
            raise RuntimeError('Missing direct .NET Framework assembly')
    return a, sorted(set(framework['references'])&INTERNAL_REFS)


def merge_pair(work, evidence, tool):
    a=build(work,'a',evidence); b=build(work,'b',evidence)
    if (a[2]['assemblies']!=b[2]['assemblies'] or a[2]['config']!=b[2]['config']
            or a[2]['symbols']!=b[2]['symbols'] or a[2]['assemblies']!=PIN['approved_input_sha256']
            or a[2]['config']!=PIN['approved_input_config_sha256']):
        raise RuntimeError('Independent assembly inputs differ from each other or the reviewed Windows inputs; stopped before fusion')
    for base,stage,proof in (a,b):
        ref=base/'nuget/microsoft.netframework.referenceassemblies.net48/1.0.3/build/.NETFramework/v4.8'
        log=evidence/f'merge-{base.name}.txt'
        run(['dotnet',str(tool/'ILRepackTool.dll'),'/ndebug','/target:exe',f'/targetplatform:v4,{ref}','/verbose',f'/out:{ARTIFACT}',*FILES],stage,log=log)
        if any('collision found' in line.lower() and 'random name' in line.lower() for line in log.read_text(encoding='utf-8',errors='replace').splitlines()):
            raise RuntimeError('ILRepack random-name fallback invoked; adoption blocked')
    first,second=a[1],b[1]
    result={'kind':PIN['kind'],'source_commit':SRC,'sdk':SDK,'target':PIN['target'],'architecture':PIN['architecture'],
            'runtime_dependencies':PIN['runtime_dependencies'],'recipe_patch_sha256':PATCH,'recipe_lock_sha256':PIN['recipe_lock_sha256'],
            'input_hashes':a[2]['assemblies'],'input_config_sha256':a[2]['config'],'symbols_identical':True,'independent_builds':2,
            'a':pe_metadata(first/ARTIFACT),'b':pe_metadata(second/ARTIFACT),
            'config_a':sha(first/(ARTIFACT+'.config')),'config_b':sha(second/(ARTIFACT+'.config')),
            'package_sha256':PACKAGE,'ddn_commit':run(['git','rev-parse','HEAD'],ROOT),'audit_advisories':[]}
    write(evidence/'reproduction.json',result)
    if (result['a']!=result['b'] or result['a']['sha256']!=PIN['sha256'] or result['config_a']!=PIN['config_sha256']
            or result['config_b']!=PIN['config_sha256'] or result['a']['machine']!='0x8664'):
        raise RuntimeError('Independent output differs from approved Windows EXE/config')
    ref=a[0]/'nuget/microsoft.netframework.referenceassemblies.net48/1.0.3/build/.NETFramework/v4.8'
    metadata,internal=inspect_managed_assemblies(work,first/ARTIFACT,second/ARTIFACT,ref,evidence)
    result.update(windows_assembly_references=metadata['references'],windows_target_framework=metadata['framework'],
                  framework_internal_references=internal)
    write(evidence/'reproduction.json',result)
    print('Independent identical pinned WinSW outputs:',result['a']['sha256'],result['config_a'],flush=True)
    return first,result


def build_pair(work, output, evidence):
    if sys.platform!='win32':
        raise RuntimeError('Windows x64 is required to reproduce the reviewed WinSW host')
    work,output,evidence=map(lambda p:Path(p).resolve(),(work,output,evidence))
    if work.exists() or output.exists() or evidence.exists():
        raise RuntimeError('WinSW reproduction requires fresh directories')
    work.mkdir();evidence.mkdir()
    (work/'global.json').write_text(json.dumps({'sdk':{'version':SDK,'rollForward':'disable'}}),encoding='utf-8')
    if run(['dotnet','--version'],work)!=SDK:
        raise RuntimeError('Unexpected SDK')
    tool=audit(work,evidence)
    stage,proof=merge_pair(work,evidence,tool)
    output.mkdir()
    for name in (PIN['file'],PIN['config_file']):
        shutil.copyfile(stage/name,output/name)
    write(output/PIN['provenance_file'],proof)
    verify_winsw_bundle(output,commit=proof['ddn_commit'])
    return output


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work',required=True)
    parser.add_argument('--output',required=True)
    parser.add_argument('--evidence',required=True)
    args=parser.parse_args()
    build_pair(args.work,args.output,args.evidence)
