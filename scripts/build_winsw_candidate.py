"""Build a test-only, self-built WinSW from a reviewed upstream tag.

Never installs services, updates distribution pins, or marks this binary approved.
Run in a disposable Windows x64 environment with Python 3.12 and SDK 10.0.405.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
RECIPE = ROOT / 'windows/winsw-candidate'
UPSTREAM = 'https://github.com/winsw/winsw.git'
COMMIT = '944f999ca21ead4f0268f2934c6a704701565bba'
TAG = 'v2.15.0'
SDK = '10.0.405'
PROJECTS = ('WinSW', 'WinSW.Core', 'WinSW.Plugins', 'WinSW.Tests')
ARTIFACT = 'WinSW.DDN.SELF-BUILT.NET48.exe'
RUNTIME = {'log4net': '3.6.0', 'YamlDotNet': '18.1.2'}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def canonical_text(path):
    # Windows Actions checkout may convert tracked text to CRLF.
    return path.read_bytes().replace(b'\r\n', b'\n')


def text_sha(path):
    return hashlib.sha256(canonical_text(path)).hexdigest()


def run(args, cwd, env=None, capture=False):
    return subprocess.run(args, cwd=cwd, env=env, check=True,
                          text=True, capture_output=capture).stdout


def build(work, output):
    if sys.platform != 'win32':
        raise RuntimeError('A Windows runner is mandatory for ILMerge and native tests')
    work, output = Path(work).resolve(), Path(output).resolve()
    # Both directories must be new, avoiding stale binaries or overwrites.
    work.mkdir(parents=False, exist_ok=False)
    output.mkdir(parents=False, exist_ok=False)
    source = work / 'source'
    env = dict(os.environ, NUGET_PACKAGES=str(work / 'nuget') + os.sep,
               DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1')
    (work / 'global.json').write_text(json.dumps({'sdk': {'version': SDK,
                                     'rollForward': 'disable'}}), encoding='utf-8')
    if run(['dotnet', '--version'], work, env, True).strip() != SDK:
        raise RuntimeError('Unapproved .NET SDK')
    run(['git', '-c', 'core.autocrlf=false', 'clone', '--config', 'core.autocrlf=false', '--depth', '1', '--branch', TAG, UPSTREAM, str(source)], work)
    if run(['git', 'rev-parse', 'HEAD'], source, capture=True).strip() != COMMIT:
        raise RuntimeError('Upstream tag moved')
    if run(['git', 'status', '--porcelain'], source, capture=True).strip():
        raise RuntimeError('Dirty upstream checkout')
    patch = work / 'upstream.patch'
    patch.write_bytes(canonical_text(RECIPE / 'upstream.patch'))
    if sha(patch) != '84082c52ef2e8148266bd706b30926c33754df16e54ad0fc38b56152bba5d622':
        raise RuntimeError('Reviewed patch hash differs')
    run(['git', '-c', 'core.autocrlf=false', 'apply', '--check', str(patch)], source)
    run(['git', '-c', 'core.autocrlf=false', 'apply', str(patch)], source)
    for project in PROJECTS:
        shutil.copyfile(RECIPE / 'locks' / (project + '.json'),
                        source / 'src' / project / 'packages.lock.json')
    # Do NOT suppress vulnerability audit warnings. Production audit remains
    # unchanged and separately blocks the currently pinned official binary.
    test_project = source / 'src/WinSW.Tests/WinSW.Tests.csproj'
    options = ['-p:TargetFrameworks=net48', '-p:RuntimeIdentifier=win-x64',
               '-p:PlatformTarget=x64', '-p:AutomaticallyUseReferenceAssemblyPackages=false', '-m:1']
    run(['dotnet', 'restore', str(test_project), '--locked-mode',
         '-p:NuGetAudit=true', '-p:NuGetAuditMode=all', *options], source, env)
    run(['dotnet', 'build', str(test_project), '-c', 'Release', '--no-restore',
         '-p:ContinuousIntegrationBuild=true', '-p:Deterministic=true', *options],
        source, env)
    # The upstream project keeps its native service host and YAML parser.
    run(['dotnet', 'test', str(test_project), '-c', 'Release', '-f', 'net48',
         '--no-build', '--no-restore',
         '--filter', 'FullyQualifiedName~ServiceDescriptorYamlTest|FullyQualifiedName~ServiceDescriptorTests',
         '--logger', 'trx;LogFileName=configuration.trx',
         '--results-directory', str(output), *options], source, env)
    report = ET.parse(output / 'configuration.trx')
    results = report.findall('.//{*}UnitTestResult')
    if (not any('ServiceDescriptorYamlTest' in row.attrib.get('testName', '')
                or 'ServiceDescriptorYamlTest' in row.attrib.get('testId', '')
                for row in results)
            and not any('ServiceDescriptorYamlTest' in row.attrib.get('className', '')
                        for row in report.findall('.//{*}TestMethod'))):
        raise RuntimeError('YAML tests did not execute')
    if not results or any(row.attrib.get('outcome') != 'Passed' for row in results):
        raise RuntimeError('Configuration test did not pass')
    # The same merged .NET Framework executable that will enter native tests.
    merged = source / 'artifacts/publish/WinSW.NET48.exe'
    artifact = output / ARTIFACT
    shutil.copyfile(merged, artifact)
    for notice in RECIPE.glob('*LICENSE.txt'):
        (output / notice.name).write_bytes(canonical_text(notice))
    for notice in RECIPE.glob('*NOTICE.txt'):
        (output / notice.name).write_bytes(canonical_text(notice))
    upstream_license = source / 'LICENSE.txt'
    if text_sha(upstream_license) != text_sha(RECIPE / 'WINSW-LICENSE.txt'):
        raise RuntimeError('Upstream license differs')
    inputs = {str(p.relative_to(RECIPE)).replace(os.sep, '/'): text_sha(p)
              for p in sorted(RECIPE.rglob('*')) if p.is_file()}
    proof = dict(kind='DDN self-built WinSW candidate; NOT RELEASE APPROVED',
                 upstream=UPSTREAM, source_commit=COMMIT, tag=TAG,
                 sdk=SDK, target='net48', architecture='win-x64', runtime_dependencies=RUNTIME,
                 input_sha256=inputs, artifact=ARTIFACT,
                 artifact_sha256=sha(artifact), config_tests=len(results),
                 config_report_sha256=sha(output / 'configuration.trx'),
                 ddn_commit=os.environ.get('GITHUB_SHA'))
    (output / 'PROVENIENCIA.json').write_text(json.dumps(proof, indent=2)+'\n',
                                               encoding='utf-8')
    print('DDN self-built WinSW candidate SHA-256:', proof['artifact_sha256'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    build(args.work, args.output)
