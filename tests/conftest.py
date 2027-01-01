"""Each run gets a fresh SQLite file or an isolated PostgreSQL schema."""
import os
import tempfile
import uuid
import sys
from pathlib import Path
import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

# Native NTFS/Win32 tests are collected only by the Windows job, where sanitized
# evidence explicitly requires their execution. Never skip PostgreSQL coverage.
def pytest_ignore_collect(collection_path, config):
    return os.name != 'nt' and collection_path == Path(__file__).parent / 'windows'

os.environ['WMS_COOKIE_SECURE'] = '0'
_test_url = os.environ.get('WMS_TEST_POSTGRES_URL')
_admin = None
_schema = None
if _test_url:
    url = make_url(_test_url)
    if url.drivername != 'postgresql+psycopg' or not url.database.endswith('_test'):
        raise RuntimeError('Use uma base PostgreSQL descartável com nome terminado em _test.')
    _schema = 'test_' + uuid.uuid4().hex
    _admin = create_engine(url)
    with _admin.begin() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA {_schema}')
    url = url.update_query_dict({'options': f'-csearch_path={_schema}'})
    os.environ['WMS_DATABASE_URL'] = url.render_as_string(hide_password=False)
else:
    os.environ['WMS_DATABASE_URL'] = 'sqlite:///' + str(Path(tempfile.mkdtemp()) / 'tests.db')

from iberbag.migrations import prepare_database
prepare_database()

@pytest.fixture(scope='session', autouse=True)
def cleanup_database():
    yield
    from iberbag.database import engine
    engine.dispose()
    if _admin:
        with _admin.begin() as conn:
            conn.exec_driver_sql(f'DROP SCHEMA {_schema} CASCADE')
        _admin.dispose()


def login_data(client, data):
    import re
    token = re.search('name="login_csrf" value="([^"]+)"', client.get('/login').text)[1]
    return dict(data, login_csrf=token)

import secrets
BACKUP_PASSWORD = secrets.token_urlsafe(32)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Expose safe failure locations through the Checks API, without fixture values."""
    outcome = yield
    report = outcome.get_result()
    if os.environ.get('GITHUB_ACTIONS') == 'true' and report.failed and call.excinfo:
        kind = call.excinfo.typename
        # Only our fixed permission errors are useful here; never echo general
        # tracebacks, credentials, HTTP bodies or parametrized fixture values.
        detail = str(call.excinfo.value)
        if not detail.startswith(('ACL Windows privada', 'Pasta privada', 'Ficheiro de backup')):
            detail = kind
        message = (item.name.split('[')[0] + ': ' + detail).replace('%', '%25').replace('\n', '%0A').replace('\r', '%0D')
        print(f'\n::error file={item.location[0]},line={item.location[1]+1}::{message}',
              file=sys.__stdout__ or sys.stdout,flush=True)


def confirm_reviewed_receipt(db, actor, receipt_id, version, choices=None, **options):
    """Submit the advertised plan during existing domain workflow tests."""
    from iberbag import commercial, receiving
    from iberbag.database import Receipt

    receipt = db.get(Receipt, receipt_id)
    if receiving.office_only(db) and receipt and receipt.status == 'draft':
        try:
            plan = commercial.incoming_plan(db, receipt_id, choices)
        except receiving.ReceivingError:
            pass  # The command must report the original authorization or plan error.
        else:
            if all(not row.get('choices') for row in plan):
                options['preview_digest'] = commercial.reviewed_plan_digest(plan)
    return receiving.confirm_receipt(db, actor, receipt_id, version, choices, **options)


def confirm_reviewed_preparation(db, actor, ident):
    """Submit the reviewed selection in the existing commercial fixtures."""
    from iberbag import dispatching
    from iberbag.database import DispatchOrder
    order = db.get(DispatchOrder, ident)
    digest = dispatching.preparation_digest(db,order) if order else None
    return dispatching.confirm_preparation(db,actor,ident,preview_digest=digest)
