#!/usr/bin/env python3
"""
Limpa aspas curvas envolvendo o texto dos tweets já recuperados no progress.json.
Útil pra não precisar re-baixar tudo só pra arrumar o texto.

Uso: python3 clean_progress.py [username]
"""
import sys
import json
import os
from json import JSONDecodeError

USERNAME = sys.argv[1] if len(sys.argv) > 1 else "victoriakaorii"
PROGRESS = f"{USERNAME}_progress.json"
OUTPUT = f"{USERNAME}_tweets.json"

QUOTES = [('"', '"'), ('“', '”'), ('«', '»'), ('‘', '’')]

def strip_outer_quotes(s):
    if not s: return s
    s = s.strip()
    for o, c in QUOTES:
        if s.startswith(o) and s.endswith(c) and len(s) > 2:
            return s[1:-1].strip()
    return s

def infer_reply(text):
    if not text:
        return None, None
    cleaned = text.lstrip('"“«‘').strip()
    if cleaned.startswith('RT @'):
        return None, None
    if cleaned.startswith('@'):
        first = cleaned.split()[0]
        if len(first) > 1:
            return True, first[1:]
    return None, None

source_file = None
data = None
for candidate in (PROGRESS, OUTPUT):
    if not os.path.exists(candidate):
        continue
    try:
        with open(candidate, encoding="utf-8") as f:
            data = json.load(f)
            source_file = candidate
            break
    except JSONDecodeError:
        continue

if data is None:
    print(f"Não achei {PROGRESS} nem {OUTPUT}")
    sys.exit(1)

changed = 0
reply_flags = 0
for tid, t in data.items():
    if not isinstance(t, dict): continue
    old = t.get("text") or ""
    new = strip_outer_quotes(old)
    if new != old:
        t["text"] = new
        changed += 1
    is_reply, reply_to_user = infer_reply(new)
    if is_reply and not t.get("is_reply"):
        t["is_reply"] = True
        changed += 1
        reply_flags += 1
    if reply_to_user and not t.get("reply_to_user"):
        t["reply_to_user"] = reply_to_user
        changed += 1

with open(PROGRESS, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False)

# Gera tweets.json bonito também
tweets = sorted(data.values(), key=lambda t: int(t["tweet_id"]))
out = {"username": USERNAME, "count": len(tweets), "tweets": tweets}
with open(OUTPUT, "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=2)

print(f"[OK] {changed} tweets limpos. Total: {len(data)}.")
print(f"[OK] {reply_flags} tweets marcados como resposta.")
print(f"[OK] Atualizado: {PROGRESS} e {OUTPUT}")