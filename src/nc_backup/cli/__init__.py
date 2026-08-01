"""The `nbctl` client CLI and the local CA/PKI tooling.

The CLI owns all certificate generation: `nbctl pki init` bootstraps the CA +
server cert + the three fixed client certs (admin, gateway, metrics) into the default
locations. The backup server only ever *consumes* the resulting cert/key/CA
files — it holds no CA key and issues nothing.
"""

from .client import main

__all__ = ["main"]
