"""Real loopback WebSocket host; all room decisions run in native Thirsty-Lang."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass,field
from datetime import datetime,timezone
import hashlib
import hmac
from http import HTTPStatus
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import uuid

from websockets.asyncio.server import serve
from websockets.datastructures import MultipleValuesError
from websockets.exceptions import ConnectionClosed

from .bus import ACTORS,ROOMS,Bus,Refused
from .wire import Frame,ID,MAX_FRAME,decode,encoded,event,parse

HERE=Path(__file__).resolve().parent
POLICY=HERE/"rooms.tarl"
PROGRAM=HERE/"rooms.thirsty"
MAX_CLIENTS=12
DEADLINE=20
TOKEN=re.compile(r"[A-Za-z0-9_-]{24,96}\Z")
OPS=("handshake","restore","join","leave","publish","deliver")
DENIALS={"authentication_required","unknown_identity","authority_revoked","room_scope_denied",
         "membership_required","unsupported_operation","publish_role_required","invalid_message_id",
         "invalid_text","invalid_binary","invalid_message_kind"}


def sig(raw):
    return hashlib.sha256(raw).hexdigest()


def safe_env():
    return {k:v for k,v in os.environ.items() if not k.startswith("TL_WS_")}


def registration():
    return {"schema":"HAP-1","adapter_id":"tl-ws-local","adapter_version":"0.1.0",
            "host_profile":"linux-loopback-websocket","owner":"Thirsty's Projects LLC",
            "adapter_sha256":sig(Path(__file__).read_bytes()),
            "declared_capabilities":[
                {"capability_id":op,"action":op,"resource_selector":"ws:fixture/[permitted room]",
                 "input_schema_ref":"contracts/rooms.md#protocol","output_schema_ref":"contracts/host-adapter.schema.json#/$defs/receipt",
                 "max_bytes":MAX_FRAME,"timeout_ms":DEADLINE*1000,
                 "effect_class":"read" if op in ("handshake","restore") else "write"}
                for op in OPS]}


class Gate:
    def __init__(self):
        self.exe=shutil.which("thirsty")
        if self.exe is None:
            raise Refused("runtime_unavailable")
        try:
            v=subprocess.run([self.exe,"--version"],input=b"",capture_output=True,
                             check=False,timeout=DEADLINE,env=safe_env())
        except (OSError,subprocess.TimeoutExpired) as exc:
            raise Refused("runtime_unavailable") from exc
        if v.returncode or v.stderr or v.stdout!=b"Thirsty-Lang 0.9.25\n":
            raise Refused("runtime_version_mismatch")
        self.slots=asyncio.Semaphore(4)

    async def decide(self,actor,revision_active,member,frame,authenticated):
        payload={"operation":frame.op,"actor":actor,"room_name":frame.room,"authenticated":authenticated,
                 "active":revision_active,"member":member,"kind":frame.kind,"message":frame.text,
                 "size":len(frame.body),"valid_id":bool(ID.fullmatch(frame.msg_id)),
                 "printable":frame.text.isprintable()}
        try:
            async with asyncio.timeout(DEADLINE):
                async with self.slots:
                    proc=await asyncio.create_subprocess_exec(
                        self.exe,"run","--policy",str(POLICY),"--authority","loopback-room-fixture",
                        "--max-stdin-bytes","8192","--max-stdout-bytes","1024","--max-steps","12000",str(PROGRAM),
                        stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,
                        env=safe_env())
                    try:
                        out,err=await proc.communicate(encoded(payload)+b"\n")
                    except BaseException:
                        if proc.returncode is None:
                            with suppress(ProcessLookupError):
                                proc.kill()
                        await proc.wait()
                        raise
                    if proc.returncode or err or len(out)>1024:
                        raise ValueError
                    decision=decode(out)
            if type(decision) is not dict or set(decision)!={"verdict","reason"}:
                raise ValueError
            verdict,why=decision["verdict"],decision["reason"]
            if type(why) is not str:
                raise ValueError
            if (verdict=="ALLOW" and why==frame.op) or (verdict=="DENY" and why in DENIALS):
                return verdict,why
        except (OSError,TimeoutError,ValueError,UnicodeError,RecursionError) as exc:
            raise Refused("runtime_denial_or_failure") from exc
        raise Refused("runtime_denial_or_failure")


@dataclass
class Session:
    socket: object
    actor: str
    revision: int
    rooms: dict=field(default_factory=dict)
    sending: asyncio.Lock=field(default_factory=asyncio.Lock)


class App:
    def __init__(self,path,credentials):
        if (set(credentials)!=set(ACTORS) or
                any(type(x) is not str or TOKEN.fullmatch(x) is None for x in credentials.values())
                or len(set(credentials.values()))!=len(ACTORS)):
            raise Refused("invalid_fixture_credentials")
        self.tokens={a:sig(s.encode()) for a,s in credentials.items()}
        self.gate=Gate()
        self.bus=Bus(path)
        self.cursor=self.bus.highwater()
        self.sockets={}
        self.pending=set()
        self.admitting=0

    def close(self):
        self.bus.close()

    async def handshake(self,conn,req):
        if req.path!="/rooms":
            return conn.respond(HTTPStatus.NOT_FOUND,"Unknown route\n")
        if self.admitting+len(self.sockets)+len(self.pending)>=MAX_CLIENTS:
            return conn.respond(HTTPStatus.SERVICE_UNAVAILABLE,"Fixture capacity reached\n")
        self.admitting+=1
        try:
            try:
                host=req.headers.get("Host","")
                actor=req.headers.get("X-Fixture-Identity","")
                bearer=req.headers.get("Authorization","")
            except MultipleValuesError:
                return conn.respond(HTTPStatus.BAD_REQUEST,"Invalid headers\n")
            if host!=f"127.0.0.1:{conn.local_address[1]}" or "Origin" in req.headers:
                return conn.respond(HTTPStatus.FORBIDDEN,"Local fixture required\n")
            token=bearer[7:] if bearer.startswith("Bearer ") else ""
            auth=(actor in self.tokens and TOKEN.fullmatch(token) is not None
                  and hmac.compare_digest(self.tokens[actor],sig(token.encode())))
            actor=actor if actor in ACTORS else "unknown"
            active,revision=self.bus.authority(actor)
            verdict,why=await self.gate.decide(actor,active,False,Frame("handshake",""),auth)
            if verdict!="ALLOW" or self.bus.authority(actor)!=(True,revision):
                return conn.respond(HTTPStatus.UNAUTHORIZED,"Fixture authentication refused\n")
            conn.fixture=(actor,revision)
            return None
        except (Refused,sqlite3.Error):
            return conn.respond(HTTPStatus.SERVICE_UNAVAILABLE,"Fixture authority unavailable\n")
        finally:
            self.admitting-=1

    def current(self,session):
        return self.bus.authority(session.actor)==(True,session.revision)

    async def send(self,session,msg,*,room=None):
        try:
            async with asyncio.timeout(3):
                async with session.sending:
                    if not self.current(session):
                        return False
                    if room is not None and not self.bus.member(session.actor,room):
                        return False
                    await session.socket.send(msg)
            return True
        except (ConnectionClosed,TimeoutError,sqlite3.Error):
            await session.socket.close(1013,"Fixture connection closed")
            return False

    async def restore(self,session):
        for room in self.bus.rooms(session.actor):
            watermark=self.bus.highwater()
            verdict,_=await self.gate.decide(session.actor,self.current(session),True,Frame("restore",room),True)
            if verdict=="ALLOW" and self.current(session) and self.bus.member(session.actor,room):
                session.rooms[room]=watermark

    def receipt(self,session,frame,verdict,why,effect,seq=None):
        return {"schema":"HAP-1","request_id":str(uuid.uuid4()),"adapter_id":"tl-ws-local","capability_id":frame.op,
                "action":frame.op,"canonical_resource":f"ws:fixture/{frame.room}","authority_ref":"local:"+session.actor,
                "adapter_sha256":registration()["adapter_sha256"],"input_sha256":sig(encoded(
                    {"room":frame.room,"id":frame.msg_id,"kind":frame.kind,"body_sha256":sig(frame.body)})),
                "policy_sha256":sig(POLICY.read_bytes()),"verdict":verdict,"reason_code":why,
                "decided_at_utc":datetime.now(timezone.utc).isoformat(),"effect_state":effect,
                "audit_ref":f"sqlite:event:{seq}" if seq is not None else None}

    async def respond(self,session,frame,result,verdict,why,effect,seq=None):
        proof=self.receipt(session,frame,verdict,why,effect,seq)
        wire={"type":"reply","for":frame.op,"room":frame.room,"result":result,"receipt":proof}
        if seq is not None:
            wire["seq"]=seq
        await self.send(session,encoded(wire).decode())

    async def handle(self,session,raw):
        try:
            frame=parse(raw)
        except Refused:
            await self.send(session,encoded({"type":"error","reason":"invalid_frame"}).decode())
            return
        active=self.current(session)
        member=self.bus.member(session.actor,frame.room)
        try:
            verdict,why=await self.gate.decide(session.actor,active,member,frame,True)
        except Refused:
            await self.respond(session,frame,"denied","DENY","runtime_unavailable","NOT_EXECUTED")
            return
        if verdict!="ALLOW":
            await self.respond(session,frame,"denied","DENY",why,"NOT_EXECUTED")
            return
        try:
            value=self.bus.mutate(session.actor,session.revision,frame.room,frame.op,frame)
        except sqlite3.Error:
            await self.respond(session,frame,"failed","ALLOW","storage_rolled_back","FAILED")
            return
        result=value["result"]
        seq=value.get("seq")
        if result=="committed":
            if frame.op=="join":
                session.rooms.setdefault(frame.room,value["watermark"])
            elif frame.op=="leave":
                session.rooms.pop(frame.room,None)
            await self.respond(session,frame,result,"ALLOW",why,"COMMITTED",seq)
        elif result=="duplicate":
            await self.respond(session,frame,result,"ALLOW","duplicate","NOT_EXECUTED",seq)
        else:
            await self.respond(session,frame,"denied","DENY",result,"NOT_EXECUTED")

    async def handler(self,socket):
        if len(self.sockets)+len(self.pending)>=MAX_CLIENTS or not hasattr(socket,"fixture"):
            await socket.close(1013,"Fixture capacity reached")
            return
        self.pending.add(socket)
        actor,revision=socket.fixture
        session=Session(socket,actor,revision)
        try:
            if not self.current(session):
                await socket.close(1008,"Fixture authority changed")
                return
            await self.restore(session)
            # Attach only after the welcome so restored-room messages cannot
            # overtake the session control frame.
            if not await self.send(session,encoded({"type":"welcome","identity":actor,
                                                   "rooms":sorted(session.rooms)}).decode()):
                return
            watermark=self.bus.highwater()
            session.rooms={room:watermark for room in session.rooms if self.bus.member(actor,room)}
            self.pending.discard(socket)
            self.sockets[socket]=session
            async for msg in socket:
                await self.handle(session,msg)
        except (Refused,sqlite3.Error):
            await socket.close(1011,"Fixture unavailable")
        except ConnectionClosed:
            pass
        finally:
            self.pending.discard(socket)
            self.sockets.pop(socket,None)

    async def deliver(self,session,row):
        room=row["room"]
        if room not in session.rooms or row["seq"]<=session.rooms[room]:
            return
        try:
            active=self.current(session)
            member=self.bus.member(session.actor,room)
            verdict,_=await self.gate.decide(session.actor,active,member,Frame("deliver",room),True)
            if verdict=="ALLOW":
                await self.send(session,event(row),room=room)
        except (Refused,sqlite3.Error):
            await session.socket.close(1011,"Delivery authority unavailable")

    async def pump(self):
        while True:
            try:
                for session in tuple(self.sockets.values()):
                    if not self.current(session):
                        await session.socket.close(1008,"Fixture authority revoked")
                for item in self.bus.events_after(self.cursor):
                    sessions=tuple(self.sockets.values())
                    await asyncio.gather(*(self.deliver(s,item) for s in sessions))
                    self.cursor=item["seq"]
            except sqlite3.Error:
                for session in tuple(self.sockets.values()):
                    await session.socket.close(1011,"Fixture bus unavailable")
            await asyncio.sleep(.05)


def listener(app,port):
    return serve(app.handler,"127.0.0.1",port,process_request=app.handshake,origins=[None],
                 server_header=None,compression=None,max_size=MAX_FRAME,max_queue=4,write_limit=4096,
                 open_timeout=DEADLINE+5,close_timeout=2,ping_interval=5,ping_timeout=3)
