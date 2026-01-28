import os
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus
from contextlib import asynccontextmanager

import feedparser
import requests
from bs4 import BeautifulSoup
from dateutil import parser as dateparser
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse
from jinja2 import Template

DB = "news.db"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome Safari"
}

# ------------------ SOURCES ------------------
FEEDS = [
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/?outputType=xml"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("The Defiant", "https://thedefiant.io/feed/"),
    ("CryptoSlate", "https://cryptoslate.com/feed/"),
    ("CryptoPotato", "https://cryptopotato.com/feed/"),
    ("CryptoNews", "https://cryptonews.com/news/feed/"),
]

GOOGLE_NEWS_QUERIES = [
    "TURTLE crypto",
    "TURTLE token Binance",
    "TURTLE Binance promotion",
    "AWE Network crypto",
    "GoPlus Security GPS crypto",
]

BINANCE_ANNOUNCEMENTS_URLS = [
    ("Binance Announcements", "https://www.binance.com/en/support/announcement"),
    ("Binance New Listings", "https://www.binance.com/en/support/announcement/c-48"),
    ("Binance Latest Activities", "https://www.binance.com/en/support/announcement/c-93"),
]

# ------------------ IMPACT ------------------
IMPACT_KEYWORDS = {
    "listing": [
        "will list", "listing", "spot listing", "new listing", "added", "introduces",
        "launchpool", "launchpad"
    ],
    "delist": ["delist", "will delist", "removal", "remove"],
    "promotion": ["promotion", "campaign", "rewards", "prize pool", "airdrop", "trading competition"],
    "maintenance": ["maintenance", "suspend", "suspension", "resume", "network upgrade"],
}

HIGH_IMPACT_SOURCES = {
    "Binance Announcements",
    "Binance New Listings",
    "Binance Latest Activities",
}

# ------------------ DB ------------------
def init_db():
    con = sqlite3.connect(DB)
    cur = con.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS items(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT,
        title TEXT,
        url TEXT UNIQUE,
        published_at TEXT,
        snippet TEXT,
        impact_score INTEGER DEFAULT 0,
        tags TEXT DEFAULT ''
    )
    """)
    # migration si DB existante ancienne
    cols = {row[1] for row in cur.execute("PRAGMA table_info(items);").fetchall()}
    if "impact_score" not in cols:
        cur.execute("ALTER TABLE items ADD COLUMN impact_score INTEGER DEFAULT 0;")
    if "tags" not in cols:
        cur.execute("ALTER TABLE items ADD COLUMN tags TEXT DEFAULT '';")
    con.commit()
    con.close()

def parse_dt_from_rss(entry):
    for key in ("published", "updated", "pubDate"):
        if key in entry and entry[key]:
            try:
                dt = dateparser.parse(entry[key])
                if not dt.tzinfo:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
            except Exception:
                pass
    return datetime.now(timezone.utc)

def compute_impact(source: str, title: str, snippet: str) -> tuple[int, list[str]]:
    text = f"{title}\n{snippet}".lower()
    score = 0
    tags = []

    if source in HIGH_IMPACT_SOURCES:
        score += 35
        tags.append("exchange")

    for tag, kws in IMPACT_KEYWORDS.items():
        for kw in kws:
            if kw in text:
                score += 25 if tag in ("listing", "delist") else 15
                tags.append(tag)
                break

    if any(w in text for w in ["binance", "spot", "usdt", "usdc", "bnb"]):
        score += 5

    score = min(score, 100)
    tags = sorted(set(tags))
    return score, tags

def upsert_item(source: str, title: str, url: str, published_at_iso: str, snippet: str):
    impact, tags = compute_impact(source, title, snippet)
    tags_str = ",".join(tags)

    con = sqlite3.connect(DB)
    cur = con.cursor()
    try:
        cur.execute(
            "INSERT OR IGNORE INTO items(source,title,url,published_at,snippet,impact_score,tags) VALUES(?,?,?,?,?,?,?)",
            (source, title, url, published_at_iso, (snippet or "")[:500], impact, tags_str)
        )
        con.commit()
    finally:
        con.close()

# ------------------ TOKEN EXTRACTION (Top mentions) ------------------
TOKEN_RE = re.compile(r"\(([A-Z0-9]{2,10})\)")
ALLCAPS_RE = re.compile(r"\b([A-Z]{2,6})\b")
COMMON_FALSE = {"USD", "USDT", "USDC", "BNB", "TRY", "EUR"}

def extract_tokens(title: str, snippet: str) -> list[str]:
    text = f"{title} {snippet}"
    tokens = set(TOKEN_RE.findall(text))
    for t in ALLCAPS_RE.findall(text):
        if t in COMMON_FALSE:
            continue
        tokens.add(t)
    return sorted({t for t in tokens if 2 <= len(t) <= 10})

# ------------------ INGESTION ------------------
def ingest_rss_feed(source: str, url: str, limit: int = 60):
    feed = feedparser.parse(url)
    for e in feed.entries[:limit]:
        title = (getattr(e, "title", "") or "").strip()
        link = (getattr(e, "link", "") or "").strip()
        if not title or not link:
            continue
        published = parse_dt_from_rss(e).isoformat()
        snippet = (getattr(e, "summary", "") or "").strip()
        upsert_item(source, title, link, published, snippet)

def google_news_rss(query: str) -> str:
    q = quote_plus(query)
    return f"https://news.google.com/rss/search?q={q}&hl=fr&gl=FR&ceid=FR:fr"

def ingest_google_news():
    for q in GOOGLE_NEWS_QUERIES:
        src = f"Google News: {q}"
        ingest_rss_feed(src, google_news_rss(q), limit=60)

def ingest_binance_announcements():
    for source, url in BINANCE_ANNOUNCEMENTS_URLS:
        try:
            r = requests.get(url, headers=HEADERS, timeout=15)
            r.raise_for_status()
        except Exception:
            continue

        soup = BeautifulSoup(r.text, "lxml")
        links = soup.find_all("a", href=True)

        candidates = []
        for a in links:
            href = a.get("href", "")
            text = (a.get_text(" ", strip=True) or "").strip()
            if not text or len(text) < 12:
                continue
            if "/support/announcement/" in href:
                full = href if not href.startswith("/") else "https://www.binance.com" + href
                candidates.append((text, full))

        seen = set()
        cleaned = []
        for t, u in candidates:
            key = (t.lower(), u)
            if key in seen:
                continue
            seen.add(key)
            cleaned.append((t, u))

        now_iso = datetime.now(timezone.utc).isoformat()
        for title, link in cleaned[:140]:
            upsert_item(source, title, link, now_iso, "")

def ingest_once():
    # garantit DB même si /ingest est appelé avant tout
    init_db()
    for source, url in FEEDS:
        ingest_rss_feed(source, url, limit=60)
    ingest_google_news()
    ingest_binance_announcements()

# ------------------ QUERIES ------------------
def search(q: str, limit: int = 80):
    init_db()
    con = sqlite3.connect(DB)
    cur = con.cursor()
    like = f"%{q.lower()}%"
    cur.execute("""
        SELECT source, title, url, published_at, snippet, impact_score, tags
        FROM items
        WHERE lower(title) LIKE ? OR lower(snippet) LIKE ?
        ORDER BY impact_score DESC, published_at DESC
        LIMIT ?
    """, (like, like, limit))
    rows = cur.fetchall()
    con.close()
    return rows

def top_tokens(hours: int = 24, limit: int = 40):
    init_db()
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    con = sqlite3.connect(DB)
    cur = con.cursor()
    cur.execute("""
        SELECT title, snippet
        FROM items
        WHERE published_at >= ?
        ORDER BY published_at DESC
        LIMIT 3000
    """, (since.isoformat(),))
    rows = cur.fetchall()
    con.close()

    c = Counter()
    for title, snip in rows:
        for t in extract_tokens(title or "", snip or ""):
            c[t] += 1
    return c.most_common(limit)

# ------------------ ✅ FIX RENDER : LIFESPAN ------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()  # <-- crée la table items à coup sûr
    yield

app = FastAPI(lifespan=lifespan)

# ------------------ UI (ancien thème cards Tailwind) ------------------
HOME = Template("""
<!doctype html>
<html lang="fr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Crypto News Radar</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-slate-950 text-slate-100">
  <div class="max-w-5xl mx-auto px-4 py-8">
    <div class="flex items-start justify-between gap-4 mb-6">
      <div>
        <h1 class="text-3xl font-bold tracking-tight">Crypto News Radar</h1>
        <p class="text-slate-400 mt-1">Recherche + scoring d’impact</p>
      </div>
      <div class="flex gap-2">
        <a href="/top" class="px-3 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 text-sm">
          Top tokens (24h)
        </a>
        <a href="/ingest" class="px-3 py-2 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-sm font-semibold">
          Refresh
        </a>
      </div>
    </div>

    <div class="bg-slate-900/60 border border-slate-800 rounded-2xl p-4 mb-6">
      <form method="get" action="/" class="flex flex-col md:flex-row gap-3">
        <input
          name="q"
          value="{{ q }}"
          placeholder="Ex: TURTLE Binance, TURTLE promotion, AWE listing…"
          class="flex-1 px-4 py-3 rounded-xl bg-slate-950 border border-slate-800 focus:outline-none focus:ring-2 focus:ring-emerald-500"
        />
        <button class="px-5 py-3 rounded-xl bg-emerald-600 hover:bg-emerald-500 font-semibold">
          Rechercher
        </button>
      </form>
      <div class="mt-3 text-sm text-slate-400">
        Astuces: <span class="text-slate-200">TURTLE Binance</span> · <span class="text-slate-200">promotion</span> · <span class="text-slate-200">listing</span>
      </div>
    </div>

    {% if q %}
      <div class="flex items-center justify-between mb-3">
        <h2 class="text-xl font-semibold">Résultats pour <span class="text-emerald-400">"{{ q }}"</span></h2>
        <div class="text-sm text-slate-400">
          Tri: <span class="text-slate-200">Impact</span> puis <span class="text-slate-200">Date</span>
        </div>
      </div>

      {% if not items %}
        <div class="bg-slate-900/60 border border-slate-800 rounded-2xl p-6">
          <p class="text-slate-300">Aucun résultat.</p>
          <p class="text-slate-400 mt-2">
            Essaie : <span class="text-slate-200">{{ q }} crypto</span> ou <span class="text-slate-200">{{ q }} Binance</span>
          </p>
        </div>
      {% endif %}

      <div class="space-y-3">
        {% for s,t,u,p,sn,sc,tags in items %}
          <div class="bg-slate-900/60 border border-slate-800 rounded-2xl p-4 hover:border-slate-700 transition">
            <div class="flex flex-col gap-2">
              <div class="flex flex-wrap items-center gap-2">
                <a href="{{ u }}" target="_blank" class="text-lg font-semibold hover:underline">
                  {{ t }}
                </a>

                <span class="text-xs px-2.5 py-1 rounded-full bg-slate-800 text-slate-200 border border-slate-700">
                  {{ s }}
                </span>

                {% set pill = "bg-slate-800" %}
                {% if sc >= 70 %}
                  {% set pill = "bg-rose-600" %}
                {% elif sc >= 50 %}
                  {% set pill = "bg-amber-600" %}
                {% elif sc >= 30 %}
                  {% set pill = "bg-emerald-700" %}
                {% endif %}

                <span class="text-xs px-2.5 py-1 rounded-full {{ pill }} text-white">
                  Impact {{ sc }}/100
                </span>

                {% if tags %}
                  <span class="text-xs px-2.5 py-1 rounded-full bg-slate-800 text-slate-200 border border-slate-700">
                    {{ tags }}
                  </span>
                {% endif %}
              </div>

              <div class="text-xs text-slate-400">
                Publié: {{ p }}
              </div>

              {% if sn %}
                <p class="text-sm text-slate-200 leading-relaxed">
                  {{ sn|safe }}
                </p>
              {% endif %}

              <div class="pt-2">
                <a href="{{ u }}" target="_blank" class="text-sm text-emerald-400 hover:text-emerald-300">
                  Ouvrir la source →
                </a>
              </div>
            </div>
          </div>
        {% endfor %}
      </div>

    {% else %}
      <div class="bg-slate-900/60 border border-slate-800 rounded-2xl p-6">
        <h2 class="text-xl font-semibold">Bienvenue 👋</h2>
        <p class="text-slate-300 mt-2">
          Tape un token et lis les news classées par <span class="text-emerald-400">impact</span>.
        </p>
        <div class="mt-4 grid grid-cols-1 md:grid-cols-2 gap-3">
          <div class="bg-slate-950 border border-slate-800 rounded-2xl p-4">
            <div class="text-slate-200 font-semibold">Exemples</div>
            <div class="text-slate-400 text-sm mt-2">
              TURTLE Binance<br/>
              TURTLE promotion<br/>
              AWE listing<br/>
              GPS airdrop
            </div>
          </div>
          <div class="bg-slate-950 border border-slate-800 rounded-2xl p-4">
            <div class="text-slate-200 font-semibold">Règle trader</div>
            <div class="text-slate-400 text-sm mt-2">
              Les annonces exchange (listing/promo/delist) bougent souvent le prix le plus vite.
            </div>
          </div>
        </div>
      </div>
    {% endif %}

    <div class="mt-10 text-xs text-slate-500">
      V3 • Tailwind CDN • Score indicatif
    </div>
  </div>
</body>
</html>
""")

TOP = Template("""
<!doctype html>
<html lang="fr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Top tokens</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-slate-950 text-slate-100">
  <div class="max-w-4xl mx-auto px-4 py-8">
    <div class="flex items-start justify-between gap-4 mb-6">
      <div>
        <h1 class="text-3xl font-bold tracking-tight">Top tokens mentionnés</h1>
        <p class="text-slate-400 mt-1">Sur les dernières {{ hours }} heures</p>
      </div>
      <div class="flex gap-2">
        <a href="/" class="px-3 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 text-sm">
          Retour
        </a>
        <a href="/ingest" class="px-3 py-2 rounded-xl bg-emerald-600 hover:bg-emerald-500 text-sm font-semibold">
          Refresh
        </a>
      </div>
    </div>

    <div class="bg-slate-900/60 border border-slate-800 rounded-2xl p-4 mb-4 text-sm text-slate-300">
      Astuce : clique un token pour afficher ses news classées par impact.
      <div class="text-slate-400 mt-2">Exemples : <span class="text-slate-200">/top?hours=6</span> ou <span class="text-slate-200">/top?hours=48</span></div>
    </div>

    <div class="space-y-2">
      {% for token, cnt in items %}
        <a href="/?q={{ token }}" class="block bg-slate-900/60 border border-slate-800 rounded-2xl p-4 hover:border-slate-700 transition">
          <div class="flex items-center justify-between">
            <div class="text-lg font-semibold">{{ token }}</div>
            <div class="text-sm text-slate-400">{{ cnt }} mentions</div>
          </div>
        </a>
      {% endfor %}
    </div>
  </div>
</body>
</html>
""")

# ------------------ ROUTES ------------------
@app.get("/", response_class=HTMLResponse)
def home(q: str = Query(default="")):
    items = search(q) if q else []
    return HOME.render(q=q, items=items)

@app.get("/top", response_class=HTMLResponse)
def top(hours: int = 24):
    items = top_tokens(hours=hours, limit=40)
    return TOP.render(hours=hours, items=items)

@app.get("/ingest")
def ingest():
    ingest_once()
    return {"status": "ok", "message": "ingested"}
