"""Run with python -m tools.validation.fake_core --core-version VERSION [client.json]."""

import argparse
import asyncio
import os
import secrets
import socket
import time
from pathlib import Path

from doom_eap.runtime import native_discovery as discovery
from doom_eap.runtime import native_tcp as tcp
from doom_eap.runtime import sentinel_protocol_generated as codec


async def authenticate(reader, writer, data, version, scope):
    offer = await tcp.receive(reader, 1, tcp.CHALLENGE.size)
    tcp.verify(offer, tcp.challenge(data, offer[-32:]))
    key = bytes.fromhex(data["key"])
    raw = tcp.CORE.pack(secrets.token_bytes(32), bytes.fromhex(data["namespace"]),
                        bytes.fromhex(data["control_sha256"]), version, bytes.fromhex(data["core_build_id"]),
                        scope["pid"], scope["process_created"], scope["instance_id"], scope["generation"])
    transcript = tcp.PREFIX + offer + raw
    core = tcp.proof(key, b"core", transcript)
    writer.write(tcp.packet(2, raw + core))
    await writer.drain()
    run, connection, bridge = tcp.GRANT.unpack(await tcp.receive(reader, 3, tcp.GRANT.size))
    tcp.verify(run, bytes.fromhex(data["run_id"]))
    tcp.verify(bridge, tcp.proof(key, b"bridge", transcript, core, connection))
    writer.write(tcp.packet(4, tcp.proof(key, b"finish", transcript, core, bridge, connection)))
    await writer.drain()


async def hello(reader, writer, scope):
    first = await reader.readexactly(1)
    raw = first + await asyncio.wait_for(reader.readexactly(31), 1)
    correlation = codec.decode("wire_header_2", raw)["correlation_id"]
    if raw != tcp.v2_header(tcp.HELLO, correlation, 0):
        raise ValueError("Expected HELLO")
    limits = codec.SCHEMA["retention"]
    result = dict(scope=scope, supported=[], max_frame=tcp.MAX_FRAME,
                  execution_slots=limits["execution_slots"], full_result_ms=limits["full_result_ms"],
                  identity_capacity=limits["identity_records"])
    body = codec.encode("hello_result", result)
    writer.write(tcp.v2_header(tcp.HELLO, correlation, len(body), flags=1) + body)
    await writer.drain()


async def connect(path, version, scope):
    data = discovery.read_client(path)
    reader, writer = await asyncio.wait_for(asyncio.open_connection(tcp.HOST, data["port"], family=socket.AF_INET), .5)
    try:
        writer.get_extra_info("socket").setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        await asyncio.wait_for(authenticate(reader, writer, data, version, scope), 2)
        await asyncio.wait_for(hello(reader, writer, scope), 5)
    finally:
        writer.close()
        await writer.wait_closed()


async def run(path, version):
    scope = dict(pid=os.getpid(), process_created=time.time_ns() // 100 + 116444736000000000,
                 instance_id=secrets.token_bytes(16), generation=0)
    delay = .25
    for attempt in range(6):
        try:
            return await connect(path, version, scope)
        except (OSError, EOFError, asyncio.TimeoutError):
            if attempt == 5:
                raise
            await asyncio.sleep(delay)
            delay = min(2, delay * 2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Answer one Sentinel HELLO on an isolated test run")
    parser.add_argument("client", type=Path, nargs="?")
    parser.add_argument("--proton-compat-data-dir")
    parser.add_argument("--core-version", required=True)
    args = parser.parse_args()
    try:
        path = args.client.absolute() if args.client else discovery.client_path(vars(args))
        asyncio.run(run(path, discovery.version_bytes(args.core_version)))
    except (OSError, EOFError, ValueError, TypeError, asyncio.TimeoutError) as error:
        parser.exit(1, f"Connection failed ({type(error).__name__})\n")
    print("AUTH_FINISH + HELLO_RESULT OK")
