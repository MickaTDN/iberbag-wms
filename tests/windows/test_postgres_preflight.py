from windows import postgres_preflight


def test_native_authenticode_rejects_unsigned_redistributable(tmp_path):
    source = tmp_path / 'vc_redist.x64.exe'
    source.write_bytes(b'FICTIONAL UNSIGNED INSTALLER')
    system, env = postgres_preflight.system_environment()
    assert postgres_preflight.install_runtime(source, system, env) == 20
    assert source.read_bytes() == b'FICTIONAL UNSIGNED INSTALLER'
