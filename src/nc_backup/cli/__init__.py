"""The `nbctl` client CLI and the local CA/PKI tooling.

The CLI owns all certificate generation: `nbctl pki init` bootstraps the CA +
server/admin/ui-user certs into the default locations, and `nbctl pki issue`
mints additional client certs from the local CA. The backup server only ever
*consumes* the resulting cert/key/CA files — it holds no CA key and issues
nothing.
"""

from .client import main

__all__ = ["main"]
