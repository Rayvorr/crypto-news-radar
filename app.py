import os
import re
import sqlite3
import subprocess
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus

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

# Google News RSS ciblé (ajoute/retire selon tes tokens)
GOOGLE_NEWS_QUERIES = [
    "TURTLE crypto",
    "TURTLE token Binance",
    "TURTLE Binance promotion",
    "AWE Network crypto",
    "GoPlus Security GPS crypto",
    "Mina MINA crypto",
    "Oasis ROSE crypto",
]

# Pages Binance (HTML)
BINANCE_ANNOUNCEMENTS_URLS = [
    ("Binance Announcements", "https://www.binance.com/en/support/announcement"),
    ("Binance New Listings", "https://www.binance.com/en/support/announcement/c-48"),
    ("Binance Latest Activities", "https://www.binance.com/en/support/announcement/c-93"),
]

# ------------------ IMPACT / TAGGING ------------------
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
    # migration légère si DB existante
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
            (source, title, url, published_at_iso, snippet[:700], impact, tags_str)
        )
        con.commit()
    finally:
        con.close()

# ------------------ TOKEN EXTRACTION (Top mentions) ------------------
TOKEN_RE = re.compile(r"\(([A-Z0-9]{2,10})\)")  # ex: Turtle (TURTLE)
ALLCAPS_RE = re.compile(r"\b([A-Z]{2,6})\b")   # ex: MINA, ROSE

COMMON_FALSE = {"USD", "USDT", "USDC", "BNB", "TRY", "EUR"}

def extract_tokens(title: str, snippet: str) -> list[str]:
    text = f"{title} {snippet}"
    tokens = set(TOKEN_RE.findall(text))
    for t in ALLCAPS_RE.findall(text):
        if t in COMMON_FALSE:
            continue
        tokens.add(t)
    return sorted({t for t in tokens if 2 <= len(t) <= 10})

# ------------------ NOTIFICATIONS (Linux) ------------------
def which(cmd: str):
    for p in os.environ.get("PATH", "").split(":"):
        full = os.path.join(p, cmd)
        if os.path.isfile(full) and os.access(full, os.X_OK):
            return full
    return None

def notify(title: str, body: str):
    path = which("notify-send")
    if not path or not os.environ.get("DISPLAY"):
        return
    try:
        subprocess.run([path, title, body], check=False)
    except Exception:
        pass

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
    # Parsing light: récupère les liens /support/announcement/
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
        for title, link in cleaned[:160]:
            upsert_item(source, title, link, now_iso, "")

def ingest_once():
    for source, url in FEEDS:
        ingest_rss_feed(source, url, limit=60)
    ingest_google_news()
    ingest_binance_announcements()

# ------------------ QUERIES ------------------
def search(q: str, limit: int = 120):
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
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    con = sqlite3.connect(DB)
    cur = con.cursor()
    cur.execute("""
        SELECT title, snippet
        FROM items
        WHERE published_at >= ?
        ORDER BY published_at DESC
        LIMIT 4000
    """, (since.isoformat(),))
    rows = cur.fetchall()
    con.close()

    c = Counter()
    for title, snip in rows:
        for t in extract_tokens(title or "", snip or ""):
            c[t] += 1
    return c.most_common(limit)

# ------------------ UI HELPERS ------------------
def score_label(score: int) -> str:
    if score >= 70:
        return "HIGH"
    if score >= 50:
        return "MED"
    if score >= 30:
        return "LOW"
    return "INFO"

def score_class(score: int) -> str:
    # CSS class name for badge
    if score >= 70:
        return "b-high"
    if score >= 50:
        return "b-med"
    if score >= 30:
        return "b-low"
    return "b-info"

# ------------------ WEB APP ------------------
app = FastAPI()

HOME = Template(r"""
<!doctype html>
<html lang="fr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Crypto News Radar</title>
  <style>
    :root{
      --bg:#0b0f14;
      --panel:#0f1620;
      --panel2:#0c131c;
      --border:#1b2838;
      --muted:#8aa0b6;
      --text:#e6eef7;
      --accent:#4dd4ff;
      --accent2:#7cffb2;
      --warn:#ffcc66;
      --danger:#ff6b6b;
    }
    *{box-sizing:border-box}
    body{
      margin:0;
      background:var(--bg);
      color:var(--text);
      font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Arial, "Apple Color Emoji","Segoe UI Emoji";
    }
    a{color:inherit;text-decoration:none}
    .wrap{max-width:1100px;margin:0 auto;padding:18px}
    .topbar{
      display:flex;gap:12px;align-items:center;justify-content:space-between;
      padding:14px 16px;border:1px solid var(--border);
      background:linear-gradient(180deg,var(--panel),var(--panel2));
      border-radius:14px;
    }
    .brand{display:flex;flex-direction:column;gap:2px}
    .brand h1{margin:0;font-size:18px;letter-spacing:.4px}
    .brand .sub{color:var(--muted);font-size:12px}
    .actions{display:flex;gap:8px;flex-wrap:wrap}
    .btn{
      border:1px solid var(--border);
      background:#0b121b;
      color:var(--text);
      padding:10px 12px;border-radius:12px;font-size:12px;
    }
    .btn:hover{border-color:#2b3e55}
    .btn-primary{
      border-color:#1d4ed8;
      background:#0b1c3a;
    }
    .btn-primary:hover{border-color:#2b6aff}
    .btn-green{
      border-color:#1f7a55;
      background:#082219;
    }
    .btn-green:hover{border-color:#2dd4bf}
    .search{
      margin-top:12px;
      padding:14px 16px;border:1px solid var(--border);
      background:linear-gradient(180deg,var(--panel),var(--panel2));
      border-radius:14px;
    }
    .search form{display:flex;gap:10px;flex-wrap:wrap}
    .search input{
      flex:1;
      min-width:240px;
      padding:12px 12px;
      border-radius:12px;
      border:1px solid var(--border);
      background:#0b121b;
      color:var(--text);
      outline:none;
    }
    .search input:focus{border-color:#2b6aff}
    .hint{margin-top:10px;color:var(--muted);font-size:12px}
    .hint code{
      background:#0b121b;border:1px solid var(--border);
      padding:2px 6px;border-radius:8px;color:#cfe6ff
    }

    .panel{
      margin-top:14px;
      border:1px solid var(--border);
      background:linear-gradient(180deg,var(--panel),var(--panel2));
      border-radius:14px;
      overflow:hidden;
    }
    .panelhead{
      padding:12px 16px;
      display:flex;align-items:center;justify-content:space-between;gap:10px;
      border-bottom:1px solid var(--border);
    }
    .panelhead .title{font-size:14px;font-weight:700}
    .panelhead .meta{font-size:12px;color:var(--muted)}
    .tablewrap{overflow:auto}
    table{width:100%;border-collapse:collapse;min-width:860px}
    thead th{
      text-align:left;
      font-size:12px;
      color:var(--muted);
      font-weight:600;
      padding:10px 12px;
      border-bottom:1px solid var(--border);
      white-space:nowrap;
    }
    tbody td{
      padding:12px 12px;
      border-bottom:1px solid rgba(27,40,56,.7);
      vertical-align:top;
      font-size:13px;
    }
    tbody tr:hover{background:rgba(255,255,255,.02)}
    .t-title{
      font-weight:650;
      line-height:1.3;
    }
    .t-snippet{
      margin-top:6px;
      color:#c9d7e6;
      font-size:12px;
      line-height:1.35;
      max-width:680px;
    }
    .small{font-size:12px;color:var(--muted)}
    .badge{
      display:inline-flex;align-items:center;gap:6px;
      font-size:11px;
      padding:4px 8px;
      border-radius:999px;
      border:1px solid var(--border);
      background:#0b121b;
      color:#cfe6ff;
      white-space:nowrap;
    }
    .b-high{border-color:#612b2b;background:#1a0b0b;color:#ffd5d5}
    .b-med{border-color:#5a4a24;background:#161106;color:#ffe7b5}
    .b-low{border-color:#1f7a55;background:#071a13;color:#c9ffe7}
    .b-info{border-color:#2b3e55;background:#0b121b;color:#cfe6ff}
    .mono{
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono","Courier New", monospace;
      letter-spacing:.2px;
    }
    .right{display:flex;gap:8px;align-items:center;justify-content:flex-end;flex-wrap:wrap}
    .foot{margin-top:14px;color:var(--muted);font-size:11px}

    /* mobile: allow table but keep layout decent */
    @media (max-width: 700px){
      .wrap{padding:14px}
      .panelhead{flex-direction:column;align-items:flex-start}
      .actions{justify-content:flex-start}
    }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <div class="brand">
        <h1>Crypto News Radar <span class="mono" style="color:var(--accent)">V3</span></h1>
        <div class="sub">Terminal view · impact-first · sources: RSS + Google News + Binance</div>
      </div>
      <div class="actions">
        <a class="btn" href="/top">Top tokens</a>
        <a class="btn btn-green" href="/ingest">Refresh</a>
      </div>
    </div>

    <div class="search">
      <form method="get" action="/">
        <input name="q" value="{{ q }}" placeholder="Ex: TURTLE Binance · TURTLE promotion · AWE listing · GPS airdrop">
        <button class="btn btn-primary" type="submit">Search</button>
      </form>
      <div class="hint">
        Small caps → cherche plutôt <code>TURTLE Binance</code>, <code>TURTLE promotion</code>, <code>TURTLE listing</code>.
      </div>
    </div>

    {% if q %}
      <div class="panel">
        <div class="panelhead">
          <div class="title">Results for <span class="mono" style="color:var(--accent2)">{{ q }}</span></div>
          <div class="meta">Sorted by: Impact ↓ then Date ↓</div>
        </div>

        {% if not items %}
          <div style="padding:16px">
            <div class="small">Aucun résultat. Essaie : <span class="mono">{{ q }} Binance</span> ou <span class="mono">{{ q }} crypto</span>.</div>
          </div>
        {% else %}
          <div class="tablewrap">
            <table>
              <thead>
                <tr>
                  <th style="width:90px">Impact</th>
                  <th style="width:160px">Source</th>
                  <th>Headline</th>
                  <th style="width:220px">Published</th>
                </tr>
              </thead>
              <tbody>
                {% for s,t,u,p,sn,sc,tags in items %}
                  <tr>
                    <td>
                      <span class="badge {{ score_class(sc) }}">
                        <span class="mono">{{ score_label(sc) }}</span>
                        <span class="mono">{{ sc }}/100</span>
                      </span>
                      {% if tags %}
                        <div style="margin-top:6px">
                          <span class="badge mono">{{ tags }}</span>
                        </div>
                      {% endif %}
                    </td>
                    <td>
                      <div class="badge">{{ s }}</div>
                    </td>
                    <td>
                      <a class="t-title" href="{{ u }}" target="_blank">{{ t }}</a>
                      {% if sn %}
                        <div class="t-snippet">{{ sn|safe }}</div>
                      {% endif %}
                      <div style="margin-top:8px">
                        <a class="small mono" href="{{ u }}" target="_blank" style="color:var(--accent)">open →</a>
                      </div>
                    </td>
                    <td class="small mono">{{ p }}</td>
                  </tr>
                {% endfor %}
              </tbody>
            </table>
          </div>
        {% endif %}
      </div>
    {% else %}
      <div class="panel">
        <div class="panelhead">
          <div class="title">Welcome</div>
          <div class="meta">Tip: use “Token + Binance/promotion/listing” for small caps</div>
        </div>
        <div style="padding:16px">
          <div class="small">
            Examples:
            <div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">
              <span class="badge mono">TURTLE Binance</span>
              <span class="badge mono">TURTLE promotion</span>
              <span class="badge mono">AWE listing</span>
              <span class="badge mono">GPS airdrop</span>
            </div>
          </div>
        </div>
      </div>
    {% endif %}

    <div class="foot">Local tool · stores titles/snippets only · no full article copy</div>
  </div>
</body>
</html>
""")

TOP = Template(r"""
<!doctype html>
<html lang="fr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Top Tokens</title>
  <style>
    :root{
      --bg:#0b0f14; --panel:#0f1620; --panel2:#0c131c; --border:#1b2838;
      --muted:#8aa0b6; --text:#e6eef7; --accent:#4dd4ff; --accent2:#7cffb2;
    }
    *{box-sizing:border-box}
    body{margin:0;background:var(--bg);color:var(--text);font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Arial}
    a{color:inherit;text-decoration:none}
    .wrap{max-width:860px;margin:0 auto;padding:18px}
    .card{border:1px solid var(--border);background:linear-gradient(180deg,var(--panel),var(--panel2));border-radius:14px;overflow:hidden}
    .head{padding:14px 16px;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap}
    .title{font-weight:800;letter-spacing:.2px}
    .meta{color:var(--muted);font-size:12px}
    .row{display:flex;justify-content:space-between;align-items:center;padding:12px 16px;border-bottom:1px solid rgba(27,40,56,.7)}
    .row:hover{background:rgba(255,255,255,.02)}
    .mono{font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono","Courier New", monospace;}
    .badge{font-size:11px;border:1px solid var(--border);background:#0b121b;padding:4px 8px;border-radius:999px;color:#cfe6ff}
    .btn{border:1px solid var(--border);background:#0b121b;padding:8px 10px;border-radius:12px;font-size:12px}
    .btn:hover{border-color:#2b3e55}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <div class="head">
        <div>
          <div class="title">Top tokens <span class="mono" style="color:var(--accent2)">({{ hours }}h)</span></div>
          <div class="meta">Click a token to search news (impact-sorted)</div>
        </div>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <a class="btn" href="/">Back</a>
          <a class="btn" href="/ingest">Refresh</a>
          <span class="badge mono">/top?hours=6</span>
          <span class="badge mono">/top?hours=48</span>
        </div>
      </div>

      {% for token, cnt in items %}
        <a class="row" href="/?q={{ token }}">
          <div class="mono" style="font-weight:800;letter-spacing:.4px">{{ token }}</div>
          <div class="badge mono">{{ cnt }} mentions</div>
        </a>
      {% endfor %}
    </div>
  </div>
</body>
</html>
""")

# Expose helpers to Jinja template
HOME.globals["score_label"] = score_label
HOME.globals["score_class"] = score_class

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
    con = sqlite3.connect(DB)
    cur = con.cursor()
    cur.execute("SELECT COUNT(*) FROM items;")
    before = cur.fetchone()[0]
    con.close()

    ingest_once()

    con = sqlite3.connect(DB)
    cur = con.cursor()
    cur.execute("SELECT COUNT(*) FROM items;")
    after = cur.fetchone()[0]
    cur.execute("""
        SELECT title, source, impact_score
        FROM items
        ORDER BY published_at DESC
        LIMIT 12
    """)
    recent = cur.fetchall()
    con.close()

    if after > before:
        for title, src, sc in recent:
            if sc >= 70:
                notify("Crypto News Radar", f"{title[:120]}")
                break

    return {"status": "ok", "added": after - before}

# --------- RUN ---------
if __name__ == "__main__":
    init_db()
    ingest_once()
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
