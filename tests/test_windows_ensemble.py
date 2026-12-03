"""Fictitious package/coexistence tests; never installs system components."""
import importlib.util
import hashlib
import json
from pathlib import Path
import struct
from types import SimpleNamespace
import pytest

ROOT=Path(__file__).resolve().parent.parent
spec=importlib.util.spec_from_file_location('ensemble',ROOT/'windows/assistente.py')
a=importlib.util.module_from_spec(spec);spec.loader.exec_module(a)
from windows import postgres_preflight as pg


def settings(**changes):
    return dict(database='ddn_wms_ensaio_test',user='ddn_wms_runtime',postgres=55433,http=8100,https=8447,**changes)


@pytest.mark.parametrize('field,value', [('database','gva'),('database','production_test'),('user','postgres'),('postgres',5432),('http',55433),('https',443),('http',True)])
def test_ensemble_rejects_unsafe_targets(field,value):
    conf=settings();conf[field]=value
    with pytest.raises(ValueError):a.validate(conf)


def test_ensemble_environment_never_inherits_database_or_bootstrap_injection(monkeypatch):
    for name in ('PGHOSTADDR','WMS_DATABASE_URL','PIP_INDEX_URL','PYTHONPATH','DDN_TEST_PG_PORT'):
        monkeypatch.setenv(name,'FICTITIOUS-UNTRUSTED')
    env=a.isolated_environment()
    assert not any(k.upper().startswith(('PG','WMS_','PIP_','PYTHON','DDN_')) for k in env)
    assert a.validate(settings())['postgres']==55433


@pytest.mark.parametrize('case', ['existing','occupied','unsupported','cancelled','failure'])
def test_ensemble_install_never_repairs_deletes_or_touches_other_services(tmp_path,monkeypatch,case):
    monkeypatch.setattr(a,'verify_bundle',lambda root:None)
    monkeypatch.setattr(a.platform,'system',lambda:'Linux' if case=='unsupported' else 'Windows')
    monkeypatch.setattr(a.platform,'machine',lambda:'AMD64')
    monkeypatch.setattr(a.sys,'getwindowsversion',lambda:SimpleNamespace(build=22631,product_type=1),raising=False)
    monkeypatch.setattr(a,'probe',lambda p:'ocupada' if case=='occupied' else 'livre')
    monkeypatch.setattr('builtins.input',lambda prompt:'INSTALAR ENSAIO' if case=='failure' else 'CANCELAR')
    other=tmp_path/'GVA';other.mkdir();sentinel=other/'sentinel';sentinel.write_bytes(b'FICTITIOUS')
    if case=='existing':(tmp_path/'.ddn-venv').mkdir()
    calls=[]
    def run(*args,**kwargs):
        calls.append(args)
        raise RuntimeError('Synthetic bootstrap failure')
    monkeypatch.setattr(a.subprocess,'run',run)
    if case=='cancelled':a.install(tmp_path)
    else:
        with pytest.raises((ValueError,RuntimeError)):a.install(tmp_path)
    assert sentinel.read_bytes()==b'FICTITIOUS'
    assert len(calls)==(1 if case=='failure' else 0)


def test_ensemble_package_manifest_detects_tampering_and_traversal(tmp_path):
    p=tmp_path/'payload.txt';p.write_bytes(b'FICTITIOUS')
    manifest=dict(mode='homologacao',commit='a'*40,files={'payload.txt':hashlib.sha256(p.read_bytes()).hexdigest()})
    target=tmp_path/'MANIFEST.json';target.write_text(json.dumps(manifest))
    assert a.verify_bundle(tmp_path)['mode']=='homologacao'
    p.write_bytes(b'ALTERED')
    with pytest.raises(ValueError):a.verify_bundle(tmp_path)
    manifest['files']={'../outside':'0'*64};target.write_text(json.dumps(manifest))
    with pytest.raises(ValueError):a.verify_bundle(tmp_path)


def test_ensemble_build_allowlist_excludes_untracked_secrets(tmp_path):
    from scripts.build_windows_ensemble import build
    wheels=tmp_path/'wheels';wheels.mkdir();(wheels/'synthetic.whl').write_bytes(b'SYNTHETIC-NOT-INSTALLABLE')
    archive=build(wheels,tmp_path/'out')
    import zipfile
    with zipfile.ZipFile(archive) as z:
        names=z.namelist()
        assert 'MANIFEST.json' in names and 'INSTALAR_DDN_ENSAIO.bat' in names
        assert 'iberbag/pwa/manifest.webmanifest' in names and 'iberbag/pwa/icon-192.png' in names
        manifest = json.loads(z.read('MANIFEST.json'))
        sql_resources = {path.relative_to(ROOT).as_posix() for path in
                         (ROOT / 'migrations' / 'versions').glob('ddn_*.sql')}
        assert len(sql_resources) >= 16
        assert {name for name in names if name.endswith('.sql')} == sql_resources
        for name in sql_resources | {'migrations/published_sha256.json', 'migrations/script.py.mako',
                                     'windows/postgres_preflight.py'}:
            assert manifest['files'][name] == hashlib.sha256(z.read(name)).hexdigest()
        assert json.loads(z.read('DDN_ENSAIO.json')) == settings()
        assert not any(n.endswith(('.db','.xlsm','.xlsx','.pem','.key','.env')) or n.startswith(('tests/','.git/')) for n in names)
        z.extractall(tmp_path/'extracted')
    a.verify_bundle(tmp_path/'extracted')


@pytest.mark.parametrize('case', ['approved', 'changed', 'extra', 'missing', 'wrong-architecture'])
def test_postgres_preflight_reconciles_every_approved_file(tmp_path, case):
    distribution = tmp_path / 'components' / 'postgres'
    (distribution / 'bin').mkdir(parents=True)
    header = bytearray(80)
    header[:2] = b'MZ'
    struct.pack_into('<I4x4sH', header, 60, 68, b'PE\0\0', 0x14C if case == 'wrong-architecture' else 0x8664)
    for relative in pg.REQUIRED:
        (distribution / relative).write_bytes(header)
    library = distribution / 'bin' / 'fictional.dll'
    library.write_bytes(b'FICTIONAL')
    files = {path.relative_to(tmp_path).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
             for path in (distribution / 'bin').iterdir()}
    (tmp_path / 'DDN_POSTGRES_APPROVED.json').write_text(json.dumps({
        'version': '17.12', 'origin': 'https://get.enterprisedb.com/postgresql-17.12-test.zip', 'files': files,
    }))
    if case == 'changed':
        library.write_bytes(b'ALTERED')
    elif case == 'extra':
        library.with_name('unapproved.dll').touch()
    elif case == 'missing':
        library.unlink()
    if case == 'approved':
        assert pg.approved_distribution(tmp_path) == (distribution, '17.12')
    else:
        with pytest.raises(ValueError):
            pg.approved_distribution(tmp_path)


@pytest.mark.parametrize('code,valid,expected', [
    (0, True, 0), (1638, True, 0), (0x80070666, False, None),
    (3010, False, 2), (1641, False, 2), (0x80070BC2, False, 2),
    (20, False, None), (21, False, None), (1603, False, None),
])
def test_runtime_requires_success_and_rechecks_or_requests_restart(tmp_path, monkeypatch, code, valid, expected):
    monkeypatch.setattr(pg, 'approved_distribution', lambda root: (root, '17.12'))
    monkeypatch.setattr(pg, 'system_environment', lambda: (tmp_path, {}))
    runtime = iter([None, '14.50.0' if valid else None])
    probes = []
    def probe(*args):
        probes.append(args)
        return [] if valid and len(probes) == 2 else ['postgres.exe']
    monkeypatch.setattr(pg, 'installed_runtime', lambda: next(runtime))
    monkeypatch.setattr(pg, 'missing_postgres_dependencies', probe)
    actions = []
    def install(source, *args):
        actions.append(source)
        return code
    monkeypatch.setattr(pg, 'install_runtime', install)
    answers = iter(['vc_redist.x64.exe', 'INSTALAR VC X64'])
    monkeypatch.setattr('builtins.input', lambda prompt: next(answers))
    if expected is None:
        with pytest.raises(ValueError):
            pg.preflight(tmp_path, check_only=False)
    else:
        assert pg.preflight(tmp_path, check_only=False) == expected
    assert actions == [Path('vc_redist.x64.exe')]
    assert len(probes) == (2 if valid else 1)


@pytest.mark.parametrize('mode', ['skip-install', 'check-only', 'decline'])
def test_runtime_is_not_installed_without_approval(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(pg, 'approved_distribution', lambda root: (root, '17.12'))
    monkeypatch.setattr(pg, 'system_environment', lambda: (tmp_path, {}))
    monkeypatch.setattr(pg, 'installed_runtime', lambda: '14.50.0' if mode == 'skip-install' else None)
    monkeypatch.setattr(pg, 'missing_postgres_dependencies', lambda *args: [])
    monkeypatch.setattr(pg, 'install_runtime', lambda *args: pytest.fail('installer called without approval'))
    answers = iter(['vc_redist.x64.exe', 'CANCELAR'] if mode == 'decline' else [])
    monkeypatch.setattr('builtins.input', lambda prompt: next(answers))
    if mode == 'check-only':
        with pytest.raises(ValueError, match='Pré-requisito'):
            pg.preflight(tmp_path, check_only=True)
    else:
        assert pg.preflight(tmp_path, check_only=False) == (0 if mode == 'skip-install' else 1)


@pytest.mark.parametrize('code,output,missing', [
    (0, b'example (PostgreSQL) 17.12\r\n', False),
    (-1073741515, b'', True),
    (0, b'example (PostgreSQL) 17.120\r\n', None),
    (1, b'example (PostgreSQL) 17.12\r\n', None),
])
def test_postgres_version_probe_validates_exit_and_exact_version(tmp_path, monkeypatch, code, output, missing):
    modes = []
    def set_error_mode(value):
        modes.append(value)
        return 0
    monkeypatch.setattr(pg.ctypes, 'windll', SimpleNamespace(kernel32=SimpleNamespace(SetErrorMode=set_error_mode)),
                        raising=False)
    def run(args, **options):
        assert args[1:] == ['--version'] and Path(args[0]).is_relative_to(tmp_path)
        assert options['env'] == {} and options['cwd'] == tmp_path / 'bin'
        return SimpleNamespace(returncode=code, stdout=output)
    monkeypatch.setattr(pg.subprocess, 'run', run)
    if missing is None:
        with pytest.raises(ValueError):
            pg.missing_postgres_dependencies(tmp_path, '17.12', {})
    else:
        assert set(pg.missing_postgres_dependencies(tmp_path, '17.12', {})) == (
            {Path(relative).name for relative in pg.REQUIRED} if missing else set())
    assert modes == [0x8003, 0]


def test_ensemble_menu_uses_only_dedicated_test_target(monkeypatch):
    from iberbag import windows_menu
    monkeypatch.setattr('sys.argv',['assistant','--isolated-ensemble'])
    monkeypatch.setenv('DDN_TEST_PG_PORT','55439');monkeypatch.setenv('DDN_TEST_HTTP_PORT','8109')
    monkeypatch.setenv('WMS_DATABASE_URL','postgresql+psycopg://fictional/production')
    monkeypatch.setenv('PGHOSTADDR','192.0.2.1')
    answers=iter(['5','0']);monkeypatch.setattr('builtins.input',lambda prompt:next(answers))
    calls=[];monkeypatch.setattr(windows_menu.subprocess,'call',lambda args,env:calls.append((args,env)) or 0)
    windows_menu.main()
    args,env=calls[0]
    assert env['WMS_DB_NAME']=='ddn_wms_ensaio_test' and env['WMS_DB_USER']=='ddn_wms_runtime'
    assert env['WMS_DB_HOST']=='127.0.0.1' and env['WMS_DB_PORT']=='55439' and env['WMS_HTTP_PORT']=='8109'
    assert 'WMS_DATABASE_URL' not in env and 'PGHOSTADDR' not in env
    assert args[-1]=='serve'


def test_ensemble_menu_reserved_port_never_starts_process(monkeypatch):
    from iberbag import windows_menu
    monkeypatch.setattr('sys.argv',['assistant','--isolated-ensemble'])
    monkeypatch.setenv('DDN_TEST_PG_PORT','5432')
    monkeypatch.setattr(windows_menu.subprocess,'call',lambda *a,**k:pytest.fail('Must not start'))
    with pytest.raises(SystemExit):windows_menu.main()


@pytest.mark.parametrize('target,allowed',[('gva_restore_test',False),('ddn_wms_restore_probe_test',True)])
def test_ensemble_restore_stays_in_ddn_namespace(monkeypatch,target,allowed):
    from iberbag import windows_menu
    monkeypatch.setattr('sys.argv',['assistant','--isolated-ensemble'])
    monkeypatch.setenv('DDN_TEST_PG_PORT','55433');monkeypatch.setenv('DDN_TEST_HTTP_PORT','8100')
    answers=iter(['7','DDN ISOLADO','FICTITIOUS-BACKUP',target,'0'])
    monkeypatch.setattr('builtins.input',lambda prompt:next(answers))
    calls=[];monkeypatch.setattr(windows_menu.subprocess,'call',lambda args,env:calls.append((args,env)) or 0)
    windows_menu.main()
    assert len(calls)==int(allowed)
    if allowed:
        assert calls[0][1]['WMS_DB_NAME']==target and calls[0][1]['WMS_DB_USER']=='ddn_wms_owner'


@pytest.mark.parametrize('field,port',[('postgres',55432),('http',8765),('https',8443)])
def test_ensemble_known_gva_ports_are_never_adopted(field,port):
    config=settings();config[field]=port
    with pytest.raises(ValueError):a.validate(config)


def test_ensemble_custom_ports_are_checked_instead_of_defaults(tmp_path,monkeypatch):
    custom=settings();custom.update(postgres=55439,http=8119,https=8459)
    (tmp_path/'DDN_LOCAL.json').write_text(json.dumps(custom))
    assert a.load_settings(tmp_path)==custom
    monkeypatch.setattr(a,'verify_bundle',lambda root:None)
    monkeypatch.setattr(a.platform,'system',lambda:'Windows')
    monkeypatch.setattr(a.platform,'machine',lambda:'AMD64')
    monkeypatch.setattr(a.sys,'getwindowsversion',lambda:SimpleNamespace(build=22631,product_type=1),raising=False)
    checked=[]
    def probe(port):
        checked.append(port)
        return 'ocupada' if port==8459 else 'livre'
    monkeypatch.setattr(a,'probe',probe)
    monkeypatch.setattr(a.subprocess,'run',lambda *x,**k:pytest.fail('Occupied custom port must block installation'))
    with pytest.raises(ValueError):a.install(tmp_path)
    assert checked==[55439,8119,8459]


@pytest.mark.parametrize('fail_at',[1,2,3,4,None])
def test_repair_preserves_partial_venv_and_previous_selection(tmp_path,monkeypatch,fail_at):
    monkeypatch.setattr(a,'verify_bundle',lambda root:None)
    monkeypatch.setattr(a.platform,'system',lambda:'Windows')
    monkeypatch.setattr(a.platform,'machine',lambda:'AMD64')
    monkeypatch.setattr(a.sys,'getwindowsversion',lambda:SimpleNamespace(build=22631,product_type=1),raising=False)
    monkeypatch.setattr('builtins.input',lambda prompt:'REPARAR ENSAIO')
    legacy=tmp_path/'.ddn-venv';legacy.mkdir();(legacy/'partial').write_text('KEEP')
    (tmp_path/'requirements-prod.lock').write_text('FICTITIOUS LOCK')
    pointer=tmp_path/'DDN_ACTIVE_ENV.json';previous=b'{"previous":"preserve"}';pointer.write_bytes(previous)
    calls=[]
    def run(args,**kwargs):
        calls.append(args)
        if len(calls)==fail_at:raise RuntimeError('Fictitious installation interruption')
        if len(calls)==1:
            path=Path(args[-1]);(path/'Scripts').mkdir();(path/'Scripts/python.exe').write_bytes(b'FICTIONAL')
    monkeypatch.setattr(a.subprocess,'run',run)
    if fail_at:
        with pytest.raises(RuntimeError):a.repair(tmp_path)
        assert pointer.read_bytes()==previous
    else:
        a.repair(tmp_path)
        selected=a.active_python(tmp_path)
        assert selected.is_file() and selected.parent.parent.parent.name=='.ddn-envs'
        # Dependencies changing after selection cannot silently run an old environment.
        (tmp_path/'requirements-prod.lock').write_text('CHANGED')
        with pytest.raises(ValueError):a.active_python(tmp_path)
    assert (legacy/'partial').read_text()=='KEEP'
    assert len(list((tmp_path/'.ddn-envs').iterdir()))==1


def test_repair_cancellation_and_forged_pointer_never_start_process(tmp_path,monkeypatch):
    monkeypatch.setattr(a,'verify_bundle',lambda root:None)
    monkeypatch.setattr(a.platform,'system',lambda:'Windows')
    monkeypatch.setattr(a.platform,'machine',lambda:'AMD64')
    monkeypatch.setattr(a.sys,'getwindowsversion',lambda:SimpleNamespace(build=22631,product_type=1),raising=False)
    monkeypatch.setattr('builtins.input',lambda prompt:'CANCELAR')
    monkeypatch.setattr(a.subprocess,'run',lambda *x,**k:pytest.fail('No process expected'))
    a.repair(tmp_path)
    assert not (tmp_path/'.ddn-envs').exists()
    (tmp_path/'DDN_ACTIVE_ENV.json').write_text(json.dumps({'environment':'../GVA'}))
    with pytest.raises(ValueError):a.active_python(tmp_path)


@pytest.mark.parametrize('channel,build,product,machine,edition,word_size,allowed', [
    ('windows11', 19045, 1, 'AMD64', 'Core', 64, False),
    ('windows11', 22631, 1, 'AMD64', 'Core', 64, True),
    ('windows10-synthetic', 22631, 1, 'AMD64', 'Professional', 64, True),
    ('windows10-synthetic', 19045, 1, 'AMD64', 'Core', 64, True),
    ('windows10-synthetic', 19044, 1, 'AMD64', 'Core', 64, False),
    ('windows10-synthetic', 19046, 1, 'AMD64', 'Core', 64, False),
    ('windows10-synthetic', 19045, 3, 'AMD64', 'Core', 64, False),
    ('windows10-synthetic', 22631, 3, 'AMD64', 'Core', 64, False),
    ('windows10-synthetic', 19045, 1, 'ARM64', 'Core', 64, False),
    ('windows10-synthetic', 19045, 1, 'AMD64', 'Core', 32, False),
    ('windows10-synthetic', 19045, 1, 'AMD64', 'Professional', 64, False),
])
def test_installation_host_channels(monkeypatch, tmp_path, channel, build, product, machine,
                                    edition, word_size, allowed):
    monkeypatch.setattr(a, 'PACKAGE_CHANNEL', channel)
    monkeypatch.setattr(a.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(a.platform, 'machine', lambda: machine)
    monkeypatch.setattr(a.sys, 'getwindowsversion',
                        lambda: SimpleNamespace(build=build, product_type=product), raising=False)
    monkeypatch.setattr(a.sys, 'maxsize', 2**(word_size - 1) - 1)
    monkeypatch.setattr(a, 'windows_edition', lambda: edition)
    monkeypatch.setattr(a, 'native_x64', lambda: machine == 'AMD64')
    calls = []
    monkeypatch.setattr(a, 'verify_bundle', lambda root, **kwargs: calls.append(kwargs))
    monkeypatch.setattr('builtins.input', lambda prompt: 'a' * 64)
    if allowed:
        a.check_installation_host(tmp_path)
        assert calls == ([{'approved_manifest_sha256': 'a' * 64}] if build == 19045 else [{}])
    else:
        with pytest.raises(ValueError):
            a.check_installation_host(tmp_path)
        assert not calls


def test_synthetic_build_requires_independently_approved_manifest(tmp_path):
    import runpy
    import zipfile
    from scripts.build_windows_ensemble import build

    wheels = tmp_path / 'wheels'
    wheels.mkdir()
    (wheels / 'synthetic.whl').write_bytes(b'FICTITIOUS')
    output = tmp_path / 'out'
    archive = build(wheels, output, channel='windows10-synthetic')
    extract = tmp_path / 'extracted'
    with zipfile.ZipFile(archive) as package:
        package.extractall(extract)
    assert 'Windows10_Sintetico' in archive.name
    verifier = runpy.run_path(str(extract / 'windows' / 'assistente.py'))['verify_bundle']
    provenance = json.loads((output / 'PROVENIENCIA.json').read_text())
    assert provenance['archive_sha256'] == hashlib.sha256(archive.read_bytes()).hexdigest()
    digest = provenance['manifest_sha256']
    manifest = verifier(extract, approved_manifest_sha256=digest)
    assert manifest['channel'] == 'windows10-synthetic'
    with pytest.raises(ValueError, match='Manifesto inválido'):
        a.verify_bundle(extract, approved_manifest_sha256=digest)
    with pytest.raises(ValueError, match='SHA-256'):
        verifier(extract, approved_manifest_sha256='')
    manifest_path = extract / 'MANIFEST.json'
    manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
    with pytest.raises(ValueError, match='SHA-256'):
        verifier(extract, approved_manifest_sha256=digest)
    manifest_path.write_text('{"channel":"windows11",' + json.dumps(manifest)[1:], encoding='utf-8')
    with pytest.raises(ValueError, match='duplicados'):
        verifier(extract, approved_manifest_sha256=hashlib.sha256(manifest_path.read_bytes()).hexdigest())
