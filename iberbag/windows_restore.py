"""Read-only approval of a synthetic restore before it can be bound to SCM."""
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import sys


DEFAULT_DATABASE = 'ddn_wms_ensaio_test'
RUNTIME = 'ddn_wms_runtime'
RESTORE_PORT = 55433


def restored_database(name):
    return isinstance(name, str) and re.fullmatch(r'ddn_wms_restore_pr[0-9]{1,20}_test', name) is not None


def validate_proof(proof, database, port):
    from .schema_revision import REVISION

    fields = {'mode', 'database', 'port', 'revision', 'owner', 'oid', 'system_identifier', 'archive_sha256'}
    if (not restored_database(database) or type(port) is not int or port != RESTORE_PORT
            or not isinstance(proof, dict) or set(proof) != fields
            or proof['mode'] != 'homologacao' or proof['database'] != database
            or type(proof['port']) is not int or proof['port'] != port or proof['revision'] != REVISION
            or not isinstance(proof['owner'], str) or not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', proof['owner'])
            or proof['owner'] in {RUNTIME, 'postgres'}
            or type(proof['oid']) is not int or not 1 <= proof['oid'] <= 2**32-1
            or not isinstance(proof['system_identifier'], str) or not re.fullmatch(r'[0-9]{1,20}', proof['system_identifier'])
            or not isinstance(proof['archive_sha256'], str) or not re.fullmatch(r'[a-f0-9]{64}', proof['archive_sha256'])):
        raise ValueError('Restored rehearsal identity refused')
    return proof


class DiscardPlaintext:
    def write(self, _data):
        pass

    def seek(self, _offset):
        pass


def authenticate_archive(folder, passphrase, approved_sha256):
    from .backup_crypto import decrypt
    from .private_files import owned_file, private_folder

    folder = private_folder(folder)
    manifest = json.loads(owned_file(folder, 'manifest.json').read_text(encoding='utf-8'))
    if (manifest.get('format') != 2 or not re.fullmatch(r'[a-f0-9]{64}', approved_sha256)
            or manifest.get('archive_sha256') != approved_sha256):
        raise ValueError('Authenticated, independently approved rehearsal archive required')
    with owned_file(folder, 'database.dump').open('rb') as archive:
        if hashlib.file_digest(archive, 'sha256').hexdigest() != approved_sha256:
            raise ValueError('Rehearsal archive hash differs')
        archive.seek(0)
        decrypt(archive, DiscardPlaintext(), passphrase, manifest)
    for path in folder.glob('restore-*.json'):
        report = json.loads(owned_file(folder, path.name).read_text(encoding='utf-8'))
        if (report.get('status') == 'reconciled' and report.get('different_tables') == []
                and report.get('archive_sha256') == approved_sha256
                and report.get('inventory') == manifest['inventory']):
            return manifest['inventory']
    raise ValueError('Reconciled restore report required')


def postgres_identity(connection):
    from sqlalchemy import text

    return connection.execute(text("""
        SELECT d.datname AS database, d.oid::bigint AS oid, pg_get_userbyid(d.datdba) AS owner,
               control.system_identifier::text AS system_identifier,
               current_setting('server_version_num')::integer AS version,
               host(inet_server_addr()) AS address, inet_server_port() AS port,
               current_user AS connected_role
        FROM pg_catalog.pg_database d CROSS JOIN pg_catalog.pg_control_system() control
        WHERE d.datname=current_database()
    """)).mappings().one()


def live_identity(connection):
    from .schema_upgrade import revision

    record = postgres_identity(connection)
    if record['version'] // 10000 != 17 or record['address'] != '127.0.0.1' or record['port'] != RESTORE_PORT:
        raise ValueError('Dedicated local PostgreSQL 17 required')
    identity = {name: record[name] for name in ('database', 'oid', 'owner', 'system_identifier', 'port')}
    return dict(identity, revision=revision(connection)), record['connected_role']


def check_runtime_target(url, proof):
    from sqlalchemy import create_engine
    from .privileges import validate_runtime

    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            identity, role = live_identity(connection)
            if role != RUNTIME or any(proof[key] != value for key, value in identity.items()):
                raise ValueError('Approved live target differs')
            validate_runtime(connection)
    finally:
        engine.dispose()


def approve(connection, database, system_identifier, archive_sha256, expected):
    from sqlalchemy import text
    from .transfer import archive_inventory

    connection.execute(text('SET TRANSACTION READ ONLY'))
    identity, role = live_identity(connection)
    if (role != identity['owner'] or identity['database'] != database
            or identity['system_identifier'] != system_identifier):
        raise ValueError('Restore owner, database or cluster differs')
    proof = dict(identity, mode='homologacao', archive_sha256=archive_sha256)
    validate_proof(proof, database, RESTORE_PORT)
    if archive_inventory(connection, expected) != expected:
        raise ValueError('Live restored inventory differs from authenticated snapshot')
    return proof


def check_proof_file():
    try:
        if os.name != 'nt' or len(sys.argv) != 3:
            raise ValueError('Windows provisioning required')
        proof = json.loads(Path(sys.argv[2]).read_text(encoding='utf-8-sig'))
        validate_proof(proof, proof['database'], proof['port'])
        return 0
    except Exception:
        print('DDN_RESTORE_PROOF_REFUSED', file=sys.stderr)
        return 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--approve-restore', action='store_true', required=True)
    parser.add_argument('--database', required=True)
    parser.add_argument('--system-identifier', required=True)
    parser.add_argument('--backup-directory', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    try:
        if os.name != 'nt' or not restored_database(args.database):
            raise ValueError('Synthetic Windows target required')
        from sqlalchemy import create_engine
        from sqlalchemy.engine import URL
        from .pg_environment import configure_process

        if input('Backup de origem exclusivamente sintética e aprovado? Escreva RESTAURO DDN: ') != 'RESTAURO DDN':
            raise ValueError('Synthetic provenance must be approved')
        digest = input('SHA-256 do backup aprovado por canal independente: ').strip().lower()
        expected = authenticate_archive(args.backup_directory, getpass.getpass('Senha de cifra do backup: '), digest)
        owner = input('Role owner existente da base DDN: ').strip()
        if not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}', owner) or owner in {RUNTIME, 'postgres'}:
            raise ValueError('Dedicated owner required')
        url = URL.create('postgresql+psycopg', username=owner, password=getpass.getpass('Senha do owner DDN: '),
                         host='127.0.0.1', port=RESTORE_PORT, database=args.database)
        configure_process(url)
        engine = create_engine(url, isolation_level='REPEATABLE READ')
        try:
            with engine.begin() as connection:
                proof = approve(connection, args.database, args.system_identifier, digest, expected)
        finally:
            engine.dispose()
        with args.output.open('x', encoding='utf-8') as stream:
            json.dump(proof, stream, indent=2)
        return 0
    except Exception:
        print('DDN_RESTORE_APPROVAL_REFUSED: rever backup cifrado, relatório, inventário, owner e cluster.', file=sys.stderr)
        return 1
