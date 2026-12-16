import hashlib

from nc_backup.auth import passwords


def test_verify_plaintext_and_pbkdf2():
    assert passwords.verify_password("pw", "pw")
    assert not passwords.verify_password("nope", "pw")
    salt, iters = b"salt1234", 1000
    dk = hashlib.pbkdf2_hmac("sha256", b"secret", salt, iters).hex()
    stored = f"pbkdf2_sha256${iters}${salt.hex()}${dk}"
    assert passwords.verify_password("secret", stored)
    assert not passwords.verify_password("wrong", stored)


def test_verify_non_ascii_plaintext_does_not_crash():
    # A non-ASCII supplied password must yield a clean False (not a TypeError
    # from comparing str with hmac.compare_digest) on the plaintext fallback.
    assert not passwords.verify_password("naïve", "pw")
    assert passwords.verify_password("naïve", "naïve")


def test_hash_roundtrip():
    h = passwords.hash_password("s3cret")
    assert passwords.is_hashed(h) and not passwords.is_hashed("s3cret")
    assert passwords.verify_password("s3cret", h)
    assert not passwords.verify_password("wrong", h)
    # a fresh salt each call → different hashes, both valid
    assert passwords.hash_password("s3cret") != h
