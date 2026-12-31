"""Local test PKI only. Never use these generated certificates for deployment."""

import hashlib
import os
from pathlib import Path
import ssl
import subprocess

NODES = ("gateway-alice", "gateway-carol", "gateway-unknown")


class TLSFixtures:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Separate-process demos share a directory; serialize certificate creation.
        with (self.directory / '.lock').open('a+b') as lock:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX)
            self._ensure()
        self.fingerprints = {
            node: hashlib.sha256(ssl.PEM_cert_to_DER_cert(
                (self.directory / f'{node}.pem').read_text())).hexdigest()
            for node in NODES
        }

    def _run(self, *args):
        subprocess.run(['openssl', *args], cwd=self.directory, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def _ensure(self):
        if not (self.directory / 'ca.pem').exists():
            self._run('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-sha256',
                      '-keyout', 'ca.key', '-out', 'ca.pem', '-days', '7',
                      '-subj', '/CN=OPA PoC Test CA')
        ext = self.directory / 'extensions.cnf'
        ext.write_text('subjectAltName=DNS:localhost,IP:127.0.0.1\n'
                       'extendedKeyUsage=serverAuth,clientAuth\n'
                       'keyUsage=digitalSignature,keyEncipherment\n')
        for node in NODES:
            if (self.directory / f'{node}.pem').exists():
                continue
            self._run('req', '-newkey', 'rsa:2048', '-nodes', '-keyout', f'{node}.key',
                      '-out', f'{node}.csr', '-subj', f'/CN={node}')
            self._run('x509', '-req', '-in', f'{node}.csr', '-CA', 'ca.pem',
                      '-CAkey', 'ca.key', '-CAcreateserial', '-out', f'{node}.pem',
                      '-days', '7', '-sha256', '-extfile', ext.name)
        for key in self.directory.glob('*.key'):
            os.chmod(key, 0o600)

    def contexts(self, node):
        ca = str(self.directory / 'ca.pem')
        cert, key = str(self.directory / f'{node}.pem'), str(self.directory / f'{node}.key')
        client = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca)
        client.load_cert_chain(cert, key)
        server = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=ca)
        server.verify_mode = ssl.CERT_REQUIRED
        server.load_cert_chain(cert, key)
        return client, server
