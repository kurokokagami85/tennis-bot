# -*- coding: utf-8 -*-
# ============ ТЕННИС-БОТ (Telegram) ============
# Анализ теннисных матчей: консенсус букмекеров, движение линии,
# рейтинг и форма игроков (Sofascore). Публикация сигналов за 15 мин до старта.
# Запуск: TELEGRAM_TOKEN="токен" ODDS_API_KEY="ключ" python tennis_bot_telegram.py

import os, json, time, math, threading, urllib.request, urllib.error, urllib.parse, sqlite3
from datetime import datetime, timedelta, timezone

IS_TELEGRAM = True
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
ODDS_API_KEY = os.environ.get("ODDS_API_KEY", "")
ADMIN_ID = os.environ.get("ADMIN_ID", "")

# ============ Конфиг ============
MIN_PROB = float(os.environ.get("MIN_PROB", "0.65"))     # порог уверенности модели
LOW_CREDITS = int(os.environ.get("LOW_CREDITS", "50"))   # порог предупреждения о квоте
POLL_MINUTES = int(os.environ.get("POLL_MINUTES", "10 * 60")) # интервал опроса линии, мин
START_NOTICE = 15            # за сколько минут до старта публиковать сигнал
MIN_ODDS = 1.30              # минимальный кэф для публикации
MIN_BOOKS = 3                # минимум контор в консенсусе
MARKET_REGIONS = "uk,eu,au,us"   # рынки The Odds API (1 рынок h2h + регионы = ~3 кредита)
SIGNAL_FILE = "sent_signals_tennis.json"
SNAPSHOT_DB = "odds_snapshots.db"
CACHE_DB = "player_cache.db"

# Вес контор в консенсусе (резкие книги двигают оценку сильнее)
BOOK_WEIGHTS = {
    "pinnacle": 2.5, "betfair": 2.0, "william_hill": 1.0, "unibet": 1.0,
    "betclic": 1.0, "betvictor": 1.0, "coral": 1.0, "ladbrokes": 1.0,
    "betonlineag": 1.0, "1xbet": 1.0, "marathonbet": 1.0, "bwin": 1.0,
    "888sport": 1.0, "10bet": 1.0, "onexbet": 1.0, "nordicbet": 1.0,
    "betsson": 1.0, "neds": 1.0, "tab": 1.0, "dads": 1.0,
}
BOOK_ALIASES = ["pinnacle", "betfair", "william", "unibet", "betclic", "betvictor",
                "coral", "ladbrokes", "betonline", "1xbet", "marathon", "bwin",
                "888sport", "10bet", "nordicbet", "betsson"]

credits_remaining = {"n": None}
chats_lock = threading.Lock()

# ============ Хранилище ============
def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)

def db():
    return sqlite3.connect("data.db")

def init_db():
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS snapshots (event_id TEXT, book TEXT, outcome TEXT, price REAL, ts INTEGER)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_snap ON snapshots (event_id, book, outcome)")
        c.execute("CREATE TABLE IF NOT EXISTS chats (chat_id INTEGER PRIMARY KEY, joined INTEGER)")
        c.execute("CREATE TABLE IF NOT EXISTS pcache (name TEXT PRIMARY KEY, data TEXT, ts INTEGER)")
        c.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")

def remember_chat(chat_id):
    with chats_lock:
        with db() as c:
            c.execute("INSERT OR IGNORE INTO chats (chat_id, joined) VALUES (?, ?)", (chat_id, int(time.time())))

def all_chats():
    with db() as c:
        return [r[0] for r in c.execute("SELECT chat_id FROM chats")]

# ============ HTTP ============
def http_json(url, headers=None, timeout=25):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0 (tennis-bot/1.0)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))

def tg_call(method, **params):
    data = json.dumps(params).encode("utf-8")
    req = urllib.request.Request(
        "https://api.telegram.org/bot" + TELEGRAM_TOKEN + "/" + method,
        data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))

def send_message(chat_id, text):
    try:
        tg_call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                disable_web_page_preview=True)
    except Exception as e:
        print("send error:", e)

def broadcast(text):
    for cid in all_chats():
        send_message(cid, text)

# ============ The Odds API ============
def odds_api(path):
    url = "https://api.the-odds-api.com/v4/" + path + ("&" if "?" in path else "?") + "apiKey=" + ODDS_API_KEY
    try:
        raw = http_json(url)
        return raw
    except urllib.error.HTTPError as e:
        rem = e.headers.get("x-requests-remaining") if e.headers else None
        if rem:
            try: credits_remaining["n"] = int(float(rem))
            except Exception: pass
        print("[odds] ошибка:", e)
        return None
    except Exception as e:
        print("[odds] ошибка:", e)
        return None

def http_json_with_headers(url):
    req = urllib.request.Request(url, headers={"User-Agent": "tennis-bot/1.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        rem = r.headers.get("x-requests-remaining")
        if rem:
            try: credits_remaining["n"] = int(float(rem))
            except Exception: pass
        return json.loads(r.read().decode("utf-8"))

def odds_api_tracked(path):
    url = "https://api.the-odds-api.com/v4/" + path + ("&" if "?" in path else "?") + "apiKey=" + ODDS_API_KEY
    try:
        return http_json_with_headers(url)
    except Exception as e:
        print("[odds] ошибка:", e)
        return None

def tennis_matches():
    sports = odds_api_tracked("sports")
    if not sports:
        return None, []
    slugs = [s["key"] for s in sports if "tennis" in (s.get("group") or "").lower()]
    matches = []
    for slug in slugs:
        data = odds_api_tracked(
            "sports/" + slug + "/odds?regions=" + MARKET_REGIONS + "&markets=h2h&oddsFormat=decimal")
        if not data:
            continue
        for m in data:
            matches.append(m)
    return len(slugs), matches

# ============ Демаржирование и консенсус ============
def demargin(prices):
    inv = [1.0 / p for p in prices if p and p > 1.0]
    if not inv:
        return None
    overround = sum(inv)
    if overround <= 0:
        return None
    return [((1.0 / p) / overround) for p in prices if p and p > 1.0]

def consensus_probability(event, home_name, away_name):
    h_probs, a_probs, prices_h, prices_a = [], [], [], []
    for bk in event.get("bookmakers", []):
        key = (bk.get("key") or "").lower()
        w = 0.0
        for alias in BOOK_ALIASES:
            if alias in key:
                w = BOOK_WEIGHTS.get(alias, 1.0)
                break
        if not w:
            continue
        for mk in bk.get("markets", []):
            if mk.get("key") != "h2h":
                continue
            prices = {}
            for oc in mk.get("outcomes", []):
                prices[oc.get("name", "")] = float(oc.get("price") or 0)
            ph, pa = prices.get(home_name), prices.get(away_name)
            if ph and pa:
                dm = demargin([ph, pa])
                if dm:
                    h_probs.append(dm[0] * w)
                    a_probs.append(dm[1] * w)
                    prices_h.append(ph)
                    prices_a.append(pa)
    if len(h_probs) < MIN_BOOKS:
        return None, None, None
    tw = sum(h_probs) + sum(a_probs)
    if tw <= 0:
        return None, None, None
    ph_cons, pa_cons = sum(h_probs) / tw, sum(a_probs) / tw
    best_h, best_a = max(prices_h), max(prices_a)
    return (ph_cons, pa_cons), best_h, best_a

# ============ Движение линии ============
def save_snapshots(event, home_name, away_name):
    now = int(time.time())
    rows = []
    for bk in event.get("bookmakers", []):
        for mk in bk.get("markets", []):
            if mk.get("key") != "h2h":
                continue
            for oc in mk.get("outcomes", []):
                rows.append((event.get("id", ""), bk.get("key", ""), oc.get("name", ""),
                             float(oc.get("price") or 0), now))
    if rows:
        with db() as c:
            c.executemany("INSERT INTO snapshots VALUES (?,?,?,?,?)", rows)
    return now

def line_movement(event_id, name):
    """Возвращает (первый кэф, текущий кэф): среднее по конторам на ранний и поздний момент"""
    with db() as c:
        rows = c.execute("SELECT price, ts FROM snapshots WHERE event_id=? AND outcome=? ORDER BY ts",
                         (event_id, name)).fetchall()
    if len(rows) < 2:
        return None, None
    first_ts, last_ts = rows[0][1], rows[-1][1]
    first = sum(p for p, t in rows if t == first_ts) / sum(1 for p, t in rows if t == first_ts)
    last = sum(p for p, t in rows if t == last_ts) / sum(1 for p, t in rows if t == last_ts)
    return first, last

def movement_adj(event_id, name):
    first, last = line_movement(event_id, name)
    if first and last:
        if last < first * 0.97:      # кэф упал — деньги пошли на игрока
            return 0.03
        if last > first * 1.05:      # кэф сильно вырос — утекает с игрока
            return -0.03
    return 0.0

# ============ Sofascore: рейтинг, форма, усталость ============
def sofascore_search(name):
    with db() as c:
        row = c.execute("SELECT data, ts FROM pcache WHERE name=?", (name,)).fetchone()
    if row and int(time.time()) - row[1] < 6 * 3600:
        return json.loads(row[0])
    try:
        data = http_json("https://api.sofascore.com/api/v1/search/players?q=" + urllib.parse.quote(name))
        items = data.get("results", [])
        info = None
        for it in items:
            team = (it.get("team") or {})
            if (team.get("sport") or "").lower() == "tennis" or it.get("type") == "player":
                info = it
                break
        out = None
        if info:
            pid = info.get("id")
            out = {"id": pid, "ranking": None, "form": None, "last_matches": []}
            try:
                det = http_json("https://api.sofascore.com/api/v1/team/" + str(pid))
                r = (det.get("team") or {}).get("ranking") or det.get("team", {}).get("stats", {}).get("ranking")
                out["ranking"] = r
            except Exception:
                pass
            try:
                evs = http_json("https://api.sofascore.com/api/v1/team/" + str(pid) + "/events/last/0")
                events = (evs.get("events") or [])[:10]
                wins, loses = 0, 0
                last_ts = []
                for ev in events:
                    t = ev.get("homeTeam") or {}
                    is_home = (t.get("name") or "").lower() == name.lower()
                    h, a = ev.get("homeScore", {}), ev.get("awayScore", {})
                    hs, as_ = h.get("current", 0), a.get("current", 0)
                    if hs is None or as_ is None:
                        continue
                    won = (hs > as_) if is_home else (as_ > hs)
                    wins += 1 if won else 0
                    loses += 0 if won else 1
                    ts = ev.get("startTimestamp")
                    if ts: last_ts.append(ts)
                out["form"] = [wins, loses]
                if last_ts:
                    hours_since = (time.time() - max(last_ts)) / 3600.0
                    out["rest_hours"] = hours_since
            except Exception:
                pass
        if out:
            with db() as c:
                c.execute("INSERT OR REPLACE INTO pcache VALUES (?,?,?)", (name, json.dumps(out), int(time.time())))
        return out
    except Exception as e:
        print("[sofa] ошибка:", e)
        return None

def player_adjust(name, opponent):
    """Корректировка вероятности по рейтингу, форме и усталости"""
    me, op = sofascore_search(name), sofascore_search(opponent)
    adj = 0.0
    if me and op:
        rm, ro = me.get("ranking"), op.get("ranking")
        if rm and ro:
            adj += 0.012 * math.log10(max(ro, 1) / max(rm, 1))
    if me and me.get("form"):
        w, l = me["form"]
        if w + l > 0:
            adj += 0.04 * (w / (w + l) - 0.5)
    if op and op.get("form"):
        w, l = op["form"]
        if w + l > 0:
            adj -= 0.04 * (w / (w + l) - 0.5)
    if me and me.get("rest_hours") is not None and me["rest_hours"] < 10:
        adj -= 0.02
    return adj

# ============ Оценка и публикация сигналов ============
def start_ts(event):
    try:
        return datetime.fromisoformat(event.get("commence_time", "").replace("Z", "+00:00"))
    except Exception:
        return None

def analyze_event(event):
    names = [o.get("name") for o in event.get("bookmakers", [{}])[0].get("markets", [{}])[0].get("outcomes", [])] \
        if event.get("bookmakers") else []
    if len(names) != 2:
        return None
    h, a = names[0], names[1]
    cons, best_h, best_a = consensus_probability(event, h, a)
    if not cons:
        return None
    save_snapshots(event, h, a)
    eid = event.get("id", "")
    ph = min(0.98, max(0.02, cons[0] + movement_adj(eid, h) + player_adjust(h, a)))
    pa = min(0.98, max(0.02, cons[1] + movement_adj(eid, a) + player_adjust(a, h)))
    # нормализация после корректировок
    s = ph + pa
    ph, pa = ph / s, pa / s
    candidates = [(h, ph, best_h), (a, pa, best_a)]
    candidates.sort(key=lambda x: -x[1])
    name, prob, odds = candidates[0]
    st = start_ts(event)
    return {"id": eid, "name": name, "prob": prob, "odds": odds,
            "start": st, "home": h, "away": a,
            "books": len(event.get("bookmakers", []))}

def publish_signal(sig):
    sent = load_json(SIGNAL_FILE, {})
    if sig["id"] in sent:
        return False
    dt_local = sig["start"].strftime("%H:%M") if sig["start"] else "?"
    first, last = line_movement(sig["id"], sig["name"])
    move = ""
    if first and last:
        if last < first:
            move = "\nЛиния: " + str(round(first, 2)) + " -> " + str(round(last, 2)) + " (деньги за игрока)"
        elif last > first:
            move = "\nЛиния: " + str(round(first, 2)) + " -> " + str(round(last, 2)) + " (уходят от игрока)"
    text = ("🎾 ТЕННИС: СИГНАЛ\n\n"
            "<b>" + sig["name"].replace("&", "&amp;") + "</b>\n"
            "Матч: " + sig["home"] + " - " + sig["away"] + "\n"
            "Начало: ~" + dt_local + " UTC\n\n"
            "Оценка модели: " + str(round(sig["prob"] * 100, 1)) + "%\n"
            "Кэф: " + str(sig["odds"]) + " (лучшая цена среди контор)\n"
            "Конторы в консенсусе: " + str(sig["books"]) + move +
            "\n\nОценка выше порога " + str(int(MIN_PROB * 100)) + "%. Ставь разумно: не больше 1-2% банка на сигнал.")
    broadcast(text)
    sent[sig["id"]] = {"name": sig["name"], "ts": int(time.time())}
    save_json(SIGNAL_FILE, sent)
    return True

# ============ Цикл опроса ============
def odds_poller():
    print("[poller] запущен, интервал " + str(POLL_MINUTES) + " мин")
    while True:
        try:
            _, matches = tennis_matches()
            if matches:
                now = datetime.now(timezone.utc)
                for m in matches:
                    try:
                        sig = analyze_event(m)
                        if not sig or not sig["start"]:
                            continue
                        dt_min = (sig["start"] - now).total_seconds() / 60.0
                        if -5 < dt_min < START_NOTICE and sig["prob"] >= MIN_PROB and sig["odds"] >= MIN_ODDS:
                            publish_signal(sig)
                    except Exception as e:
                        print("[poller] матч:", e)
        except Exception as e:
            print("[poller] цикл:", e)
        time.sleep(POLL_MINUTES * 60)

# ============ Дайджест в 00:00 ============
def digest_loop():
    while True:
        try:
            now = datetime.now()
            if now.hour == 0 and now.minute < 5:
                key = now.strftime("%Y-%m-%d")
                sent = load_json(SIGNAL_FILE, {})
                if sent.get("_digest") != key:
                    _, matches = tennis_matches()
                    lines = []
                    if matches:
                        sigs = []
                        for m in matches:
                            try:
                                s = analyze_event(m)
                                if s and s["start"]:
                                    sigs.append(s)
                            except Exception:
                                pass
                        sigs = [x for x in sigs if x["start"] - datetime.now(timezone.utc) >= timedelta(hours=0)]
                        sigs.sort(key=lambda x: x["start"])
                        for s in sigs[:10]:
                            lines.append(str(round(s["prob"] * 100)) + "% | " + s["name"] + " (" + str(s["odds"]) + ") | "
                                         + s["start"].strftime("%d.%m %H:%M") + " UTC")
                    cred = ""
                    if credits_remaining["n"] is not None:
                        cred = "\nОстаток кредитов The Odds API: " + str(credits_remaining["n"])
                        if credits_remaining["n"] < LOW_CREDITS:
                            cred += " — квота тает, сократи частоту опроса"
                    text = ("☀️ Дайджест на " + now.strftime("%d.%m.%Y") + ": топ-фавориты дня\n\n"
                            + ("\n".join(lines) if lines else "Сегодня матчей с данными по конторам не нашлось.")
                            + cred + "\n\nСигналы за 15 минут до старта. Удачного дня!")
                    broadcast(text)
                    sent["_digest"] = key
                    save_json(SIGNAL_FILE, sent)
        except Exception as e:
            print("[digest] ошибка:", e)
        time.sleep(60)

# ============ Команды ============
def status_text():
    sent = load_json(SIGNAL_FILE, {})
    sigs = [v for k, v in sent.items() if k != "_digest"]
    cred = "нет данных" if credits_remaining["n"] is None else str(credits_remaining["n"])
    out = ("📊 Статус:\n- сигналов отправлено: " + str(len(sigs)) +
           "\n- остаток кредитов: " + cred +
           "\n- порог: " + str(int(MIN_PROB * 100)) + "%, интервал опроса: " + str(POLL_MINUTES) + " мин")
    if credits_remaining["n"] is not None and credits_remaining["n"] < LOW_CREDITS:
        out += "\n⚠️ Квота тает — поставь POLL_MINUTES=60"
    return out

def handle_message(uid, text):
    tl = text.strip().lower()
    if tl.startswith("/start"):
        remember_chat(uid)
        send_message(uid, "🎾 Привет! Я теннисный аналитик.\n\n"
                          "- слежу за линией всех популярных контор\n"
                          "- считаю консенсус и движение денег\n"
                          "- сверяю рейтинг и форму игроков\n"
                          "- публикую только сигналы выше " + str(int(MIN_PROB * 100)) + "% за 15 минут до старта\n"
                          "- каждые сутки в 00:00 присылаю сводку дня\n\n"
                          "Команды: /status — статус и кредиты, /help — помощь.\n"
                          "Ставь разумно: не больше 1-2% банка на сигнал.")
        return
    if tl.startswith("/status"):
        remember_chat(uid)
        send_message(uid, status_text())
        return
    if tl.startswith("/help"):
        send_message(uid, "Команды:\n- /start — активировать\n- /status — статус и остаток кредитов\n"
                          "Сигналы приходят автоматически за 15 минут до начала матча, дайджест — в 00:00.")
        return
    remember_chat(uid)

# ============ Основной цикл Telegram ============
def tg_main():
    if not TELEGRAM_TOKEN:
        print("ОШИБКА: не задана переменная окружения TELEGRAM_TOKEN!")
        return
    if not ODDS_API_KEY:
        print("ОШИБКА: не задана переменная окружения ODDS_API_KEY!")
    offset = 0
    while True:
        try:
            updates = tg_call("getUpdates", offset=offset, timeout=50)
            for u in updates.get("result", []):
                offset = u["update_id"] + 1
                m = u.get("message")
                if not m:
                    continue
                uid, text = m["chat"]["id"], (m.get("text") or "")
                if text:
                    handle_message(uid, text)
        except Exception as e:
            print("[tg] ошибка цикла:", e)
            time.sleep(3)

def main():
    print("Теннис-бот запущен. Порог: " + str(int(MIN_PROB * 100)) + "%, опрос каждые "
          + str(POLL_MINUTES) + " мин, сигналы за " + str(START_NOTICE) + " мин до старта.")
    init_db()
    threading.Thread(target=odds_poller, daemon=True).start()
    threading.Thread(target=digest_loop, daemon=True).start()
    tg_main()

if __name__ == "__main__":
    main()
