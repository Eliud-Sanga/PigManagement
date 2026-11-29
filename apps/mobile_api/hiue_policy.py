"""Bounded, independently trusted, read-only release policy. No DB or signing key."""
import base64
import binascii
import hashlib
import json
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlsplit

MAX = 250 * 1024 * 1024
MAX_POLICY = 196608
PACKAGE = 'com.eliud.business_management_app'
HEX = re.compile(r'[0-9a-f]{64}\Z')
NUM = re.compile(r'[1-9][0-9]{0,18}\Z')
HOST = re.compile(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?\Z')

class PolicyError(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise PolicyError(message)


def positive(value, limit=(1 << 63) - 1):
    require(type(value) is int or (isinstance(value, str) and NUM.fullmatch(value)), 'invalid_integer')
    value = int(value)
    require(0 < value <= limit, 'invalid_integer')
    return value


def https_host(value):
    require(isinstance(value, str) and 0 < len(value) <= 2048 and value.startswith("https://") and all(33 <= ord(c) <= 126 for c in value) and '\\' not in value, 'invalid_url')
    try:
        u = urlsplit(value)
        require(u.scheme == 'https' and u.hostname and u.username is None and u.password is None and not u.fragment and '#' not in value and u.port in (None, 443) and HOST.fullmatch(u.hostname), 'invalid_url')
        return u.hostname
    except ValueError as exc:
        raise PolicyError('invalid_url') from exc


def decode(value, limit):
    require(isinstance(value, str) and 0 < len(value) <= 4 * ((limit + 2) // 3), 'invalid_base64')
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise PolicyError('invalid_base64') from exc
    require(0 < len(data) <= limit and base64.b64encode(data).decode('ascii') == value, 'invalid_base64')
    return data


def no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, 'duplicate_json_key')
        result[key] = value
    return result


def public_key(der, fingerprint):
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    require(isinstance(der, bytes) and 0 < len(der) <= 4096 and isinstance(fingerprint, str) and HEX.fullmatch(fingerprint) and hashlib.sha256(der).hexdigest() == fingerprint, 'key_fingerprint_mismatch')
    try:
        key = serialization.load_der_public_key(der)
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise PolicyError('invalid_public_key') from exc
    require(isinstance(key, rsa.RSAPublicKey) and 3072 <= key.key_size <= 8192, 'invalid_public_key')
    require(key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo) == der, 'noncanonical_public_key')
    return key


@dataclass(frozen=True)
class Plan:
    base: int
    target: int
    base_hash: str
    target_hash: str
    patch_hash: str
    full_bytes: int
    patch_bytes: int
    url: str
    expires: int
    manifest_b64: str
    signature_b64: str

    def envelope(self):
        return {'manifestBase64': self.manifest_b64, 'signatureBase64': self.signature_b64}


def verify_envelope(envelope, key, hosts, package=PACKAGE):
    from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    require(isinstance(envelope, dict) and set(envelope) == {'manifestBase64', 'signatureBase64'}, 'invalid_envelope')
    manifest = decode(envelope['manifestBase64'], 8192)
    sig = decode(envelope['signatureBase64'], 1024)
    try:
        key.verify(sig, manifest, padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, ValueError, UnsupportedAlgorithm) as exc:
        raise PolicyError('invalid_signature') from exc
    require(all(c == 10 or 32 <= c <= 126 for c in manifest), 'invalid_manifest')
    f = manifest.decode('ascii').split('\n')
    require(len(f) == 12 and f[0] == 'HOMEDELTA-MANIFEST-1' and f[1] == package and f[-1] == '', 'invalid_manifest')
    require(all(HEX.fullmatch(x) for x in f[4:7]), 'invalid_digest')
    base, target, full, patch, expires = (positive(f[i]) for i in (2,3,7,8,10))
    require(base < target and full <= MAX and patch <= MAX and patch * 10 < full * 7, 'invalid_delta_size_or_version')
    require(https_host(f[9]) in hosts, 'unapproved_patch_host')
    return Plan(base, target, *f[4:7], full, patch, f[9], expires, envelope['manifestBase64'], envelope['signatureBase64'])


@lru_cache(maxsize=4)
def load_policy(raw, der_b64, fingerprint, host_list, package=PACKAGE):
    require(isinstance(raw, str) and 0 < len(raw) <= MAX_POLICY, 'invalid_policy_size')
    require(isinstance(host_list, str) and 0 < len(host_list) <= 2048, 'invalid_hosts')
    hosts = frozenset(x.strip().lower() for x in host_list.split(','))
    require(0 < len(hosts) <= 16 and all(HOST.fullmatch(h) for h in hosts), 'invalid_hosts')
    key = public_key(decode(der_b64, 4096), fingerprint)
    try:
        config = json.loads(raw, object_pairs_hook=no_duplicates)
    except (ValueError, RecursionError) as exc:
        raise PolicyError('invalid_policy_json') from exc
    require(isinstance(config, dict) and set(config) == {'schema', 'deltas'} and type(config['schema']) is int and config['schema'] == 1, 'invalid_policy_schema')
    entries = config['deltas']
    require(isinstance(entries, list) and 0 < len(entries) <= 16, 'invalid_delta_inventory')
    plans = tuple(verify_envelope(e, key, hosts, package) for e in entries)
    require(len({p.base for p in plans}) == len(plans), 'duplicate_base_version')
    return plans


def evaluate(*, enabled, raw, der_b64, fingerprint, hosts, target, target_hash, full_bytes, now=None, package=PACKAGE):
    """Return sanitized status and eligible plans; failure never disables the APK path."""
    if enabled != '1':
        return 'disabled', ()
    try:
        full = positive(full_bytes, MAX)
        plans = load_policy(raw, der_b64, fingerprint, hosts, package)
        require(all(p.target == target and p.target_hash == target_hash and p.full_bytes == full for p in plans), 'release_mismatch')
    except (PolicyError, ImportError, TypeError, ValueError, OverflowError):
        return 'invalid_configuration', ()
    current = int(time.time()) if now is None else now
    valid = tuple(p for p in plans if current < p.expires <= current + 7 * 86400 and current > 0)
    return ('ready' if valid else 'no_active_delta'), valid


def requested_base(query):
    values = query.getlist('installedVersionCode')
    channels = query.getlist('channel')
    if len(values) != 1 or channels not in ([], ['apk']):
        return None
    try:
        return positive(values[0], 2147483647)
    except PolicyError:
        return None
