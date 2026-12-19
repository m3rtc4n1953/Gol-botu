import os
import re
import time
import sqlite3
import threading
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify, request

# ORION V3 - Ucretsiz en iyi surum
# Iki asamali kontrol + momentum sarti + sonuc takibi

app = Flask(__name__)

API_KEY = os.getenv("API_KEY", "").strip()
BOT_TOKEN = (os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or "").strip()
CHAT_ID = (os.getenv("CHAT_ID") or os.getenv("TELEGRAM_CHAT_ID") or "").strip()
ADMIN_KEY = os.getenv("ADMIN_KEY", "").strip()

API_BASE = "https://v3.football.api-sports.io"
TZ = ZoneInfo("Europe/Istanbul")

POLL_MINUTES = 20
DAILY_API_LIMIT = 90
MIN_SCORE = 8
DB_PATH = "orion_v3.sqlite3"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ORION")

http = requests.Session()
http.headers.update({"x-apisports-key": API_KEY, "Accept": "application/json"})

db_lock = threading.RLock()
scan_lock = threading.Lock()
son_tarama = {"zaman": 0}
son_test = {"zaman": 0}
scheduler_started = False

def db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.execute("PRAGMA busy_timeout=20000")
    return conn

def init_db():
    with db_lock:
        conn = db()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sent_fixtures (
                fixture_id INTEGER PRIMARY KEY,
                sent_at TEXT, minute INTEGER,
                home_score INTEGER, away_score INTEGER,
                data_score INTEGER, result TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS api_usage (
                usage_date TEXT PRIMARY KEY, calls INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS snapshots (
                fixture_id INTEGER PRIMARY KEY,
                captured_at TEXT, shots_on REAL, total_shots REAL,
                corners REAL, box_shots REAL, dangerous REAL
            )
        """)
        conn.commit()
        conn.close()

def api_calls_today():
    today = datetime.now(TZ).date().isoformat()
    with db_lock:
        conn = db()
        row = conn.execute("SELECT calls FROM api_usage WHERE usage_date=?", (today,)).fetchone()
        conn.close()
    return row[0] if row else 0

def api_get(path, params=None):
    today = datetime.now(TZ).date().isoformat()
    with db_lock:
        conn = db()
        row = conn.execute("SELECT calls FROM api_usage WHERE usage_date=?", (today,)).fetchone()
        calls = row[0] if row else 0
        if calls >= DAILY_API_LIMIT:
            conn.close()
            raise RuntimeError("Gunluk API sinirina ulasildi.")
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
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": message, "disable_web_page_preview": True},
            timeout=15,
        )
        r.raise_for_status()
        return bool(r.json().get("ok"))
    except Exception:
        log.exception("Telegram hatasi")
        return False

def already_sent(fid):
    with db_lock:
        conn = db()
        row = conn.execute("SELECT 1 FROM sent_fixtures WHERE fixture_id=?", (fid,)).fetchone()
        conn.close()
    return row is not None

def mark_sent(fid, minute, hg, ag, score):
    with db_lock:
        conn = db()
        conn.execute(
            "INSERT OR IGNORE INTO sent_fixtures VALUES (?, ?, ?, ?, ?, ?, NULL)",
            (fid, datetime.now(TZ).isoformat(), minute, hg, ag, score),
        )
        conn.commit()
        conn.close()

def get_snapshot(fid):
    with db_lock:
        conn = db()
        row = conn.execute("SELECT * FROM snapshots WHERE fixture_id=?", (fid,)).fetchone()
        conn.close()
    return row

def save_snapshot(fid, st):
    with db_lock:
        conn = db()
        conn.execute("""
            INSERT INTO snapshots VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(fixture_id) DO UPDATE SET
                captured_at=excluded.captured_at, shots_on=excluded.shots_on,
                total_shots=excluded.total_shots, corners=excluded.corners,
                box_shots=excluded.box_shots, dangerous=excluded.dangerous
        """, (fid, datetime.now(TZ).isoformat(), st["shots_on"], st["total_shots"],
              st["corners"], st["box_shots"], st["dangerous"]))
        conn.commit()
        conn.close()

def normalize(value):
    return re.sub(r"[\s_-]", "", str(value).lower())

def stat_value(team_stats, *names):
    wanted = {normalize(n) for n in names}
    for item in team_stats or []:
        if normalize(item.get("type", "")) not in wanted:
            continue
        value = item.get("value")
        if value is None:
            return 0.0
        if isinstance(value, str):
            value = value.replace("%", "").replace(",", ".").strip()
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0
    return 0.0

def collect_stats(rows):
    if not isinstance(rows, list) or len(rows) < 2:
        return None
    home = rows[0].get("statistics", [])
    away = rows[1].get("statistics", [])
    if not home or not away:
        return None

    def total(*names):
        return stat_value(home, *names) + stat_value(away, *names)

    return {
        "shots_on": total("Shots on Goal"),
        "total_shots": total("Total Shots"),
        "corners": total("Corner Kicks"),
        "box_shots": total("Shots insidebox", "Shots inside Box"),
        "dangerous": total("Dangerous Attacks"),
        "saves": total("Goalkeeper Saves"),
        "red_cards": total("Red Cards"),
        "possession_gap": abs(
            stat_value(home, "Ball Possession") - stat_value(away, "Ball Possession")
        ),
        "possession_total": stat_value(home, "Ball Possession") + stat_value(away, "Ball Possession"),
    }

def analyze(st, momentum):
    if st is None or st["total_shots"] < 8:
        return 0, ["Veri yetersiz"]
    if st["red_cards"] >= 2:
        return 0, ["2+ kirmizi kart, mac kopmus"]

    score = 0
    reasons = []

    if st["shots_on"] >= 6:
        score += 3; reasons.append(f"Isabetli sut: {int(st['shots_on'])} (+3)")
    elif st["shots_on"] >= 4:
        score += 2; reasons.append(f"Isabetli sut: {int(st['shots_on'])} (+2)")

    if st["total_shots"] >= 18:
        score += 2; reasons.append(f"Toplam sut: {int(st['total_shots'])} (+2)")
    elif st["total_shots"] >= 12:
        score += 1; reasons.append(f"Toplam sut: {int(st['total_shots'])} (+1)")

    if st["corners"] >= 8:
        score += 2; reasons.append(f"Korner: {int(st['corners'])} (+2)")
    elif st["corners"] >= 5:
        score += 1; reasons.append(f"Korner: {int(st['corners'])} (+1)")

    if st["box_shots"] >= 10:
        score += 2; reasons.append(f"Ceza sahasi sutu: {int(st['box_shots'])} (+2)")
    elif st["box_shots"] >= 6:
        score += 1; reasons.append(f"Ceza sahasi sutu: {int(st['box_shots'])} (+1)")

    if st["dangerous"] >= 80:
        score += 1; reasons.append(f"Tehlikeli atak: {int(st['dangerous'])} (+1)")

    if st["saves"] >= 6:
        score += 1; reasons.append(f"Kaleci kurtarisi: {int(st['saves'])} (+1)")

    if st["possession_total"] > 0 and st["possession_gap"] <= 25:
        score += 1; reasons.append("Oyun dengesi makul (+1)")

    if st["red_cards"] == 1:
        reasons.append("1 kirmizi kart var, dikkat")

    if momentum is not None:
        pressure = (
            (momentum["shots_on"] >= 1 and momentum["total_shots"] >= 2)
            or momentum["corners"] >= 2
            or momentum["box_shots"] >= 2
            or momentum["dangerous"] >= 10
        )
        if pressure:
            score += 2
            reasons.append(
                f"Son aralikta hareket: +{int(momentum['total_shots'])} sut, "
                f"+{int(momentum['corners'])} korner (+2)"
            )
        else:
            score = min(score, 7)
            reasons.append("Son aralikta hareket yok, puan 7 ile sinirlandi")

    return min(score, 10), reasons

def league_ok(match):
    league = match.get("league", {}).get("name", "")
    home = match.get("teams", {}).get("home", {}).get("name", "")
    away = match.get("teams", {}).get("away", {}).get("name", "")
    text = f"{league} {home} {away}".lower()
    if re.search(r"\b(women|woman|u1[5-9]|u2[0-3]|reserve|reserves|youth|girls)\b", text):
        return False
    if home.strip().endswith(" W") or away.strip().endswith(" W"):
        return False
    return True

def scan_live_matches():
    if not API_KEY or not BOT_TOKEN or not CHAT_ID:
        return {"ok": False, "message": "Ayarlar eksik"}
    if not scan_lock.acquire(blocking=False):
        return {"ok": True, "message": "Onceki tarama devam ediyor"}

    sent = []
    examined = 0
    try:
        fixtures = api_get("fixtures", {"live": "all"})
        first_look = []
        second_look = []

        for match in fixtures:
            fixture = match.get("fixture", {})
            minute = fixture.get("status", {}).get("elapsed")
            fid = fixture.get("id")
            goals = match.get("goals", {})
            try:
                minute = int(minute)
                hg = int(goals.get("home"))
                ag = int(goals.get("away"))
            except (TypeError, ValueError):
                continue
            if not fid or not 55 <= minute <= 82:
                continue
            if not 1 <= hg + ag <= 3 or abs(hg - ag) > 1:
                continue
            if already_sent(fid) or not league_ok(match):
                continue

            item = {"match": match, "minute": minute, "fid": fid, "hg": hg, "ag": ag}
            if get_snapshot(fid):
                second_look.append(item)
            elif minute <= 70:
                first_look.append(item)

        # Once ikinci kontrolu gelen mac, yoksa yeni mac
        second_look.sort(key=lambda x: abs(x["minute"] - 72))
        first_look.sort(key=lambda x: abs(x["minute"] - 62))
        candidates = (second_look + first_look)[:1]

        for cand in candidates:
            fid = cand["fid"]
            rows = api_get("fixtures/statistics", {"fixture": fid})
            examined += 1
            st = collect_stats(rows)
            if st is None:
                continue

            previous = get_snapshot(fid)
            momentum = None
            if previous:
                age = datetime.now(TZ) - datetime.fromisoformat(previous[1])
                if timedelta(0) < age <= timedelta(minutes=45):
                    momentum = {
                        "shots_on": max(0, st["shots_on"] - previous[2]),
                        "total_shots": max(0, st["total_shots"] - previous[3]),
                        "corners": max(0, st["corners"] - previous[4]),
                        "box_shots": max(0, st["box_shots"] - previous[5]),
                        "dangerous": max(0, st["dangerous"] - previous[6]),
                    }
            save_snapshot(fid, st)

            rating, reasons = analyze(st, momentum)
            log.info("Mac %s dakika %s puan %s momentum %s", fid, cand["minute"], rating, momentum is not None)

            # Ilk bakista sadece cok yuksek puan ve gec dakika ise sinyal
            if momentum is None and not (rating >= 9 and cand["minute"] >= 68):
                continue
            if rating < MIN_SCORE:
                continue

            match = cand["match"]
            home = match.get("teams", {}).get("home", {}).get("name", "Home")
            away = match.get("teams", {}).get("away", {}).get("name", "Away")
            league = match.get("league", {}).get("name", "Bilinmiyor")

            message = (
                "⚽ ORION V3 - CANLI GOL SINYALI\n\n"
                f"🏆 {league}\n"
                f"⚔️ {home} - {away}\n"
                f"📊 Skor: {cand['hg']} - {cand['ag']}\n"
                f"⏱ Dakika: {cand['minute']}\n"
                f"🎯 Veri puani: {rating}/10\n\n"
                + "\n".join(f"• {r}" for r in reasons)
                + "\n\n🎯 Hedef: kalan surede en az 1 gol"
                + f"\n📌 Giris: {cand['hg'] + cand['ag'] + 0.5} Ust"
                + "\n⚠️ Oran 1.50 altindaysa girme"
            )
            if telegram_send(message):
                mark_sent(fid, cand["minute"], cand["hg"], cand["ag"], rating)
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
        log.exception("Tarama hatasi")
        return {"ok": False, "error": str(exc), "api_calls_today": api_calls_today()}
    finally:
        scan_lock.release()

def check_results():
    with db_lock:
        conn = db()
        rows = conn.execute(
            "SELECT fixture_id, home_score, away_score, data_score FROM sent_fixtures WHERE result IS NULL"
        ).fetchall()
        conn.close()
    if not rows:
        return "Kontrol edilecek sinyal yok"

    ids = "-".join(str(r[0]) for r in rows[:20])
    fixtures = api_get("fixtures", {"ids": ids})
    by_id = {f["fixture"]["id"]: f for f in fixtures}

    wins = losses = pending = 0
    lines = []
    for fid, hg, ag, score in rows[:20]:
        match = by_id.get(fid)
        if not match:
            pending += 1
            continue
        status = match["fixture"]["status"]["short"]
        fh = match["goals"]["home"] or 0
        fa = match["goals"]["away"] or 0
        if status not in ("FT", "AET", "PEN"):
            pending += 1
            continue
        result = "WIN" if fh + fa > hg + ag else "LOSS"
        if result == "WIN":
            wins += 1
        else:
            losses += 1
        home = match["teams"]["home"]["name"]
        away = match["teams"]["away"]["name"]
        lines.append(f"{'✅' if result == 'WIN' else '❌'} {home} - {away} | sinyal {hg}-{ag}, bitis {fh}-{fa}, puan {score}")
        with db_lock:
            conn = db()
            conn.execute("UPDATE sent_fixtures SET result=? WHERE fixture_id=?", (result, fid))
            conn.commit()
            conn.close()

    with db_lock:
        conn = db()
        total = conn.execute("SELECT COUNT(*) FROM sent_fixtures WHERE result IS NOT NULL").fetchone()[0]
        total_wins = conn.execute("SELECT COUNT(*) FROM sent_fixtures WHERE result='WIN'").fetchone()[0]
        conn.close()

    if lines:
        rate = round(total_wins * 100 / total) if total else 0
        telegram_send(
            "📋 ORION GUNLUK RAPOR\n\n" + "\n".join(lines)
            + f"\n\nBugun: {wins} kazandi, {losses} kaybetti"
            + f"\nGenel: {total} sinyal, %{rate} basari"
        )
    return f"{wins} win, {losses} loss, {pending} bekliyor"

def scheduler_loop():
    log.info("ORION V3 basladi")
    last_slot = None
    last_report = None
    while True:
        try:
            now = datetime.now(TZ)
            if 12 <= now.hour < 24:
                slot = (now.date().isoformat(), now.hour, (now.minute // POLL_MINUTES) * POLL_MINUTES)
                if now.minute % POLL_MINUTES == 0 and now.second < 25 and slot != last_slot:
                    last_slot = slot
                    log.info("Tarama sonucu: %s", scan_live_matches())
            if now.hour == 23 and now.minute == 40 and last_report != now.date():
                last_report = now.date()
                log.info("Rapor: %s", check_results())
            time.sleep(5)
        except Exception:
            log.exception("Zamanlayici hatasi")
            time.sleep(10)

def start_scheduler():
    global scheduler_started
    if scheduler_started:
        return
    scheduler_started = True
    threading.Thread(target=scheduler_loop, daemon=True).start()

def admin_allowed():
    return not ADMIN_KEY or request.args.get("key", "") == ADMIN_KEY

@app.get("/")
def home():
    return jsonify({
        "bot": "ORION V3",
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
    if not admin_allowed():
        return jsonify({"ok": False}), 403
    if time.time() - son_test["zaman"] < 300:
        return jsonify({"ok": False, "message": "5 dakika bekle"})
    son_test["zaman"] = time.time()
    return jsonify({"ok": telegram_send("✅ ORION V3 test mesaji")})

@app.get("/kontrol")
def kontrol():
    if not admin_allowed():
        return jsonify({"ok": False}), 403
    r = http.get(f"{API_BASE}/status", timeout=15)
    return r.text

@app.get("/tara")
def tara():
    if not admin_allowed():
        return jsonify({"ok": False}), 403
    if time.time() - son_tarama["zaman"] < 600:
        return jsonify({"ok": False, "message": "10 dakika dolmadan tekrar tarama yok"})
    son_tarama["zaman"] = time.time()
    return jsonify(scan_live_matches())

@app.get("/rapor")
def rapor():
    if not admin_allowed():
        return jsonify({"ok": False}), 403
    return jsonify({"ok": True, "result": check_results()})

init_db()
start_scheduler()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")), debug=False, use_reloader=False)
