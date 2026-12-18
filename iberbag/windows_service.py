"""Noninteractive service entry; credential read only by the virtual service identity."""
import argparse,base64,json,os,sys
from pathlib import Path

def configure(profile, encoded, restore_proof=None):
    from sqlalchemy.engine import URL
    from .windows_restore import DEFAULT_DATABASE, RUNTIME, validate_proof

    database = profile.get('database')
    if profile.get('user') != RUNTIME:
        raise ValueError('Dedicated runtime required')
    if database != DEFAULT_DATABASE or restore_proof is not None:
        validate_proof(restore_proof, database, profile.get('postgres'))
    ports=[profile[k] for k in ('postgres','http','https')]
    if any(type(p) is not int or not 1024<=p<=65535 or p in {5432,8000,55432,8765,8443,8480} for p in ports) or len(set(ports))!=3:
        raise ValueError('Dedicated ports required')
    if len(encoded)>16384:raise ValueError('Credential too large')
    password=base64.b64decode(encoded,validate=True).decode('utf-8')
    if not password or '\x00' in password:raise ValueError('Credential invalid')
    for name in list(os.environ):
        if name.upper().startswith(('PG','WMS_')):os.environ.pop(name)
    url = URL.create('postgresql+psycopg',username=RUNTIME,password=password,host='127.0.0.1',
                     port=profile['postgres'],database=database)
    os.environ['WMS_DATABASE_URL'] = url.render_as_string(hide_password=False)
    os.environ['WMS_HTTP_PORT']=str(profile['http']);os.environ['WMS_COOKIE_SECURE']='1'
    return url

def main():
    try:
        if os.name!='nt':raise ValueError('Windows service required')
        parser=argparse.ArgumentParser();parser.add_argument('--config',required=True);args=parser.parse_args()
        profile=json.loads(Path(args.config).read_text(encoding='utf-8-sig'))
        from .windows_credentials import read_secret
        from .windows_restore import DEFAULT_DATABASE, check_runtime_target
        secret = Path(profile['secret'])
        proof = (json.loads(read_secret(secret.with_name('restore.dpapi')))
                 if profile.get('database') != DEFAULT_DATABASE else None)
        url = configure(profile,base64.b64encode(read_secret(secret)).decode('ascii'),proof)
        if proof is not None:
            from .pg_environment import configure_process
            configure_process(url)
            check_runtime_target(url, proof)
        sys.argv=[sys.argv[0],'serve']
        from .server import main as serve
        serve()
    except (Exception,SystemExit):
        print('DDN_WMS_START_REFUSED',file=sys.stderr)
        return 1
    return 0

if __name__=='__main__':raise SystemExit(main())
