"""Passes port 9160 on to the request page, byte for byte. The page itself sits on a network with no way out, so even
taken over it could not reach the PC, the home network or the DJ page."""
import asyncio

TO = ("requests", 9160)


async def pipe(r, w):
    try:
        while data := await r.read(65536):
            w.write(data)
            await w.drain()
    except OSError:
        pass
    finally:
        w.close()


async def guest(r, w):
    try:
        r2, w2 = await asyncio.wait_for(asyncio.open_connection(*TO), 5)
    except (OSError, asyncio.TimeoutError):
        w.close()
        return
    await asyncio.gather(pipe(r, w2), pipe(r2, w))


async def main():
    async with await asyncio.start_server(guest, "0.0.0.0", 9160) as s:
        await s.serve_forever()


asyncio.run(main())
