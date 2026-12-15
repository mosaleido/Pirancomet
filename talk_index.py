# -*- coding: utf-8 -*-
"""Search conversation records and non-conversation text with a SQLite index (BM25). This file is the only writer of the index.

Material
- Conversation records (Claude Code transcripts). Nothing is discarded; each utterance is kept as one row with a speaker label.
- Non-conversation text (what text_import.py placed in data/text). Its label is "document".
- For topic search it also keeps "clusters": the utterances of one conversation (or one document) grouped 8 at a time, sliding by 4.
- Score = BM25 (frequent words weigh less) x a recency weight (half-life 30 days, floor 0.3; changeable in config.yaml).

Write rules (to avoid contention)
- The only entry points that write to the index are build / ingest / relabel in this file. Each takes the write lock (index/write.lock).
- The search entry point (search) opens the index read-only. It writes nothing while searching.
- If the lock cannot be taken, it gives up after the wait time (the caller is picked up again by the next round).

    python talk_index.py --build          # rebuild the whole index
    python talk_index.py --refresh        # round entry point: add what is missing and reapply labels (full rebuild every 24 hours)
    python talk_index.py "search words"   # search by topic
    python talk_index.py "search words" --who document    # search only non-conversation text
"""
import argparse
import datetime as dt
import glob
import io
import json
import os
import re
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import paths

HALF_DAYS = paths.num("half_days", 30)
FLOOR = paths.num("floor", 0.3)
SEG_SIZE = paths.num("seg_size", 8)
SEG_STEP = paths.num("seg_step", 4)
FULL_HOURS = paths.num("full_rebuild_hours", 24)

KIND_NAME = {
    "human": "user", "human_legacy": "user",
    "popup_answer": "dialog_answer",
    "ai": "AI", "ai_thinking": "AI_thinking",
    "subagent": "subagent", "subagent_prompt": "subagent_request",
    "subagent_thinking": "subagent_thinking",
    "coordinator": "coordinator", "peer": "other_session", "plugin": "extension",
    "task": "background_task_notice", "hook": "hook", "queued": "hook",
    "sdk": "other_entrypoint_machine", "scheduled": "scheduled", "machine": "machine",
    "tool_use": "tool_call", "tool_result": "tool_result", "summary": "summary",
    "document": "document",
}
WHO = {}
for _k, _v in KIND_NAME.items():
    WHO.setdefault(_v, []).append(_k)
WHO["machine"] = ["machine", "sdk", "hook", "queued", "task", "plugin", "scheduled"]
SEG_KINDS = ("human", "human_legacy", "popup_answer", "ai", "document")
TAGS = ("approval", "rejection", "request", "criticism_or_complaint", "opinion_or_preference", "question", "event_report")

PFX = re.compile(r"^\s*(<cross-session-message|<agent-message|\[Subagent hand-back\]|<task-notification|"
                 r"<system-reminder|<local-command|<ide_|<command-name|\[SYSTEM NOTIFICATION|"
                 r"\[Request interrupted|Stop hook feedback|Another Claude session|The coordinator sent|"
                 r"\[Workflow harness|\[Cross-session)")
TOK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uff66-\uff9f]+|[A-Za-z0-9_\-\.]+")
HIRA = re.compile(r"^[\u3040-\u309f]+$")


def db_path():
    return os.path.join(paths.index_dir(), "talk-index.sqlite3")


def toks(s):
    out = []
    for m in TOK.finditer(s or ""):
        w = m.group(0)
        if w[0].isascii():
            out.append(w.lower())
        elif len(w) == 1:
            out.append(w)
        else:
            out += [w[i:i + 2] for i in range(len(w) - 1)]
    return out



def _kind_user(d, text, sub):
    o = d.get("origin") or {}
    k = o.get("kind")
    to = d.get("turnOrigin")
    if sub:
        if k == "coordinator":
            return "coordinator"
        return "hook" if d.get("isMeta") else "subagent_prompt"
    if k == "plugin":
        return "plugin"
    if k == "task-notification" or to == "task_notification":
        return "task"
    if k == "peer" or to == "peer":
        return "peer"
    if to == "scheduled":
        return "scheduled"
    if to == "sdk" or d.get("entrypoint") == "sdk-cli":
        return "sdk"
    if d.get("isMeta"):
        return "hook"
    if d.get("isCompactSummary"):
        return "summary"
    if PFX.match(text):
        return "machine"
    if k == "human" or to == "human" or d.get("promptSource") == "typed":
        return "human"
    return "human_legacy"


def rows_from_lines(lines, sub, seat, names, cut=2000):
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        cwd = d.get("cwd") or ""
        for r in _rows_one(d, sub, seat, names, cut):
            yield r + (cwd,)


def _rows_one(d, sub, seat, names, cut):
    def _c(s):
        return s if cut is None else s[:cut]
    t = d.get("type")
    if t not in ("user", "assistant", "attachment"):
        return
    ts, sess, agent = d.get("timestamp") or "", d.get("sessionId") or "", d.get("agentId") or ""
    if t == "attachment":
        a = d.get("attachment") or {}
        at = a.get("type")
        if at in ("hook_additional_context", "hook_system_message", "hook_blocking_error"):
            c = a.get("content")
            yield ts, seat, sess, "hook", agent, c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
        elif at == "queued_command":
            c = a.get("prompt")
            yield ts, seat, sess, "queued", agent, c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
        return
    c = (d.get("message") or {}).get("content")
    if isinstance(c, str):
        c = [{"type": "text", "text": c}]
    if not isinstance(c, list):
        return
    for b in c:
        if not isinstance(b, dict):
            continue
        bt = b.get("type")
        if bt == "text":
            s = b.get("text") or ""
            k = _kind_user(d, s, sub) if t == "user" else ("subagent" if sub else "ai")
            yield ts, seat, sess, k, agent, s
        elif bt == "thinking" and t == "assistant":
            yield ts, seat, sess, ("subagent_thinking" if sub else "ai_thinking"), agent, b.get("thinking") or ""
        elif bt == "tool_use":
            names[b.get("id")] = b.get("name") or ""
            yield ts, seat, sess, "tool_use", agent, "%s %s" % (
                b.get("name") or "", _c(json.dumps(b.get("input"), ensure_ascii=False)))
        elif bt == "tool_result":
            rc = b.get("content")
            if isinstance(rc, list):
                rc = " ".join(x.get("text", "") for x in rc if isinstance(x, dict))
            k = "popup_answer" if names.get(b.get("tool_use_id")) == "AskUserQuestion" else "tool_result"
            yield ts, seat, sess, k, agent, _c(rc or "") if isinstance(rc, str) else ""


def _rows_of(f):
    parts = f.replace("\\", "/").split("/")
    sub = "subagents" in parts
    root = paths.transcripts().replace("\\", "/").rstrip("/")
    rel = f.replace("\\", "/")[len(root):].lstrip("/") if f.replace("\\", "/").startswith(root) else ""
    seat = rel.split("/")[0] if rel else ""
    try:
        fh = io.open(f, encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for r in rows_from_lines(fh, sub, seat, {}):
            yield r[:6]


def _seat_of_cwd(cwd):
    return re.sub(r"[^A-Za-z0-9]", "-", cwd or "")



def _data_root():
    return paths.data_dir()


def _data_files():
    out = []
    for kind in ("talk", "text"):
        out += glob.glob(os.path.join(_data_root(), kind, "*", "*.jsonl"))
    return out


def _rel(f):
    return os.path.relpath(f, _data_root()).replace("\\", "/")


_DATA_KEY = re.compile(r"^(talk|text)/[0-9]{4}-[0-9]{2}/[^/\\:]+\.jsonl$")


def data_key(path):
    if not path:
        return None
    p = str(path).replace("\\", "/")
    if os.path.isabs(p) or re.match(r"^[A-Za-z]:", p):
        root = _data_root().replace("\\", "/").rstrip("/") + "/"
        if not os.path.normcase(p).startswith(os.path.normcase(root)):
            return None
        p = p[len(root):]
    return p if _DATA_KEY.match(p) and ".." not in p else None


def _label_root():
    return os.path.join(_data_root(), "talk_labels")


def _label_files():
    return [f for f in glob.glob(os.path.join(_label_root(), "*", "*.jsonl"))
            if os.path.basename(os.path.dirname(f)) != "_state"]



_LAB = {"sig": None, "map": {}, "seen": 0}


def labels():
    files = _label_files()
    try:
        sig = (len(files), max((os.path.getmtime(f) for f in files), default=0))
    except OSError:
        sig = None
    if sig is not None and sig == _LAB["sig"]:
        return _LAB["map"]
    m = {}
    for f in files:
        try:
            for line in io.open(f, encoding="utf-8", errors="replace"):
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("sess") and d.get("utc"):
                    m[(d["sess"], d["utc"])] = (list(d.get("tags") or []), d.get("topic") or "")
        except OSError:
            continue
    _LAB.update(sig=sig, map=m)
    return m


def _with_topic(sess, ts, text):
    now = time.time()
    if now - _LAB["seen"] > 30:
        labels()
        _LAB["seen"] = now
    lab = _LAB["map"].get((sess, ts))
    return (text or "") + ((" " + lab[1]) if lab and lab[1] else "")


def _has_topic(sess, ts):
    lab = _LAB["map"].get((sess, ts))
    return bool(lab and lab[1])



class Busy(Exception):
    pass


class _WriteLock:
    STALE = 3600

    def __init__(self, wait):
        self.wait = wait
        self.path = os.path.join(paths.index_dir(), "write.lock")

    def __enter__(self):
        os.makedirs(paths.index_dir(), exist_ok=True)
        end = time.time() + self.wait
        while True:
            try:
                if time.time() - os.path.getmtime(self.path) > self.STALE:
                    os.remove(self.path)
            except OSError:
                pass
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return self
            except (FileExistsError, PermissionError):
                if time.time() >= end:
                    raise Busy("another process is writing to the index")
                time.sleep(0.2)

    def __exit__(self, *a):
        try:
            os.remove(self.path)
        except OSError:
            pass


def _schema(db, journal=True):
    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(t, tokenize='unicode61')")
    db.execute("CREATE TABLE IF NOT EXISTS meta(id INTEGER PRIMARY KEY, ts TEXT, seat TEXT, sess TEXT, "
               "kind TEXT, agent TEXT, text TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_kind ON meta(kind)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_ts ON meta(ts)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_sess ON meta(sess, ts)")
    db.execute("CREATE INDEX IF NOT EXISTS ix_dedupe ON meta(sess, kind)")
    db.execute("CREATE TABLE IF NOT EXISTS seg(id INTEGER PRIMARY KEY, sess TEXT, seat TEXT, ts0 TEXT, ts1 TEXT, ids TEXT)")
    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS segf USING fts5(t, tokenize='unicode61')")
    db.execute("CREATE INDEX IF NOT EXISTS ix_seg_sess ON seg(sess)")
    db.execute("CREATE TABLE IF NOT EXISTS ingested(path TEXT PRIMARY KEY, off INTEGER)")
    db.execute("CREATE TABLE IF NOT EXISTS labeled(path TEXT PRIMARY KEY, off INTEGER)")
    db.execute("CREATE TABLE IF NOT EXISTS topiced(id INTEGER PRIMARY KEY)")
    db.execute("CREATE TABLE IF NOT EXISTS stamp(k TEXT PRIMARY KEY, v TEXT)")


def _connect_write():
    db = sqlite3.connect(db_path(), timeout=30)
    _schema(db)
    return db


def _put_segs(db, sess):
    old = [r[0] for r in db.execute("SELECT id FROM seg WHERE sess=?", (sess,))]
    if old:
        db.executemany("DELETE FROM segf WHERE rowid=?", [(i,) for i in old])
        db.execute("DELETE FROM seg WHERE sess=?", (sess,))
    marks = ",".join("?" * len(SEG_KINDS))
    rows = db.execute("SELECT id, sess, seat, ts, text FROM meta WHERE sess=? AND kind IN (%s) ORDER BY ts, id"
                      % marks, (sess,) + SEG_KINDS).fetchall()
    if not rows:
        return
    sid = (db.execute("SELECT max(id) FROM seg").fetchone()[0] or 0)
    for i in range(0, max(1, len(rows) - SEG_STEP), SEG_STEP):
        w = rows[i:i + SEG_SIZE]
        sid += 1
        db.execute("INSERT INTO seg VALUES(?,?,?,?,?,?)",
                   (sid, w[0][1], w[0][2], w[0][3], w[-1][3], ",".join(str(x[0]) for x in w)))
        db.execute("INSERT INTO segf(rowid,t) VALUES(?,?)",
                   (sid, " ".join(t for x in w for t in toks(_with_topic(x[1], x[3], x[4][:1500])))))



def _ingest_one(db, key, off, touched, cache):
    f = os.path.join(_data_root(), *key.split("/"))
    try:
        size = os.path.getsize(f)
    except OSError:
        return 0
    if size <= off:
        return 0
    with open(f, "rb") as fh:
        fh.seek(off)
        b = fh.read()
    cut = b.rfind(b"\n")
    if cut < 0:
        return 0
    b = b[:cut + 1]
    added = 0
    for line in b.decode("utf-8", "replace").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        s, kind, sess = (d.get("text") or "").strip(), d.get("kind") or "", d.get("sess") or ""
        if not s:
            continue
        if db.execute("SELECT 1 FROM meta WHERE sess=? AND kind=? AND substr(text,1,200)=? LIMIT 1",
                      (sess, kind, s[:200])).fetchone():
            continue
        cache["rid"] += 1
        rid = cache["rid"]
        db.execute("INSERT INTO fts(rowid,t) VALUES(?,?)", (rid, " ".join(toks(_with_topic(sess, d.get("utc") or "", s)))))
        if _has_topic(sess, d.get("utc") or ""):
            db.execute("INSERT OR IGNORE INTO topiced VALUES(?)", (rid,))
        db.execute("INSERT INTO meta VALUES(?,?,?,?,?,?,?)",
                   (rid, d.get("utc") or "", _seat_of_cwd(d.get("cwd")), sess, kind,
                    d.get("agent") or "", s[:4000]))
        added += 1
        if kind in SEG_KINDS:
            touched.add(sess)
    db.execute("INSERT OR REPLACE INTO ingested VALUES(?,?)", (key, off + len(b)))
    return added


def _ingest_keys(db, keys):
    if keys is None:
        keys = [_rel(f) for f in _data_files()]
    done = dict(db.execute("SELECT path, off FROM ingested"))
    cache = {"rid": db.execute("SELECT max(id) FROM meta").fetchone()[0] or 0}
    added, touched = 0, set()
    for key in keys:
        added += _ingest_one(db, key, int(done.get(key, 0)), touched, cache)
    for sess in touched:
        _put_segs(db, sess)
    db.commit()
    return added


def ingest_file(path, wait=5):
    key = data_key(path)
    if not key:
        raise ValueError("not talk/<month>/<name>.jsonl or text/<month>/<name>.jsonl inside data: %s" % path)
    with _WriteLock(wait):
        db = _connect_write()
        try:
            return _ingest_keys(db, [key])
        finally:
            db.close()


def ingest(wait=60):
    with _WriteLock(wait):
        db = _connect_write()
        try:
            return _ingest_keys(db, None)
        finally:
            db.close()


def relabel(wait=60):
    with _WriteLock(wait):
        db = _connect_write()
        try:
            done = dict(db.execute("SELECT path, off FROM labeled"))
            new, offs = {}, {}
            for f in _label_files():
                key = os.path.relpath(f, _label_root()).replace("\\", "/")
                off = int(done.get(key, 0))
                try:
                    size = os.path.getsize(f)
                except OSError:
                    continue
                if size <= off:
                    continue
                with open(f, "rb") as fh:
                    fh.seek(off)
                    b = fh.read()
                cut = b.rfind(b"\n")
                if cut < 0:
                    continue
                b = b[:cut + 1]
                for line in b.decode("utf-8", "replace").splitlines():
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if d.get("sess") and d.get("utc") and d.get("topic"):
                        new[(d["sess"], d["utc"])] = d["topic"]
                offs[key] = off + len(b)
            labels()
            _LAB["seen"] = time.time()
            n, touched = 0, set()
            for (sess, utc), topic in new.items():
                tail = " ".join(toks(topic))
                if not tail:
                    continue
                for rid, in db.execute("SELECT id FROM meta WHERE sess=? AND ts=?", (sess, utc)).fetchall():
                    if db.execute("SELECT 1 FROM topiced WHERE id=?", (rid,)).fetchone():
                        continue
                    row = db.execute("SELECT t FROM fts WHERE rowid=?", (rid,)).fetchone()
                    old = row[0] if row else ""
                    db.execute("DELETE FROM fts WHERE rowid=?", (rid,))
                    db.execute("INSERT INTO fts(rowid,t) VALUES(?,?)", (rid, (old + " " + tail).strip()))
                    db.execute("INSERT OR IGNORE INTO topiced VALUES(?)", (rid,))
                    n += 1
                    touched.add(sess)
            for sess in touched:
                _put_segs(db, sess)
            db.executemany("INSERT OR REPLACE INTO labeled VALUES(?,?)", list(offs.items()))
            db.commit()
            return n
        finally:
            db.close()


def _built_at():
    if not os.path.exists(db_path()):
        return None
    try:
        db = sqlite3.connect("file:%s?mode=ro" % db_path().replace("\\", "/"), uri=True, timeout=10)
        try:
            r = db.execute("SELECT v FROM stamp WHERE k='built'").fetchone()
        finally:
            db.close()
        return paths.parse_time((r[0] or "").replace(" ", "T", 1), naive=paths.LEGACY) if r else None
    except (sqlite3.Error, ValueError, TypeError):
        return None


def refresh():
    built = _built_at()
    if built is None or not (-dt.timedelta(minutes=6) <= paths.now_utc() - built < dt.timedelta(hours=FULL_HOURS)):
        return ("build",) + build()
    return ("incremental", ingest(), relabel())


def build(wait=600):
    with _WriteLock(wait):
        _LAB["seen"] = 0
        os.makedirs(paths.index_dir(), exist_ok=True)
        out = db_path()
        tmp = out + ".tmp"
        for p in (tmp, tmp + "-journal"):
            if os.path.exists(p):
                os.remove(p)
        db = sqlite3.connect(tmp)
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA synchronous=OFF")
        db.execute("CREATE VIRTUAL TABLE fts USING fts5(t, tokenize='unicode61')")
        db.execute("CREATE TABLE meta(id INTEGER PRIMARY KEY, ts TEXT, seat TEXT, sess TEXT, kind TEXT, agent TEXT, text TEXT)")
        seen, rid, bf, bm, tp = set(), 0, [], [], []

        def put(ts, seat, sess, kind, agent, s):
            nonlocal rid
            s = (s or "").strip()
            if not s:
                return
            key = (sess, kind[:5], s[:200])
            if key in seen:
                return
            seen.add(key)
            rid += 1
            bf.append((rid, " ".join(toks(_with_topic(sess, ts, s)))))
            if _has_topic(sess, ts):
                tp.append((rid,))
            bm.append((rid, ts, seat, sess, kind, agent, s[:4000]))
            if len(bf) >= 20000:
                db.executemany("INSERT INTO fts(rowid,t) VALUES(?,?)", bf)
                db.executemany("INSERT INTO meta VALUES(?,?,?,?,?,?,?)", bm)
                bf.clear()
                bm.clear()

        for f in glob.glob(os.path.join(paths.transcripts(), "**", "*.jsonl"), recursive=True):
            for r in _rows_of(f):
                put(*r)
        if bf:
            db.executemany("INSERT INTO fts(rowid,t) VALUES(?,?)", bf)
            db.executemany("INSERT INTO meta VALUES(?,?,?,?,?,?,?)", bm)
        db.execute("CREATE INDEX ix_kind ON meta(kind)")
        db.execute("CREATE INDEX ix_ts ON meta(ts)")
        db.execute("CREATE INDEX ix_sess ON meta(sess, ts)")
        db.execute("CREATE INDEX ix_dedupe ON meta(sess, kind)")
        db.execute("CREATE TABLE seg(id INTEGER PRIMARY KEY, sess TEXT, seat TEXT, ts0 TEXT, ts1 TEXT, ids TEXT)")
        db.execute("CREATE VIRTUAL TABLE segf USING fts5(t, tokenize='unicode61')")
        marks = ",".join("?" * len(SEG_KINDS))
        cur, rows, sid = None, [], 0

        def flush():
            nonlocal sid
            if not rows:
                return
            for i in range(0, max(1, len(rows) - SEG_STEP), SEG_STEP):
                w = rows[i:i + SEG_SIZE]
                sid += 1
                db.execute("INSERT INTO seg VALUES(?,?,?,?,?,?)",
                           (sid, w[0][1], w[0][2], w[0][3], w[-1][3], ",".join(str(x[0]) for x in w)))
                db.execute("INSERT INTO segf(rowid,t) VALUES(?,?)",
                           (sid, " ".join(t for x in w for t in toks(_with_topic(x[1], x[3], x[4][:1500])))))
        for r in db.execute("SELECT id, sess, seat, ts, text FROM meta WHERE kind IN (%s) ORDER BY sess, ts, id"
                            % marks, SEG_KINDS).fetchall():
            if r[1] != cur:
                flush()
                cur, rows = r[1], []
            rows.append(r)
        flush()
        db.execute("CREATE INDEX ix_seg_sess ON seg(sess)")
        db.execute("CREATE TABLE ingested(path TEXT PRIMARY KEY, off INTEGER)")
        db.execute("CREATE TABLE labeled(path TEXT PRIMARY KEY, off INTEGER)")
        db.execute("CREATE TABLE topiced(id INTEGER PRIMARY KEY)")
        db.executemany("INSERT INTO topiced VALUES(?)", tp)
        db.execute("CREATE TABLE stamp(k TEXT PRIMARY KEY, v TEXT)")
        db.execute("INSERT INTO stamp VALUES('built', ?)", (paths.utc_text(),))
        db.commit()
        db.close()
        for i in range(20):
            try:
                os.replace(tmp, out)
                break
            except PermissionError:
                if i == 19:
                    raise
                time.sleep(0.5)
        db = _connect_write()
        try:
            _ingest_keys(db, None)
        finally:
            db.close()
    relabel(wait=60)
    db = sqlite3.connect(out)
    try:
        return (db.execute("SELECT count(*) FROM meta").fetchone()[0],
                db.execute("SELECT count(*) FROM seg").fetchone()[0])
    finally:
        db.close()



def _local(ts):
    t = paths.parse_time(ts)
    return paths.to_local(t) if t else None


def _utc(text):
    return paths.local_input_to_utc_text(text)


def _weight(ts, now):
    t = paths.parse_time(ts)
    if t is None:
        return FLOOR
    age = max(0.0, (now - t).total_seconds() / 86400)
    return max(FLOOR, 0.5 ** (age / HALF_DAYS))


def _kinds(who):
    if not who:
        return None
    out = []
    for w in who:
        if w not in WHO:
            raise ValueError("who accepts only: %s" % ", ".join(sorted(WHO)))
        out += WHO[w]
    return out


def _tag_filter(db, tags):
    bad = [t for t in tags if t not in TAGS]
    if bad:
        raise ValueError("tags accepts only: %s" % ", ".join(TAGS))
    want = set(tags)
    lab = labels()
    db.execute("CREATE TEMP TABLE IF NOT EXISTS lab(k TEXT PRIMARY KEY)")
    db.execute("CREATE TEMP TABLE IF NOT EXISTS laball(k TEXT PRIMARY KEY)")
    db.execute("DELETE FROM lab")
    db.execute("DELETE FROM laball")
    db.executemany("INSERT OR IGNORE INTO lab VALUES(?)",
                   [("%s|%s" % k,) for k, (tg, _) in lab.items() if want.intersection(tg)])
    db.executemany("INSERT OR IGNORE INTO laball VALUES(?)", [("%s|%s" % k,) for k in lab])
    return (" AND ((m.sess || '|' || m.ts) IN (SELECT k FROM lab)"
            " OR (m.sess || '|' || m.ts) NOT IN (SELECT k FROM laball))")


def _line(ts, seat, kind, text, cut, sess=None):
    t = _local(ts)
    s = " ".join((text or "").split())
    if cut and len(s) > cut:
        s = s[:cut] + "..."
    lab = labels().get((sess, ts)) if sess else None
    mark = " | tags: %s | topic: %s" % (", ".join(lab[0]), lab[1]) if lab else (
        " | not yet labeled" if sess and kind in WHO["user"] else "")
    return "[%s %s / %s%s] %s" % (t.strftime("%Y-%m-%d %H:%M") if t else "unknown time", seat or "-",
                                 KIND_NAME.get(kind, kind), mark, s)


def _open():
    if not os.path.exists(db_path()):
        raise FileNotFoundError("The index does not exist yet (%s). Create it with python talk_index.py --build" % db_path())
    return sqlite3.connect("file:%s?mode=ro" % db_path().replace("\\", "/"), uri=True, timeout=10)


def _match(q):
    tk = [t for t in dict.fromkeys(toks(q)) if not HIRA.match(t)]
    return " OR ".join('"%s"' % t.replace('"', "") for t in tk)


def _where(kinds, since, until, seat):
    w, a = [], []
    if kinds:
        w.append("m.kind IN (%s)" % ",".join("?" * len(kinds)))
        a += kinds
    if since:
        w.append("m.ts >= ?")
        a.append(_utc(since))
    if until:
        w.append("m.ts < ?")
        a.append(_utc(until))
    if seat:
        w.append("m.seat LIKE ?")
        a.append("%" + seat + "%")
    return (" AND " + " AND ".join(w)) if w else "", a


def search(q="", how="topic", who=None, since=None, until=None, seat=None, limit=None, offset=0, cut=300, tags=None):
    if how not in ("topic", "utterance", "verbatim", "period"):
        raise ValueError("how accepts only topic, utterance, verbatim, period (topic if omitted)")
    db = _open()
    now = paths.now_utc()
    kinds = _kinds(who)
    if tags:
        kinds = WHO["user"]
    try:
        tf = _tag_filter(db, tags) if tags else ""
        tnote = ", tags=%s" % ",".join(tags) if tags else ""
        built = (db.execute("SELECT v FROM stamp WHERE k='built'").fetchone() or ["unknown"])[0]
        bt = paths.parse_time(built.replace(" ", "T", 1), naive=paths.LEGACY)
        built = paths.to_local(bt).strftime("%Y-%m-%d %H:%M") if bt else built
        if how == "verbatim":
            if not q:
                raise ValueError("verbatim requires q to be the exact text to match")
            ks = kinds or WHO["user"] + WHO["document"]
            wh, a = _where(ks, since, until, seat)
            wh += tf
            rows = db.execute("SELECT m.ts, m.seat, m.kind, m.text, m.sess FROM meta m WHERE instr(m.text, ?) > 0%s "
                              "ORDER BY m.ts DESC LIMIT ? OFFSET ?" % wh,
                              [q] + a + [limit or 20, offset]).fetchall()
            head = "[verbatim] %s (%s%s, near matches are not returned, times in %s)" % ("%d found" % len(rows) if rows else "none found",
                                                          ", ".join(who or ["user", "document"]), tnote, paths.zone_label())
            return head, [_line(*r[:4], cut=0, sess=r[4]) for r in rows]
        if how == "period" or (not q and (since or until)):
            ks = kinds or WHO["user"] + WHO["document"]
            wh, a = _where(ks, since, until, seat)
            wh += tf
            if q:
                wh += " AND instr(m.text, ?) > 0"
                a.append(q)
            rows = db.execute("SELECT m.ts, m.seat, m.kind, m.text, m.sess FROM meta m WHERE 1=1%s ORDER BY m.ts LIMIT ? OFFSET ?"
                              % wh, a + [limit or 30, offset]).fetchall()
            n = db.execute("SELECT count(*) FROM meta m WHERE 1=1%s" % wh, a).fetchone()[0]
            head = "[period] %s to %s (%s), %s%s, items %d-%d of %d (for more, offset=%d)" % (
                since or "the beginning", until or "now", paths.zone_label(), ", ".join(who or ["user", "document"]), tnote,
                offset + 1, offset + len(rows), n, offset + len(rows))
            return head, [_line(*r[:4], cut=cut, sess=r[4]) for r in rows]
        m = _match(q)
        if not m:
            raise ValueError("Pass the search words in q (words made only of hiragana are not used)")
        if how == "utterance":
            wh, a = _where(kinds, since, until, seat)
            wh += tf
            rows = db.execute("SELECT m.ts, m.seat, m.kind, m.text, bm25(fts), m.sess FROM fts JOIN meta m ON m.id=fts.rowid "
                              "WHERE fts MATCH ?%s ORDER BY 5 LIMIT 3000" % wh, [m] + a).fetchall()
            sc = sorted(((-r[4] * _weight(r[0], now), r) for r in rows), key=lambda x: -x[0])
            sc = sc[offset:offset + (limit or 10)]
            head = "[searched by utterance] %s%s, top %d, times in %s" % (", ".join(who) if who else ("user" if tags else "all labels"), tnote, len(sc), paths.zone_label())
            return head, [_line(*r[:4], cut=cut, sess=r[5]) for _, r in sc]
        w2, a2 = [], []
        if since:
            w2.append("s.ts1 >= ?")
            a2.append(_utc(since))
        if until:
            w2.append("s.ts0 < ?")
            a2.append(_utc(until))
        if seat:
            w2.append("s.seat LIKE ?")
            a2.append("%" + seat + "%")
        wh2 = (" AND " + " AND ".join(w2)) if w2 else ""
        rows = db.execute("SELECT s.id, s.ts1, s.ids, bm25(segf) FROM segf JOIN seg s ON s.id=segf.rowid "
                          "WHERE segf MATCH ?%s ORDER BY 4 LIMIT 2000" % wh2, [m] + a2).fetchall()
        sc = sorted(((-r[3] * _weight(r[1], now), r) for r in rows), key=lambda x: -x[0])
        out, used = [], set()
        n = 0
        for _, (sid, ts1, ids, _b) in sc:
            idl = [int(x) for x in ids.split(",")]
            if used.intersection(idl):
                continue
            used.update(idl)
            n += 1
            if n <= offset:
                continue
            got = db.execute("SELECT ts, seat, kind, text, sess FROM meta WHERE id IN (%s) ORDER BY ts, id"
                             % ",".join("?" * len(idl)), idl).fetchall()
            if tags:
                lab = labels()
                if not any(g[2] in WHO["user"] and ((g[4], g[0]) not in lab
                                                      or set(tags).intersection(lab[(g[4], g[0])][0]))
                           for g in got):
                    continue
            elif kinds:
                got = [g for g in got if g[2] in kinds]
            if not got:
                continue
            out.append("-- cluster %d" % (n))
            out += [_line(*g[:4], cut=cut, sess=g[4]) for g in got]
            if n - offset >= (limit or 3):
                break
        head = "[conversations searched by topic] top %d clusters (the 8 surrounding utterances of one conversation, newer first)%s%s" % (
            n - offset if n > offset else 0, ", %s only" % ", ".join(who) if who and not tags else "",
            ", only clusters containing utterances tagged %s" % ", ".join(tags) if tags else "")
        return head + ". The index was built at %s, times in %s" % (built, paths.zone_label()), out
    finally:
        db.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("q", nargs="?", default="")
    ap.add_argument("--build", action="store_true", help="rebuild the whole index")
    ap.add_argument("--refresh", action="store_true", help="round entry point. Add what is missing and reapply labels")
    ap.add_argument("--how", default="topic", choices=("topic", "utterance", "verbatim", "period"))
    ap.add_argument("--who", nargs="*")
    ap.add_argument("--since")
    ap.add_argument("--until")
    ap.add_argument("--seat")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--tags", nargs="*")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    if a.build:
        t0 = time.time()
        r, s = build()
        print("Index built: %d rows, %d clusters (%.1f s) -> %s" % (r, s, time.time() - t0, db_path()))
        return 0
    if a.refresh:
        t0 = time.time()
        try:
            r = refresh()
        except Busy as e:
            print("Skipped this time: %s" % e)
            return 0
        if r[0] == "build":
            print("Rebuilt the whole index: %d rows, %d clusters (%.1f s)" % (r[1], r[2], time.time() - t0))
        else:
            print("Added: %d rows, labels reapplied: %d rows (%.1f s)" % (r[1], r[2], time.time() - t0))
        return 0
    head, lines = search(a.q, a.how, a.who, a.since, a.until, a.seat, a.limit, tags=a.tags)
    print(head)
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
