"""Verify the credentials in .env actually work, without printing the token.

Two checks, in increasing cost:

  1. resolve them (catches a missing file or an unset variable), and
  2. log in and read the profile (catches a token the server has rejected).

Kept as a script rather than a `python3 -c` one-liner in the Makefile: the login
is async, and a multi-line `-c` collapses under make's line continuation into
unparseable code.
"""
import asyncio
import ssl
import sys

sys.path.insert(0, "tools")

import audit_forge as A  # noqa: E402
from load_codec import decode_load  # noqa: E402
from save_codec import R, W  # noqa: E402


async def main():
    creds = A.credentials()
    print(f"user={creds.user}  token={len(creds.token)} chars  "
          f"device={creds.device}")

    import websockets

    ws = await websockets.connect(
        A.HOST, ssl=ssl.create_default_context(), max_size=None,
        additional_headers=dict(A.HDRS))
    rid = [0]

    async def call(mt, body=b"", sid=""):
        rid[0] += 1
        await ws.send(A.envelope(mt, body, sid, rid[0]))
        while True:
            f = A.parse_frame(await ws.recv())
            if f["req"] == rid[0] and f["type"] == mt:
                return f["body"]

    try:
        b = await call(A.MSG_INIT, W().s(A.VER).s(
            f"device={creds.device}&route=1&queue=1").out())
        sid = R(b).s()
        b = await call(A.MSG_LOGIN,
                       W().s(creds.user).s(creds.token).s(A.VER).u8(1).out(), sid)
        r = R(b)
        status = r.u31()
        new_sid = r.s()
        if new_sid:
            sid = new_sid
        if status != 7000:
            print(f"\nlogin rejected: status={status}")
            print("The token is stale. Capture a fresh one with `make token`.")
            return 1

        print("login ok (7000)")
        u = decode_load(await call(A.MSG_LOAD, b"", sid)).get("user")
        if not u:
            print("logged in but the profile would not decode")
            return 1
        print(f"live: credits={u['credits']} items={len(u['_items'])}")
        return 0
    finally:
        try:
            await ws.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
