"""Real Windows build pair integrity tests, without installing or packaging."""
import json
import os
from pathlib import Path
import shutil
import zipfile
import hashlib
from io import BytesIO
import pytest
from scripts.windows_component_integrity import load_lock,verify_winsw_bundle,EXE_HASH,CONFIG_HASH

@pytest.fixture
def reviewed(tmp_path):
    # Mandatory on the Windows runner; no silent skip or old host fallback.
    original=Path(os.environ['DDN_WINSW_CANDIDATE_DIR'])
    commit=os.environ['GITHUB_SHA']
    verified=verify_winsw_bundle(original,commit=commit)
    for name,data in verified.items(): (tmp_path/name).write_bytes(data)
    return tmp_path,commit


@pytest.mark.parametrize('case',['approved','alter_exe','alter_config','missing_config','missing_proof','wrong_commit','divergence','config_divergence','wrong_refs','wrong_input','symlink'])
def test_exact_pair_and_reproduction_rejects_tampering(reviewed,case):
    path,commit=reviewed;w=load_lock()['winsw'];proof_file=path/w['provenance_file']
    p=json.loads(proof_file.read_text())
    if case=='alter_exe':(path/w['file']).write_bytes(b'ALTERED')
    if case=='alter_config':(path/w['config_file']).write_bytes(b'ALTERED')
    if case=='missing_config':(path/w['config_file']).unlink()
    if case=='missing_proof':proof_file.unlink()
    if case=='wrong_commit':p['ddn_commit']='a'*40
    if case=='divergence':p['b']['sha256']='a'*64
    if case=='config_divergence':p['config_b']='a'*64
    if case=='wrong_refs':p['windows_assembly_references'].append('SMDiagnostics')
    if case=='wrong_input':p['input_hashes']['WinSW.exe']='a'*64
    if case in ('wrong_commit','divergence','config_divergence','wrong_refs','wrong_input'):
        proof_file.write_text(json.dumps(p))
    if case=='symlink':
        # Windows runners may not permit symbolic links. A missing sidecar
        # must still fail closed, and native ACL/link handling has a separate test.
        target=path/'extra';shutil.copyfile(path/w['config_file'],target)
        (path/w['config_file']).unlink()
        try:(path/w['config_file']).symlink_to(target)
        except OSError:pass
    if case=='approved':assert set(verify_winsw_bundle(path,commit=commit))=={w['file'],w['config_file'],w['provenance_file']}
    else:
        with pytest.raises((ValueError,FileNotFoundError)):verify_winsw_bundle(path,commit=commit)


def test_package_component_selection_keeps_pair_and_provenance_without_building_zip(reviewed,monkeypatch):
    from scripts import build_windows_ensemble as package
    path,commit=reviewed;lock=load_lock()
    payload=BytesIO()
    with zipfile.ZipFile(payload,'w') as archive:
        archive.writestr('caddy.exe',b'FICTITIOUS-NOT-EXECUTABLE')
        archive.writestr('LICENSE.txt',b'FICTITIOUS')
    (path/lock['caddy']['file']).write_bytes(payload.getvalue())
    lock['caddy']['sha256']=hashlib.sha256(payload.getvalue()).hexdigest()
    monkeypatch.setattr(package,'load_lock',lambda:lock)
    files=package.component_files(path,commit)
    w=lock['winsw'];bundled=json.loads(files['components/BUNDLED.json'])
    for name,digest in ((w['file'],EXE_HASH),(w['config_file'],CONFIG_HASH)):
        assert hashlib.sha256(files['components/'+name]).hexdigest()==digest
    assert bundled['winsw_config_sha256']==CONFIG_HASH and bundled['winsw_sha256']==EXE_HASH
    assert bundled['winsw_provenance_sha256']==hashlib.sha256(files['components/'+w['provenance_file']]).hexdigest()
    (path/w['config_file']).write_bytes(b'ALTERED')
    with pytest.raises(ValueError):package.component_files(path,commit)
