"""Local service, fixture clients, and the two-instance smoke path."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager,suppress
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import sys
from tempfile import TemporaryDirectory

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed,InvalidStatus

from .bus import ACTORS,ROOMS,Bus,Refused
from .service import App,listener,registration
from .wire import MAX_FRAME,binary_header,decode,encoded,split_bin

ENV={key:f"TL_WS_{key.upper()}" for key in ACTORS}


def fixture_tokens():
    return {key:secrets.token_urlsafe(24) for key in ACTORS}


def identity_env():
    return {key:os.environ.get(name,"") for key,name in ENV.items()}


async def serve_forever(path,port):
    app=App(path,identity_env())
    loop=asyncio.get_running_loop()
    done=asyncio.Event()
    for sig in (signal.SIGINT,signal.SIGTERM):
        loop.add_signal_handler(sig,done.set)
    pump=None
    try:
        async with listener(app,port) as server:
            port=server.sockets[0].getsockname()[1]
            print(encoded({"host":"127.0.0.1","port":port}).decode(),flush=True)
            pump=asyncio.create_task(app.pump())
            await done.wait()
    finally:
        if pump is not None:
            pump.cancel()
            with suppress(asyncio.CancelledError):
                await pump
        app.close()
        for sig in (signal.SIGINT,signal.SIGTERM):
            loop.remove_signal_handler(sig)


@asynccontextmanager
async def fixture_server(path,tokens):
    env={**os.environ,**{ENV[k]:v for k,v in tokens.items()}}
    p=await asyncio.create_subprocess_exec(sys.executable,"-m","tl_ws.cli","serve","--db",str(path),"--port","0",
                                          env=env,stdin=asyncio.subprocess.DEVNULL,stdout=asyncio.subprocess.PIPE,
                                          stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(35):
            start=decode(await p.stdout.readline())
        if start.get("host")!="127.0.0.1" or not 1<=start.get("port",0)<=65535:
            raise Refused("invalid_local_server")
        yield start["port"],p
    except (ValueError,AttributeError) as exc:
        raise Refused("local_server_did_not_start") from exc
    finally:
        if p.returncode is None:
            p.terminate()
        try:
            await asyncio.wait_for(p.wait(),8)
        except TimeoutError:
            p.kill()
            await p.wait()


def client(port,actor,token):
    return connect(f"ws://127.0.0.1:{port}/rooms",
                   additional_headers={"X-Fixture-Identity":actor,"Authorization":"Bearer "+token},
                   proxy=None,max_size=MAX_FRAME,max_queue=4,compression=None,open_timeout=30,
                   close_timeout=2,ping_interval=5,ping_timeout=3)


async def receive(ws):
    raw=await asyncio.wait_for(ws.recv(),25)
    if isinstance(raw,bytes):
        header,body=split_bin(raw)
        return {**header,"binary_hex":body.hex()}
    return decode(raw)


async def reply(ws,op):
    for _ in range(8):
        r=await receive(ws)
        if r.get("type")=="reply" and r.get("for")==op:
            return r
    raise Refused("local_reply_missing")


async def join(ws,room):
    await ws.send(encoded({"type":"join","room":room}).decode())
    return await reply(ws,"join")


async def demo():
    tokens=fixture_tokens()
    with TemporaryDirectory(prefix="tl-ws-") as temp:
        db=Path(temp,"rooms.sqlite3")
        async with fixture_server(db,tokens) as (one,p1), fixture_server(db,tokens) as (two,p2):
            async with client(one,"alice",tokens["alice"]) as alice, client(two,"bob",tokens["bob"]) as bob:
                await receive(alice)
                await receive(bob)
                if any(x["result"]!="committed" for x in (await join(alice,"general"),await join(bob,"general"))):
                    raise Refused("demo_join_refused")
                await alice.send(encoded({"type":"send","room":"general","id":"demo-text","text":"Rain at the window."}).decode())
                sent=await reply(alice,"publish")
                remote=await receive(bob)
                if sent["result"]!="committed" or remote.get("text")!="Rain at the window." or remote.get("seq")!=sent.get("seq"):
                    raise Refused("demo_delivery_not_verified")
            async with client(two,"bob",tokens["bob"]) as bob:
                resumed=await receive(bob)
                if resumed.get("rooms")!=["general"]:
                    raise Refused("demo_restore_failed")
        if p1.returncode!=0 or p2.returncode!=0:
            raise Refused("demo_shutdown_not_verified")
    return {"status":"PASS","instances":2,"cross_instance_event":remote,"restored_rooms":resumed["rooms"]}


async def listen_events(port,actor,token,room,count):
    # Reconnect transport only. Publication is never automatically retried.
    delivered=0
    for attempt in range(3):
        try:
            async with client(port,actor,token) as ws:
                welcome=await receive(ws)
                if room not in welcome["rooms"] and (await join(ws,room))["result"]!="committed":
                    raise Refused("join_refused")
                while delivered<count:
                    frame=await receive(ws)
                    if frame.get("type")=="event":
                        print(encoded(frame).decode(),flush=True)
                        delivered+=1
                return None
        except (OSError,TimeoutError,ConnectionClosed):
            if attempt==2:
                raise Refused("local_reconnect_exhausted") from None
            await asyncio.sleep(.2*(attempt+1))
    return None


def port_number(value):
    n=int(value)
    if not 0<=n<=65535:
        raise argparse.ArgumentTypeError("expected port 0 through 65535")
    return n


def main(argv=None):
    p=argparse.ArgumentParser(description="Thirsty-Lang loopback WebSocket room fixture")
    args=p.add_subparsers(dest="cmd",required=True)
    serve_cmd=args.add_parser("serve",help="Start a local fixture instance.")
    serve_cmd.add_argument("--db",type=Path,required=True)
    serve_cmd.add_argument("--port",type=port_number,default=0)
    revoke=args.add_parser("disable",help="Revoke an identity in the explicitly named local fixture.")
    revoke.add_argument("identity",choices=ACTORS)
    revoke.add_argument("--db",type=Path,required=True)
    watch=args.add_parser("listen",help="Listen on loopback with bounded reconnection.")
    watch.add_argument("--identity",choices=ACTORS,required=True)
    watch.add_argument("--port",type=port_number,required=True)
    watch.add_argument("--room",choices=ROOMS,required=True)
    watch.add_argument("--count",type=int,choices=range(1,101),default=1,metavar="[1..100]")
    args.add_parser("registration",help="Print the HAP-1 host registration.")
    args.add_parser("demo",help="Run real local clients through two service instances.")
    options=p.parse_args(argv)
    try:
        if options.cmd=="serve":
            asyncio.run(serve_forever(options.db,options.port))
            return 0
        if options.cmd=="disable":
            bus=Bus(options.db)
            try:
                state=bus.disable(options.identity)
            finally:
                bus.close()
            out={"identity":options.identity,"active":state[0],"revision":state[1]}
        elif options.cmd=="listen":
            if not options.port:
                raise Refused("explicit_local_port_required")
            asyncio.run(listen_events(options.port,options.identity,identity_env()[options.identity],options.room,options.count))
            return 0
        elif options.cmd=="registration":
            out=registration()
        else:
            out=asyncio.run(demo())
        print(encoded(out).decode())
        return 0
    except (Refused,OSError,sqlite3.Error,TimeoutError,ConnectionClosed,InvalidStatus) as exc:
        reason=str(exc) if isinstance(exc,Refused) else "local_resource_unavailable"
        print(encoded({"error":reason}).decode(),file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__=="__main__":
    raise SystemExit(main())
