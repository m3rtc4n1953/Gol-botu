import os
import time
import sqlite3
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify

# ORION LIVE GOAL BOT - bize uygun surum
# 12:00-24:00 arasi 20 dakikada bir otomatik tarar.

app = Flask(__name__)

API_KEY = os.getenv("API_KEY", "").strip()
BOT_TOKEN = (os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or "").strip()
CHAT_ID = (os.getenv("CHAT_ID") or os.getenv("TELEGRAM_CHAT_ID") or "").strip()

API_BASE = "https://v3.football.api-sports.io"
TZ = ZoneInfo("Europe/Istanbul")

POLL_MINUTES = 20
DAILY_API_LIMIT = 90
MIN_MINUTE = 55
MAX_MINUTE = 82
MIN_SCORE = 8
DB_PATH = "orion_state.sqlite3"

http = requests.Session()
http.headers.update({"x-apisports-key": API_KEY})

db_lock = threading.Lock()
scan_lock = threading.Lock()
son_tarama = {"zaman": 0}
son_test = {"zaman": 0}

def db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sent_fixtures (
            fixture_id INTEGER PRIMARY KEY,
            sent_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS api_usage (
            usage_date TEXT PRIMARY KEY,
            calls INTEGER NOT NULL
        )
    """)
    conn.commit()
    return conn

def api_calls_today():
    today = datetime.now(TZ).date().isoformat()
    with db_lock:
        conn = db()
        row = conn.execute(
            "SELECT calls FROM api_usage WHERE usage_date=?", (today,)
        ).fetchone()
        conn.close()
    return row[0] if row else 0

def api_get(path, params=None):
    today = datetime.now(TZ).date().isoformat()
    with db_lock:
        conn = db()
        row = conn.execute(
            "SELECT calls FROM api_usage WHERE usage_date=?", (today,)
        ).fetchone()
        calls = row[0] if row else 0
        if calls >= DAILY_API_LIMIT:
            conn.close()
            raise RuntimeError(f"Gunluk guvenli API sinirina ulasildi ({DAILY_API_LIMIT}).")
        conn.execute("""
            INSERT INTO api_usage (usage_date, calls) VALUES (?, 1)
            ON CONFLICT(usage_date) DO UPDATE SET calls=calls+1
        """, (today,))
        conn.commit()
        conn.close()

    response = http.get(f"{API_BASE}/{path}", params=params or {}, timeout=20)
    response.raise_for_status()
    payload = response.json()
    if payload.get("errors"):
        raise RuntimeError(str(payload["errors"]))
    return payload.get("response", [])

def telegram_send(message):
    if not BOT_TOKEN or not CHAT_ID:
        print("Telegram ayarlari eksik.")
        return False
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(
            url,
            json={"chat_id": CHAT_ID, "text": message, "disable_web_page_preview": True},
            timeout=15,
        )
        r.raise_for_status()
        return bool(r.json().get("ok"))
    except Exception as exc:
        print("Telegram hatasi:", exc)
        return False

def already_sent(fixture_id):
    with db_lock:
        conn = db()
        row = conn.execute(
            "SELECT 1 FROM sent_fixtures WHERE fixture_id=?", (fixture_id,)
        ).fetchone()
        conn.close()
    return row is not None

def mark_sent(fixture_id):
    with db_lock:
        conn = db()
        conn.execute(
            "INSERT OR IGNORE INTO sent_fixtures (fixture_id, sent_at) VALUES (?, ?)",
            (fixture_id, datetime.now(TZ).isoformat()),
        )
        conn.commit()
        conn.close()

def stat_value(team_stats, *names):
    for item in team_stats or []:
        if str(item.get("type", "")).strip().lower() in {n.lower() for n in names}:
            value = item.get("value")
            if value is None:
                return 0.0
            if isinstance(value, str) and "%" in value:
                value = value.replace("%", "").strip()
            try:
                return float(value)
            except (TypeError, ValueError):
                return 0.0
    return 0.0

def analyze_stats(stat_rows):
    if len(stat_rows) < 2:
        return 0, ["Istatistik verisi eksik"]

    home = stat_rows[0].get("statistics", [])
    away = stat_rows[1].get("statistics", [])

    shots_on = stat_value(home, "Shots on Goal") + stat_value(away, "Shots on Goal")
    total_shots = stat_value(home, "Total Shots") + stat_value(away, "Total Shots")
    corners = stat_value(home, "Corner Kicks") + stat_value(away, "Corner Kicks")
    box_shots = (
        stat_value(home, "Shots insidebox", "Shots inside Box")
        + stat_value(away, "Shots insidebox", "Shots inside Box")
    )
    possession_home = stat_value(home, "Ball Possession")
    possession_away = stat_value(away, "Ball Possession")
    possession_gap = abs(possession_home - possession_away)

    if total_shots < 8:
        return 0, ["Sut verisi yetersiz"]

    score = 0
    reasons = []

    if shots_on >= 6:
        score += 3
        reasons.append(f"Isabetli sut: {int(shots_on)}")
    elif shots_on >= 4:
        score += 2
        reasons.append(f"Isabetli sut: {int(shots_on)}")

    if total_shots >= 18:
        score += 2
        reasons.append(f"Toplam sut: {int(total_shots)}")
    elif total_shots >= 12:
        score += 1
        reasons.append(f"Toplam sut: {int(total_shots)}")

    if corners >= 8:
        score += 2
        reasons.append(f"Korner: {int(corners)}")
    elif corners >= 5:
        score += 1
        reasons.append(f"Korner: {int(corners)}")

    if box_shots >= 10:
        score += 2
        reasons.append(f"Ceza sahasi sutu: {int(box_shots)}")
    elif box_shots >= 6:
        score += 1
        reasons.append(f"Ceza sahasi sutu: {int(box_shots)}")

    if possession_gap <= 25 and (possession_home + possession_away) > 0:
        score += 1
        reasons.append("Oyun dengesi makul")

    return min(score, 10), reasons

def scan_live_matches():
    if not API_KEY:
        return {"ok": False, "message": "API_KEY ayarlanmamis."}
    if not BOT_TOKEN or not CHAT_ID:
        return {"ok": False, "message": "Telegram BOT_TOKEN veya CHAT_ID eksik."}
    if not scan_lock.acquire(blocking=False):
        return {"ok": True, "message": "Onceki tarama hala devam ediyor."}

    sent = []
    examined = 0
    try:
        fixtures = api_get("fixtures", {"live": "all"})
        candidates = []

        for match in fixtures:
            fixture = match.get("fixture", {})
            minute = fixture.get("status", {}).get("elapsed")
            goals = match.get("goals", {})
            home_goals = goals.get("home")
            away_goals = goals.get("away")
            fixture_id = fixture.get("id")

            if not fixture_id or minute is None:
                continue
            if not (MIN_MINUTE <= int(minute) <= MAX_MINUTE):
                continue
            if home_goals is None or away_goals is None:
                continue
            total_goals = int(home_goals) + int(away_goals)
            if total_goals < 1 or total_goals > 3:
                continue
            if abs(int(home_goals) - int(away_goals)) > 1:
                continue
            if already_sent(fixture_id):
                continue
            candidates.append(match)

        # En uygun dakika 70 civari, once onlara bak
        candidates.sort(
            key=lambda m: abs(int(m["fixture"]["status"]["elapsed"]) - 70)
        )
        # Kota azaldiysa tek maca dus
        limit = 2 if api_calls_today() < 70 else 1
        candidates = candidates[:limit]

        for match in candidates:
            fixture = match.get("fixture", {})
            fixture_id = fixture["id"]
            stats_rows = api_get("fixtures/statistics", {"fixture": fixture_id})
            examined += 1
            rating, reasons = analyze_stats(stats_rows)

            if rating < MIN_SCORE:
                continue

            teams = match.get("teams", {})
            home = teams.get("home", {}).get("name", "Home")
            away = teams.get("away", {}).get("name", "Away")
            goals = match.get("goals", {})
            minute = fixture.get("status", {}).get("elapsed")
            league = match.get("league", {}).get("name", "Lig bilgisi yok")

            message = (
                "⚽ ORION CANLI GOL SINYALI\n\n"
                f"🏆 {league}\n"
                f"⚔️ {home} - {away}\n"
                f"📊 Skor: {goals.get('home')} - {goals.get('away')}\n"
                f"⏱ Dakika: {minute}\n"
                f"🎯 Veri puani: {rating}/10\n\n"
                "One cikan veriler:\n"
                + "\n".join(f"• {item}" for item in reasons)
                + "\n\nNot: Bu puan kalibre edilmis gol olasiligi degildir."
            )

            if telegram_send(message):
                mark_sent(fixture_id)
                sent.append(f"{home} - {away}")

        return {
            "ok": True,
            "live_fixtures": len(fixtures),
            "candidates_checked": examined,
            "signals_sent": sent,
            "api_calls_today": api_calls_today(),
            "daily_api_limit": DAILY_API_LIMIT,
        }
    except Exception as exc:
        print("Tarama hatasi:", exc)
        return {
            "ok": False,
            "error": str(exc),
            "api_calls_today": api_calls_today(),
            "daily_api_limit": DAILY_API_LIMIT,
        }
    finally:
        scan_lock.release()

def scheduler_loop():
    print("Otomatik tarayici basladi: 20 dakikada bir, 12:00-24:00.")
    last_slot = None
    while True:
        now = datetime.now(TZ)
        if 12 <= now.hour < 24:
            slot = (now.date().isoformat(), now.hour, (now.minute // POLL_MINUTES) * POLL_MINUTES)
            if now.minute % POLL_MINUTES == 0 and now.second < 25 and slot != last_slot:
                last_slot = slot
                print("Otomatik tarama:", now.isoformat())
                print(scan_live_matches())
        time.sleep(10)

# Zamanlayici, baslatma komutu ne olursa olsun calissin
threading.Thread(target=scheduler_loop, daemon=True).start()

@app.get("/")
def home():
    return jsonify({
        "bot": "ORION Live Goal Bot",
        "active_hours": "12:00-24:00 Europe/Istanbul",
        "poll_minutes": POLL_MINUTES,
        "api_calls_today": api_calls_today(),
        "daily_api_limit": DAILY_API_LIMIT,
    })

@app.get("/health")
def health():
    return jsonify({"ok": True, "time": datetime.now(TZ).isoformat()})

@app.get("/test")
def test_telegram():
    if time.time() - son_test["zaman"] < 300:
        return jsonify({"ok": False, "message": "5 dakika bekle."})
    son_test["zaman"] = time.time()
    ok = telegram_send("✅ ORION bot test mesaji. Telegram baglantisi calisiyor.")
    return jsonify({"ok": ok})

@app.get("/kontrol")
def kontrol():
    r = http.get(f"{API_BASE}/status", timeout=15)
    return r.text

@app.get("/tara")
def tara():
    if time.time() - son_tarama["zaman"] < 600:
        return jsonify({"ok": False, "message": "10 dakika dolmadan tekrar tarama yok."})
    son_tarama["zaman"] = time.time()
    return jsonify(scan_live_matches())

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")), debug=False, use_reloader=False)
    
