# -*- coding: utf-8 -*-
"""Attach labels to conversations (called by the round). Labels only; there is no ledger and no theme paper.

For each user utterance in the conversations copied every turn (secondary data, data/talk), it attaches one of the seven tags and a topic.
Labels are placed in data/talk_labels, one utterance per line, one file per conversation; the index refresh (talk_index --refresh) adds them as search material.

One run (one AI call):
  1. Compare each conversation's bookmark (up to which line it is labeled) with the current line count of the copy.
  2. Starting from the most recently active conversation, take everything after the bookmark and move on to the next conversation until the counted text reaches label_max_chars (default 60,000 characters).
  3. At the head of each conversation, attach a few exchanges just before the bookmark as "read only, not labeled".
  4. Call the AI once with no tools (the instruction text is the body of talk_label_agent.md).
     The AI is claude, or, when label_api_url is set, an OpenAI-compatible chat completions endpoint.
  5. Only when labels came back for every user utterance handed over, place the labels and advance the bookmarks. If any is missing, place nothing.
  The AI is called at most once per label_every_hours (default 3 hours).

    python talk_label.py --run      # run once
    python talk_label.py --dry      # only print what would be handed over (does not call the AI)
    python talk_label.py --spawn    # from the round: detach and run once
"""
import argparse
import datetime as dt
import glob
import io
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import paths

LABEL_RUN = True
MAX_CHARS = paths.num("label_max_chars", 60000)
EVERY_HOURS = paths.num("label_every_hours", 3)
WAIT_SEC = paths.num("label_wait_sec", 600)
MODEL = paths.get("label_model", "sonnet")
API_URL = paths.get("label_api_url", "")
API_KEY_ENV = paths.get("label_api_key_env", "")
LEAD_LINES = 6
COUNT_WHO = ("user", "dialog_answer", "AI")
LABEL_WHO = "user"
TAGS = ("approval", "rejection", "request", "criticism_or_complaint", "opinion_or_preference", "question", "event_report")

TALK = os.path.join(paths.data_dir(), "talk")
OUT = os.path.join(paths.data_dir(), "talk_labels")
STATE = os.path.join(OUT, "_state", "bookmarks.json")
RUNS = os.path.join(OUT, "_state", "runs.jsonl")
LOCK = os.path.join(OUT, "_state", "run.lock")
LOCK_STALE = 3600

AGENT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "talk_label_agent.md")


def instruct():
    try:
        with io.open(AGENT, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        raise ValueError("Cannot read the labeling instruction text (%s)" % e)
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end < 0:
            raise ValueError("The front matter of the labeling instruction text is not closed")
        text = text[end + 4:]
    text = text.strip("\n")
    if not text:
        raise ValueError("The body of the labeling instruction text is empty")
    return text + "\n"


class Stop(Exception):
    pass


def _now():
    return paths.utc_text()


def _ignore_all():
    os.makedirs(OUT, exist_ok=True)
    p = os.path.join(OUT, ".gitignore")
    if not os.path.exists(p):
        with io.open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write("# Do not commit conversation labels and bookmarks to git. Placed by talk_label.py\n*\n")


def _jl_append(path, rows):
    _ignore_all()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with io.open(path, "a", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def load_marks():
    try:
        with io.open(STATE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_marks(d):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with io.open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def read_rows(path):
    rows = []
    with io.open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                rows.append(json.loads(line))
            except ValueError:
                rows.append(None)
    return rows


def counted(r):
    return bool(r) and not r.get("agent") and r.get("who") in COUNT_WHO and (r.get("text") or "").strip()


def _who(r):
    return "user" if r.get("who") == LABEL_WHO else r.get("who")


def pick(marks):
    files = sorted((p for p in glob.glob(os.path.join(TALK, "*", "*.jsonl"))
                    if os.path.basename(os.path.dirname(p)) != "_state"),
                   key=os.path.getmtime, reverse=True)
    budget = MAX_CHARS
    out = []
    for p in files:
        if budget <= 0:
            break
        name = os.path.splitext(os.path.basename(p))[0]
        rows = read_rows(p)
        mark = int(marks.get(name) or 0)
        if len(rows) <= mark:
            continue
        if not any(r.get("who") == LABEL_WHO for r in rows[mark:]):
            out.append((name, [], [], len(rows)))
            continue
        lead =[(i + 1, r) for i, r in enumerate(rows[:mark]) if counted(r)][-LEAD_LINES:]
        body, end = [], mark
        for i in range(mark, len(rows)):
            r = rows[i]
            if counted(r):
                n = len(r["text"])
                if n > budget and (body or budget < MAX_CHARS):
                    break
                body.append((i + 1, r))
                budget -= n
            end = i + 1
        if not body and end < len(rows):
            break
        if not any(r.get("who") == LABEL_WHO for _, r in body):
            out.append((name, [], [], end))
            continue
        out.append((name, lead, body, end))
    return out


def build_prompt(batch):
    parts = [instruct()]
    for name, lead, body, _ in batch:
        if not body:
            continue
        parts.append("## Conversation %s" % name)
        if lead:
            parts.append("### Read only")
            parts += ["[L%d %s] %s" % (n, _who(r), r["text"]) for n, r in lead]
        parts.append("### Label these")
        parts += ["[L%d %s] %s" % (n, _who(r), r["text"]) for n, r in body]
    return "\n".join(parts)


def check(batch, ans):
    want = {(name, n) for name, _, body, _ in batch for n, r in body if r.get("who") == LABEL_WHO}
    got = {}
    for a in ans if isinstance(ans, list) else []:
        try:
            key = (str(a["file"]), int(a["line"]))
        except (KeyError, TypeError, ValueError):
            continue
        tags = a.get("tags")
        tags = [t for t in tags if t in TAGS] if isinstance(tags, list) else []
        if key in want and tags:
            got[key] = {"tags": tags, "topic": str(a.get("topic") or "")[:40]}
    return got, len(want - set(got))


def _hours_since_ai():
    last = None
    try:
        for line in io.open(RUNS, encoding="utf-8"):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("mine") and d.get("at"):
                last = d["at"]
    except OSError:
        return 1e9
    if not last:
        return 1e9
    t = paths.parse_time(last, naive=paths.LEGACY)
    if t is None:
        return 1e9
    hours = (paths.now_utc() - t).total_seconds() / 3600
    if hours < -0.1:
        return 1e9
    return max(0.0, hours)


def run_once(dry=False):
    marks = load_marks()
    batch = pick(marks)
    if not batch:
        print("Nothing left to label")
        return 0
    chars = sum(len(r["text"]) for _, _, body, _ in batch for _, r in body)
    mine = sum(1 for _, _, body, _ in batch for _, r in body if r.get("who") == LABEL_WHO)
    print("%d conversations, %d characters, %d user utterances" % (len(batch), chars, mine))
    if dry:
        for name, lead, body, end in batch:
            print("  %s lead lines %d, label lines %d, bookmark -> %d" % (name, len(lead), len(body), end))
        return 0
    row = {"at": _now(), "files": len(batch), "chars": chars, "mine": mine}
    if mine and _hours_since_ai() < EVERY_HOURS:
        print("Less than %d hours since the last AI call. Not running this time" % EVERY_HOURS)
        return 0
    if mine:
        try:
            text, use = ask(build_prompt(batch))
            ans = _parse_list(text)
        except (Stop, ValueError) as e:
            row["stop"] = str(e)
            _jl_append(RUNS, [row])
            print("Stopped: %s" % e)
            return 1
        row.update(use)
        got, missing = check(batch, ans)
        if missing:
            row["stop"] = "%d user utterances got no label back. Bookmarks are not advanced" % missing
            _jl_append(RUNS, [row])
            print(row["stop"])
            return 1
    else:
        got = {}
    at = _now()
    for name, _, body, end in batch:
        rows = [{"line": n, "utc": r.get("utc"), "sess": r.get("sess"),
                 "tags": got[(name, n)]["tags"], "topic": got[(name, n)]["topic"], "at": at}
                for n, r in body if (name, n) in got]
        if rows:
            _jl_append(os.path.join(OUT, name[:7], name + ".jsonl"), rows)
        marks[name] = end
    save_marks(marks)
    row["labeled"] = len(got)
    _jl_append(RUNS, [row])
    print("Placed %d labels" % len(got))
    return 0


def ask(prompt):
    return ask_api(prompt) if API_URL else ask_claude(prompt)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the key to another address, so it is treated as a failure."""

    def redirect_request(self, *args):
        return None


def ask_api(prompt):
    """Error messages never include the key, the URL, or what the server sent back (any of them may contain the key)."""
    headers = {"Content-Type": "application/json"}
    if API_KEY_ENV:
        key = os.environ.get(API_KEY_ENV, "").strip()
        if not key:
            raise Stop("The environment variable named by label_api_key_env is not set")
        headers["Authorization"] = "Bearer " + key
    body = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": prompt}], "stream": False})
    t0 = time.time()
    try:
        url = API_URL.rstrip("/") + "/chat/completions"
        handlers = [_NoRedirect()]
        if urllib.parse.urlsplit(url).hostname in ("localhost", "127.0.0.1", "::1"):
            handlers.append(urllib.request.ProxyHandler({}))  # never send a local call through a proxy
        req = urllib.request.Request(url, data=body.encode("utf-8"), headers=headers)
        with urllib.request.build_opener(*handlers).open(req, timeout=WAIT_SEC) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise Stop("The AI usage limit was reached (HTTP 429)")
        raise Stop("The AI returned HTTP %d. Check label_api_url, label_model and the key" % e.code)
    except Exception as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, socket.timeout):
            raise Stop("The AI did not reply within %d seconds" % WAIT_SEC)
        raise Stop("Cannot call the AI (%s). Check label_api_url and the key" % type(reason).__name__)
    try:
        d = json.loads(raw.decode("utf-8"))
        text = d["choices"][0]["message"]["content"]
        if not isinstance(text, str):
            raise TypeError
        u = d.get("usage") or {}
        use = {"sec": round(time.time() - t0, 1), "in": int(u.get("prompt_tokens") or 0),
               "out": int(u.get("completion_tokens") or 0)}
    except (ValueError, LookupError, TypeError, AttributeError):
        raise Stop("Cannot read the AI reply")
    return text, use


def ask_claude(prompt):
    exe = paths.claude_bin()
    if not exe:
        raise Stop("claude not found (PATH or claude_bin in config.yaml)")
    argv = [exe, "-p", "--model", MODEL, "--output-format", "json", "--tools", "",
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
            "--no-session-persistence"]
    os.makedirs(os.path.dirname(RUNS), exist_ok=True)
    t0 = time.time()
    try:
        p = subprocess.run(argv, input=prompt, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=WAIT_SEC, cwd=os.path.dirname(RUNS))
    except subprocess.TimeoutExpired:
        raise Stop("The AI did not reply within %d seconds" % WAIT_SEC)
    raw = (p.stdout or "") + (p.stderr or "")
    if re.search(r"usage limit|rate limit|limit reached", raw, re.I):
        raise Stop("The AI usage limit was reached")
    try:
        d = json.loads(p.stdout)
    except ValueError:
        raise Stop("Cannot read the AI reply (exit code %s): %s" % (p.returncode, raw[:200]))
    if d.get("is_error"):
        raise Stop("The AI returned a failure: %s" % str(d.get("result"))[:200])
    u = d.get("usage") or {}
    use = {"sec": round(time.time() - t0, 1),
           "in": int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
           + int(u.get("cache_read_input_tokens") or 0),
           "out": int(u.get("output_tokens") or 0)}
    return str(d.get("result") or ""), use


def _parse_list(text):
    t = re.sub(r"^```(?:json)?\s*|\s*```\s*$", "", str(text or "").strip())
    try:
        return json.loads(t)
    except ValueError:
        m = re.search(r"\[.*\]", t, re.S)
        if not m:
            raise ValueError("The reply is not JSON")
        return json.loads(m.group(0))


class _Lock:
    def __enter__(self):
        os.makedirs(os.path.dirname(LOCK), exist_ok=True)
        try:
            if time.time() - os.path.getmtime(LOCK) > LOCK_STALE:
                os.remove(LOCK)
        except OSError:
            pass
        try:
            os.close(os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            raise Stop("The previous run is still going")
        return self

    def __exit__(self, *a):
        try:
            os.remove(LOCK)
        except OSError:
            pass


def spawn():
    if not LABEL_RUN:
        return False
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000008
    try:
        subprocess.Popen([sys.executable, os.path.realpath(__file__), "--run"], cwd=HERE,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags, close_fds=True)
        return True
    except OSError as e:
        _jl_append(RUNS, [{"at": _now(), "stop": "could not spawn (%s)" % e}])
        return False


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", action="store_true", help="run once")
    ap.add_argument("--dry", action="store_true", help="only print what would be handed over (does not call the AI)")
    ap.add_argument("--spawn", action="store_true", help="detach and run once (called by the round)")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    if a.spawn:
        print("Labeling spawned" if spawn() else "Labeling not spawned")
        return 0
    if a.dry:
        return run_once(dry=True)
    if a.run and LABEL_RUN:
        try:
            with _Lock():
                return run_once()
        except Stop as e:
            print("Stopped: %s" % e)
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
