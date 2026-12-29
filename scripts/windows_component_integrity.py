"""One reviewed WinSW pair; no reliance on a self-reported candidate hash."""
import hashlib
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
NAME = 'WinSW.DDN.SELF-BUILT.NET48.exe'
EXE_HASH = '3e61664e8351883df59f4d1ffa36885dc3a09bee37f5038f4c3cb8562b896627'
CONFIG_HASH = '44c1c7db40a19c6dfe9fd9e7b13f33921e1aa4d62f48b4eae5a0b1df6eee8d90'
RUNTIME = {'log4net':'3.6.0','YamlDotNet':'18.1.2'}
REQUIRED_AUDIT_DEPENDENCIES = {'BamlParser': '1.0.1', 'dotnet-ilrepack': '2.0.49', 'fasterflect': '3.0.0', 'ILMerge': '3.0.41', 'ILRepack': '2.0.49', 'log4net': '3.6.0', 'Microsoft.Build.Tasks.Git': '1.0.0', 'Microsoft.NETFramework.ReferenceAssemblies': '1.0.3', 'Microsoft.NETFramework.ReferenceAssemblies.net40': '1.0.3', 'Microsoft.NETFramework.ReferenceAssemblies.net48': '1.0.3', 'Microsoft.SourceLink.Common': '1.0.0', 'Microsoft.SourceLink.GitHub': '1.0.0', 'Mono.Cecil': '0.11.5', 'Mono.Cecil.Mdb': '0.11.5', 'Mono.Cecil.Pdb': '0.11.5', 'SourceLink': '1.1.0', 'StyleCop.Analyzers': '1.2.0-beta.556', 'StyleCop.Analyzers.Unstable': '1.2.0.556', 'System.Reflection.Emit.ILGeneration': '4.7.0', 'System.Reflection.Emit.Lightweight': '4.7.0', 'YamlDotNet': '18.1.2'}
FRAMEWORK_REFS = {'mscorlib','System.ServiceProcess','System','System.Core','System.Xml',
                  'System.IO.Compression','System.IO.Compression.FileSystem','System.Web',
                  'System.Data','System.Configuration'}
INTERNAL_REFS = {'System.ServiceModel.Internals','SMDiagnostics'}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_regular(path):
    path = Path(path)
    if path.is_symlink() or path.is_junction() or not path.is_file():
        raise ValueError('Unsafe or missing component file')
    return path.read_bytes()


def load_lock():
    lock = json.loads(read_regular(ROOT/'windows/components.lock.json'))
    w=lock['winsw']
    if (w['kind']!='ddn-self-built-ilrepack' or w['file']!=NAME or w['config_file']!=NAME+'.config'
            or w['sha256']!=EXE_HASH or w['config_sha256']!=CONFIG_HASH
            or w['runtime_dependencies']!=RUNTIME or w['audit_dependencies']!=REQUIRED_AUDIT_DEPENDENCIES
            or w['target']!='net48' or w['architecture']!='win-x64'
            or w['merger']['id']!='dotnet-ilrepack' or w['merger']['version']!='2.0.49'):
        raise ValueError('Unapproved WinSW distribution selection')
    return lock


def verify_winsw_bundle(directory, *, commit=None):
    """Check exact reviewed bytes and evidence of two independent reproductions."""
    w=load_lock()['winsw']; directory=Path(directory)
    if directory.is_symlink() or directory.is_junction() or not directory.is_dir():
        raise ValueError('Unsafe WinSW component directory')
    exe=read_regular(directory/w['file']); config=read_regular(directory/w['config_file'])
    if sha(exe)!=w['sha256'] or sha(config)!=w['config_sha256']:
        raise ValueError('WinSW EXE/config hash differs')
    proof_data=read_regular(directory/w['provenance_file'])
    proof=json.loads(proof_data)
    if (proof.get('kind')!=w['kind'] or proof.get('source_commit')!=w['source_commit']
            or proof.get('sdk')!=w['sdk'] or proof.get('target')!=w['target']
            or proof.get('architecture')!=w['architecture'] or proof.get('package_sha256')!=w['merger']['sha256']
            or proof.get('recipe_patch_sha256')!=w['patch_sha256']
            or proof.get('recipe_lock_sha256')!=w['recipe_lock_sha256']
            or proof.get('runtime_dependencies')!=w['runtime_dependencies']
            or proof.get('input_hashes')!=w['approved_input_sha256']
            or proof.get('input_config_sha256')!=w['approved_input_config_sha256']
            or proof.get('independent_builds')!=2
            or proof.get('symbols_identical') is not True
            or proof.get('a',{}).get('sha256')!=w['sha256'] or proof.get('b',{}).get('sha256')!=w['sha256']
            or proof.get('a')!=proof.get('b') or proof.get('a',{}).get('machine')!='0x8664'
            or proof.get('config_a')!=w['config_sha256'] or proof.get('config_b')!=w['config_sha256']
            or set(proof.get('windows_assembly_references',[]))!=FRAMEWORK_REFS
            or set(proof.get('framework_internal_references',[]))!=INTERNAL_REFS
            or proof.get('windows_target_framework')!='.NETFramework,Version=v4.8'
            or proof.get('audit_advisories')!=[]
            or not re.fullmatch('[a-f0-9]{40}',proof.get('ddn_commit') or '')
            or (commit is not None and proof['ddn_commit']!=commit)):
        raise ValueError('WinSW reproduction/provenance refused')
    return {w['file']:exe,w['config_file']:config,w['provenance_file']:proof_data}
