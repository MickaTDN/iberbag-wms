"""Directed integrity regressions for the approved WinSW pair; no real package output."""
from pathlib import Path
import pytest
from scripts.windows_component_integrity import load_lock, NAME, EXE_HASH, CONFIG_HASH
from scripts.audit_windows_components import audit


def test_audit_covers_selected_runtime_and_merger_without_exceptions():
    w=load_lock()['winsw']; calls=[]
    def fetch(url):
        from urllib.parse import urlparse,parse_qs
        calls.append(parse_qs(urlparse(url).query)['affects'][0]);return []
    assert audit(fetch)==set()
    assert set(calls)=={f'{name}@{version}' for name,version in w['audit_dependencies'].items()}
    assert {'YamlDotNet@18.1.2','log4net@3.6.0','dotnet-ilrepack@2.0.49','Mono.Cecil@0.11.5','BamlParser@1.0.1','fasterflect@3.0.0'}<=set(calls)
    assert 'YamlDotNet@8.1.2' not in calls
    with pytest.raises(ValueError):audit(lambda url:[{'ghsa_id':'GHSA-UNREVIEWED'}])
    with pytest.raises(ValueError):audit(lambda url:[{}]*100)


def test_powershell_dual_pins_agree_with_distribution_lock():
    w=load_lock()['winsw']
    assert w['file']==NAME and w['sha256']==EXE_HASH and w['config_sha256']==CONFIG_HASH
    root=Path(__file__).resolve().parents[1]
    manager=(root/'windows/gestao.ps1').read_text()
    provisioner=(root/'windows/provisionar_servicos.ps1').read_text()
    assert all(v in manager for v in (NAME,EXE_HASH,CONFIG_HASH))
    assert "'Assert-DDNWinSWPair'" in provisioner
    assert "[IO.File]::Copy(($Source+'.config'),($Destination+'.config'),$false)" in provisioner
    assert "Copy-DDNWinSWPair $winsw $exe" in provisioner
    assert 'WinSW.NET462.exe' not in manager+provisioner


