from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse
import sqlite3
import feedparser
import requests
from datetime import datetime

app = FastAPI(title="Crypto News Radar")

DB_PATH = "news.db"

# =========================
# DATABASE
# =========================

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS news (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token TEXT,
            title TEXT,
            source TEXT,
            link TEXT,
            published TEXT,
            score INTEGER
        )
    """)
    conn.commit()
    conn.close()


def insert_news(token, title, source, link, published, score):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        INSERT INTO news (token, title, source, link, published, score)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (token, title, source, link, published, score))
    conn.commit()
    conn.close()


def get_news(keyword=None, limit=50):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    if keyword:
        c.execute("""
            SELECT token, title, source, link, published, score
            FROM news
            WHERE token LIKE ? OR title LIKE ?
            ORDER BY score DESC
            LIMIT ?
        """, (f"%{keyword}%", f"%{keyword}%", limit))
    else:
        c.execute("""
            SELECT token, title, source, link, published, score
            FROM news
            ORDER BY score DESC
            LIMIT ?
        """, (limit,))
    rows = c.fetchall()
    conn.close()
    return rows


# =========================
# INGESTION
# =========================

RSS_SOURCES = {
    "Binance": "https://www.binance.com/en/support/announcement/rss",
    "Cointelegraph": "https://cointelegraph.com/rss",
    "CoinDesk": "https://www.coindesk.com/arc/outboundfeeds/rss/"
}

KEYWORDS = ["TURTLE", "AWE", "GPS", "MINA", "ROSE", "PUMP"]

def score_item(title, source):
    score = 10
    if "binance" in source.lower():
        score += 30
    if any(k.lower() in title.lower() for k in KEYWORDS):
        score += 40
    if "listing" in title.lower() or "launch" in title.lower():
        score += 20
    return min(score, 100)


def ingest_once():
    for source, url in RSS_SOURCES.items():
        feed = feedparser.parse(url)
        for entry in feed.entries[:20]:
            title = entry.title
            link = entry.link
            published = entry.get("published", str(datetime.utcnow()))
            for kw in KEYWORDS:
                if kw.lower() in title.lower():
                    score = score_item(title, source)
                    insert_news(
                        token=kw,
                        title=title,
                        source=source,
                        link=link,
                        published=published,
                        score=score
                    )


# =========================
# ✅ FIX IMPORTANT : STARTUP EVENT
# =========================

@app.on_event("startup")
def startup_event():
    init_db()


# =========================
# ROUTES
# =========================

@app.get("/", response_class=HTMLResponse)
def home():
    return """
    <html>
    <head>
        <title>Crypto News Radar</title>
        <style>
            body {
                background-color: #0d0d0d;
                color: #eaeaea;
                font-family: monospace;
                padding: 20px;
            }
            h1 {
                color: #00ff9c;
            }
            input {
                background: #111;
                border: 1px solid #333;
                color: #fff;
                padding: 8px;
                width: 200px;
            }
            button {
                background: #00ff9c;
                border: none;
                padding: 8px 12px;
                cursor: pointer;
            }
            table {
                width: 100%;
                border-collapse: collapse;
                margin-top: 20px;
            }
            th, td {
                border-bottom: 1px solid #222;
                padding: 8px;
                text-align: left;
            }
            th {
                color: #00ff9c;
            }
            a {
                color: #4ea1ff;
                text-decoration: none;
            }
            .score {
                font-weight: bold;
            }
        </style>
    </head>
    <body>
        <h1>Crypto News Radar</h1>
        <form method="get" action="/search">
            <input name="q" placeholder="Search token (ex: TURTLE)" />
            <button type="submit">Search</button>
        </form>
        <p>Endpoints: <code>/ingest</code> | <code>/top</code></p>
    </body>
    </html>
    """


@app.get("/ingest")
def ingest():
    ingest_once()
    return {"status": "ok", "message": "Ingestion completed"}


@app.get("/search", response_class=HTMLResponse)
def search(q: str = Query(default=None)):
    results = get_news(q)
    rows = ""
    for token, title, source, link, published, score in results:
        rows += f"""
        <tr>
            <td>{token}</td>
            <td><a href="{link}" target="_blank">{title}</a></td>
            <td>{source}</td>
            <td class="score">{score}</td>
            <td>{published}</td>
        </tr>
        """
    return f"""
    <html>
    <head><title>Results</title></head>
    <body style="background:#0d0d0d;color:#eaeaea;font-family:monospace">
        <h2>Results for "{q}"</h2>
        <table>
            <tr>
                <th>Token</th>
                <th>Title</th>
                <th>Source</th>
                <th>Score</th>
                <th>Date</th>
            </tr>
            {rows}
        </table>
        <p><a href="/">← Back</a></p>
    </body>
    </html>
    """


@app.get("/top")
def top():
    data = get_news(limit=20)
    return JSONResponse(data)
