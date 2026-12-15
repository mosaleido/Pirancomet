# -*- coding: utf-8 -*-
"""Entry point for importing text other than conversation records so that it can be searched.

Give it an ordinary text file (or standard input) such as a memo, minutes, a document, or a log.
It is cut into paragraph-based chunks, stored one chunk per line under `<home>/data/text/<month>/`, and added to the index.
Only talk_index writes to the index (this file writes to the storage folder and then calls the add function).
Importing the same document again does not add the same chunks twice.

    python text_import.py memo.txt                          # title is the file name
    python text_import.py minutes.md --title "Monday minutes"
    cat something.txt | python text_import.py - --title something   # standard input
    python talk_index.py "word" --who document              # search documents only
"""
import argparse
import datetime as dt
import hashlib
import io
import json
import os
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import paths
import talk_index

CHUNK = 1500


def chunks(text, size=CHUNK):
    out, cur = [], ""
    for para in [p.strip() for p in text.replace("\r\n", "\n").split("\n\n")]:
        if not para:
            continue
        while len(para) > size:
            if cur:
                out.append(cur)
                cur = ""
            out.append(para[:size])
            para = para[size:]
        if cur and len(cur) + len(para) + 2 > size:
            out.append(cur)
            cur = ""
        cur = (cur + "\n\n" + para) if cur else para
    if cur:
        out.append(cur)
    return out


def add_text(text, title, wait=60):
    parts = chunks(text)
    if not parts:
        raise ValueError("The text is empty")
    now = dt.datetime.now(dt.timezone.utc)
    sess = "doc-" + hashlib.sha1(title.encode("utf-8")).hexdigest()[:10]
    month = now.strftime("%Y-%m")
    name = "%s_%s" % (now.strftime("%Y-%m-%d_%H%M%S"), sess)
    key = "text/%s/%s.jsonl" % (month, name)
    path = os.path.join(paths.data_dir(), *key.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    gi = os.path.join(paths.data_dir(), "text", ".gitignore")
    if not os.path.exists(gi):
        with io.open(gi, "w", encoding="utf-8", newline="\n") as f:
            f.write("*\n")
    with io.open(path, "a", encoding="utf-8", newline="\n") as f:
        for i, p in enumerate(parts):
            ts = paths.utc_text(now + dt.timedelta(milliseconds=i))
            f.write(json.dumps({"utc": ts, "cwd": "", "sess": sess, "kind": "document", "who": "document",
                                "agent": "", "text": "[%s] %s" % (title, p)}, ensure_ascii=False) + "\n")
    added = talk_index.ingest_file(key, wait=wait)
    return key, len(parts), added


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file", help="text file to import; - means standard input")
    ap.add_argument("--title", help="document title (defaults to the file name)")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    if a.file == "-":
        text = sys.stdin.buffer.read().decode("utf-8", "replace")
        title = a.title or "stdin"
    else:
        with io.open(a.file, encoding="utf-8", errors="replace") as f:
            text = f.read()
        title = a.title or os.path.basename(a.file)
    key, n, added = add_text(text, title)
    print("Imported: title \"%s\", %d chunks, %d rows added to the index -> %s" % (title, n, added, key))
    return 0


if __name__ == "__main__":
    sys.exit(main())
