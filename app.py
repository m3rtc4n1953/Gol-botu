import os, math, requests
from flask import Flask

app = Flask(__name__)
API_KEY = os.environ["API_KEY"]
TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]
ESIK = float(os.environ.get("ESIK", "80"))
gonderilen = set()

def telegram(mesaj):
    requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                  json={"chat_id": CHAT_ID, "text": mesaj}, timeout=15)

def api(yol, params=None):
    r = requests.get("https://v3.football.api-sports.io" + yol,
                     headers={"x-apisports-key": API_KEY},
                     params=params or {}, timeout=15)
    return r.json().get("response", [])

def istatistik(fid):
    toplam = {"sut": 0, "isabet": 0, "korner": 0}
    for takim in api("/fixtures/statistics", {"fixture": fid}):
        for s in takim.get("statistics", []):
            deger = s.get("value") or 0
            if s["type"] == "Total Shots": toplam["sut"] += deger
            if s["type"] == "Shots on Goal": toplam["isabet"] += deger
            if s["type"] == "Corner Kicks": toplam["korner"] += deger
    return toplam

@app.route("/")
def ana():
    return "Bot calisiyor"

@app.route("/test")
def test():
    telegram("✅ Test basarili. Gol botun calisiyor.")
    return "Test gonderildi"

@app.route("/tara")
def tara():
      from datetime import datetime, timezone, timedelta
    saat = (datetime.now(timezone.utc) + timedelta(hours=3)).hour
    if saat < 12:
        return "gece modu, tarama yok"
    
    
    
    maclar = api("/fixtures", {"live": "all"})
    adaylar = []
    for m in maclar:
        dakika = m["fixture"]["status"]["elapsed"] or 0
        ev, dep = m["goals"]["home"] or 0, m["goals"]["away"] or 0
        if 50 <= dakika <= 85 and abs(ev - dep) <= 1 and ev + dep >= 1:
            adaylar.append((m, dakika, ev, dep))
    for m, dakika, ev, dep in adaylar[:3]:
        fid = m["fixture"]["id"]
        if fid in gonderilen: continue
        st = istatistik(fid)
        kalan = max(90 - dakika, 1)
        baski = st["isabet"] * 0.08 + st["sut"] * 0.02 + st["korner"] * 0.03
        gol_hizi = (ev + dep) / max(dakika, 1)
        lam = kalan * (0.025 + gol_hizi * 0.5 + baski / max(dakika, 1))
        ihtimal = round((1 - math.exp(-lam)) * 100)
        if ihtimal >= ESIK:
            gonderilen.add(fid)
            telegram(f"⚽ GOL IHTIMALI YUKSEK\n"
                     f"{m['teams']['home']['name']} - {m['teams']['away']['name']}\n"
                     f"Dakika: {dakika}' | Skor: {ev}-{dep}\n"
                     f"Ihtimal: %{ihtimal}\n"
                     f"Sut: {st['sut']} | Isabetli: {st['isabet']} | Korner: {st['korner']}")
    return f"{len(maclar)} canli mac, {len(adaylar)} aday tarandi"
@app.route("/kontrol")
def kontrol():
    r = requests.get("https://v3.football.api-sports.io/status",
                     headers={"x-apisports-key": API_KEY}, timeout=15)
    return r.text
    
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
