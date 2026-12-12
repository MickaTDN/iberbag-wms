from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from iberbag.windows_crl import crl_path, verify


def test_local_crl_validates_issuer_cdp_expiry_and_revocation():
    now = datetime.now(timezone.utc)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'DDN Test CA')])
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'ddn.invalid')])
    def certificate(name, public_key, serial):
        return (x509.CertificateBuilder().subject_name(name).issuer_name(issuer).public_key(public_key)
                .serial_number(serial).not_valid_before(now-timedelta(days=1)).not_valid_after(now+timedelta(days=5)))
    ca = certificate(issuer, ca_key.public_key(), 1).sign(ca_key, hashes.SHA256())
    path = '/pki/ddn.crl'
    point = x509.DistributionPoint([x509.UniformResourceIdentifier(f'http://127.0.0.1:8480{path}')], None, None, None)
    leaf = certificate(leaf_name, leaf_key.public_key(), 2).add_extension(
        x509.CRLDistributionPoints([point]), False).sign(ca_key, hashes.SHA256())
    builder = x509.CertificateRevocationListBuilder().issuer_name(issuer).last_update(now-timedelta(hours=1)).next_update(now+timedelta(hours=1))
    ca_pem = ca.public_bytes(serialization.Encoding.PEM)
    leaf_pem = leaf.public_bytes(serialization.Encoding.PEM)
    der = builder.sign(ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.DER)
    def pem_key(key):
        return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    verify(leaf_pem, ca_pem, der, path, server_key=pem_key(leaf_key), now=now)
    with pytest.raises(ValueError, match='distinct TLS leaf'):
        verify(leaf_pem, ca_pem, der, path, server_key=pem_key(ca_key), now=now)
    for invalid in ('//ddn.crl', '/../ca.key', '/ddn.crl?download', '/ddn.crl*'):
        assert not crl_path(invalid)
    with pytest.raises(ValueError, match='reference'):
        verify(leaf_pem, ca_pem, der, '/wrong.crl', now=now)
    with pytest.raises(ValueError, match='refused'):
        verify(leaf_pem, ca_pem, der, path, now=now+timedelta(hours=2))
    revoked = x509.RevokedCertificateBuilder().serial_number(2).revocation_date(now).build()
    revoked_der = builder.add_revoked_certificate(revoked).sign(ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.DER)
    with pytest.raises(ValueError, match='refused'):
        verify(leaf_pem, ca_pem, revoked_der, path, now=now)
