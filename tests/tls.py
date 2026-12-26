# SPDX-License-Identifier: MIT
"""A store's server that speaks TLS with a certificate that the cloud does not trust, as one
whose certificate the deployment got wrong: issued by another authority than the one that the
cloud trusts (docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)."""

import asyncio
import contextlib
import datetime
import ipaddress
import ssl
from collections.abc import AsyncIterator
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

LOOPBACK = "127.0.0.1"
# PostgreSQL's SSLRequest: its length, then its code, each an Int32 (PostgreSQL 18, Frontend/
# Backend Protocol, Message Formats, SSLRequest, read 2026-12-26).
SSL_REQUEST = (8).to_bytes(4) + (80877103).to_bytes(4)
# A certificate's validity, either side of now.
VALIDITY = datetime.timedelta(hours=1)


def authority(directory: Path, name: str) -> tuple[Path, Path]:
    """The files of a certificate for ``LOOPBACK`` that is its own authority, named ``name``,
    and of its key, in ``directory``."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - VALIDITY)
        .not_valid_after(now + VALIDITY)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(LOOPBACK))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    certificate_file = directory / f"{name}.crt"
    key_file = directory / f"{name}.key"
    certificate_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return certificate_file, key_file


@contextlib.asynccontextmanager
async def serving(certificate: tuple[Path, Path], *, postgres: bool) -> AsyncIterator[int]:
    """The port of ``LOOPBACK`` where a server speaks TLS with ``certificate``, its file and
    its key's: at once, as Redis does, or once PostgreSQL's SSLRequest has asked for it, if
    ``postgres``. It serves nothing else: the client gives up in the handshake."""
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(*certificate)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # The loop's start_tls, not the writer's, which keeps what the loop's returns: None if
        # the connection closes in the handshake with no error, as the server's own close does
        # to a client that has not closed yet, which breaks the writer, its deallocator
        # included (Python 3.14, asyncio/base_events.py and asyncio/streams.py, start_tls).
        transport = writer.transport
        try:
            with contextlib.suppress(Exception):
                if postgres:
                    assert await reader.readexactly(len(SSL_REQUEST)) == SSL_REQUEST
                    writer.write(b"S")
                    await writer.drain()
                    await asyncio.get_running_loop().start_tls(
                        transport, transport.get_protocol(), context, server_side=True
                    )
                await reader.read()
        finally:
            transport.close()

    server = await asyncio.start_server(handle, LOOPBACK, 0, ssl=None if postgres else context)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        server.close_clients()
        await server.wait_closed()
