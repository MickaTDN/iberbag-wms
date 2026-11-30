"""Verify an approved PostgreSQL distribution and assist with its Windows runtime."""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from import_postgres import REQUIRED, validate_x64

OFFICIAL_REDIST = 'https://aka.ms/vc14/vc_redist.x64.exe'
REBOOT_CODES = {1641, 3010, 0x80070669, 0x80070BC2}
ALREADY_INSTALLED = {1638, 0x80070666}
MISSING_DLL = 0xC0000135

# Lock the snapshot against writes and deletion while verifying and running it.
# The path is data passed through the environment, never part of PowerShell code.
INSTALL_REDIST = r"""
$ErrorActionPreference = 'Stop'
$env:PSModulePath = Join-Path $PSHOME 'Modules'
$path = $env:DDN_VC_REDIST
$lock = [IO.File]::Open($path, 'Open', 'Read', 'Read')
try {
    $sig = Get-AuthenticodeSignature -LiteralPath $path
    if ($sig.Status -ne 'Valid' -or
        $sig.SignerCertificate.GetNameInfo('SimpleName', $false) -cne 'Microsoft Corporation') {
        exit 20
    }
    $meta = [Diagnostics.FileVersionInfo]::GetVersionInfo($path)
    if ($meta.ProductName -notmatch 'Visual C\+\+.*Redistributable.*\(x64\)' -and
        $meta.FileDescription -notmatch 'Visual C\+\+.*Redistributable.*\(x64\)') {
        exit 21
    }
    Write-Host ('Microsoft Visual C++ Redistributable x64: ' + $meta.ProductVersion)
    $setup = Start-Process -FilePath $path -ArgumentList '/install','/passive','/norestart' `
        -WorkingDirectory ([IO.Path]::GetDirectoryName($path)) -Verb RunAs -Wait -PassThru
    exit $setup.ExitCode
} finally {
    $lock.Dispose()
}
"""


def check_path(path):
    if getattr(path.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or path.is_symlink():
        raise ValueError('Ligação ou ponto de reanálise recusado.')


def approved_distribution(root):
    root = root.absolute()
    for path in (*reversed(root.parents), root):
        check_path(path)
    approval_file = root / 'DDN_POSTGRES_APPROVED.json'
    check_path(approval_file)
    approval = json.loads(approval_file.read_text(encoding='utf-8-sig'))
    origin = urlsplit(approval['origin'])
    if (origin.scheme != 'https' or origin.hostname not in
            {'get.enterprisedb.com', 'www.enterprisedb.com', 'ftp.postgresql.org'}
            or origin.username or origin.password or origin.query or origin.fragment):
        raise ValueError('Origem PostgreSQL aprovada inválida.')
    version = approval['version']
    if not re.fullmatch(r'17\.[0-9]+', version):
        raise ValueError('A aprovação deve indicar a versão PostgreSQL 17 exata.')
    files = approval['files']
    for directory in (root / 'components', root / 'components' / 'postgres'):
        check_path(directory)
    distribution = root / 'components' / 'postgres'
    verified = set()
    pending = [distribution]
    while pending:
        for path in pending.pop().iterdir():
            check_path(path)
            if path.is_dir():
                pending.append(path)
                continue
            relative = path.relative_to(root).as_posix()
            if not path.is_file() or relative not in files:
                raise ValueError('Ficheiro PostgreSQL fora da aprovação.')
            with path.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != files[relative]:
                    raise ValueError('Hash PostgreSQL divergente.')
                if path.relative_to(distribution).as_posix() in REQUIRED:
                    stream.seek(0)
                    validate_x64(stream.read(4096))
            verified.add(relative)
    if verified != files.keys() or not all('components/postgres/' + name in verified for name in REQUIRED):
        raise ValueError('Distribuição PostgreSQL aprovada incompleta.')
    return distribution, version


def installed_runtime():
    import winreg

    versions = []
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64',
                                access=winreg.KEY_READ | view) as key:
                installed, _ = winreg.QueryValueEx(key, 'Installed')
                version, _ = winreg.QueryValueEx(key, 'Version')
        except FileNotFoundError:
            continue
        if installed == 1 and isinstance(version, str) and re.fullmatch(r'v?14(?:\.\d+){2,3}', version):
            versions.append(version.removeprefix('v'))
    return max(versions, key=lambda version: tuple(map(int, version.split('.'))), default=None)


def system_environment():
    buffer = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < size < len(buffer):
        raise OSError('Pasta de sistema Windows indisponível.')
    system = Path(buffer.value)
    keep = {'TEMP', 'TMP', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'PROGRAMDATA'}
    env = {key: value for key, value in os.environ.items() if key.upper() in keep}
    env.update(PATH=str(system), SystemRoot=str(system.parent), WINDIR=str(system.parent))
    return system, env


def missing_postgres_dependencies(distribution, version, env):
    # Prevent the Windows loader from stopping an unattended probe on an error dialog.
    set_error_mode = ctypes.windll.kernel32.SetErrorMode
    previous = set_error_mode(0x8003)
    missing = []
    try:
        for relative in sorted(REQUIRED):
            exe = distribution / relative
            result = subprocess.run([str(exe), '--version'], cwd=exe.parent, env=env, stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=30, check=False)
            code = result.returncode & 0xFFFFFFFF
            if code == MISSING_DLL:
                missing.append(exe.name)
            elif code or not re.search(rb'\(PostgreSQL\)\s+' + re.escape(version.encode('ascii')) + rb'(?:\s|$)', result.stdout):
                raise ValueError(f'{exe.name}: execução ou versão PostgreSQL inválida (0x{code:08X}).')
    finally:
        set_error_mode(previous)
    return missing


def install_runtime(source, system, env):
    check_path(source)
    if source.name.casefold() != 'vc_redist.x64.exe' or not source.is_file():
        raise ValueError('Selecionar o ficheiro oficial vc_redist.x64.exe.')
    powershell = system / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe'
    with tempfile.TemporaryDirectory(prefix='ddn-vc-redist-') as directory:
        snapshot = Path(directory) / 'vc_redist.x64.exe'
        shutil.copyfile(source, snapshot)
        result = subprocess.run([str(powershell), '-NoProfile', '-NonInteractive', '-Command', INSTALL_REDIST],
                                cwd=system, env=dict(env, DDN_VC_REDIST=str(snapshot)), check=False)
    return result.returncode & 0xFFFFFFFF


def preflight(root, check_only):
    distribution, version = approved_distribution(root)
    system, env = system_environment()
    runtime = installed_runtime()
    print(f'Microsoft Visual C++ x64 no registo: {runtime or "não detetado"}.')
    missing = missing_postgres_dependencies(distribution, version, env)
    if missing:
        print('0xC0000135 (dependência DLL em falta): ' + ', '.join(missing))
    if not runtime or missing:
        if check_only:
            raise ValueError('Pré-requisito em falta. Executar a opção 8 do bootstrap e rever a causa.')
        print(f'Obter vc_redist.x64.exe apenas em {OFFICIAL_REDIST}.')
        print('A instalação altera o runtime partilhado do Windows e pede elevação UAC.')
        source = input('Caminho do instalador Microsoft (vazio para sair): ').strip().strip('"')
        if not source or input('Escreva INSTALAR VC X64 para aprovar: ') != 'INSTALAR VC X64':
            return 1
        code = install_runtime(Path(source), system, env)
        if code in REBOOT_CODES:
            print(f'Código 0x{code:08X}. Reiniciar manualmente o Windows e repetir esta verificação antes de continuar.')
            return 2
        if code in (20, 21):
            raise ValueError('Instalador recusado: assinatura Authenticode ou identidade do produto x64 inválida.')
        if code and code not in ALREADY_INSTALLED:
            raise ValueError(f'Instalação não concluída (0x{code:08X}). Rever UAC e o instalador Microsoft.')
        if not installed_runtime() or missing_postgres_dependencies(distribution, version, env):
            raise ValueError('Runtime ou executáveis ainda indisponíveis. Rever dependências, sem substituir binários.')
    print(f'PostgreSQL {version}: executáveis x64 aprovados e validados com --version.')
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    if sys.platform != 'win32':
        parser.error('A validação nativa exige Windows.')
    try:
        return preflight(args.root, args.check_only)
    except ValueError as error:
        print(f'Pré-verificação recusada: {error}')
    except (OSError, KeyError, TypeError, subprocess.SubprocessError):
        print('Pré-verificação falhou. Rever permissões, manifesto, assinatura e estado do Windows.')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
