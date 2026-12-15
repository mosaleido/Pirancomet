# -*- coding: utf-8 -*-
import datetime as dt
import glob
import io
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import paths

INGEST_WAIT = 5


def roots():
    return paths.primary_dir(), os.path.join(paths.data_dir(), "talk")


def _ignore_all(root):
    os.makedirs(root, exist_ok=True)
    p = os.path.join(root, ".gitignore")
    if not os.path.exists(p):
        with io.open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write("# Do not commit conversation records to git (they may contain password- or token-like strings, and they are large). Placed by talk_capture.py\n*\n")


def _start_name(path, sess):
    try:
        with io.open(path, encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i > 200:
                    break
                try:
                    ts = json.loads(line).get("timestamp")
                except (ValueError, AttributeError):
                    continue
                if ts:
                    t = paths.parse_time(ts)
                    if t is None:
                        continue
                    t = t.astimezone(paths.UTC)
                    return "%s_%s" % (t.strftime("%Y-%m-%d_%H%M"), sess)
    except OSError:
        pass
    t = dt.datetime.fromtimestamp(os.path.getctime(path), dt.timezone.utc)
    return "%s_%s" % (t.strftime("%Y-%m-%d_%H%M"), sess)


def _new_bytes(path, offset):
    with open(path, "rb") as f:
        f.seek(offset)
        b = f.read()
    cut = b.rfind(b"\n")
    return b[:cut + 1] if cut >= 0 else b""


def capture(transcript, sess, grew=None):
    import talk_index
    prim, data = roots()
    _ignore_all(prim)
    _ignore_all(data)
    sdir = os.path.join(data, "_state")
    os.makedirs(sdir, exist_ok=True)
    spath = os.path.join(sdir, "%s.json" % sess)
    try:
        with io.open(spath, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    name = st.get("name") or _start_name(transcript, sess)
    month = name[:7]
    st["name"] = name
    offs = st.setdefault("files", {})
    names = st.setdefault("names", {})
    seat = os.path.basename(os.path.dirname(transcript))
    pfile = os.path.join(prim, month, name + ".jsonl")
    dfile = os.path.join(data, month, name + ".jsonl")
    os.makedirs(os.path.dirname(pfile), exist_ok=True)
    os.makedirs(os.path.dirname(dfile), exist_ok=True)

    srcs = [(transcript, pfile, False)]
    subdir = os.path.join(os.path.splitext(transcript)[0], "subagents")
    for f in sorted(glob.glob(os.path.join(subdir, "*.jsonl"))):
        srcs.append((f, os.path.join(prim, month, name, "subagents", os.path.basename(f)), True))

    added = 0
    for src, dst, sub in srcs:
        key = os.path.basename(src)
        off = int(offs.get(key, 0))
        try:
            size = os.path.getsize(src)
        except OSError:
            continue
        if size < off:
            off = size
        if size == off:
            continue
        b = _new_bytes(src, off)
        if not b:
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "ab") as f:
            f.write(b)
        lines = b.decode("utf-8", "replace").splitlines()
        out = []
        for ts, _seat, s_id, kind, agent, text, cwd in talk_index.rows_from_lines(lines, sub, seat, names, cut=None):
            text = (text or "").strip()
            if not text:
                continue
            out.append(json.dumps({"utc": ts, "cwd": cwd, "sess": s_id or sess, "kind": kind,
                                   "who": talk_index.KIND_NAME.get(kind, kind), "agent": agent,
                                   "text": text}, ensure_ascii=False))
        if out:
            with io.open(dfile, "a", encoding="utf-8", newline="\n") as f:
                f.write("\n".join(out) + "\n")
            added += len(out)
            if grew is not None and not grew:
                grew.append("%s/%s.jsonl" % (month, name))
        offs[key] = off + len(b)
    st["names"] = {k: v for k, v in names.items() if v == "AskUserQuestion"}
    tmp = spath + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, spath)
    return added


def tell_index(key):
    try:
        import talk_index
        talk_index.ingest_file("talk/" + key, wait=INGEST_WAIT)
        return True
    except Exception as e:
        return "%s: %s" % (type(e).__name__, str(e)[:120])


def main():
    t0 = time.perf_counter()
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", "replace")
        h = json.loads(raw or "{}")
        tp, sess = h.get("transcript_path") or "", h.get("session_id") or ""
        if tp and sess and os.path.isfile(tp):
            grew = []
            n = capture(tp, sess, grew)
            told = tell_index(grew[0]) if grew else None
            _log(sess, h.get("hook_event_name", ""), n, time.perf_counter() - t0, told=told)
    except Exception as e:
        try:
            _log("", "error", 0, time.perf_counter() - t0, "%s: %s" % (type(e).__name__, e))
        except Exception:
            pass
    return 0


def _log(sess, ev, n, sec, err="", told=None):
    _, data = roots()
    p = os.path.join(data, "_state", "capture.log.jsonl")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with io.open(p, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps({"at": paths.utc_text(), "sess": sess,
                            "event": ev, "rows": n, "sec": round(sec, 3),
                            **({"error": err[:300]} if err else {}),
                            **({"told": told} if told is not None else {})}, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    sys.exit(main())
