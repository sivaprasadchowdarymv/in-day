"""
One-time: create a signing key for the In-Day APK so app updates install over the old version.

    pip install cryptography
    python tools/make_keystore.py

Then add the three printed values as GitHub secrets. Keep keystore.p12 somewhere safe and
NEVER commit it (it's in .gitignore). If you lose it, you'll need to uninstall the app to update.
"""
import base64
import datetime
import getpass
import secrets

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

alias = "inday"
pw = getpass.getpass("Keystore password (Enter = generate one): ") or secrets.token_urlsafe(18)
key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "In-Day"),
                  x509.NameAttribute(NameOID.COUNTRY_NAME, "IN")])
now = datetime.datetime.now(datetime.timezone.utc)
cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=365 * 30))
        .sign(key, hashes.SHA256()))
p12 = pkcs12.serialize_key_and_certificates(
    alias.encode(), key, cert, None,
    serialization.BestAvailableEncryption(pw.encode()))
with open("keystore.p12", "wb") as f:
    f.write(p12)

print("\nSaved keystore.p12. Back it up and don't commit it.\n")
print("Add these GitHub secrets (Settings → Secrets and variables → Actions):\n")
print("ANDROID_KEY_ALIAS =", alias)
print("ANDROID_KEYSTORE_PASSWORD =", pw)
print("ANDROID_KEYSTORE_B64 = (the long text below, all on one line)\n")
print(base64.b64encode(p12).decode())
