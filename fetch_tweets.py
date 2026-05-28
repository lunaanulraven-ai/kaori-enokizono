#!/usr/bin/env python3
"""
Recupera tweets arquivados no Wayback Machine para um username do Twitter/X.
Gera um JSON com os tweets extraídos pra ser usado na timeline HTML.

Melhorias sobre a versão anterior:
- Filtra rigorosamente pelo @ exato (evita victoriakaorii_ confundir com victoriakaorii)
- Tenta múltiplos snapshots por tweet_id (pega o que tiver texto, não só o primeiro)
- Detecta redirects para a home da conta (tweet deletado) e descarta
- Extrai texto de mais fontes: meta tags, JSON embed, tweet-text antigo, p.js-tweet-text-container
- Detecta retweets/respostas
- Salva progresso incremental (pode interromper e retomar)
- Lida com rate limit do Wayback (429) com backoff

Uso: python3 fetch_tweets.py <username>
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
import argparse
import subprocess

parser = argparse.ArgumentParser(description='Recupera tweets arquivados do Wayback e enriquece replies')
parser.add_argument('username', nargs='?', default='victoriakaorii', help='nome do usuário (sem @)')
parser.add_argument('--shutdown', action='store_true', help='desligar o PC quando terminar')
parser.add_argument('--shutdown-delay', type=int, default=60, help='segundos até o desligamento (Windows)')
parser.add_argument('--max-workers', type=int, default=6, help='número de workers concorrentes')
args = parser.parse_args()

USERNAME = args.username
MAX_WORKERS = args.max_workers
SHUTDOWN_ON_FINISH = args.shutdown
SHUTDOWN_DELAY = args.shutdown_delay
# diminuí pra evitar rate limit
TIMEOUT = 25
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
OUT_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_JSON = os.path.join(OUT_DIR, f"{USERNAME}_tweets.json")
PROGRESS_FILE = os.path.join(OUT_DIR, f"{USERNAME}_progress.json")

def fetch(url, timeout=TIMEOUT, max_retries=3):
    """Fetch com retry exponencial pra 429/5xx."""
    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", errors="replace"), r.status, r.geturl()
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                wait = (2 ** attempt) * 2
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionResetError):
            if attempt < max_retries - 1:
                time.sleep(2 ** attempt)
                continue
            raise
    return None, None, None

def get_snapshots(username):
    """Pega lista de snapshots de tweets via CDX API do Wayback.

    Estratégia genérica: pega TODOS os snapshots (sem filter de statuscode, sem collapse),
    e deixa a filtragem inteligente pra fase de extração. Assim cada tweet_id pode ter
    múltiplos snapshots disponíveis pra tentar.
    """
    all_snapshots = []
    for i, domain in enumerate(["twitter.com", "mobile.twitter.com", "x.com"]):
        if i > 0:
            time.sleep(5)  # CDX tem rate limit agressivo entre queries grandes
        url = (
            f"https://web.archive.org/cdx/search/cdx?"
            f"url={domain}/{username}/status/*&output=json"
        )
        print(f"[*] Buscando snapshots em {domain}/{username}/status/...")
        try:
            data, _, _ = fetch(url, timeout=90)
            rows = json.loads(data)
            if len(rows) > 1:
                header = rows[0]
                count_before = len(all_snapshots)
                for row in rows[1:]:
                    snap = dict(zip(header, row))
                    original = snap.get("original", "")
                    # Confere que o path é exatamente /username/status/<id>
                    # (não /username_/status, não /username/status/photo, etc)
                    m = re.search(
                        rf"https?://(?:www\.|mobile\.)?(?:twitter\.com|x\.com)/{re.escape(username)}/status/(\d+)",
                        original,
                        re.IGNORECASE
                    )
                    if not m:
                        continue
                    snap["tweet_id"] = m.group(1)
                    all_snapshots.append(snap)
                print(f"    encontrados (após filtro de @): {len(all_snapshots) - count_before}")
        except Exception as e:
            print(f"    erro: {e}")

    # Agrupa por tweet_id, mantém múltiplos snapshots por id (vamos tentar todos)
    by_id = {}
    for s in all_snapshots:
        tid = s["tweet_id"]
        by_id.setdefault(tid, []).append(s)

    print(f"[*] Total de tweet_ids únicos: {len(by_id)}")
    print(f"[*] Snapshots totais: {len(all_snapshots)}")
    if by_id:
        avg = len(all_snapshots) / len(by_id)
        max_snaps = max(len(s) for s in by_id.values())
        print(f"[*] Média de {avg:.1f} snapshots por tweet (máx: {max_snaps})")
    return by_id

def extract_tweet_data(html, url, username):
    """Tenta extrair texto, data e mídia de uma página arquivada do Twitter."""
    data = {"text": None, "date": None, "media": [], "raw_url": url,
            "is_retweet": False, "is_reply": False, "author": None}

    reply_to_user = None

    # Reply metadata aparece em algumas variações antigas do HTML.
    m = re.search(r'data-in-reply-to-screen-name="([^"]+)"', html, re.I)
    if m:
        reply_to_user = m.group(1)
    if not reply_to_user:
        m = re.search(r'"in_reply_to_screen_name":"([^"]+)"', html)
        if m:
            reply_to_user = m.group(1)

    # 1. Detecta se o snapshot é uma página de erro/redirect pra home
    # Twitter clássico redirecionava tweets deletados pra /username
    if re.search(r'<title>[^<]*(Page not found|Tweet not available|This Tweet|Sorry)[^<]*</title>', html, re.I):
        return None
    # Detecta página "essa conta foi suspensa"
    if 'has been suspended' in html.lower() or 'account suspended' in html.lower():
        # Tweets de conta suspensa podem ter sido arquivados antes — continuar
        pass

    # 2. Tenta og:description (mais confiável no Twitter antigo)
    m = re.search(r'<meta\s+property="og:description"\s+content="([^"]*)"', html)
    og_desc = unescape(m.group(1)).strip() if m else None
    if og_desc:
        # No Twitter antigo, og:description vinha como '"texto do tweet"' entre aspas.
        # Cobre aspas retas, curvas e angulares.
        for q_open, q_close in [('"', '"'), ('“', '”'), ('«', '»'), ('‘', '’')]:
            if og_desc.startswith(q_open) and og_desc.endswith(q_close) and len(og_desc) > 2:
                og_desc = og_desc[1:-1]
                break
        data["text"] = og_desc

    # 3. Twitter:description como fallback
    if not data["text"]:
        m = re.search(r'<meta\s+name="twitter:description"\s+content="([^"]*)"', html)
        if m:
            txt = unescape(m.group(1)).strip()
            for q_open, q_close in [('"', '"'), ('“', '”'), ('«', '»'), ('‘', '’')]:
                if txt.startswith(q_open) and txt.endswith(q_close) and len(txt) > 2:
                    txt = txt[1:-1]
                    break
            data["text"] = txt

    # 4. Tweet clássico: <p class="tweet-text" ...>
    if not data["text"]:
        m = re.search(r'<p[^>]*class="[^"]*(?:tweet-text|js-tweet-text)[^"]*"[^>]*>(.*?)</p>', html, re.DOTALL)
        if m:
            inner = m.group(1)
            # converte <br> em quebra de linha
            inner = re.sub(r'<br\s*/?>', '\n', inner)
            txt = re.sub(r'<[^>]+>', '', inner)
            data["text"] = unescape(txt).strip()

    # 5. JSON-LD (Twitter usou em algumas versões)
    if not data["text"]:
        for m in re.finditer(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', html, re.DOTALL):
            try:
                ld = json.loads(m.group(1))
                if isinstance(ld, dict):
                    txt = ld.get("articleBody") or ld.get("description")
                    if txt:
                        data["text"] = unescape(txt).strip()
                        break
            except Exception:
                continue

    # 6. Twitter moderno: às vezes embute __INITIAL_STATE__
    if not data["text"]:
        m = re.search(r'"full_text":"((?:[^"\\]|\\.)*)"', html)
        if m:
            try:
                txt = json.loads('"' + m.group(1) + '"')
                data["text"] = txt
            except Exception:
                pass

    # Limpa o texto: remove "pic.twitter.com/..." final que o og:description anexa
    if data["text"]:
        data["text"] = re.sub(r'\s*pic\.twitter\.com/\S+\s*$', '', data["text"]).strip()
        # remove "— Username (@user)" sufixo que aparece em alguns snapshots
        data["text"] = re.sub(r'\s*—\s*[^()]+\(@[^)]+\)\s*$', '', data["text"]).strip()

        # Se a resposta não veio como metadata, usa a heurística do texto inicial.
        normalized = data["text"].lstrip('"“«‘').strip()
        m = re.match(r'^@(\w{1,15})\b', normalized)
        if m and not normalized.startswith("RT @"):
            data["is_reply"] = True
            if not reply_to_user:
                reply_to_user = m.group(1)

    if reply_to_user:
        data["is_reply"] = True
        data["reply_to_user"] = reply_to_user

    # Se ainda não tem texto OU texto é só o nome da pessoa, descarta
    if not data["text"] or len(data["text"]) < 1:
        return None

    # Detecta retweet: og:description começando com "RT @"
    if data["text"].startswith("RT @"):
        data["is_retweet"] = True

    # Data: timestamp do wayback
    m = re.search(r'/web/(\d{14})/', url)
    if m:
        ts = m.group(1)
        data["date"] = f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}"

    # Data real de publicação (Twitter clássico tinha data-time)
    m = re.search(r'data-time="(\d+)"', html)
    if m:
        try:
            ts = int(m.group(1))
            from datetime import datetime, timezone
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            data["published"] = dt.isoformat()
        except Exception:
            pass
    if not data.get("published"):
        # snowflake-based timestamp (todo tweet_id codifica data)
        m = re.search(r'/status/(\d+)', url)
        if m:
            try:
                tid = int(m.group(1))
                # Twitter snowflake: bits 22-63 são ms desde 1288834974657 (2010-11-04)
                ms = (tid >> 22) + 1288834974657
                from datetime import datetime, timezone
                dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
                data["published"] = dt.isoformat()
            except Exception:
                pass

    # Mídia: og:image (descarta avatar/default)
    seen_media = set()
    for m in re.finditer(r'<meta\s+property="og:image"\s+content="([^"]+)"', html):
        img = m.group(1)
        if "profile_images" in img or "default_profile" in img:
            continue
        if "card_img" in img:  # link preview, não foto real
            continue
        if img not in seen_media:
            seen_media.add(img)
            data["media"].append(img)

    # twitter:image também
    for m in re.finditer(r'<meta\s+name="twitter:image[^"]*"\s+content="([^"]+)"', html):
        img = m.group(1)
        if "profile_images" in img or "default_profile" in img or "card_img" in img:
            continue
        if img not in seen_media:
            seen_media.add(img)
            data["media"].append(img)

    return data

def get_extra_snapshots_for_url(original_url):
    """Busca TODOS snapshots de uma URL específica via CDX (sem collapse, sem filter).
    Usado como fallback quando os snapshots da query inicial não rendem texto."""
    cdx_url = (
        f"https://web.archive.org/cdx/search/cdx?"
        f"url={urllib.parse.quote(original_url, safe='')}&output=json"
    )
    try:
        data, _, _ = fetch(cdx_url, timeout=30)
        if not data:
            return []
        rows = json.loads(data)
        if len(rows) > 1:
            header = rows[0]
            return [dict(zip(header, row)) for row in rows[1:]]
    except Exception:
        pass
    return []

def fetch_tweet_with_fallback(tweet_id, snapshots, username):
    """Tenta múltiplos snapshots pra um mesmo tweet_id, retorna o primeiro que extrair texto.

    Estratégia:
    1. Tenta os snapshots da query inicial, priorizando status 200 > 302 > resto,
       e dentro de cada tier, timestamp mais antigo primeiro.
    2. Se nenhum funcionou, busca todos os snapshots adicionais via CDX pra essa URL
       e pra variantes (twitter.com / x.com / mobile.twitter.com), e tenta os mais antigos.
    """
    def priority(snap):
        sc = snap.get("statuscode", "")
        if sc == "200": tier = 0
        elif sc == "302": tier = 1
        else: tier = 2
        return (tier, snap.get("timestamp", ""))

    def try_snapshot(snap):
        ts = snap["timestamp"]
        original = snap["original"]
        archive_url = f"https://web.archive.org/web/{ts}/{original}"
        try:
            html, status, final_url = fetch(archive_url)
            if not html or status != 200:
                return None
            if final_url:
                # Redirect pra home/perfil (tweet deletado pré-ban)
                if re.search(rf"/{re.escape(username)}/?(?:\?|$)", final_url, re.I) and "/status/" not in final_url:
                    return None
                # Redirect pra página de suspensão
                if "account/suspended" in final_url.lower() or "suspended" in final_url.lower() and "status" not in final_url.lower():
                    return None
            data = extract_tweet_data(html, final_url or archive_url, username)
            if data and data.get("text"):
                data["tweet_id"] = tweet_id
                data["archive_url"] = archive_url
                data["timestamp"] = ts
                return data
        except Exception:
            pass
        return None

    # 1ª passagem: snapshots da query inicial
    snapshots_sorted = sorted(snapshots, key=priority)
    for snap in snapshots_sorted[:8]:
        result = try_snapshot(snap)
        if result:
            return result

    # 2ª passagem: busca TODOS snapshots dessa URL específica E suas variantes via CDX.
    # Pra cada variante, pega snapshots que ainda não tentamos, prioriza 200 e ts antigo.
    already_tried = {(s["timestamp"], s["original"]) for s in snapshots_sorted}
    variants = set()
    for s in snapshots_sorted:
        orig = s["original"]
        # gera variantes da URL pra forçar busca em domains alternativos
        for from_dom, to_dom in [
            ("twitter.com", "x.com"), ("x.com", "twitter.com"),
            ("twitter.com", "mobile.twitter.com"), ("mobile.twitter.com", "twitter.com"),
        ]:
            if f"//{from_dom}/" in orig or f"//www.{from_dom}/" in orig:
                variants.add(orig.replace(from_dom, to_dom))
        variants.add(orig)

    extra_all = []
    for var_url in list(variants)[:3]:  # limita 3 variantes pra economizar requests
        extras = get_extra_snapshots_for_url(var_url)
        for e in extras:
            key = (e.get("timestamp"), e.get("original"))
            if key not in already_tried:
                already_tried.add(key)
                extra_all.append(e)

    extra_all.sort(key=priority)
    for snap in extra_all[:6]:  # tenta até 6 dos extras
        result = try_snapshot(snap)
        if result:
            return result

    return None

def load_progress():
    if os.path.exists(PROGRESS_FILE):
        try:
            with open(PROGRESS_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    if os.path.exists(OUT_JSON):
        try:
            with open(OUT_JSON, encoding="utf-8") as f:
                data = json.load(f)
            tweets = data.get("tweets") if isinstance(data, dict) else None
            if isinstance(tweets, list):
                return {
                    t["tweet_id"]: t
                    for t in tweets
                    if isinstance(t, dict) and t.get("tweet_id")
                }
        except Exception:
            return {}
    return {}

def save_progress(tweets_dict):
    with open(PROGRESS_FILE, "w", encoding="utf-8") as f:
        json.dump(tweets_dict, f, ensure_ascii=False)

def save_outputs(tweets_dict):
    save_progress(tweets_dict)
    tweets = sorted(
        (t for t in tweets_dict.values() if isinstance(t, dict)),
        key=lambda t: int(t["tweet_id"])
    )
    out = {"username": USERNAME, "count": len(tweets), "tweets": tweets}
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)

def main():
    by_id = get_snapshots(USERNAME)
    if not by_id:
        print("Nenhum snapshot encontrado.")
        return

    # Carrega progresso anterior se existir
    done_tweets = load_progress()
    print(f"[*] {len(done_tweets)} tweets já processados anteriormente.")

    todo = {tid: snaps for tid, snaps in by_id.items() if tid not in done_tweets}
    print(f"[*] Faltam {len(todo)} pra processar.")

    if todo:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futures = {
                ex.submit(fetch_tweet_with_fallback, tid, snaps, USERNAME): tid
                for tid, snaps in todo.items()
            }
            done_count = 0
            recovered = 0
            for fut in as_completed(futures):
                tid = futures[fut]
                done_count += 1
                try:
                    res = fut.result()
                    if res:
                        done_tweets[tid] = res
                        recovered += 1
                except Exception as e:
                    pass
                if done_count % 25 == 0:
                    print(f"    {done_count}/{len(todo)} processados nesta rodada, {recovered} recuperados")
                    save_outputs(done_tweets)

    # Salva progresso final
    save_outputs(done_tweets)

    # Estatísticas
    tweets = sorted((t for t in done_tweets.values() if isinstance(t, dict)), key=lambda t: int(t["tweet_id"]))
    with_media = sum(1 for t in tweets if t.get("media"))
    retweets = sum(1 for t in tweets if t.get("is_retweet"))
    print(f"\n[OK] {len(tweets)} tweets recuperados com texto.")
    print(f"     {with_media} com mídia, {retweets} retweets")
    print(f"[OK] Salvo em {OUT_JSON}")

    # Enriquecimento de respostas em seguida, sem depender de outra execução manual.
    try:
        from fetch_replies import enrich_replies
        print("[*] Enriquecendo replies...")
        enrich_replies(done_tweets, username=USERNAME, progress_file=PROGRESS_FILE, out_json=OUT_JSON)
    except Exception as e:
        print(f"[!] Não consegui rodar a etapa de replies automaticamente: {e}")

    if SHUTDOWN_ON_FINISH:
        try:
            print(f"[*] Desligando o PC em {SHUTDOWN_DELAY} segundos...")
            # Windows shutdown
            if os.name == 'nt':
                subprocess.run(["shutdown", "/s", "/t", str(max(0, int(SHUTDOWN_DELAY)))])
            else:
                # Unix-like: use shutdown with minutes; convert seconds to minutes (ceil)
                mins = max(1, (int(SHUTDOWN_DELAY) + 59) // 60)
                subprocess.run(["shutdown", "-h", f"+{mins}"])
        except Exception as e:
            print(f"[!] Falha ao tentar desligar: {e}")

if __name__ == "__main__":
    main()