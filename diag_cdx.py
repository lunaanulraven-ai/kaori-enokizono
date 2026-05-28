#!/usr/bin/env python3
"""
Diagnóstico: testa diferentes queries no CDX pra entender quantos snapshots
existem de fato. Não baixa nada de tweet, só conta.

Uso: python3 diag_cdx.py victoriakaorii
"""
import sys
import json
import urllib.request
import re

USERNAME = sys.argv[1] if len(sys.argv) > 1 else "victoriakaorii"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"

def fetch(url, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")

def count_query(url, label):
    print(f"\n[{label}]")
    print(f"  URL: {url[:120]}{'...' if len(url) > 120 else ''}")
    try:
        data = fetch(url)
        rows = json.loads(data)
        n = max(0, len(rows) - 1)
        print(f"  Resultados brutos: {n}")
        if n > 0:
            # conta tweet_ids únicos com filtro EXATO de username
            ids_exatos = set()
            ids_qualquer = set()
            outros_users = set()
            for row in rows[1:]:
                # row = [urlkey, timestamp, original, mimetype, statuscode, digest, length]
                original = row[2] if len(row) > 2 else ""
                m_exato = re.search(
                    rf"https?://(?:www\.|mobile\.)?(?:twitter\.com|x\.com)/{re.escape(USERNAME)}/status/(\d+)",
                    original, re.I
                )
                if m_exato:
                    ids_exatos.add(m_exato.group(1))
                m_qq = re.search(r"/([^/]+)/status/(\d+)", original)
                if m_qq:
                    ids_qualquer.add(m_qq.group(2))
                    if m_qq.group(1).lower() != USERNAME.lower():
                        outros_users.add(m_qq.group(1))
            print(f"  Tweet IDs únicos (qualquer user): {len(ids_qualquer)}")
            print(f"  Tweet IDs únicos (só @{USERNAME} exato): {len(ids_exatos)}")
            if outros_users:
                print(f"  Outros usernames que apareceram: {sorted(outros_users)[:10]}{'...' if len(outros_users) > 10 else ''}")
        return n
    except Exception as e:
        print(f"  ERRO: {e}")
        return 0

# Bateria de queries pra entender o que tem disponível
queries = [
    # 1. Como tava no SEU script original
    (f"https://web.archive.org/cdx/search/cdx?url=twitter.com/{USERNAME}/status/*&output=json&filter=statuscode:200&collapse=urlkey",
     "ORIGINAL: twitter.com com wildcard *, collapse=urlkey"),

    # 2. Como tá agora (problema)
    (f"https://web.archive.org/cdx/search/cdx?url=twitter.com/{USERNAME}/status/&matchType=prefix&output=json&filter=statuscode:200&filter=mimetype:text/html",
     "ATUAL: matchType=prefix, sem collapse, com mime filter"),

    # 3. Sem filtro de mime
    (f"https://web.archive.org/cdx/search/cdx?url=twitter.com/{USERNAME}/status/&matchType=prefix&output=json&filter=statuscode:200",
     "TESTE: matchType=prefix, sem collapse, SEM mime filter"),

    # 4. Com collapse por digest (deduplica só conteúdos idênticos)
    (f"https://web.archive.org/cdx/search/cdx?url=twitter.com/{USERNAME}/status/&matchType=prefix&output=json&filter=statuscode:200&collapse=digest",
     "TESTE: matchType=prefix, collapse=digest, sem mime"),

    # 5. Com collapse urlkey (1 por URL única)
    (f"https://web.archive.org/cdx/search/cdx?url=twitter.com/{USERNAME}/status/&matchType=prefix&output=json&filter=statuscode:200&collapse=urlkey",
     "TESTE: matchType=prefix, collapse=urlkey"),

    # 6. Sem filtro de status code também (pega tudo, inclusive 302/404)
    (f"https://web.archive.org/cdx/search/cdx?url=twitter.com/{USERNAME}/status/&matchType=prefix&output=json&collapse=urlkey",
     "TESTE: SEM filtro de status, collapse=urlkey"),

    # 7. Tente x.com também
    (f"https://web.archive.org/cdx/search/cdx?url=x.com/{USERNAME}/status/&matchType=prefix&output=json&filter=statuscode:200&collapse=urlkey",
     "TESTE: x.com prefix collapse urlkey"),

    # 8. mobile.twitter.com
    (f"https://web.archive.org/cdx/search/cdx?url=mobile.twitter.com/{USERNAME}/status/&matchType=prefix&output=json&filter=statuscode:200&collapse=urlkey",
     "TESTE: mobile.twitter.com prefix collapse urlkey"),
]

totais = {}
for url, label in queries:
    n = count_query(url, label)
    totais[label] = n

print("\n" + "=" * 60)
print("RESUMO")
print("=" * 60)
for label, n in totais.items():
    print(f"  {n:6d}  {label}")