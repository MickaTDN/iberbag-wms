"""Validate the public inputs for the optional loopback-only Caddy CRL."""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import re
import sys


def crl_path(value):
    return isinstance(value, str) and re.fullmatch(r'/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.crl', value) is not None


def verify(certificate, issuer, der, path, *, server_key=None, now=None):
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat, load_pem_private_key

    if not crl_path(path) or not 1 <= len(der) <= 1024 * 1024:
        raise ValueError('Invalid local CRL path or size')
    leaf = x509.load_pem_x509_certificate(certificate)
    ca = x509.load_pem_x509_certificate(issuer)
    leaf.verify_directly_issued_by(ca)
    def public_key(cert_or_key):
        return cert_or_key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    if public_key(leaf) == public_key(ca) or (
        server_key is not None and public_key(load_pem_private_key(server_key, password=None)) != public_key(leaf)
    ):
        raise ValueError('Server key does not identify a distinct TLS leaf')
    points = leaf.extensions.get_extension_for_class(x509.CRLDistributionPoints).value
    uris = {name.value for point in points for name in (point.full_name or ())
            if isinstance(name, x509.UniformResourceIdentifier)}
    if f'http://127.0.0.1:8480{path}' not in uris:
        raise ValueError('Certificate does not reference the chosen local CRL')
    crl = x509.load_der_x509_crl(der)
    now = now or datetime.now(timezone.utc)
    if (crl.issuer != ca.subject or not crl.is_signature_valid(ca.public_key())
            or crl.next_update_utc is None or not crl.last_update_utc <= now < crl.next_update_utc
            or not leaf.not_valid_before_utc <= now < leaf.not_valid_after_utc
            or crl.get_revoked_certificate_by_serial_number(leaf.serial_number) is not None):
        raise ValueError('CRL or server certificate refused')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check-crl', action='store_true', required=True)
    parser.add_argument('--tls-directory', required=True, type=Path)
    parser.add_argument('--path', required=True)
    args = parser.parse_args()
    leaf = args.tls_directory / 'server.crt'
    ca = args.tls_directory / 'issuer.crt'
    crl = args.tls_directory / 'public-crl' / 'ddn.crl'
    try:
        verify(leaf.read_bytes(), ca.read_bytes(), crl.read_bytes(), args.path,
               server_key=(args.tls_directory / 'server.key').read_bytes())
    except Exception:
        print('DDN_CRL_REFUSED: rever certificado DDN, emissor, CDP e CRL DER em vigor.', file=sys.stderr)
        return 1
    return 0
