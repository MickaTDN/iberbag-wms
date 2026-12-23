"""No real credentials or database; validate the service boundary before imports."""
import base64,os
import pytest
from iberbag.windows_service import configure
from scripts.audit_windows_components import audit


def profile():return dict(database='ddn_wms_ensaio_test',user='ddn_wms_runtime',postgres=55433,http=8100,https=8447)


def test_service_profile_clears_inherited_targets_and_keeps_credentials_out_of_arguments(monkeypatch):
    from sqlalchemy.engine import make_url
    original=dict(os.environ)
    monkeypatch.setenv('PGHOSTADDR','192.0.2.50');monkeypatch.setenv('WMS_DATABASE_URL','postgresql://fictional/production')
    try:
        configure(profile(),base64.b64encode(b'FICTITIOUS @ complex / value').decode())
        url=make_url(os.environ['WMS_DATABASE_URL'])
        assert url.host=='127.0.0.1' and url.database=='ddn_wms_ensaio_test' and url.port==55433
        assert url.password=='FICTITIOUS @ complex / value' and 'PGHOSTADDR' not in os.environ
        assert os.environ['WMS_COOKIE_SECURE']=='1' and os.environ['WMS_HTTP_PORT']=='8100'
    finally:os.environ.clear();os.environ.update(original)


@pytest.mark.parametrize('change',[{'database':'gva_test'},{'user':'postgres'},{'postgres':55432},{'https':8443},{'http':55433},{'postgres':True}])
def test_service_profile_rejects_other_targets(change):
    p=profile();p.update(change)
    with pytest.raises(ValueError):configure(p,base64.b64encode(b'FICTITIOUS').decode())


@pytest.mark.parametrize('encoded',['','invalid***','A'*16385,base64.b64encode(b'bad\0value').decode()])
def test_service_profile_refuses_missing_malformed_or_oversized_credential(encoded):
    with pytest.raises((ValueError,UnicodeError)):configure(profile(),encoded)


def test_windows_component_advisory_gate_refuses_every_applicable_issue():
    assert audit(lambda url:[])==set()
    with pytest.raises(ValueError):audit(lambda url:[{'ghsa_id':'GHSA-4f7c-pmjv-c25w'}])
    with pytest.raises(ValueError):audit(lambda url:[{'ghsa_id':'GHSA-UNREVIEWED'}])


def test_restore_profile_requires_sealed_proof_and_uses_exact_database():
    from iberbag.schema_revision import REVISION
    from sqlalchemy.engine import make_url

    database = 'ddn_wms_restore_pr43_test'
    settings = dict(profile(), database=database)
    proof = dict(mode='homologacao', database=database, port=55433, revision=REVISION,
                 owner='ddn_wms_owner', oid=1234, system_identifier='7123456789', archive_sha256='a'*64)
    encoded = base64.b64encode(b'fictional-runtime').decode()
    with pytest.raises(ValueError):
        configure(settings, encoded)
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv('WMS_DATABASE_URL', 'unrelated')
        url = configure(settings, encoded, proof)
        assert url.database == database and url.username == 'ddn_wms_runtime'
        assert make_url(os.environ['WMS_DATABASE_URL']).host == '127.0.0.1'
    for override in ({'database': 'ddn_wms_restore_pr44_test'}, {'owner': 'postgres'},
                     {'revision': 'ddn_0024'}, {'system_identifier': 'x'}, {'archive_sha256': ''}):
        with pytest.raises(ValueError):
            configure(settings, encoded, dict(proof, **override))
    with pytest.raises(ValueError):
        configure(dict(settings, database='production_test'), encoded, dict(proof, database='production_test'))


@pytest.mark.parametrize('modified', [
    {}, {'deployment': 'unknown'}, {'database': 'ddn_wms_ensaio_test'},
    {'user': 'ddn_wms_runtime'}, {'postgres': 55433}, {'system_identifier': None},
])
def test_production_service_profile_has_separate_target(monkeypatch, modified):
    from iberbag.windows_service import configure

    monkeypatch.setenv('WMS_DEPLOYMENT_PROFILE', 'rehearsal')
    profile = dict(deployment='production-office', system_identifier='123',
                   database='ddn_wms_producao', user='ddn_wms_prod_runtime',
                   postgres=55434, http=8101, https=8448)
    profile.update(modified)
    if modified:
        with pytest.raises(ValueError):
            configure(profile, 'ZmljdGl0aW91cw==')
    else:
        url = configure(profile, 'ZmljdGl0aW91cw==')
        assert (url.username, url.host, url.port, url.database) == (
            'ddn_wms_prod_runtime', '127.0.0.1', 55434, 'ddn_wms_producao')
        assert os.environ['WMS_DEPLOYMENT_PROFILE'] == 'production-office'
        with pytest.raises(ValueError):
            configure(profile, 'ZmljdGl0aW91cw==', {})
