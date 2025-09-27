#!/usr/bin/env python3
"""
async_listener.py

Asyncio TCP listener using length-prefixed binary protocol with HMAC-SHA256 challenge-response auth.

Protocol:
1. Client connects.
2. Server sends 16-byte random nonce (challenge).
3. Client responds with 32-byte HMAC-SHA256(nonce || shared_secret). (raw bytes)
4. If valid, server sends a single byte 0x01 (OK). If invalid, server sends 0x00 then closes.
5. After successful auth, client may send zero or more messages:
   Each message: 4-byte big-endian unsigned length (N) followed by N bytes of payload.
   Server will store a JSONL entry for each message.

Security & robustness:
- Per-IP token-bucket rate limiting.
- Max message size enforced.
- Connection timeouts and per-connection idle timeout.
- Optional TLS using certfile/keyfile.
- Graceful shutdown on signals.
"""

import asyncio
import argparse
import logging
import logging.handlers
import json
from datetime import datetime, timezone
import hmac
import hashlib
import secrets
import base64
import signal
from typing import Dict, Tuple

# ---------------------------
# Configuration
# ---------------------------
HOST = "0.0.0.0"
PORT = 8888
MAX_MSG_BYTES = 4 * 1024 * 1024  # 4 MiB max message size
AUTH_NONCE_BYTES = 16
AUTH_OK_BYTE = b"\x01"
AUTH_FAIL_BYTE = b"\x00"
CONNECTION_IDLE_TIMEOUT = 120  # seconds of no activity -> close
LOG_JSONL = "collected_data.jsonl"
LOG_ROTATING = "listener.log"
RATE_LIMIT_TOKENS = 8         # tokens per IP
RATE_LIMIT_REFILL_SEC = 10.0  # refill period in seconds
RATE_LIMIT_BURST = 12         # max tokens

# Shared secret for the challenge response.
# In production this should come from env or a secrets manager.
SHARED_SECRET = b"replace-with-strong-secret"  # MUST be bytes

# ---------------------------
# Logging
# ---------------------------
logger = logging.getLogger("async_listener")
logger.setLevel(logging.INFO)
fmt = logging.Formatter("%(asctime)s %(levelname)s: %(message)s")
sh = logging.StreamHandler()
sh.setFormatter(fmt)
logger.addHandler(sh)
rh = logging.handlers.RotatingFileHandler(LOG_ROTATING, maxBytes=5_000_000, backupCount=3)
rh.setFormatter(fmt)
logger.addHandler(rh)

# ---------------------------
# Rate limiter (token bucket) per IP
# ---------------------------
class TokenBucket:
    def __init__(self, tokens: float, capacity: float, refill_time: float):
        self.tokens = tokens
        self.capacity = capacity
        self.refill_time = refill_time
        self.last = asyncio.get_event_loop().time()

    def consume(self, amount: float) -> bool:
        now = asyncio.get_event_loop().time()
        elapsed = now - self.last
        # refill
        refill_amount = (elapsed / self.refill_time) * self.capacity
        if refill_amount > 0:
            self.tokens = min(self.capacity, self.tokens + refill_amount)
            self.last = now
        if self.tokens >= amount:
            self.tokens -= amount
            return True
        return False

rate_table: Dict[str, TokenBucket] = {}
rate_table_lock = asyncio.Lock()

async def allow_ip(addr: str, cost: float = 1.0) -> bool:
    async with rate_table_lock:
        tb = rate_table.get(addr)
        if tb is None:
            tb = TokenBucket(tokens=RATE_LIMIT_TOKENS, capacity=RATE_LIMIT_BURST, refill_time=RATE_LIMIT_REFILL_SEC)
            rate_table[addr] = tb
        return tb.consume(cost)

# ---------------------------
# JSONL writer (offload to thread)
# ---------------------------
async def write_jsonl(entry: dict):
    line = json.dumps(entry, ensure_ascii=False)
    # write in thread to avoid blocking event loop
    await asyncio.to_thread(_sync_write_line, line)

def _sync_write_line(line: str):
    with open(LOG_JSONL, "a", encoding="utf-8") as f:
        f.write(line + "\n")
        f.flush()

# ---------------------------
# Auth functions
# ---------------------------
def compute_hmac(nonce: bytes, secret: bytes) -> bytes:
    # HMAC-SHA256 over nonce || secret (concatenation)
    hm = hmac.new(secret, nonce, hashlib.sha256)
    return hm.digest()

# ---------------------------
# Connection handler
# ---------------------------
async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, args):
    peer = writer.get_extra_info("peername")
    ip = peer[0] if peer else "unknown"
    port = peer[1] if peer else 0
    logger.info("Incoming connection from %s:%d", ip, port)

    # rate limit initial connection (cost 1)
    allowed = await allow_ip(ip, cost=1.0)
    if not allowed:
        logger.warning("Rate limit: dropping connection from %s", ip)
        writer.close()
        await writer.wait_closed()
        return

    try:
        # Step 1: send nonce (challenge)
        nonce = secrets.token_bytes(AUTH_NONCE_BYTES)
        writer.write(nonce)
        await writer.drain()

        # Step 2: read HMAC (32 bytes expected)
        try:
            expected_hmac_len = hashlib.sha256().digest_size
            resp = await asyncio.wait_for(reader.readexactly(expected_hmac_len), timeout=10.0)
        except asyncio.IncompleteReadError:
            logger.warning("Auth: incomplete HMAC from %s", ip)
            writer.write(AUTH_FAIL_BYTE)
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            return
        except asyncio.TimeoutError:
            logger.warning("Auth: timeout waiting HMAC from %s", ip)
            writer.write(AUTH_FAIL_BYTE)
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            return

        # verify
        expected = compute_hmac(nonce, SHARED_SECRET)
        if not hmac.compare_digest(resp, expected):
            logger.warning("Auth failure from %s", ip)
            try:
                writer.write(AUTH_FAIL_BYTE)
                await writer.drain()
            except Exception:
                pass
            writer.close()
            await writer.wait_closed()
            return

        # success
        writer.write(AUTH_OK_BYTE)
        await writer.drain()
        logger.info("Auth success for %s", ip)

        # main read loop: length-prefixed messages
        while True:
            # enforce per-message rate limit (cost 1)
            allowed = await allow_ip(ip, cost=1.0)
            if not allowed:
                logger.warning("Rate limit exceeded for %s; closing", ip)
                break

            # read 4-byte length prefix
            try:
                header = await asyncio.wait_for(reader.readexactly(4), timeout=CONNECTION_IDLE_TIMEOUT)
            except asyncio.IncompleteReadError:
                logger.info("Client %s disconnected", ip)
                break
            except asyncio.TimeoutError:
                logger.info("Idle timeout for %s", ip)
                break

            msg_len = int.from_bytes(header, "big")
            if msg_len <= 0 or msg_len > MAX_MSG_BYTES:
                logger.warning("Invalid message length %d from %s", msg_len, ip)
                break

            # read payload
            try:
                payload = await asyncio.wait_for(reader.readexactly(msg_len), timeout=CONNECTION_IDLE_TIMEOUT)
            except asyncio.IncompleteReadError:
                logger.warning("Incomplete payload from %s", ip)
                break
            except asyncio.TimeoutError:
                logger.info("Payload read timeout for %s", ip)
                break

            # compute fingerprint
            data_hash = hashlib.sha256(payload).hexdigest()

            # try decode utf-8, otherwise base64-encode
            try:
                data_text = payload.decode("utf-8")
                is_binary_b64 = False
                stored_data = data_text
            except UnicodeDecodeError:
                is_binary_b64 = True
                stored_data = base64.b64encode(payload).decode("ascii")

            entry = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "source_ip": ip,
                "source_port": port,
                "data": stored_data,
                "is_binary_base64": is_binary_b64,
                "data_hash": data_hash,
                "msg_len": msg_len,
            }

            await write_jsonl(entry)
            logger.info("Stored msg from %s len=%d hash=%s", ip, msg_len, data_hash[:16])

            # optional small ack (length-prefixed ack)
            if args.ack:
                ack_payload = f"OK {datetime.now(timezone.utc).isoformat()}".encode("utf-8")
                ack_hdr = len(ack_payload).to_bytes(4, "big")
                try:
                    writer.write(ack_hdr + ack_payload)
                    await writer.drain()
                except Exception:
                    logger.debug("Failed to send ack to %s", ip)
                    # don't close immediately, but continue

    except Exception as exc:
        logger.exception("Unhandled exception for %s: %s", ip, exc)
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass
        logger.info("Connection closed for %s", ip)

# ---------------------------
# Server runner & graceful shutdown
# ---------------------------
async def run_server(host: str, port: int, args):
    server = None
    ssl_context = None
    if args.certfile and args.keyfile:
        import ssl
        ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_context.load_cert_chain(certfile=args.certfile, keyfile=args.keyfile)
        logger.info("TLS enabled (certfile=%s)", args.certfile)

    server = await asyncio.start_server(
        lambda r, w: handle_client(r, w, args),
        host=host,
        port=port,
        ssl=ssl_context,
        backlog=100,
    )
    addrs = ", ".join(str(sock.getsockname()) for sock in server.sockets)
    logger.info("Serving on %s", addrs)
    async with server:
        await server.serve_forever()

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", default=PORT, type=int)
    parser.add_argument("--ack", action="store_true", help="Send small length-prefixed ACKs")
    parser.add_argument("--certfile", help="TLS certfile (optional)")
    parser.add_argument("--keyfile", help="TLS keyfile (optional)")
    args = parser.parse_args()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    # graceful shutdown
    stop_event = asyncio.Event()

    def _on_signal():
        logger.info("Received shutdown signal")
        stop_event.set()

    for s in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(s, _on_signal)

    srv_task = loop.create_task(run_server(args.host, args.port, args))

    try:
        loop.run_until_complete(stop_event.wait())
    finally:
        logger.info("Shutting down server task")
        srv_task.cancel()
        try:
            loop.run_until_complete(srv_task)
        except asyncio.CancelledError:
            pass
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()
        logger.info("Server stopped")

if __name__ == "__main__":
    main()
