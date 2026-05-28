#!/usr/bin/env python3
"""
Segunda fase: enriquece o _progress.json com info de respostas.

Pra cada tweet já recuperado que parece ser uma resposta (começa com @ ou tem
"in_reply_to" no HTML do snapshot), tenta:
1. extrair @username e tweet_id do tweet pai (data-conversation-id, links de reply)
2. baixar o tweet pai do Wayback (mesma lógica do fetch principal)
3. salvar como "parent" dentro do tweet filho

Uso: python3 fetch_replies.py [username]
"""
import sys
import json
import re
import time
import os
import urllib.request
import urllib.parse
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from html import unescape

# Reusa funções do fetch_tweets.py
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fetch_tweets import (
    fetch, extract_tweet_data, get_extra_snapshots_for_url,
    USER_AGENT, TIMEOUT
)

USERNAME = sys.argv[1] if len(sys.argv) > 1 else "victoriakaorii"
MAX_WORKERS = 4
OUT_DIR = os.path.dirname(os.path.abspath(__file__))
PROGRESS_FILE = os.path.join(OUT_DIR, f"{USERNAME}_progress.json")
OUT_JSON = os.path.join(OUT_DIR, f"{USERNAME}_tweets.json")

def save_outputs(done, progress_file=PROGRESS_FILE, out_json=OUT_JSON):
    with open(progress_file, "w", encoding="utf-8") as f:
        json.dump(done, f, ensure_ascii=False)

    tweets = sorted(
        (t for t in done.values() if isinstance(t, dict)),
        key=lambda t: int(t["tweet_id"])
    )
    out = {"username": USERNAME, "count": len(tweets), "tweets": tweets}
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)

def detect_reply_info(html, text):
    """Extrai info sobre se o tweet é uma resposta.
    Retorna dict com 'parent_id', 'parent_user' ou None se não for reply."""
    info = {}

    # Twitter clássico: data-in-reply-to-status-id e data-in-reply-to-screen-name
    m = re.search(r'data-in-reply-to-status-id[-\w]*="(\d+)"', html)
    if m:
        info["parent_id"] = m.group(1)
    m = re.search(r'data-in-reply-to-screen-name="([^"]+)"', html)
    if m:
        info["parent_user"] = m.group(1)

    # JSON do Twitter moderno: "in_reply_to_status_id_str":"...", "in_reply_to_screen_name":"..."
    if "parent_id" not in info:
        m = re.search(r'"in_reply_to_status_id_str":"(\d+)"', html)
        if m:
            info["parent_id"] = m.group(1)
    if "parent_user" not in info:
        m = re.search(r'"in_reply_to_screen_name":"([^"]+)"', html)
        if m:
            info["parent_user"] = m.group(1)

    # Heurística no texto: se começa com "@username " (não retweet), é provável resposta
    if not info and text:
        m = re.match(r'^@(\w+)\s', text)
        if m and not text.startswith("RT @"):
            info["parent_user"] = m.group(1)
            # parent_id desconhecido nesse caso, ainda salva pra mostrar "respondeu a @user"

    return info if info else None

def fetch_parent_tweet(parent_id, parent_user):
    """Busca um tweet pai específico no Wayback (tenta domains diferentes)."""
    if not parent_id or not parent_user:
        return None

    # URLs possíveis pro pai
    candidate_urls = [
        f"https://twitter.com/{parent_user}/status/{parent_id}",
        f"https://x.com/{parent_user}/status/{parent_id}",
        f"https://mobile.twitter.com/{parent_user}/status/{parent_id}",
    ]

    all_snapshots = []
    for url in candidate_urls:
        snaps = get_extra_snapshots_for_url(url)
        for s in snaps:
            s["original"] = url  # garante consistência
            all_snapshots.append(s)
        if all_snapshots:
            break  # achou em pelo menos um domain, suficiente

    if not all_snapshots:
        return None

    # Prioriza 200 antigos
    def priority(s):
        sc = s.get("statuscode", "")
        if sc == "200": tier = 0
        elif sc == "302": tier = 1
        else: tier = 2
        return (tier, s.get("timestamp", ""))

    all_snapshots.sort(key=priority)

    for snap in all_snapshots[:6]:
        ts = snap["timestamp"]
        original = snap["original"]
        archive_url = f"https://web.archive.org/web/{ts}/{original}"
        try:
            html, status, final_url = fetch(archive_url)
            if not html or status != 200:
                continue
            if final_url:
                if "account/suspended" in final_url.lower():
                    continue
                if "/status/" not in final_url:
                    continue
            data = extract_tweet_data(html, final_url or archive_url, parent_user)
            if data and data.get("text"):
                data["tweet_id"] = parent_id
                data["author"] = parent_user
                data["archive_url"] = archive_url
                data["timestamp"] = ts
                return data
        except Exception:
            continue
    return None

def process_reply(tweet_id, tweet):
    """Pra um tweet que pode ser resposta: detecta info e tenta buscar o pai."""
    # Tenta detectar via HTML cacheado se ainda tivermos (não temos guardado),
    # então usa só o texto + checa se tem parent info inferida
    text = tweet.get("text", "")

    # Inferência básica do texto
    reply_info = {}
    m = re.match(r'^@(\w+)\s', text)
    if m and not text.startswith("RT @"):
        reply_info["parent_user"] = m.group(1)
        reply_info["from_heuristic"] = True

    if not reply_info:
        return None

    # Re-baixa o HTML do tweet pra pegar o parent_id real
    archive_url = tweet.get("archive_url")
    if archive_url:
        try:
            html, status, final_url = fetch(archive_url)
            if html and status == 200:
                more = detect_reply_info(html, text)
                if more:
                    reply_info.update(more)
        except Exception:
            pass

    # Agora se temos parent_id, busca o tweet pai
    parent = None
    if reply_info.get("parent_id") and reply_info.get("parent_user"):
        parent = fetch_parent_tweet(reply_info["parent_id"], reply_info["parent_user"])

    return {
        "is_reply": True,
        "reply_to_user": reply_info.get("parent_user"),
        "reply_to_id": reply_info.get("parent_id"),
        "parent_tweet": parent,
    }

def enrich_replies(done, username=USERNAME, progress_file=PROGRESS_FILE, out_json=OUT_JSON, max_workers=MAX_WORKERS):
    if not isinstance(done, dict):
        raise TypeError("done precisa ser um dict com tweets por tweet_id")

    # Filtra os que parecem ser respostas (começam com @ e não são RT)
    # E que ainda não foram processados como reply
    candidates = {}
    for tid, t in done.items():
        if not isinstance(t, dict): continue
        if t.get("is_reply_processed"): continue
        text = t.get("text", "") or ""
        if text.startswith("RT @"): continue
        if re.match(r'^@\w+\s', text):
            candidates[tid] = t

    print(f"[*] {len(candidates)} candidatos a resposta (de {len(done)} totais).")

    if not candidates:
        print("Nada pra processar.")
        return

    with_parent = 0
    processed = 0
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(process_reply, tid, t): tid for tid, t in candidates.items()}
        for fut in as_completed(futures):
            tid = futures[fut]
            processed += 1
            try:
                info = fut.result()
                if info:
                    done[tid].update(info)
                    done[tid]["is_reply_processed"] = True
                    if info.get("parent_tweet"):
                        with_parent += 1
            except Exception as e:
                pass

            if processed % 25 == 0:
                print(f"    {processed}/{len(candidates)} processados, {with_parent} com pai recuperado")
                save_outputs(done, progress_file=progress_file, out_json=out_json)

    # Salva tudo
    save_outputs(done, progress_file=progress_file, out_json=out_json)

    print(f"\n[OK] Processados {processed} candidatos.")
    print(f"     {with_parent} tweets pais foram recuperados.")
    print(f"[OK] Salvo em {out_json}")
    return done

def main():
    source_file = PROGRESS_FILE if os.path.exists(PROGRESS_FILE) else OUT_JSON
    if not os.path.exists(source_file):
        print(f"Não achei {PROGRESS_FILE} nem {OUT_JSON}. Roda o fetch_tweets.py primeiro.")
        return

    with open(source_file, encoding="utf-8") as f:
        loaded = json.load(f)

    if isinstance(loaded, dict) and isinstance(loaded.get("tweets"), list):
        done = {
            t["tweet_id"]: t
            for t in loaded["tweets"]
            if isinstance(t, dict) and t.get("tweet_id")
        }
    else:
        done = loaded

    enrich_replies(done)

if __name__ == "__main__":
    main()