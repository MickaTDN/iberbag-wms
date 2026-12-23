"""Allowlisted source/wheel package, never collects worktree databases or secrets."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parent.parent
WIN11 = 'windows11'
WIN10_SYNTHETIC = 'windows10-synthetic'
CHANNELS = (WIN11, WIN10_SYNTHETIC)

try:
    from scripts.windows_component_integrity import load_lock, read_regular, verify_winsw_bundle
except ModuleNotFoundError:
    from windows_component_integrity import load_lock, read_regular, verify_winsw_bundle


def component_files(components, commit):
    lock=load_lock()
    selected=verify_winsw_bundle(components,commit=commit)
    files={'components/'+name:data for name,data in selected.items()}
    caddy=read_regular(Path(components)/lock['caddy']['file'])
    if hashlib.sha256(caddy).hexdigest()!=lock['caddy']['sha256']:
        raise ValueError('Caddy component hash differs')
    from io import BytesIO
    with zipfile.ZipFile(BytesIO(caddy)) as z:
        files['components/caddy.exe']=z.read('caddy.exe')
        for name in z.namelist():
            if Path(name).name.lower() in ('license','license.txt'):
                files['components/Caddy-LICENSE.txt']=z.read(name)
    w=lock['winsw']
    files['components/BUNDLED.json']=json.dumps({
        'caddy_sha256':hashlib.sha256(files['components/caddy.exe']).hexdigest(),
        'caddy_version':lock['caddy']['version'],'winsw_kind':w['kind'],
        'winsw_file':w['file'],'winsw_sha256':w['sha256'],
        'winsw_config_file':w['config_file'],'winsw_config_sha256':w['config_sha256'],
        'winsw_provenance_file':w['provenance_file'],
        'winsw_provenance_sha256':hashlib.sha256(selected[w['provenance_file']]).hexdigest()
    },sort_keys=True).encode()
    return files


def build(wheels, output, components=None, *, channel=WIN11):
    if channel not in CHANNELS:
        raise ValueError('Unknown package channel')
    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    if not re.fullmatch('[a-f0-9]{40}', commit): raise ValueError('Invalid commit')
    names = subprocess.check_output(['git', 'ls-files'], cwd=ROOT, text=True).splitlines()
    files = {}
    for name in names:
        p = Path(name)
        if ((p.parts[0] in ('iberbag', 'migrations') and p.suffix in ('.py','.html','.css','.js','.svg','.txt','.png','.webmanifest'))
            or (p.parts[:2] == ('migrations', 'versions') and len(p.parts) == 3
                and re.fullmatch(r'ddn_[0-9]{4}_[a-z0-9_]+\.sql', p.name))
            or name in ('migrations/published_sha256.json', 'migrations/script.py.mako',
                        'requirements-prod.lock', 'windows/assistente.py', 'windows/import_postgres.py', 'windows/postgres_preflight.py', 'windows/service_bootstrap.py', 'windows/components.lock.json', 'windows/WinSW-LICENSE.txt', 'windows/THIRD_PARTY_NOTICES.txt', 'windows/segredo_servico.ps1', 'windows/provisionar_servicos.ps1', 'windows/INSTALAR_DDN_ENSAIO.bat', 'windows/GESTAO_DDN.bat', 'windows/gestao.ps1', 'windows/renovar_crl.ps1', 'windows/gestao_launcher.ps1', 'windows/atalho_assistente.ps1',
                        'docs/DDN_PROVISIONAMENTO_ASSISTIDO.md', 'docs/SCM_E_CREDENCIAIS_WINDOWS.md', 'docs/DDN_PRODUCAO_ESCRITORIO.md', 'docs/HOMOLOGACAO_VM_CURTA.md',
                        'docs/INSTALADOR_DDN_ENSAIO.md', 'docs/INSTALACAO_WINDOWS.md', 'docs/PWA_OPERADORES.md',
                        'docs/HOMOLOGACAO_IBERBAG_COSMOPAK.md', 'docs/COSMOPAK_STOCK_INICIAL.md',
                        'docs/DDN_WINSW_CANDIDATA.md',
                        'windows/winsw-candidate/WINSW-LICENSE.txt','windows/winsw-candidate/YAMLDOTNET-LICENSE.txt',
                        'windows/winsw-candidate/LOG4NET-LICENSE.txt','windows/winsw-candidate/LOG4NET-NOTICE.txt',
                        'windows/winsw-candidate/upstream.patch','windows/winsw-candidate/locks/WinSW.json',
                        'windows/winsw-candidate/locks/WinSW.Core.json','windows/winsw-candidate/locks/WinSW.Plugins.json',
                        'windows/winsw-candidate/locks/WinSW.Tests.json','windows/winsw-candidate/ILREPACK-PROVENANCE.json')):
            if (ROOT / p).is_symlink(): raise ValueError('Symlink in package')
            target = p.name if name.endswith('.bat') else name
            files[target] = (ROOT / p).read_bytes()
    for p in Path(wheels).iterdir():
        if p.is_symlink() or not p.is_file() or p.suffix != '.whl': raise ValueError('Only wheels accepted')
        files['wheels/' + p.name] = p.read_bytes()
    if not any(n.startswith('wheels/') for n in files): raise ValueError('Missing wheels')
    if components is not None:
        files.update(component_files(components,commit))
    files['DDN_ENSAIO.json'] = json.dumps(dict(database='ddn_wms_ensaio_test',user='ddn_wms_runtime',postgres=55433,http=8100,https=8447)).encode()
    files['LEIA-ME_DDN_ENSAIO.txt'] = (ROOT / 'docs/INSTALADOR_DDN_ENSAIO.md').read_bytes()
    files['PROCEDIMENTO_TECNICO_DDN.txt'] = (ROOT / 'docs/SCM_E_CREDENCIAIS_WINDOWS.md').read_bytes()
    files['ROTEIRO_VM.txt']=(ROOT/'docs/HOMOLOGACAO_VM_CURTA.md').read_bytes()
    if channel == WIN10_SYNTHETIC:
        assistant = files['windows/assistente.py']
        marker = b"PACKAGE_CHANNEL = 'windows11'"
        if assistant.count(marker) != 1:
            raise ValueError('Package channel marker changed')
        files['windows/assistente.py'] = assistant.replace(
            marker, b"PACKAGE_CHANNEL = 'windows10-synthetic'")
    manifest = dict(mode='homologacao', channel=channel, commit=commit, files={k:hashlib.sha256(v).hexdigest() for k,v in files.items()})
    files['MANIFEST.json'] = json.dumps(manifest,sort_keys=True,indent=2).encode()
    output = Path(output);output.mkdir(parents=True,exist_ok=True)
    label = 'Windows10_Sintetico' if channel == WIN10_SYNTHETIC else 'Windows_Ensaio'
    archive = output / f'DDN_WMS_{label}_{commit[:8]}.zip'
    with zipfile.ZipFile(archive,'w',compression=zipfile.ZIP_DEFLATED) as z:
        for name,data in sorted(files.items()): z.writestr(name,data)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (output / (archive.name + '.sha256')).write_text(f'{digest}  {archive.name}\n')
    provenance = {
        'channel': channel,
        'commit': commit,
        'archive': archive.name,
        'archive_sha256': digest,
        'manifest_sha256': hashlib.sha256(files['MANIFEST.json']).hexdigest(),
        'component_lock_sha256': hashlib.sha256(files['windows/components.lock.json']).hexdigest(),
    }
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        provenance['workflow'] = os.environ['GITHUB_WORKFLOW_REF']
        provenance['run'] = (f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
                             f"/actions/runs/{os.environ['GITHUB_RUN_ID']}/attempts/{os.environ['GITHUB_RUN_ATTEMPT']}")
    (output / 'PROVENIENCIA.json').write_text(json.dumps(provenance, indent=2) + '\n',
                                               encoding='utf-8')
    (output / 'COMMIT.txt').write_text(commit+'\n')
    return archive


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--wheels',required=True);parser.add_argument('--output',required=True);parser.add_argument('--components')
    parser.add_argument('--channel', choices=CHANNELS, default=WIN11)
    args = parser.parse_args()
    print(build(args.wheels, args.output, args.components, channel=args.channel))
