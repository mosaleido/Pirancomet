# -*- coding: utf-8 -*-
import json
import os
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import talk_index

TOOL = {
    "name": "recall",
    "description": (
        "Search the stored conversation records and the imported texts (documents). "
        "how = topic (default; returns clusters of conversation about the topic) / utterance (one utterance at a time) / "
        "verbatim (only utterances containing the exact sentence in q) / "
        "period (every utterance from since to until, in time order). Pass \"document\" in who to search only non-conversation text, "
        "or \"user\" / \"AI\" to search only that speaker label within conversations. Pass dates in this machine's local time "
        "(2026-08-10 or 2026-08-10 09:30; a trailing Z or +09:00 is also accepted). Displayed times use the same local zone."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "q": {"type": "string", "description": "Search words. Words made only of hiragana do not match"},
            "how": {"type": "string", "enum": ["topic", "utterance", "verbatim", "period"]},
            "who": {"type": "array", "items": {"type": "string"}},
            "since": {"type": "string"}, "until": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string", "enum": list(talk_index.TAGS)}},
            "limit": {"type": "integer"}, "offset": {"type": "integer"},
        },
    },
    "annotations": {"readOnlyHint": True},
}


def recall(a):
    head, lines = talk_index.search(
        q=a.get("q") or "", how=a.get("how") or "topic", who=a.get("who") or None,
        since=a.get("since") or None, until=a.get("until") or None, seat=None,
        limit=a.get("limit") or None, offset=int(a.get("offset") or 0), tags=a.get("tags") or None)
    return head + "\n" + "\n".join(lines)


def handle(msg):
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": (msg.get("params") or {}).get("protocolVersion") or "2025-03-26",
            "capabilities": {"tools": {}}, "serverInfo": {"name": "pirancomet", "version": "0.1"}}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": [TOOL]}}
    if method == "tools/call":
        p = msg.get("params") or {}
        if p.get("name") != "recall":
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool: %s" % p.get("name")}}
        try:
            text, err = recall(p.get("arguments") or {}), False
        except (ValueError, FileNotFoundError) as e:
            text, err = str(e), True
        except Exception as e:
            text, err = "%s: %s" % (type(e).__name__, e), True
        return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}], "isError": err}}
    if mid is None:
        return None
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "unknown method: %s" % method}}


def main():
    inp = sys.stdin.buffer
    out = sys.stdout.buffer
    for raw in inp:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        r = handle(msg)
        if r is not None:
            out.write((json.dumps(r, ensure_ascii=False) + "\n").encode("utf-8"))
            out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
