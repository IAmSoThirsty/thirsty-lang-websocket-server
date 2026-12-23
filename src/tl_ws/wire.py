"""Only bounded room protocol data; stdout and wire envelopes cannot execute code."""
from __future__ import annotations
from dataclasses import dataclass
import json
import re

from .bus import Refused

MAX_FRAME = 2048
ID = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")
LABEL = re.compile(r"[a-z]{1,20}\Z")


def encoded(obj):
    return json.dumps(obj,sort_keys=True,separators=(",",":"),ensure_ascii=True,allow_nan=False).encode()


def unique(pairs):
    out = {}
    for k,v in pairs:
        if k in out:
            raise ValueError
        out[k] = v
    return out


def constant(_):
    raise ValueError


def decode(data):
    if isinstance(data,bytes):
        data = data.decode("utf-8",errors="strict")
    return json.loads(data,object_pairs_hook=unique,parse_constant=constant)


@dataclass(frozen=True)
class Frame:
    op: str
    room: str
    msg_id: str = ""
    kind: str = ""
    text: str = ""
    body: bytes = b""


def binary_header(meta,body):
    head = encoded(meta)
    return len(head).to_bytes(2,"big")+head+body


def split_bin(raw):
    n = int.from_bytes(raw[:2],"big")
    if not 2 <= n <= 256 or len(raw) < n+2:
        raise ValueError
    return decode(raw[2:2+n]),raw[2+n:]


def parse(raw):
    try:
        if isinstance(raw,bytes):
            if len(raw)>MAX_FRAME:
                raise ValueError
            obj,body = split_bin(raw)
            if type(obj) is not dict or set(obj) != {"type","room","id"} or obj["type"] != "send":
                raise ValueError
            if type(obj["room"]) is not str or LABEL.fullmatch(obj["room"]) is None or type(obj["id"]) is not str:
                raise ValueError
            return Frame("publish",obj["room"],obj["id"],"binary",body=body)
        if len(raw.encode("utf-8"))>MAX_FRAME:
            raise ValueError
        obj = decode(raw)
        if type(obj) is not dict or type(obj.get("room")) is not str or LABEL.fullmatch(obj["room"]) is None:
            raise ValueError
        op = obj.get("type")
        if op in ("join","leave") and set(obj) == {"type","room"}:
            return Frame(op,obj["room"])
        if op == "send" and set(obj) == {"type","room","id","text"} and type(obj["id"]) is str and type(obj["text"]) is str:
            return Frame("publish",obj["room"],obj["id"],"text",obj["text"],obj["text"].encode("utf-8"))
    except (ValueError,UnicodeError,RecursionError):
        pass
    raise Refused("invalid_frame")


def event(row):
    meta = {"type":"event","room":row["room"],"actor":row["actor"],"id":row["msg_id"],"seq":row["seq"]}
    if row["kind"] == "binary":
        return binary_header(meta,row["body"])
    return encoded({**meta,"text":row["body"].decode("utf-8")}).decode()
