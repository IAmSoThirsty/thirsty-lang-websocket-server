"""Real Linux loopback WebSocket integration; no external targets."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import jsonschema
from websockets.exceptions import ConnectionClosed,InvalidStatus
from tl_ws import bus,cli,service,wire

ROOT=Path(__file__).resolve().parents[1]
APP=[str(Path(sys.executable).parent/"tl-ws")] if os.environ.get("WS_INSTALLED") else [sys.executable,"-m","tl_ws.cli"]
SCHEMA=json.loads((ROOT/"contracts/host-adapter.schema.json").read_text())


def valid(which,record):
    jsonschema.Draft202012Validator({**SCHEMA,"$ref":"#/$defs/"+which}).validate(record)


def sql(path,stmt):
    with sqlite3.connect(path) as db:
        return db.execute(stmt).fetchall()


class Verify(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)

    @asynccontextmanager
    async def room(self):
        with TemporaryDirectory() as tmp:
            path=Path(tmp,"rooms.sqlite3")
            tokens=cli.fixture_tokens()
            async with cli.fixture_server(path,tokens) as (port,p):
                yield path,tokens,port,p

    def entry(self,*args):
        p=subprocess.run([*APP,*args],input=b"",capture_output=True,check=False,timeout=180)
        self.assertEqual(p.returncode,0,p.stderr+p.stdout)
        return json.loads(p.stdout)

    async def publish(self,ws,room,msgid,text):
        await ws.send(wire.encoded({"type":"send","room":room,"id":msgid,"text":text}).decode())
        outcome=await cli.reply(ws,"publish")
        valid("receipt",outcome["receipt"])
        return outcome

    async def test_01_two_instance_demo(self):
        result=await asyncio.to_thread(self.entry,"demo")
        self.assertEqual(result["status"],"PASS")
        self.assertEqual(result["instances"],2)
        self.assertEqual(result["cross_instance_event"]["seq"],1)
        self.assertEqual(result["restored_rooms"],["general"])

    async def test_02_handshake_identity(self):
        async with self.room() as (_,tokens,port,_):
            with self.assertRaises(InvalidStatus) as err:
                async with cli.client(port,"alice",tokens["casey"]):
                    self.fail("wrong token passed")
            self.assertEqual(err.exception.response.status_code,401)
            async with cli.client(port,"alice",tokens["alice"]) as alice:
                self.assertEqual((await cli.receive(alice))["identity"],"alice")

    async def test_03_scope_and_role(self):
        async with self.room() as (path,tokens,port,_):
            async with cli.client(port,"bob",tokens["bob"]) as bob:
                await cli.receive(bob)
                denied=await cli.join(bob,"lab")
                self.assertEqual(denied["receipt"]["reason_code"],"room_scope_denied")
                self.assertEqual(denied["receipt"]["effect_state"],"NOT_EXECUTED")
                self.assertEqual((await cli.join(bob,"general"))["result"],"committed")
                rejected=await self.publish(bob,"general","ro","Read only")
                self.assertEqual(rejected["receipt"]["reason_code"],"publish_role_required")
            self.assertEqual(sql(path,"SELECT room FROM members"),[("general",)])
            self.assertEqual(sql(path,"SELECT count(*) FROM events"),[(0,)])

    async def test_04_invalid_frames(self):
        async with self.room() as (path,tokens,port,_):
            async with cli.client(port,"alice",tokens["alice"]) as alice:
                await cli.receive(alice)
                await cli.join(alice,"general")
                await alice.send('{"type":"join","room":"general","room":"lab"}')
                self.assertEqual((await cli.receive(alice))["reason"],"invalid_frame")
                for key,text,why in (("valid","", "invalid_text"),("bad key","nominal","invalid_message_id"),
                                     ("valid","r"*281,"invalid_text")):
                    result=await self.publish(alice,"general",key,text)
                    self.assertEqual(result["receipt"]["reason_code"],why)
                await alice.send(wire.binary_header({"type":"send","room":"general","id":"binary-too-long"},b"c"*513))
                self.assertEqual((await cli.reply(alice,"publish"))["receipt"]["reason_code"],"invalid_binary")
            self.assertEqual(sql(path,"SELECT count(*) FROM events"),[(0,)])

    async def test_05_binary_and_dedup(self):
        async with self.room() as (path,tokens,one,_):
            async with cli.fixture_server(path,tokens) as (two,_):
                async with cli.client(one,"alice",tokens["alice"]) as a, cli.client(two,"bob",tokens["bob"]) as b:
                    await cli.receive(a)
                    await cli.receive(b)
                    await cli.join(a,"general")
                    await cli.join(b,"general")
                    body=b"\x01\x00\xff"
                    packet=wire.binary_header({"type":"send","room":"general","id":"binary"},body)
                    await a.send(packet)
                    first=await cli.reply(a,"publish")
                    row=await cli.receive(b)
                    self.assertEqual(row["binary_hex"],body.hex())
                    self.assertEqual(row["seq"],first["seq"])
                    await a.send(packet)
                    duplicate=await cli.reply(a,"publish")
                    self.assertEqual((duplicate["result"],duplicate["seq"]),("duplicate",first["seq"]))
                    conflict=await self.publish(a,"general","binary","This would change the body.")
                    self.assertEqual(conflict["receipt"]["reason_code"],"message_id_conflict")
                    marker=await self.publish(a,"general","after","Marker after duplicate.")
                    received=await cli.receive(b)
                    self.assertEqual((received["id"],received["seq"]),("after",marker["seq"]))
            self.assertEqual(sql(path,"SELECT msg_id,kind FROM events ORDER BY seq"),[("binary","binary"),("after","text")])

    async def test_06_restore_and_leave(self):
        async with self.room() as (path,tokens,one,_):
            async with cli.client(one,"alice",tokens["alice"]) as alice:
                await cli.receive(alice)
                self.assertEqual((await cli.join(alice,"general"))["result"],"committed")
                self.assertEqual((await cli.join(alice,"lab"))["result"],"committed")
                await alice.send(wire.encoded({"type":"leave","room":"general"}).decode())
                self.assertEqual((await cli.reply(alice,"leave"))["result"],"committed")
            async with cli.fixture_server(path,tokens) as (two,_):
                async with cli.client(two,"alice",tokens["alice"]) as alice:
                    self.assertEqual((await cli.receive(alice))["rooms"],["lab"])
                    rejected=await self.publish(alice,"general","no-membership","Not joined")
                    self.assertEqual(rejected["receipt"]["reason_code"],"membership_required")

    async def test_07_revoked_socket(self):
        async with self.room() as (path,tokens,port,_):
            async with cli.client(port,"bob",tokens["bob"]) as bob:
                await cli.receive(bob)
                await cli.join(bob,"general")
                state=await asyncio.to_thread(self.entry,"disable","bob","--db",str(path))
                self.assertFalse(state["active"])
                with self.assertRaises(ConnectionClosed) as closed:
                    await cli.receive(bob)
                self.assertEqual(closed.exception.rcvd.code,1008)
            with self.assertRaises(InvalidStatus) as err:
                async with cli.client(port,"bob",tokens["bob"]):
                    self.fail("revoked identity was restored")
            self.assertEqual(err.exception.response.status_code,401)
            self.assertEqual(sql(path,"SELECT count(*) FROM members WHERE actor='bob'"),[(0,)])

    async def test_08_ping_disconnect_shutdown(self):
        async with self.room() as (_,tokens,port,p):
            async with cli.client(port,"alice",tokens["alice"]) as alice:
                await cli.receive(alice)
                pong=await alice.ping(b"fixture")
                self.assertGreaterEqual(await asyncio.wait_for(pong,5),0)
                p.terminate()
                with self.assertRaises(ConnectionClosed) as closed:
                    await cli.receive(alice)
                self.assertEqual(closed.exception.rcvd.code,1001)
            self.assertEqual(await asyncio.wait_for(p.wait(),6),0)

    async def test_09_frame_bound(self):
        async with self.room() as (path,tokens,port,_):
            async with cli.client(port,"alice",tokens["alice"]) as alice:
                await cli.receive(alice)
                await alice.send("Z"*(wire.MAX_FRAME+1))
                with self.assertRaises(ConnectionClosed) as closed:
                    await cli.receive(alice)
                self.assertEqual(closed.exception.rcvd.code,1009)
            self.assertEqual(sql(path,"SELECT count(*) FROM events"),[(0,)])

    async def test_10_runtime_denial(self):
        valid("register",await asyncio.to_thread(self.entry,"registration"))
        target=service.Gate()
        with TemporaryDirectory() as tmp:
            denied=Path(tmp,"policy.tarl")
            denied.write_text('when action == "import" and target == "thirst::json" => ALLOW\n'
                              'when action == "import" and target == "thirst::collections" => ALLOW\n'
                              'when action == "read" and target == "stdin" => ALLOW\nwhen true => DENY\n')
            with patch.object(service,"POLICY",denied):
                with self.assertRaisesRegex(bus.Refused,"runtime_denial_or_failure"):
                    await target.decide("alice",True,False,wire.Frame("join","general"),True)

    async def test_11_bus_capacity(self):
        # Preload trusted synthetic rows rather than issuing hundreds of
        # publications; the actual next over-cap WebSocket request is tested.
        with TemporaryDirectory() as tmp:
            path=Path(tmp,"full.sqlite3")
            setup=bus.Bus(path)
            setup.db.executemany("INSERT INTO events(actor,room,msg_id,kind,body) VALUES(?,?,?,?,?)",
                                 [("casey","lab",f"history-{k}","text",b"historic fixture") for k in range(bus.EVENT_CAP)])
            setup.close()
            tokens=cli.fixture_tokens()
            async with cli.fixture_server(path,tokens) as (port,_):
                async with cli.client(port,"alice",tokens["alice"]) as alice:
                    await cli.receive(alice)
                    await cli.join(alice,"general")
                    refused=await self.publish(alice,"general","over-cap","This should not persist.")
                    self.assertEqual(refused["receipt"]["reason_code"],"fixture_bus_full")
            self.assertEqual(sql(path,"SELECT count(*) FROM events"),[(bus.EVENT_CAP,)])

    async def test_12_connection_capacity(self):
        tokens=cli.fixture_tokens()
        with TemporaryDirectory() as tmp:
            app=service.App(Path(tmp,"capacity.sqlite3"),tokens)
            try:
                with patch.object(service,"MAX_CLIENTS",1):
                    async with service.listener(app,0) as listener:
                        port=listener.sockets[0].getsockname()[1]
                        async with cli.client(port,"alice",tokens["alice"]) as alice:
                            await cli.receive(alice)
                            with self.assertRaises(InvalidStatus) as refused:
                                async with cli.client(port,"bob",tokens["bob"]):
                                    self.fail("second fixture connection escaped cap")
                            self.assertEqual(refused.exception.response.status_code,503)
                        # Disconnection returns the exact slot to the application.
                        for _ in range(30):
                            if not app.sockets and not app.pending:
                                break
                            await asyncio.sleep(.02)
                        async with cli.client(port,"bob",tokens["bob"]) as bob:
                            self.assertEqual((await cli.receive(bob))["identity"],"bob")
            finally:
                app.close()


if __name__=="__main__":
    unittest.main(verbosity=2)
