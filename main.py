# -*- coding: utf-8 -*-
"""
المدينة والمافيا - نسخة أندرويد (Kivy)
نفس خادم ولعبة النسخة المكتبية، بواجهة مناسبة للجوال.

الأونلاين:
  - أحد اللاعبين يضغط "استضافة لعبة" ويعطي الباقين العنوان الظاهر له (IP:PORT).
  - الباقون يكتبون العنوان ويضغطون "انضمام".
  - على نفس الشبكة (واي فاي) يعمل مباشرة. عبر الإنترنت يلزم فتح المنفذ (Port Forwarding)
    أو استخدام برنامج شبكة افتراضية مثل Radmin VPN / ZeroTier / Tailscale.
"""
import json
import queue
import random
import socket
import threading
import time
import traceback
from collections import Counter

MAX_PLAYERS = 15
MIN_PLAYERS = 5
NIGHT_SECS = 40
DAY_SECS = 60
VOTE_SECS = 30
DEFAULT_PORT = 5555

# اسم الدور، الوصف، اللون، الفريق (m = مافيا / c = مدينة)
ROLES = {
    "mafia":      ("مافيا",  "تقتل لاعباً كل ليلة مع فريقك.", "#e74c3c", "m"),
    "spy":        ("جاسوس",  "تكشف الدور الحقيقي للاعب كل ليلة. من فريق المافيا.", "#e67e22", "m"),
    "police":     ("شرطي",   "تفتّش لاعباً كل ليلة لتعرف هل هو مافيا (الجاسوس يظهر بريئاً).", "#3498db", "c"),
    "detective":  ("محقق",   "تكشف الدور الحقيقي للاعب تختاره كل ليلة.", "#1abc9c", "c"),
    "doctor":     ("طبيب",   "تحمي لاعباً كل ليلة من القتل (يمكنك حماية نفسك).", "#2ecc71", "c"),
    "soldier":    ("جندي",   "تنجو من أول محاولة قتل ضدك.", "#95a5a6", "c"),
    "politician": ("سياسي",  "لا يمكن إخراجك بالتصويت في النهار.", "#9b59b6", "c"),
    "journalist": ("صحفي",   "مرة واحدة تختار لاعباً، وفي الصباح ينشر دوره أمام الجميع.", "#fd79a8", "c"),
    "thief":      ("لص",     "مرة واحدة تسرق دور لاعب آخر: تأخذ دوره ويصبح هو مواطناً.", "#f1c40f", "c"),
    "citizen":    ("مواطن",  "لا قدرة خاصة. سلاحك النقاش والتصويت.", "#ecf0f1", "c"),
}
PROMPTS = {
    "kill": "اختر من تريد قتله الليلة ثم اضغط تأكيد",
    "spy": "اختر لاعباً لكشف دوره ثم اضغط تأكيد",
    "police": "اختر لاعباً لتفتيشه ثم اضغط تأكيد",
    "detective": "اختر لاعباً لكشف دوره ثم اضغط تأكيد",
    "doctor": "اختر لاعباً لحمايته ثم اضغط تأكيد",
    "thief": "اختر لاعباً لسرقة دوره (مرة واحدة فقط) ثم اضغط تأكيد",
    "journalist": "اختر لاعباً لينشر الصحفي دوره (مرة واحدة فقط) ثم اضغط تأكيد",
}
ACTION_MODES = set(PROMPTS.keys())
BOT_NAMES = ["سلطان", "نورة", "فهد", "ريم", "خالد", "هند", "ماجد", "لمى",
             "بدر", "سارة", "عمر", "دانة", "تركي", "جود", "زياد", "شهد"]


def is_team(p):
    return ROLES[p["role"]][3] == "m"


# ====================================================================
#                              الخادم
# ====================================================================
class Conn:
    def __init__(self, sock):
        self.sock = sock
        self.lock = threading.Lock()

    def send(self, obj):
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            with self.lock:
                self.sock.sendall(data)
        except Exception:
            pass

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class Server:
    def __init__(self, host, port):
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind((host, port))
        self.srv.listen(20)
        self.port = self.srv.getsockname()[1]
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.players = []
        self.host_name = None
        self.started = False
        self.phase = "lobby"
        self.stop = False
        self.modes = {}
        self.actions = {}
        self.ready = set()
        self.night_no = 0
        self.bot_found = set()
        self.claimers = set()
        self.accuse = {}
        threading.Thread(target=self.accept_loop, daemon=True).start()

    # ------------------------------------------------ الشبكة
    def accept_loop(self):
        while True:
            try:
                s, _ = self.srv.accept()
            except OSError:
                break
            threading.Thread(target=self.client_loop, args=(s,), daemon=True).start()

    def client_loop(self, s):
        conn = Conn(s)
        player = None
        try:
            f = s.makefile("r", encoding="utf-8")
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                player = self.handle(conn, player, msg)
        except Exception:
            pass
        finally:
            self.on_disconnect(player)
            conn.close()

    def shutdown(self):
        self.stop = True
        try:
            self.srv.close()
        except Exception:
            pass
        with self.lock:
            for p in self.players:
                if p.get("conn"):
                    p["conn"].close()
            self.cond.notify_all()

    # ------------------------------------------------ أدوات
    def new_player(self, name, bot, conn):
        return {"name": name, "bot": bot, "conn": conn, "role": None, "alive": True,
                "used": False, "stolen": False, "jused": False, "talks": 0}

    def find(self, name):
        for p in self.players:
            if p["name"] == name:
                return p
        return None

    def alive(self):
        return [p for p in self.players if p["alive"]]

    def unique_name(self, name):
        names = {p["name"] for p in self.players}
        if name not in names:
            return name
        i = 2
        while "%s%d" % (name, i) in names:
            i += 1
        return "%s%d" % (name, i)

    def send(self, p, obj):
        if p.get("conn") and not p["bot"]:
            p["conn"].send(obj)

    def broadcast(self, obj):
        for p in self.players:
            self.send(p, obj)

    def log(self, text, tag="chat"):
        self.broadcast({"t": "log", "text": text, "tag": tag})

    def send_log(self, p, text, tag="info"):
        self.send(p, {"t": "log", "text": text, "tag": tag})

    def send_lobby(self):
        self.broadcast({"t": "lobby", "host": self.host_name,
                        "players": [{"name": p["name"], "bot": p["bot"]} for p in self.players]})

    def send_players(self):
        lst = [{"name": p["name"], "alive": p["alive"],
                "role": None if p["alive"] else p["role"]} for p in self.players]
        self.broadcast({"t": "players", "list": lst})

    def send_role(self, p):
        team = []
        if is_team(p):
            team = [q["name"] for q in self.players if is_team(q) and q is not p]
        self.send(p, {"t": "role", "role": p["role"], "team": team})

    def spectator_prompts(self):
        for p in self.players:
            if not p["alive"]:
                self.send(p, {"t": "prompt", "mode": "wait", "text": "أنت خارج اللعبة وتتفرج", "valid": []})

    # ------------------------------------------------ معالجة رسائل العملاء
    def handle(self, conn, player, msg):
        t = msg.get("t")
        with self.lock:
            if t == "join":
                if player:
                    return player
                if self.started:
                    conn.send({"t": "error", "text": "اللعبة بدأت بالفعل، انتظر الجولة القادمة."})
                    return None
                if len(self.players) >= MAX_PLAYERS:
                    conn.send({"t": "error", "text": "الغرفة ممتلئة (%d لاعباً)." % MAX_PLAYERS})
                    return None
                name = str(msg.get("name", "")).strip()[:14] or "لاعب"
                name = self.unique_name(name)
                p = self.new_player(name, False, conn)
                self.players.append(p)
                if self.host_name is None:
                    self.host_name = name
                conn.send({"t": "welcome", "name": name})
                self.send_lobby()
                return p
            if not player:
                return player
            if t == "chat":
                self.on_chat(player, str(msg.get("text", "")).strip()[:200])
            elif t == "ready":
                if self.phase == "day" and player["alive"]:
                    self.ready.add(player["name"])
                    self.cond.notify_all()
            elif t in ("action", "vote"):
                self.on_choice(player, t, msg.get("target"))
            elif t in ("add_bot", "remove_bot", "start", "restart"):
                if player["name"] == self.host_name:
                    self.on_host(t)
            return player

    def on_host(self, t):
        if t == "add_bot" and not self.started and len(self.players) < MAX_PLAYERS:
            used = {p["name"] for p in self.players}
            free = [n for n in BOT_NAMES if n not in used]
            name = random.choice(free) if free else "بوت%d" % len(self.players)
            self.players.append(self.new_player(name, True, None))
            self.send_lobby()
        elif t == "remove_bot" and not self.started:
            bots = [p for p in self.players if p["bot"]]
            if bots:
                self.players.remove(bots[-1])
                self.send_lobby()
        elif t == "start" and not self.started:
            if len(self.players) < MIN_PLAYERS:
                hp = self.find(self.host_name)
                if hp:
                    self.send(hp, {"t": "error", "text": "تحتاج %d لاعبين على الأقل (أضف بوتات)." % MIN_PLAYERS})
                return
            self.started = True
            self.stop = False
            threading.Thread(target=self.run_game, daemon=True).start()
        elif t == "restart" and self.phase == "end":
            self.players = [p for p in self.players if not p.get("dc")]
            for p in self.players:
                p.update(role=None, alive=True, used=False, stolen=False, jused=False, talks=0)
            self.started = False
            self.phase = "lobby"
            self.night_no = 0
            self.bot_found = set()
            self.claimers = set()
            self.send_lobby()

    def on_chat(self, player, text):
        if not text:
            return
        name = player["name"]
        if not player["alive"]:
            for q in self.players:
                if not q["alive"]:
                    self.send(q, {"t": "chat", "from": "👻 " + name, "text": text})
        elif self.phase == "night":
            if self.started and is_team(player):
                for q in self.players:
                    if q["alive"] and is_team(q):
                        self.send(q, {"t": "chat", "from": "🕶️ " + name + " (فريق)", "text": text})
        else:
            self.broadcast({"t": "chat", "from": name, "text": text})

    def on_choice(self, player, t, target):
        name = player["name"]
        m = self.modes.get(name)
        if not m or not player["alive"]:
            return
        mode, valid = m
        if (t == "vote") != (mode == "vote"):
            return
        if self.phase not in ("night", "vote"):
            return
        if mode == "vote" and not target:
            self.actions[name] = None
        elif target in valid:
            self.actions[name] = target
            if mode != "vote":
                self.send_log(player, "✅ تم تسجيل اختيارك: %s" % target, "info")
        else:
            return
        self.cond.notify_all()

    def on_disconnect(self, player):
        if not player:
            return
        with self.lock:
            if player not in self.players:
                return
            if not self.started:
                self.players.remove(player)
            else:
                player.update(bot=True, conn=None, dc=True)
                self.log("⚠️ %s غادر اللعبة وسيكمل عنه بوت." % player["name"], "info")
            humans = [p for p in self.players if not p["bot"]]
            if player["name"] == self.host_name:
                self.host_name = humans[0]["name"] if humans else None
            if not humans:
                self.stop = True
                if not self.started:
                    self.players = []
            elif not self.started:
                self.send_lobby()
            self.cond.notify_all()

    # ------------------------------------------------ مسار اللعبة
    def wait_until(self, secs, done, tick=None):
        end = time.time() + secs
        with self.cond:
            while not self.stop and time.time() < end and not done():
                if tick:
                    tick()
                self.cond.wait(timeout=1.0)

    def setup_roles(self):
        n = len(self.players)
        n_team = max(1, (n + 2) // 4)
        team = ["mafia"]
        if n_team >= 2:
            team.append("spy")
        team += ["mafia"] * (n_team - len(team))
        opt = ["soldier", "politician", "detective", "journalist", "thief"]
        random.shuffle(opt)
        specials = ["police", "doctor"] + opt
        city = n - n_team
        roles = team + [specials[i] if i < len(specials) else "citizen" for i in range(city)]
        random.shuffle(roles)
        for p, r in zip(self.players, roles):
            p["role"] = r
            p["alive"] = True
            p["used"] = p["stolen"] = p["jused"] = False
            p["talks"] = 0
        self.night_no = 0
        self.bot_found = set()
        self.claimers = set()
        self.log("══ بدأت اللعبة (%d لاعباً) ══" % n, "info")
        self.log("عدد أعضاء المافيا (مافيا + جاسوس): %d" % n_team, "info")
        for p in self.players:
            self.send_role(p)
        self.send_players()

    def run_game(self):
        try:
            with self.lock:
                self.setup_roles()
            while not self.stop:
                self.night()
                with self.lock:
                    if self.stop or self.check_win():
                        return
                self.day()
                if self.stop:
                    return
                self.vote()
                with self.lock:
                    if self.stop or self.check_win():
                        return
        except Exception:
            traceback.print_exc()

    # ---------------- الليل
    def night_mode(self, p):
        r = p["role"]
        if r == "mafia":
            return "kill"
        if r == "spy":
            mafia_alive = any(q["alive"] and q["role"] == "mafia" for q in self.players)
            return "spy" if mafia_alive else "kill"
        if r in ("police", "detective", "doctor"):
            return r
        if r == "thief" and not p["stolen"]:
            return "thief"
        if r == "journalist" and not p["jused"]:
            return "journalist"
        return None

    def valid_targets(self, p, mode):
        al = self.alive()
        if mode == "kill":
            return [q["name"] for q in al if not is_team(q)]
        if mode == "doctor":
            return [q["name"] for q in al]
        return [q["name"] for q in al if q is not p]

    def night(self):
        with self.lock:
            self.night_no += 1
            self.phase = "night"
            self.actions = {}
            self.modes = {}
            self.log("\n🌙 الليلة %d: يخيّم الظلام على المدينة..." % self.night_no, "night")
            self.broadcast({"t": "phase", "phase": "night", "secs": NIGHT_SECS})
            for p in self.alive():
                if p["bot"]:
                    continue
                mode = self.night_mode(p)
                if mode:
                    valid = self.valid_targets(p, mode)
                    self.modes[p["name"]] = (mode, valid)
                    self.send(p, {"t": "prompt", "mode": mode, "text": PROMPTS[mode], "valid": valid})
                else:
                    self.send(p, {"t": "prompt", "mode": "wait", "text": "أنت نائم... بانتظار الصباح", "valid": []})
            self.spectator_prompts()
            t0 = time.time()
        self.wait_until(NIGHT_SECS, lambda: all(n in self.actions for n in self.modes))
        el = time.time() - t0
        if el < 4:
            time.sleep(4 - el + random.random())
        with self.lock:
            if not self.stop:
                self.resolve_night()

    def bot_choice(self, p, mode):
        al = self.alive()
        if mode == "doctor":
            return random.choice(al)["name"]
        pool = [q for q in al if q is not p]
        return random.choice(pool)["name"] if pool else None

    def resolve_night(self):
        alive = self.alive()
        for p in alive:
            if p["bot"]:
                mode = self.night_mode(p)
                if mode and mode != "kill":
                    self.actions[p["name"]] = self.bot_choice(p, mode)

        # التحقيقات
        for p in alive:
            mode = self.night_mode(p)
            t = self.actions.get(p["name"])
            if mode not in ("spy", "police", "detective") or not t:
                continue
            tp = self.find(t)
            if tp is None:
                continue
            if mode == "police":
                res = tp["role"] == "mafia"
                if p["bot"]:
                    if res:
                        self.bot_found.add(t)
                else:
                    self.send_log(p, "👮 نتيجة التفتيش: %s %s" % (t, "من المافيا!" if res else "ليس مافيا."),
                                  "bad" if res else "good")
            else:
                if p["bot"]:
                    if p["role"] == "detective" and is_team(tp):
                        self.bot_found.add(t)
                else:
                    self.send_log(p, "🔎 كشفت أن %s دوره: %s" % (t, ROLES[tp["role"]][0]), "info")

        # القتل والحماية
        killers = [p for p in alive if self.night_mode(p) == "kill"]
        target = None
        if killers:
            human_picks = [self.actions[p["name"]] for p in killers
                           if not p["bot"] and self.actions.get(p["name"])]
            if human_picks:
                cnt = Counter(human_picks)
                top = max(cnt.values())
                target = random.choice([n for n, c in cnt.items() if c == top])
            elif any(p["bot"] for p in killers):
                pool = [q["name"] for q in alive if not is_team(q)]
                if pool:
                    target = random.choice(pool)
        protects = {self.actions.get(p["name"]) for p in alive if p["role"] == "doctor"}
        protects.discard(None)

        self.log("\n☀️ طلع الصباح...", "day")
        if target:
            tp = self.find(target)
            if target in protects:
                self.log("🩺 حاولت المافيا قتل أحدهم لكن الطبيب أنقذه!", "good")
            elif tp["role"] == "soldier" and not tp["used"]:
                tp["used"] = True
                self.log("🛡️ تعرّض %s لهجوم لكنه نجا بفضل درعه!" % target, "good")
            else:
                tp["alive"] = False
                self.log("💀 وُجد %s مقتولاً. دوره كان: %s" % (target, ROLES[tp["role"]][0]), "bad")
        else:
            self.log("مرّت الليلة بسلام.", "info")

        # الصحفي
        for p in self.players:
            if p["alive"] and p["role"] == "journalist" and not p["jused"]:
                t = self.actions.get(p["name"])
                tp = self.find(t) if t else None
                if tp:
                    p["jused"] = True
                    self.log("📰 خبر عاجل: كشف صحفي أن %s دوره: %s" % (t, ROLES[tp["role"]][0]), "info")

        # اللص
        changed = False
        for p in list(self.players):
            if p["alive"] and p["role"] == "thief" and not p["stolen"]:
                t = self.actions.get(p["name"])
                tp = self.find(t) if t else None
                if tp is None or tp is p:
                    continue
                if tp["alive"]:
                    old = tp["role"]
                    p["role"] = old
                    p["stolen"] = True
                    p["used"] = False
                    tp["role"] = "citizen"
                    self.send_log(p, "🎭 سرقت دور %s! أصبح دورك: %s" % (t, ROLES[old][0]), "good")
                    self.send_log(tp, "🎭 سرق اللص دورك! أصبحت الآن: مواطن.", "bad")
                    changed = True
                else:
                    self.send_log(p, "🎭 فشلت السرقة لأن الهدف مات.", "info")
        if changed:
            for p in self.players:
                self.send_role(p)
        self.send_players()

    # ---------------- النهار
    def day(self):
        with self.lock:
            self.phase = "day"
            self.ready = set()
            self.modes = {}
            self.accuse = {}
            for p in self.players:
                p["talks"] = 0
            self.log("\n🗣️ النقاش (اضغط «جاهز للتصويت» عندما تنتهي):", "day")
            self.broadcast({"t": "phase", "phase": "day", "secs": DAY_SECS})
            for p in self.alive():
                self.send(p, {"t": "prompt", "mode": "ready", "text": "ناقش الآن، ثم اضغط جاهز للتصويت", "valid": []})
            self.spectator_prompts()
        start = time.time()

        def done():
            hs = [p["name"] for p in self.alive() if not p["bot"]]
            if not hs:
                return time.time() - start > 8
            return all(n in self.ready for n in hs)

        self.wait_until(DAY_SECS, done, tick=self.bot_talk_tick)

    def bot_talk_tick(self):
        alive = self.alive()
        bots = [p for p in alive if p["bot"] and p["talks"] < 2]
        if not bots or random.random() > 0.35:
            return
        p = random.choice(bots)
        p["talks"] += 1
        others = [q for q in alive if q is not p]
        if not others:
            return
        found = [q for q in others if q["name"] in self.bot_found]
        if p["role"] in ("police", "detective") and found:
            t = found[0]["name"]
            text = "أنا %s! تأكدت أن %s من المافيا، صوّتوا عليه!" % (ROLES[p["role"]][0], t)
            self.accuse[t] = self.accuse.get(t, 0) + 3
            self.claimers.add(p["name"])
        else:
            pool = [q for q in others if not is_team(q)] if is_team(p) else others
            t = random.choice(pool or others)["name"]
            text = random.choice([
                "أشك في %s، تصرفاته غريبة.",
                "برأيي %s هو المافيا.",
                "لا أثق بـ %s أبداً.",
                "أنا بريء، دوّروا على %s.",
                "%s ساكت كثير، هذا مريب!",
            ]) % t
            self.accuse[t] = self.accuse.get(t, 0) + 1
        self.broadcast({"t": "chat", "from": p["name"], "text": text})

    # ---------------- التصويت
    def bot_vote(self, p):
        alive = self.alive()
        others = [q for q in alive if q is not p]
        if not others:
            return None
        if is_team(p):
            claims = [q for q in others if q["name"] in self.claimers]
            if claims and random.random() < 0.6:
                return random.choice(claims)["name"]
            pool = [q for q in others if not is_team(q)] or others
            return random.choice(pool)["name"]
        found = [q for q in others if q["name"] in self.bot_found]
        if found:
            return found[0]["name"]
        weighted = []
        for q in others:
            weighted += [q["name"]] * (1 + self.accuse.get(q["name"], 0))
        return random.choice(weighted)

    def vote(self):
        with self.lock:
            self.phase = "vote"
            self.actions = {}
            self.modes = {}
            self.log("\n🗳️ التصويت (اختر لاعباً أو امتنع):", "day")
            self.broadcast({"t": "phase", "phase": "vote", "secs": VOTE_SECS})
            for p in self.alive():
                if p["bot"]:
                    self.actions[p["name"]] = self.bot_vote(p)
                else:
                    valid = [q["name"] for q in self.alive() if q is not p]
                    self.modes[p["name"]] = ("vote", valid)
                    self.send(p, {"t": "prompt", "mode": "vote", "text": "اختر من تصوّت لإخراجه", "valid": valid})
            self.spectator_prompts()
        self.wait_until(VOTE_SECS, lambda: all(n in self.actions for n in self.modes))
        with self.lock:
            if self.stop:
                return
            votes = Counter()
            for p in self.alive():
                v = self.actions.get(p["name"])
                if v and self.find(v) and self.find(v)["alive"]:
                    votes[v] += 1
                    self.log("%s ← %s" % (p["name"], v), "chat")
                else:
                    self.log("%s امتنع عن التصويت" % p["name"], "chat")
            if votes:
                top = max(votes.values())
                leaders = [n for n, c in votes.items() if c == top]
                if len(leaders) == 1:
                    victim = self.find(leaders[0])
                    if victim["role"] == "politician":
                        self.log("🏛️ %s حصل على أعلى الأصوات لكنه سياسي ولا يُخرج بالتصويت!" % victim["name"], "good")
                    else:
                        victim["alive"] = False
                        self.log("⚖️ تم إخراج %s. دوره كان: %s" % (victim["name"], ROLES[victim["role"]][0]),
                                 "good" if is_team(victim) else "bad")
                else:
                    self.log("تعادل في الأصوات، لم يخرج أحد.", "info")
            else:
                self.log("لم يصوّت أحد.", "info")
            self.send_players()

    # ---------------- النهاية
    def check_win(self):
        alive = self.alive()
        team = [p for p in alive if is_team(p)]
        rest = [p for p in alive if not is_team(p)]
        winner = None
        if not team:
            winner = "city"
        elif len(team) >= len(rest):
            winner = "mafia"
        if not winner:
            return False
        self.phase = "end"
        self.modes = {}
        text = "🏆 فاز المواطنون! تم القضاء على المافيا." if winner == "city" \
            else "😈 فازت المافيا! سيطرت على المدينة."
        self.log("\n" + text, "good")
        self.log("الأدوار النهائية:", "info")
        for p in self.players:
            self.log("   %s — %s" % (p["name"], ROLES[p["role"]][0]), "info")
        self.broadcast({"t": "end", "winner": winner})
        self.broadcast({"t": "prompt", "mode": "end", "text": "انتهت اللعبة", "valid": []})
        return True



def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


# ====================================================================
#                      واجهة Kivy (أندرويد / ويندوز / لينكس)
# ====================================================================
import os
import re
import textwrap

from kivy.app import App
from kivy.clock import Clock
from kivy.core.text import LabelBase
from kivy.core.window import Window
from kivy.metrics import dp, sp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.gridlayout import GridLayout
from kivy.uix.label import Label
from kivy.uix.popup import Popup
from kivy.uix.screenmanager import NoTransition, Screen, ScreenManager
from kivy.uix.scrollview import ScrollView
from kivy.uix.textinput import TextInput
from kivy.uix.togglebutton import ToggleButton
from kivy.uix.widget import Widget
from kivy.utils import get_color_from_hex

try:
    import arabic_reshaper
    HAS_AR = True
except Exception:
    HAS_AR = False

BG, PANEL, FG = "#1b1f2a", "#252b3a", "#f0f0f0"
TAG_COLORS = {"night": "#7f8fff", "day": "#f7d358", "bad": "#ff6b6b",
              "good": "#6bff95", "info": "#9ad1ff", "chat": "#f0f0f0"}


def find_font():
    here = os.path.dirname(os.path.abspath(__file__))
    cands = [
        os.path.join(here, "fonts", "Amiri-Regular.ttf"),
        os.path.join(here, "font.ttf"),
        "/system/fonts/NotoNaskhArabic-Regular.ttf",
        "/system/fonts/NotoNaskhArabicUI-Regular.ttf",
        "/system/fonts/NotoSansArabic-Regular.ttf",
        "/system/fonts/NotoSansArabicUI-Regular.ttf",
        "/system/fonts/DroidSansArabic.ttf",
        "C:/Windows/Fonts/tahoma.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for c in cands:
        if os.path.exists(c):
            return c
    return None


# --- helpers begin ---
_LAT = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 .:_%/\-]*[A-Za-z0-9])?")
_MIRROR = str.maketrans("()[]<>", ")(][><")


def clean(t):
    """إزالة الرموز التعبيرية (الخط العربي لا يدعمها) وتبسيط النص."""
    t = t.replace("←", " صوّت لـ ").replace("—", "-").replace("…", "...")
    t = "".join(ch for ch in t if ord(ch) < 0x2000 or 0xFB50 <= ord(ch) <= 0xFEFF)
    return re.sub(r"[ \t]+", " ", t).strip()


def visual(t):
    """تشكيل الحروف العربية وعكس الاتجاه ليظهر صحيحاً في Kivy."""
    t = clean(t)
    if not HAS_AR:
        return t
    s = arabic_reshaper.reshape(t)
    rev = s[::-1]
    rev = _LAT.sub(lambda m: m.group(0)[::-1], rev)
    return rev.translate(_MIRROR)


def arw(text, width=34):
    """نص عربي متعدد الأسطر: التفاف منطقي ثم تشكيل كل سطر."""
    out = []
    for line in text.split("\n"):
        line = clean(line)
        if not line:
            continue
        for chunk in textwrap.wrap(line, width) or [""]:
            out.append(visual(chunk))
    return "\n".join(out)
# --- helpers end ---


def mklabel(text="", size=14, color=FG, h=None, bold=False):
    lbl = Label(text=text, font_size=sp(size), color=get_color_from_hex(color),
                halign="right", valign="middle", bold=bold)
    lbl.bind(width=lambda i, w: setattr(i, "text_size", (w, None)))
    if h:
        lbl.size_hint_y = None
        lbl.height = dp(h)
    return lbl


def mkbtn(text, cb=None, bg="#4a90e2", **kw):
    b = Button(text=visual(text), background_normal="", background_down="",
               background_color=get_color_from_hex(bg), color=(1, 1, 1, 1),
               font_size=sp(15), **kw)
    if cb:
        b.bind(on_release=lambda *_: cb())
    return b


def set_vis(w, vis, h=None, hide_w=False):
    w.opacity = 1 if vis else 0
    w.disabled = not vis
    if hide_w:
        w.size_hint_x = 0.6 if vis else 0
    elif h is not None:
        w.height = dp(h) if vis else 0


class MafiaApp(App):
    title = "Mafia City"

    # ---------------------------------------------------------- البناء
    def build(self):
        f = find_font()
        if f:
            LabelBase.register(name="Roboto", fn_regular=f, fn_bold=f)
        Window.softinput_mode = "below_target"
        Window.clearcolor = get_color_from_hex(BG)
        self.q = queue.Queue()
        self.sock = None
        self.server = None
        self.reset_state()
        self.sm = ScreenManager(transition=NoTransition())
        self.sm.add_widget(self.make_menu())
        self.sm.add_widget(self.make_game())
        Clock.schedule_interval(self.poll, 0.1)
        Clock.schedule_interval(self.tick, 0.5)
        Window.bind(on_keyboard=self.on_key)
        return self.sm

    def reset_state(self):
        self.me = None
        self.role = None
        self.team = []
        self.plist = []
        self.lobby_players = []
        self.host = None
        self.phase = "lobby"
        self.mode = "none"
        self.valid = []
        self.deadline = 0
        self.listnames = []
        self.joined = False
        self.share = ""
        self.sel = None

    def make_menu(self):
        s = Screen(name="menu")
        root = BoxLayout(orientation="vertical", padding=dp(20), spacing=dp(8))
        root.add_widget(Label(text=visual("المدينة والمافيا"), font_size=sp(32),
                              color=get_color_from_hex("#f7d358"), size_hint_y=None, height=dp(70)))
        root.add_widget(mklabel(visual("لعبة استنتاج اجتماعي حتى 15 لاعباً"), 14, h=26))

        def field(label, value):
            root.add_widget(mklabel(visual(label), 13, "#9aa3b5", h=22))
            ti = TextInput(text=value, multiline=False, size_hint_y=None, height=dp(44),
                           halign="center", font_size=sp(16))
            root.add_widget(ti)
            return ti

        self.in_name = field("اسمك (يفضّل بالإنجليزي)", "Player")
        self.in_addr = field("عنوان الخادم للانضمام (IP)", "192.168.1.")
        self.in_port = field("المنفذ", str(DEFAULT_PORT))
        root.add_widget(Widget(size_hint_y=None, height=dp(6)))
        for text, cb, col in [("لعب فردي ضد بوتات", lambda: self.host_game(True), "#2ecc71"),
                              ("استضافة لعبة أونلاين", lambda: self.host_game(False), "#4a90e2"),
                              ("انضمام للعبة", self.join_game, "#e67e22")]:
            root.add_widget(mkbtn(text, cb, col, size_hint_y=None, height=dp(52)))
        root.add_widget(Widget())
        s.add_widget(root)
        return s

    def make_game(self):
        s = Screen(name="game")
        root = BoxLayout(orientation="vertical", padding=dp(8), spacing=dp(4))

        top = BoxLayout(size_hint_y=None, height=dp(40), spacing=dp(6))
        top.add_widget(mkbtn("خروج", self.leave, "#444b5e", size_hint_x=0.25))
        self.header = mklabel("", 20, bold=True)
        top.add_widget(self.header)
        root.add_widget(top)
        self.timer = mklabel("", 13, "#9ad1ff", h=22)
        root.add_widget(self.timer)

        self.hostbar = BoxLayout(orientation="vertical", size_hint_y=None, height=0,
                                 spacing=dp(4), opacity=0, disabled=True)
        self.info = mklabel("", 12, "#f7d358", h=50)
        self.hostbar.add_widget(self.info)
        row = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(4))
        row.add_widget(mkbtn("ابدأ", lambda: self.send({"t": "start"}), "#2ecc71"))
        row.add_widget(mkbtn("- بوت", lambda: self.send({"t": "remove_bot"}), "#e74c3c"))
        row.add_widget(mkbtn("+ بوت", lambda: self.send({"t": "add_bot"}), "#4a90e2"))
        self.hostbar.add_widget(row)
        root.add_widget(self.hostbar)

        sv = ScrollView(size_hint_y=None, height=dp(150))
        self.players_grid = GridLayout(cols=3, size_hint_y=None, spacing=dp(4), padding=dp(2))
        self.players_grid.bind(minimum_height=self.players_grid.setter("height"))
        sv.add_widget(self.players_grid)
        root.add_widget(sv)

        self.log_sv = ScrollView()
        self.log_box = GridLayout(cols=1, size_hint_y=None, spacing=dp(2), padding=dp(6))
        self.log_box.bind(minimum_height=self.log_box.setter("height"))
        self.log_sv.add_widget(self.log_box)
        root.add_widget(self.log_sv)

        chat = BoxLayout(size_hint_y=None, height=dp(42), spacing=dp(4))
        self.chat_in = TextInput(multiline=False, hint_text=visual("اكتب رسالة"), font_size=sp(15))
        self.chat_in.bind(on_text_validate=lambda *_: self.send_chat())
        chat.add_widget(self.chat_in)
        chat.add_widget(mkbtn("إرسال", self.send_chat, "#4a90e2", size_hint_x=0.3))
        root.add_widget(chat)

        self.prompt = mklabel("", 13, "#f7d358", h=44)
        root.add_widget(self.prompt)
        brow = BoxLayout(size_hint_y=None, height=dp(52), spacing=dp(6))
        self.btn = mkbtn("-", self.on_button, "#4a90e2")
        self.btn.disabled = True
        self.skip_btn = mkbtn("امتناع", lambda: self.send_vote(None), "#7f8c8d")
        brow.add_widget(self.btn)
        brow.add_widget(self.skip_btn)
        root.add_widget(brow)
        set_vis(self.skip_btn, False, hide_w=True)
        s.add_widget(root)
        return s

    # ---------------------------------------------------------- الاتصال
    def say(self, text, tag="chat"):
        color = get_color_from_hex(TAG_COLORS.get(tag, FG))
        w = self.log_sv.width
        chars = max(16, int(w / (sp(15) * 0.5))) if w > 60 else 34
        if text.startswith("\n"):
            self.log_box.add_widget(Widget(size_hint_y=None, height=dp(8)))
        for line in text.split("\n"):
            line = clean(line)
            if not line:
                continue
            for chunk in textwrap.wrap(line, chars) or [""]:
                lbl = Label(text=visual(chunk), color=color, font_size=sp(15),
                            halign="right", valign="middle", size_hint_y=None)
                lbl.bind(width=lambda i, v: setattr(i, "text_size", (v, None)))
                lbl.bind(texture_size=lambda i, sz: setattr(i, "height", sz[1] + dp(2)))
                self.log_box.add_widget(lbl)
        while len(self.log_box.children) > 400:
            self.log_box.remove_widget(self.log_box.children[-1])
        Clock.schedule_once(self.scroll_bottom, 0.1)
        Clock.schedule_once(self.scroll_bottom, 0.4)

    def scroll_bottom(self, dt):
        self.log_sv.scroll_y = 0

    def toast(self, text):
        content = Label(text=arw(text, 30), font_size=sp(15), halign="center")
        Popup(title=visual("تنبيه"), content=content, size_hint=(0.85, 0.35)).open()

    def send(self, obj):
        if not self.sock:
            return
        try:
            self.sock.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        except Exception:
            pass

    def reader(self, s):
        try:
            f = s.makefile("r", encoding="utf-8")
            for line in f:
                try:
                    self.q.put(json.loads(line))
                except ValueError:
                    pass
        except Exception:
            pass
        self.q.put({"t": "_closed", "sock": s})

    def connect(self, host, port, name):
        try:
            s = socket.create_connection((host, port), timeout=6)
        except OSError as e:
            self.toast("تعذّر الاتصال بالخادم: %s" % e)
            return False
        s.settimeout(None)
        self.reset_state()
        self.sock = s
        threading.Thread(target=self.reader, args=(s,), daemon=True).start()
        self.send({"t": "join", "name": name})
        self.log_box.clear_widgets()
        self.sm.current = "game"
        self.say("جارٍ الاتصال...", "info")
        self.refresh_list()
        self.update_header()
        self.set_mode("none", "")
        return True

    def get_port(self):
        try:
            p = int(self.in_port.text)
            if 0 <= p <= 65535:
                return p
        except ValueError:
            pass
        return DEFAULT_PORT

    def host_game(self, solo):
        name = self.in_name.text.strip() or "Player"
        try:
            srv = Server("127.0.0.1" if solo else "0.0.0.0", 0 if solo else self.get_port())
        except OSError as e:
            self.toast("تعذّر بدء الخادم (ربما المنفذ مستخدم): %s" % e)
            return
        self.server = srv
        if self.connect("127.0.0.1", srv.port, name):
            if solo:
                for _ in range(8):
                    self.send({"t": "add_bot"})
            else:
                self.share = "%s:%d" % (get_local_ip(), srv.port)
        else:
            srv.shutdown()
            self.server = None

    def join_game(self):
        host = self.in_addr.text.strip()
        port = self.get_port()
        if ":" in host:
            host, p = host.rsplit(":", 1)
            try:
                port = int(p)
            except ValueError:
                pass
        self.connect(host, port, self.in_name.text.strip() or "Player")

    def leave(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
        if self.server:
            self.server.shutdown()
            self.server = None
        self.reset_state()
        self.sm.current = "menu"

    def on_key(self, window, key, *args):
        if key == 27:  # زر الرجوع في أندرويد
            if self.sm.current == "game":
                self.leave()
                return True
            return False
        return False

    # ---------------------------------------------------------- معالجة الرسائل
    def poll(self, dt):
        try:
            while True:
                self.handle(self.q.get_nowait())
        except queue.Empty:
            pass

    def handle(self, m):
        t = m.get("t")
        if t == "welcome":
            self.me = m["name"]
            self.joined = True
        elif t == "lobby":
            self.joined = True
            if self.phase != "lobby" or self.role:
                self.say("\n== غرفة الانتظار ==", "info")
            self.phase = "lobby"
            self.lobby_players = m["players"]
            self.host = m["host"]
            self.role, self.team, self.plist = None, [], []
            self.deadline = 0
            self.set_mode("none", "")
            self.update_header()
            self.refresh_list()
            self.update_hostbar()
        elif t == "phase":
            self.phase = m["phase"]
            self.deadline = time.time() + m.get("secs", 0)
            self.update_hostbar()
            self.update_header()
            self.refresh_list()
        elif t == "players":
            self.plist = m["list"]
            self.refresh_list()
        elif t == "role":
            changed = m["role"] != self.role
            self.role, self.team = m["role"], m["team"]
            self.update_header()
            if changed:
                r = ROLES[self.role]
                self.say("دورك: %s - %s" % (r[0], r[1]), "info")
                if self.team:
                    self.say("فريقك: " + "، ".join(self.team), "bad")
            self.refresh_list()
        elif t == "log":
            self.say(m["text"], m.get("tag", "chat"))
        elif t == "chat":
            self.say("%s: %s" % (m["from"], m["text"]), "chat")
        elif t == "prompt":
            self.set_mode(m["mode"], m["text"], m.get("valid", []))
        elif t == "end":
            self.phase = "end"
            self.deadline = 0
            won = None
            if self.role:
                won = (m["winner"] == "mafia") == (ROLES[self.role][3] == "m")
            self.say("فزت!" if won else "خسرت!", "good" if won else "bad")
            self.update_header()
        elif t == "error":
            if not self.joined:
                self.toast(m["text"])
                self.leave()
            else:
                self.prompt.text = arw(m["text"], 38)
                self.say(m["text"], "bad")
        elif t == "_closed":
            if m.get("sock") is self.sock:
                self.sock = None
                if self.server:
                    return
                self.toast("تم قطع الاتصال بالخادم.")
                self.leave()

    # ---------------------------------------------------------- تحديث الواجهة
    def update_header(self):
        if self.role:
            r = ROLES[self.role]
            self.header.text = visual("دورك: " + r[0])
            self.header.color = get_color_from_hex(r[2])
        else:
            self.header.text = visual("غرفة الانتظار") if self.phase == "lobby" else ""
            self.header.color = get_color_from_hex(FG)

    def update_hostbar(self):
        if self.phase == "lobby" and self.me and self.me == self.host:
            n = len(self.lobby_players)
            txt = "اللاعبون: %d/%d (الحد الأدنى %d)" % (n, MAX_PLAYERS, MIN_PLAYERS)
            if self.share:
                txt = "عنوان الانضمام: %s\n%s" % (self.share, txt)
            self.info.text = arw(txt, 38)
            set_vis(self.hostbar, True, 100)
            self.prompt.text = arw("أنت المضيف: أضف بوتات أو انتظر لاعبين ثم اضغط ابدأ", 38)
        else:
            set_vis(self.hostbar, False, 0)
            if self.phase == "lobby":
                self.prompt.text = arw("بانتظار المضيف لبدء اللعبة...", 38)

    def on_sel(self, name, btn, state):
        btn.background_color = get_color_from_hex("#4a90e2" if state == "down" else "#3a4258")
        if state == "down":
            self.sel = name
        elif self.sel == name:
            self.sel = None

    def refresh_list(self):
        g = self.players_grid
        g.clear_widgets()
        self.listnames = []
        entries = []
        if self.phase == "lobby" or not self.plist:
            for p in self.lobby_players:
                label = ("[بوت] " if p["bot"] else "") + p["name"]
                if p["name"] == self.host:
                    label += " (مضيف)"
                if p["name"] == self.me:
                    label += " (أنت)"
                entries.append((p["name"], label, True))
        else:
            for p in self.plist:
                n = p["name"]
                if p["alive"]:
                    label = n
                    if n == self.me:
                        label += " (أنت)"
                    elif n in self.team:
                        label += " [فريقك]"
                    entries.append((n, label, True))
                else:
                    entries.append((n, "x %s (%s)" % (n, ROLES[p["role"]][0]), False))
        for n, label, alive in entries:
            b = ToggleButton(text=arw(label, 14), group="players", allow_no_selection=True,
                             font_size=sp(13), size_hint_y=None, height=dp(48),
                             background_normal="", background_down="",
                             background_color=get_color_from_hex("#3a4258"),
                             color=(1, 1, 1, 1) if alive else (0.5, 0.5, 0.5, 1),
                             disabled=not alive)
            if alive and n == self.sel:
                b.state = "down"
                b.background_color = get_color_from_hex("#4a90e2")
            b.bind(state=lambda inst, st, nm=n: self.on_sel(nm, inst, st))
            g.add_widget(b)
            self.listnames.append(n)

    def set_mode(self, mode, text, valid=None):
        self.mode = mode
        self.valid = valid or []
        set_vis(self.skip_btn, mode == "vote", hide_w=True)
        if mode in ACTION_MODES:
            self.btn.text, self.btn.disabled = visual("تأكيد"), False
        elif mode == "vote":
            self.btn.text, self.btn.disabled = visual("تصويت"), False
        elif mode == "ready":
            self.btn.text, self.btn.disabled = visual("جاهز للتصويت"), False
        elif mode == "end":
            if self.me and self.me == self.host:
                self.btn.text, self.btn.disabled = visual("لعبة جديدة"), False
            else:
                self.btn.text, self.btn.disabled = visual("بانتظار المضيف"), True
        else:
            self.btn.text, self.btn.disabled = "-", True
        if text or mode != "none":
            self.prompt.text = arw(text, 38)

    def tick(self, dt):
        names = {"lobby": "غرفة الانتظار", "night": "الليل", "day": "النقاش",
                 "vote": "التصويت", "end": "انتهت اللعبة"}
        txt = names.get(self.phase, "")
        if self.deadline:
            txt += " - %d ث" % max(0, int(self.deadline - time.time()))
        self.timer.text = visual(txt)

    # ---------------------------------------------------------- الإجراءات
    def send_chat(self):
        text = self.chat_in.text.strip()
        if text:
            self.send({"t": "chat", "text": text})
        self.chat_in.text = ""

    def send_vote(self, name):
        self.send({"t": "vote", "target": name})
        self.prompt.text = arw("تم تسجيل صوتك: %s" % (name or "امتناع"), 38)

    def on_button(self):
        m = self.mode
        if m in ACTION_MODES:
            n = self.sel
            if not n or n not in self.valid:
                self.prompt.text = arw("اختر هدفاً صالحاً من القائمة أولاً!", 38)
                return
            self.send({"t": "action", "target": n})
            self.prompt.text = arw("تم تسجيل اختيارك: %s (يمكنك تغييره قبل انتهاء الوقت)" % n, 38)
        elif m == "vote":
            n = self.sel
            if not n or n not in self.valid:
                self.prompt.text = arw("اختر لاعباً صالحاً من القائمة أو اضغط امتناع!", 38)
                return
            self.send_vote(n)
        elif m == "ready":
            self.send({"t": "ready"})
            self.btn.disabled = True
            self.prompt.text = arw("بانتظار بقية اللاعبين...", 38)
        elif m == "end":
            self.send({"t": "restart"})


if __name__ == "__main__":
    MafiaApp().run()
