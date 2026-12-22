"""A Redis server for the live tests: fakeredis's engine behind a socket.  python redis_server.py PORT

Like real Redis, one thread runs every command in the order it arrives, and a burst of new connections waits in the
accept queue. (fakeredis's own TCP server uses a thread per connection and froze when 60 arrived at once.)"""
import asyncio
import sys

import fakeredis


def encode(v) -> bytes:
    if v is None:
        return b"$-1\r\n"
    if isinstance(v, Exception):
        text = str(v)
        return f"-{'' if text.split(' ')[0].isupper() else 'ERR '}{text}\r\n".encode()
    if isinstance(v, int):
        return b":%d\r\n" % v
    if isinstance(v, (list, tuple)):
        return b"*%d\r\n" % len(v) + b"".join(encode(x) for x in v)
    data = v if isinstance(v, bytes) else str(v).encode()
    return b"$%d\r\n%s\r\n" % (len(data), data)


async def main(port: int):
    engine = fakeredis.FakeRedis(protocol=2).connection_pool.get_connection()

    async def serve(reader, writer):
        try:
            while head := await reader.readline():
                args = []
                for _ in range(int(head[1:])):
                    size = int((await reader.readline())[1:])
                    args.append((await reader.readexactly(size + 2))[:-2])
                try:
                    engine.send_command(*args)  # no await between these two: commands never interleave
                    reply = engine.read_response()
                except Exception as e:
                    # redis-py strips the error code its clients look for; put back the one that matters here.
                    reply = Exception(f"NOSCRIPT {e}") if type(e).__name__ == "NoScriptError" else e
                writer.write(encode(reply))
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", port, backlog=511)  # Redis's own default backlog
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1])))
