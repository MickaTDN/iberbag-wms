"""Verify rehearsal evidence without real credentials or hand-written attestations."""
import io
from hashlib import sha256
from unittest.mock import patch

import pytest

from iberbag.backup_crypto import encrypt
from iberbag.schema_revision import REVISION
from iberbag.windows_restore import approve, authenticate_archive, check_runtime_target, restored_database
from test_receiving import warehouse
from test_transfer import pg_databases, docker_client


def test_restore_requires_authenticated_manifest_and_matching_report(tmp_path):
    from iberbag.private_files import private_binary_file, private_folder, save_private_json

    folder = private_folder(tmp_path / 'backup', create=True)
    manifest = dict(format=2, created_at='2026-01-01', inventory={'fictitious': 'hash'}, encryption='AES-256-GCM')
    with private_binary_file(folder, 'database.dump') as archive:
        encrypt(io.BytesIO(b'Fictitious dump'), archive, 'fictitious passphrase', manifest)
    digest = sha256((folder / 'database.dump').read_bytes()).hexdigest()
    manifest['archive_sha256'] = digest
    save_private_json(folder / 'manifest.json', manifest)
    with pytest.raises(ValueError, match='Reconciled'):
        authenticate_archive(folder, 'fictitious passphrase', digest)
    save_private_json(folder / 'restore-fictional.json', dict(status='reconciled', different_tables=[],
                      archive_sha256=digest, inventory=manifest['inventory']))
    assert authenticate_archive(folder, 'fictitious passphrase', digest) == manifest['inventory']
    with pytest.raises(ValueError, match='autenticação'):
        authenticate_archive(folder, 'wrong fictitious passphrase', digest)
    with pytest.raises(ValueError, match='independently approved'):
        authenticate_archive(folder, 'fictitious passphrase', '0'*64)


def test_restore_approval_checks_live_inventory_cluster_owner_and_revision():
    from unittest.mock import Mock

    connection = Mock()
    database = 'ddn_wms_restore_pr43_test'
    identity = dict(database=database, oid=42, owner='ddn_wms_owner', system_identifier='123',
                    port=55433, revision=REVISION)
    expected = {'fictitious': 'hash'}
    with patch('iberbag.windows_restore.live_identity', return_value=(identity, identity['owner'])), \
         patch('iberbag.transfer.archive_inventory', return_value=expected) as actual:
        assert approve(connection, database, '123', 'a'*64, expected)['oid'] == 42
        with pytest.raises(ValueError, match='cluster differs'):
            approve(connection, database, '124', 'a'*64, expected)
        actual.return_value = {'fictitious': 'changed'}
        with pytest.raises(ValueError, match='inventory differs'):
            approve(connection, database, '123', 'a'*64, expected)
    assert not restored_database('gva_test') and not restored_database('ddn_wms_production_test')


def test_restore_runtime_checks_actual_owner_oid_and_cluster_after_dpapi():
    from unittest.mock import MagicMock

    identity = dict(database='ddn_wms_restore_pr43_test', oid=42, owner='ddn_wms_owner',
                    system_identifier='123', port=55433, revision=REVISION)
    engine = MagicMock()
    with patch('sqlalchemy.create_engine', return_value=engine), \
         patch('iberbag.windows_restore.live_identity', return_value=(identity, 'ddn_wms_runtime')), \
         patch('iberbag.privileges.validate_runtime') as validate:
        check_runtime_target('fictitious', identity)
        validate.assert_called_once()
        validate.reset_mock()
        for override in ({'oid': 43}, {'owner': 'postgres'}, {'system_identifier': '124'}):
            with pytest.raises(ValueError, match='target differs'):
                check_runtime_target('fictitious', dict(identity, **override))
        validate.assert_not_called()


def test_scm_approval_reconciles_real_restored_postgres_and_restricted_runtime(warehouse, pg_databases, tmp_path, monkeypatch):
    import os
    import secrets
    from psycopg import sql
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from iberbag import backup, windows_restore
    from iberbag.privileges import grant_runtime

    source, _ = warehouse
    restored = pg_databases(restricted=True)
    folder = tmp_path / 'approved-backup'
    passphrase = 'synthetic rehearsal archive password'
    manifest = backup.backup(source, folder, runner=docker_client, passphrase=passphrase)
    assert backup.restore(restored, folder, runner=docker_client, passphrase=passphrase)['status'] == 'reconciled'
    # The disposable container maps a random port and the fixture names its databases.
    monkeypatch.setattr(windows_restore, 'RESTORE_PORT', restored.url.port)
    monkeypatch.setattr(windows_restore, 'restored_database', lambda name: name == restored.url.database)
    real_identity = windows_restore.postgres_identity
    def mapped_container_identity(connection):
        record = real_identity(connection)
        assert connection.engine.url.host == '127.0.0.1' and record['port'] == 5432
        return dict(record, address='127.0.0.1', port=restored.url.port)
    monkeypatch.setattr(windows_restore, 'postgres_identity', mapped_container_identity)
    expected = authenticate_archive(folder, passphrase, manifest['archive_sha256'])
    with restored.connect().execution_options(isolation_level='REPEATABLE READ') as connection:
        system = connection.scalar(text('SELECT system_identifier::text FROM pg_catalog.pg_control_system()'))
        connection.rollback()
        proof = approve(connection, restored.url.database, system, manifest['archive_sha256'], expected)
    role = 'ddn_wms_runtime'
    password = secrets.token_urlsafe(24)
    admin = create_engine(make_url(os.environ['WMS_TEST_POSTGRES_URL']).set(database=restored.url.database))
    runtime = create_engine(restored.url.set(username=role, password=password))
    with admin.begin() as connection:
        connection.exec_driver_sql(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}').format(
            sql.Identifier(role), sql.Literal(password)).as_string())
    try:
        with restored.begin() as connection:
            grant_runtime(connection, role, True)
        windows_restore.check_runtime_target(runtime.url, proof)
        with pytest.raises(ValueError, match='target differs'):
            windows_restore.check_runtime_target(runtime.url, dict(proof, oid=proof['oid']+1))
    finally:
        runtime.dispose()
        with admin.begin() as connection:
            connection.exec_driver_sql(sql.SQL('DROP OWNED BY {}').format(sql.Identifier(role)).as_string())
            connection.exec_driver_sql(sql.SQL('DROP ROLE {}').format(sql.Identifier(role)).as_string())
        admin.dispose()
