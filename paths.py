# -*- coding: utf-8 -*-
import datetime as dt
import os

HERE = os.path.dirname(os.path.realpath(__file__))
_CFG = {}


def _load():
    if _CFG:
        return _CFG
    _CFG["_"] = ""
    p = os.path.join(HERE, "config.yaml")
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#") or ":" not in s:
                    continue
                k, v = s.split(":", 1)
                v = v.split(" #", 1)[0].strip().strip('"').strip("'")
                _CFG[k.strip()] = v
    except OSError:
        pass
    return _CFG


def get(key, default=""):
    v = os.environ.get("PIRANCOMET_" + key.upper())
    if v is None or not v.strip():
        v = _load().get(key, "")
    return v.strip() if v and v.strip() else default


def num(key, default):
    try:
        return type(default)(get(key, default))
    except (TypeError, ValueError):
        return default


def home():
    return os.path.abspath(os.path.expanduser(get("home", os.path.join("~", ".pirancomet"))))


def transcripts():
    return os.path.abspath(os.path.expanduser(get("transcripts", os.path.join("~", ".claude", "projects"))))


def primary_dir():
    return os.path.join(home(), "primary", "talk")


def data_dir():
    return os.path.join(home(), "data")


def index_dir():
    return os.path.join(home(), "index")


def claude_bin():
    import shutil
    named = os.path.expanduser(get("claude_bin", ""))
    if named and os.path.exists(named):
        return named
    on_path = shutil.which("claude")
    if on_path:
        return on_path
    fallback = os.path.join(os.path.expanduser("~"), ".local", "bin", "claude.exe")
    return fallback if os.path.exists(fallback) else ""


UTC = dt.timezone.utc
LEGACY = dt.timezone(dt.timedelta(hours=9))


def now_utc():
    return dt.datetime.now(UTC)


def utc_text(t=None):
    t = (t or now_utc()).astimezone(UTC)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (t.microsecond // 1000)


def parse_time(text, naive=UTC):
    s = (text or "").strip()
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=naive)


def to_local(t):
    return t.astimezone()


def zone_label():
    off = dt.datetime.now().astimezone().strftime("%z")
    return "UTC%s:%s" % (off[:3], off[3:]) if off else "UTC"


def local_input_to_utc_text(text):
    s = (text or "").strip()
    t = None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            t = dt.datetime.strptime(s, fmt).astimezone()
            break
        except ValueError:
            pass
    if t is None:
        t = parse_time(s) if len(s) > 10 and s[10] in "T " and (s.endswith(("Z", "z")) or "+" in s[10:]) else None
    if t is None:
        raise ValueError("Dates must look like 2026-08-10 or 2026-08-10 09:30 (this machine's local time). "
                         "A trailing Z or +09:00 is also accepted: %s" % s)
    return utc_text(t)
