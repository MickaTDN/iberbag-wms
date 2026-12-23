"""Noninteractive service entry; credential read only by the virtual service identity."""
import argparse,base64,json,os,re,sys
from pathlib import Path

def configure(profile, encoded, restore_proof=None):
    from sqlalchemy.engine import URL
    from .windows_restore import DEFAULT_DATABASE, RUNTIME, validate_proof

    database = profile.get('database')
    deployment = profile.get('deployment', 'rehearsal')
    if deployment not in {'rehearsal', 'production-office'}:
        raise ValueError('Unknown DDN service profile')
    production = deployment == 'production-office'
    role = 'ddn_wms_prod_runtime' if production else RUNTIME
    if profile.get('user') != role:
        raise ValueError('Dedicated runtime required')
    if production:
        if (database != 'ddn_wms_producao' or restore_proof is not None
                or not re.fullmatch(r'[0-9]{1,20}', str(profile.get('system_identifier', '')))):
            raise ValueError('Dedicated production cluster required')
    elif database != DEFAULT_DATABASE or restore_proof is not None:
        validate_proof(restore_proof, database, profile.get('postgres'))
    ports=[profile[k] for k in ('postgres','http','https')]
    if any(type(p) is not int or not 1024<=p<=65535 or p in {5432,8000,55432,8765,8443,8480} for p in ports) or len(set(ports))!=3:
        raise ValueError('Dedicated ports required')
    if production and ports != [55434, 8101, 8448]:
        raise ValueError('Dedicated production ports required')
    if len(encoded)>16384:raise ValueError('Credential too large')
    password=base64.b64decode(encoded,validate=True).decode('utf-8')
    if not password or '\x00' in password:raise ValueError('Credential invalid')
    for name in list(os.environ):
        if name.upper().startswith(('PG','WMS_')):os.environ.pop(name)
    url = URL.create('postgresql+psycopg',username=role,password=password,host='127.0.0.1',
                     port=profile['postgres'],database=database)
    os.environ['WMS_DATABASE_URL'] = url.render_as_string(hide_password=False)
    os.environ['WMS_HTTP_PORT']=str(profile['http']);os.environ['WMS_COOKIE_SECURE']='1'
    os.environ['WMS_DEPLOYMENT_PROFILE'] = deployment
    return url

def check_production_target(url, system_identifier):
    from sqlalchemy import create_engine
    from .privileges import validate_runtime

    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            # The existing live identity helper reserves port 55433 for restores.
            from .windows_restore import postgres_identity
            actual = postgres_identity(connection)
            if (actual['connected_role'] != url.username or actual['database'] != url.database
                    or actual['address'] != '127.0.0.1' or actual['port'] != url.port
                    or actual['system_identifier'] != str(system_identifier)
                    or actual['version'] // 10000 != 17):
                raise ValueError('Production PostgreSQL identity differs')
            validate_runtime(connection)
    finally:
        engine.dispose()


def main():
    try:
        if os.name!='nt':raise ValueError('Windows service required')
        parser=argparse.ArgumentParser();parser.add_argument('--config',required=True);args=parser.parse_args()
        profile=json.loads(Path(args.config).read_text(encoding='utf-8-sig'))
        from .windows_credentials import read_secret
        from .windows_restore import DEFAULT_DATABASE, check_runtime_target
        production = profile.get('deployment') == 'production-office'
        if production:
            root = Path(os.environ['ProgramFiles']) / 'DDN WMS Producao'
            expected_secret = Path(os.environ['ProgramData']) / 'DDNWMS-Producao' / 'secrets' / 'runtime.dpapi'
            if (sys.getwindowsversion().build < 22000 or sys.getwindowsversion().product_type != 1
                    or Path(args.config) != root / 'DDN_WMS_SERVICE.json'
                    or Path(profile['secret']) != expected_secret):
                raise ValueError('Wrong production service host or path')
        secret = Path(profile['secret'])
        proof = (json.loads(read_secret(secret.with_name('restore.dpapi')))
                 if not production and profile.get('database') != DEFAULT_DATABASE else None)
        url = configure(profile,base64.b64encode(read_secret(secret, production=production)).decode('ascii'),proof)
        if proof is not None:
            from .pg_environment import configure_process
            configure_process(url)
            check_runtime_target(url, proof)
        if production:
            from .pg_environment import configure_process
            configure_process(url)
            check_production_target(url, profile['system_identifier'])
        sys.argv=[sys.argv[0],'serve']
        from .server import main as serve
        serve()
    except (Exception,SystemExit):
        print('DDN_WMS_START_REFUSED',file=sys.stderr)
        return 1
    return 0

if __name__=='__main__':raise SystemExit(main())
