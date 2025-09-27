#!/usr/bin/env python3
"""
async_client.py

Client that performs the challenge-response handshake and then sends length-prefixed messages.
"""

import asyncio
import hmac
import hashlib
import argparse
import secrets

# MUST match server secret
SHARED_SECRET = b"replace-with-strong-secret"

async def send_messages(host, port, messages, use_tls=False):
    ssl = None
    if use_tls:
        import ssl as sslmod
        ssl = sslmod.create_default_context()

    reader, writer = await asyncio.open_connection(host=host, port=port, ssl=ssl)

    try:
        # receive nonce
        nonce = await reader.readexactly(16)  # must match server's AUTH_NONCE_BYTES
        # compute hmac
        hm = hmac.new(SHARED_SECRET, nonce, hashlib.sha256).digest()
        # send hmac
        writer.write(hm)
        await writer.drain()

        # read 1 byte result
        res = await reader.readexactly(1)
        if res != b"\x01":
            print("Auth failed")
            writer.close()
            await writer.wait_closed()
            return
        print("Auth OK")

        # send messages
        for m in messages:
            payload = m.encode("utf-8")
            header = len(payload).to_bytes(4, "big")
            writer.write(header + payload)
            await writer.drain()
            print("Sent message:", m)
            # optionally read ack if server sends them
            # try:
            #     ack_hdr = await asyncio.wait_for(reader.readexactly(4), timeout=2.0)
            #     ack_len = int.from_bytes(ack_hdr, "big")
            #     ack = await reader.readexactly(ack_len)
            #     print("Received ack:", ack.decode())
            # except Exception:
            #     pass

    finally:
        writer.close()
        await writer.wait_closed()

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8888, type=int)
    parser.add_argument("messages", nargs="*", help="Messages to send")
    parser.add_argument("--tls", action="store_true", help="Use TLS")
    args = parser.parse_args()

    if not args.messages:
        args.messages = ["Hello world", "This is a second message"]

    asyncio.run(send_messages(args.host, args.port, args.messages, use_tls=args.tls))
