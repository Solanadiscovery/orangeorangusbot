"""OrangeOrangus bot: processo sempre attivo su GitHub Actions.

Ogni minuto: comandi admin, countdown fissato (modificato sul posto), traguardi membri,
pubblicazioni programmate su Telegram con controllo anti-ripetizione, promemoria giornaliero Orange Racing.
La pubblicazione automatica su X è stata rimossa (content/x.json resta solo come archivio).
Stato e storico sono salvati nel repository (state.json, history.json), quindi sopravvivono ai riavvii.

Variabili: BOT_TOKEN, CHAT_ID, ADMIN_USER_ID (facoltativo), GITHUB_TOKEN (riavvio).
Uso: python bot.py            -> processo continuo
     python bot.py --preview  -> mostra i prossimi contenuti senza pubblicare
"""
import datetime, json, os, subprocess, sys, time, urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

import antiraid, content, countdown, groupfilters, points, tg

ROOT = Path(__file__).parent
RUN_SECONDS = 5 * 3600  # dopo 5h chiede il riavvio
OVERLAP_SECONDS = 40 * 60  # resta acceso mentre il nuovo avvio fa i test (~20 min); limite job 355 min
SLOT_WINDOW = datetime.timedelta(minutes=30)
PIN_CHECK_EVERY = 1800
COMMAND_POLL = 4  # secondi: i comandi in privato ricevono risposta quasi subito, il resto gira ogni minuto
HELP = """🦧 Comandi admin OrangeOrangus

/status → stato del bot: pausa, anteprima, countdown, contenuti nuovi rimasti, ultimi post
/pause → ferma i post su Telegram e il promemoria giornaliero (il countdown continua ad aggiornarsi)
/resume → riattiva i post
/preview_on → modalità prova: i post arrivano solo a te in privato, non nel gruppo
/preview_off → torna a pubblicare nel gruppo
/next → mostra i prossimi contenuti che verranno pubblicati
/countdown_reset → crea e fissa un NUOVO countdown (solo se quello vecchio è stato cancellato)
/reward_test → ti invia in privato il prossimo promemoria Orange Racing (non tocca il gruppo né la rotazione)
/help → questo elenco

Nel gruppo (admin del gruppo): /filter parola testo · /filters · /stop parola · /setrules testo · /rules (tutti)

Solo tu puoi usare questi comandi: gli altri utenti vengono ignorati."""


def load(name, default=None):
    p = ROOT / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def save(name, data):
    (ROOT / name).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


class Bot:
    def __init__(self, now=None):
        self.cfg = load("config.json")
        self.state = load("state.json", {})
        self.history = load("history.json", [])
        self.points = points.Points(self, load("points.json", {}))
        self.group = groupfilters.GroupFilters(self)
        self.raid = antiraid.AntiRaid(self)
        self.pools = {"telegram": load("content/telegram.json")}  # X rimosso: content/x.json resta solo come archivio
        self.chat = os.environ.get("CHAT_ID", "").strip()
        self.admin = os.environ.get("ADMIN_USER_ID", "").strip()
        self.dirty = False
        self.now = now
        self.mem = {}  # dati solo in memoria (testo countdown, ultimo controllo pin): niente commit ogni minuto

    # --- utilità -------------------------------------------------------------
    def clock(self):
        return self.now or datetime.datetime.now(datetime.timezone.utc)

    def persist(self, msg="Bot state"):
        save("state.json", self.state)
        save("history.json", self.history)
        save("points.json", self.points.d)
        if os.environ.get("GITHUB_ACTIONS"):
            for cmd in (["config", "user.name", "orangeorangus-bot"], ["config", "user.email", "bot@users.noreply.github.com"],
                        ["add", "state.json", "history.json", "points.json", "members.json"], ["commit", "-qm", msg],
                        ["pull", "-q", "--rebase", "origin", "main"], ["push", "-q", "origin", "HEAD:main"]):
                subprocess.run(["git", *cmd], check=False)
        self.dirty = False

    def alert(self, key, text, every=3600):
        """Avviso all'admin (al massimo una volta ogni `every` secondi per tipo)."""
        alerts = self.state.setdefault("alerts", {})
        ts = self.clock().timestamp()
        if ts - alerts.get(key, 0) < every:
            return
        alerts[key], self.dirty = ts, True
        print(f"ALERT {key}: {text}", flush=True)
        if self.admin:
            try:
                tg.call("sendMessage", {"chat_id": self.admin, "text": f"⚠️ OrangeOrangus bot\n{text}"})
            except Exception as e:
                print(f"Avviso admin non inviato: {e}", flush=True)

    def flag(self, name):  # i comandi admin hanno la precedenza sul file di configurazione
        return self.state.get(name, self.cfg.get(name, False))

    # --- comandi admin (chat privata con il bot) ------------------------------
    def commands(self):
        updates = tg.call("getUpdates", {"offset": self.state.get("update_offset", 0), "timeout": 0,
                                         "allowed_updates": ["message", "chat_member", "callback_query"]})
        joined = []
        for u in updates:
            self.state["update_offset"], self.dirty = u["update_id"] + 1, True
            if u.get("callback_query"):
                self.safe_points(lambda cb=u["callback_query"]: self.points.on_callback(cb))
                continue
            cm = u.get("chat_member")
            if cm and cm["new_chat_member"]["status"] == "member" and cm["old_chat_member"]["status"] in ("left", "kicked"):
                user = cm["new_chat_member"]["user"]
                if not self.safe_group(lambda u=user: self.raid.on_join(u)):
                    joined.append(user.get("first_name") or "Peeler")
                self.safe_points(lambda cm=cm: self.points.on_join(cm))
                continue
            msg = u.get("message") or {}
            if msg.get("new_chat_members"):  # gruppi: ingresso segnalato anche come messaggio di servizio
                joined += [m.get("first_name") or "Peeler" for m in msg["new_chat_members"]
                           if not m.get("is_bot") and not self.safe_group(lambda u=m: self.raid.on_join(u))]
                continue
            if self.group.is_main(msg.get("chat", {})):  # filtri e regole del gruppo (stile Rose)
                self.safe_group(lambda m=msg: self.group.on_message(m))
                continue
            if msg.get("chat", {}).get("type") != "private":
                continue
            sender = str(msg.get("from", {}).get("id"))
            if (msg.get("text") or "").startswith("/") and self.safe_points(lambda m=msg: self.points.on_message(m, bool(self.admin) and sender == self.admin)):
                continue
            if not self.admin:
                continue
            if sender != self.admin:  # gli altri utenti vengono ignorati in silenzio
                continue
            cmd = (msg.get("text") or "").split()[0].lower() if msg.get("text") else ""
            reply = self.handle(cmd)
            if reply:
                tg.call("sendMessage", {"chat_id": self.admin, "text": reply})
        if joined:
            self.welcome(list(dict.fromkeys(joined)))

    def safe_points(self, fn):
        """Peel Points never stop countdown or posts: any error is logged and the admin is alerted once an hour."""
        try:
            return fn()
        except Exception as e:
            print(f"Errore Peel Points: {e}", flush=True)
            self.alert("points_error", f"Errore nei Peel Points: {e}")
            return False

    def safe_group(self, fn):
        try:
            return fn()
        except Exception as e:
            print(f"Errore filtri gruppo: {e}", flush=True)
            self.alert("group_error", f"Errore nei filtri del gruppo: {e}")

    def welcome(self, names):
        """Un solo messaggio di benvenuto per gli ingressi del minuto; il precedente viene cancellato (niente spam)."""
        c = self.cfg["welcome"]
        if not c.get("enabled"):
            return
        count = self.member_count()
        goal = self.cfg["countdown"]["goal"]
        who = ", ".join(names[:5]) + (f" +{len(names) - 5}" if len(names) > 5 else "")
        text = (c["text"] if count < goal else c["text_after_goal"]).format(names=who, count=count, left=max(goal - count, 0), goal=goal)
        old = self.state.get("welcome_id")
        msg = tg.call("sendMessage", {"chat_id": self.chat, "text": text, "link_preview_options": {"is_disabled": True}})
        self.state["welcome_id"], self.dirty = msg["message_id"], True
        if old:
            try:
                tg.call("deleteMessage", {"chat_id": self.chat, "message_id": old})
            except tg.TelegramError:
                pass

    def handle(self, cmd):
        if cmd in ("/pause", "/resume"):
            self.state["paused"] = cmd == "/pause"
            return "⏸ Pubblicazioni in pausa (il countdown continua)." if self.state["paused"] else "▶️ Pubblicazioni riattivate."
        if cmd in ("/preview_on", "/preview_off"):
            self.state["preview"] = cmd == "/preview_on"
            return "👀 Anteprima ON: i post arrivano solo a te." if self.state["preview"] else "✅ Anteprima OFF: si pubblica nel gruppo."
        if cmd == "/next":
            return self.preview_text()
        if cmd == "/reward_test":
            if not self.cfg.get("daily_reward"):
                return "Promemoria giornaliero non configurato."
            self.send_reward(self.admin, self.reward_text(advance=False))
            return None
        if cmd == "/countdown_reset":
            return self.reset_countdown()
        if cmd == "/status":
            left = {p: content.remaining(self.pools[p], self.history, self.cfg["similarity_threshold"]) for p in self.pools}
            return (f"Pausa: {self.flag('paused')} | Anteprima: {self.flag('preview')}\n"
                    f"Countdown: modalità {self.cfg['countdown']['mode']}, messaggio {self.state.get('counter_id')}\n"
                    f"Contenuti nuovi rimasti: Telegram {left['telegram']}\n"
                    f"Ultimi slot: {self.state.get('slots', {})}")
        return HELP

    def preview_text(self):
        out = []
        for p in self.pools:
            item = content.pick(self.pools[p], self.history, self.cfg[p]["rotation"],
                                self.state.get("last_type", {}).get(p), self.cfg["similarity_threshold"])
            out.append(f"[{p.upper()}] " + (f"{item['type']}: {content.text_of(item)}" if item else "nessun contenuto nuovo"))
        return "\n\n".join(out)

    # --- countdown -------------------------------------------------------------
    def member_count(self):
        return tg.call("getChatMemberCount", {"chat_id": self.chat})

    def publish_members(self, count):
        """members.json pubblico (letto dal sito): salvato solo quando il numero cambia."""
        if self.state.get("members_public") == count:
            return
        save("members.json", {"telegram": count, "goal": self.cfg["countdown"]["goal"],
                              "updated": self.clock().strftime("%Y-%m-%dT%H:%M:%SZ")})
        self.state["members_public"], self.dirty = count, True

    def update_countdown(self, count):
        text, _done = countdown.render(self.cfg, self.clock(), count)
        cid = self.state.get("counter_id")
        if not cid:
            if self.state.get("counter_created"):  # già creato in passato: mai un secondo messaggio
                return self.alert("countdown_missing", "Il messaggio del countdown non è più registrato. Non ne creo un altro: controlla.")
            msg = tg.call("sendMessage", {"chat_id": self.chat, "text": text, "link_preview_options": {"is_disabled": True}})
            self.state.update(counter_id=msg["message_id"], counter_created=True)
            self.mem["counter_text"] = text
            tg.call("pinChatMessage", {"chat_id": self.chat, "message_id": msg["message_id"], "disable_notification": True})
            self.dirty = True
            return
        if text == self.mem.get("counter_text"):
            return
        try:
            tg.call("editMessageText", {"chat_id": self.chat, "message_id": cid, "text": text,
                                         "link_preview_options": {"is_disabled": True}})
        except tg.TelegramError as e:
            if "not modified" in e.description:
                pass
            elif "not found" in e.description or "MESSAGE_ID_INVALID" in e.description or "can't be edited" in e.description:
                return self.alert("countdown_missing", f"Non trovo il messaggio del countdown ({cid}): {e.description}. "
                                  "Non ne creo uno nuovo per evitare duplicati.")
            else:
                raise
        self.mem["counter_text"] = text

    def reset_countdown(self):
        """Solo su comando admin: dimentica il vecchio messaggio, ne crea uno nuovo e lo fissa."""
        old = self.state.get("counter_id")
        self.state.pop("counter_id", None)
        self.state["counter_created"] = False
        self.state.get("alerts", {}).pop("countdown_missing", None)
        self.state.get("alerts", {}).pop("pin_failed", None)
        self.mem.pop("counter_text", None)
        self.dirty = True
        try:
            self.update_countdown(self.member_count())
        except tg.TelegramError as e:
            return f"❌ Non riesco a creare il countdown: {e.description}"
        return f"✅ Nuovo countdown creato e fissato (messaggio {self.state.get('counter_id')}, prima era {old})."

    def ensure_pinned(self):
        ts = self.clock().timestamp()
        if ts - self.mem.get("pin_checked", 0) < PIN_CHECK_EVERY or not self.state.get("counter_id"):
            return
        self.mem["pin_checked"] = ts
        pinned = tg.call("getChat", {"chat_id": self.chat}).get("pinned_message", {}).get("message_id")
        if pinned != self.state["counter_id"]:
            try:
                tg.call("pinChatMessage", {"chat_id": self.chat, "message_id": self.state["counter_id"],
                                           "disable_notification": True})
            except tg.TelegramError as e:
                self.alert("pin_failed", f"Non riesco a fissare il countdown: {e.description}")

    def og_existing(self, count):
        """Una sola volta: nomina OG Peeler chi era già nel canale (la Bot API non elenca i membri, quindi un annuncio)."""
        og, goal = self.cfg.get("og", {}), self.cfg["countdown"]["goal"]
        if not og.get("enabled") or self.state.get("og_existing_done") or count >= goal:
            return
        self.state["og_existing_done"] = True
        self.persist("OG Peelers announced")  # salvato prima: mai due annunci
        tg.call("sendMessage", {"chat_id": self.chat, "text": og["text_existing"].format(count=count, goal=goal, left=goal - count),
                                "link_preview_options": {"is_disabled": True}})

    def milestones(self, count):
        c = self.cfg["countdown"]
        if c["mode"] != "members":
            return
        new = [m for m in c["milestones"] if count >= m and m not in self.state.setdefault("announced", [])]
        if not new:
            return
        m = max(new)
        text = c["text_goal_post"].format(goal=c["goal"]) if m == c["goal"] else c["text_milestone_post"].format(m=m, goal=c["goal"])
        self.state["announced"] += new
        self.persist(f"Milestone {m}")  # salvato prima di pubblicare: mai due annunci uguali
        self.send_telegram({"type": "text", "text": text})

    # --- pubblicazioni ---------------------------------------------------------
    def send_telegram(self, item, target=None):
        chat = target or self.chat
        if item["type"] in ("quiz", "poll"):
            fields = {"chat_id": chat, "question": item["question"], "options": item["options"]}
            if item["type"] == "quiz":
                fields.update(type="quiz", correct_option_id=item["correct"])
                if item.get("explanation"):
                    fields["explanation"] = item["explanation"][:200]
            return tg.call("sendPoll", fields)
        return tg.call("sendMessage", {"chat_id": chat, "text": f"{item['text']}\n\n{self.cfg['telegram']['footer']}",
                                       "disable_web_page_preview": True})

    def due_slot(self, platform, times="times"):
        tz = ZoneInfo(self.cfg["timezone"])
        local = self.clock().astimezone(tz)
        for hhmm in ([times] if ":" in times else self.cfg[platform].get(times, [])):
            h, m = map(int, hhmm.split(":"))
            slot = local.replace(hour=h, minute=m, second=0, microsecond=0)
            if slot <= local < slot + SLOT_WINDOW:
                return slot.strftime("%Y-%m-%d %H:%M")
        return None

    def too_soon(self, platform):
        gap = self.cfg[platform].get("min_gap_minutes")
        last = [datetime.datetime.fromisoformat(e["ts"]) for e in self.history if e.get("platform") == platform]
        return bool(gap and last and self.clock() - max(last) < datetime.timedelta(minutes=gap))

    def publish(self, platform, kind="main"):
        """kind "main": the normal rotation. kind "poll": one poll a day, in its own slot, without disturbing the rotation."""
        poll = kind == "poll"
        key = self.due_slot(platform, "poll_times" if poll else "times")
        slot_name = f"{platform}_poll" if poll else platform
        slots = self.state.setdefault("slots", {})
        if not key or slots.get(slot_name) == key or self.flag("paused"):
            return
        if self.too_soon(platform) and not poll:
            slots[platform] = key  # the slot is skipped, never delayed into a burst
            return self.persist(f"{platform} {key}: troppo vicino al post precedente")
        threshold = self.cfg["similarity_threshold"]
        fixed = None if poll else self.cfg[platform].get("slot_types", {}).get(key[-5:])  # tipo fisso per orario (10:00 → quiz)
        item = content.pick(self.pools[platform], self.history, [fixed], None, threshold) if fixed else None
        if item is None:  # nessun tipo fisso, o contenuti di quel tipo finiti: rotazione normale
            item = content.pick(self.pools[platform], self.history, ["poll"] if poll else self.cfg[platform]["rotation"],
                                self.state.get("last_type", {}).get(slot_name), threshold)
        slots[slot_name] = key
        if item is None:
            self.persist(f"{platform} {key}: nessun contenuto")
            return self.alert(f"empty_{platform}", f"Contenuti {platform} finiti: aggiungine di nuovi.", every=21600)
        self.state.setdefault("last_type", {})[slot_name] = item["type"]
        content.record(self.history, item, platform, self.clock().isoformat())
        self.persist(f"{platform} {key}: {item['id']}")  # registrato PRIMA dell'invio: mai doppioni dopo un riavvio
        try:
            if self.flag("preview"):
                if self.admin:
                    tg.call("sendMessage", {"chat_id": self.admin,
                                            "text": f"[ANTEPRIMA {platform.upper()}] {item['type']}\n{content.text_of(item)}"})
            else:
                self.send_telegram(item)
            print(f"Pubblicato {platform} {item['id']}", flush=True)
        except Exception as e:
            self.alert(f"publish_{platform}", f"Pubblicazione {platform} fallita ({item['id']}): {e}")
        pool = [i for i in self.pools[platform] if i["type"] == "poll"] if poll else self.pools[platform]
        left = content.remaining(pool, self.history, threshold)
        if left <= (4 if poll else 8):
            self.alert(f"low_{slot_name}", f"Restano solo {left} {'sondaggi' if poll else 'contenuti'} nuovi per {platform}.", every=86400)

    def publish_friday(self):
        """Peel Friday: a fixed weekly meme-contest invitation on Telegram (text rotates by week, same format every week)."""
        c = self.cfg["telegram"].get("friday")
        local = self.clock().astimezone(ZoneInfo(self.cfg["timezone"]))
        if not c or not c.get("enabled", True) or local.weekday() != 4 or self.flag("paused"):
            return
        h, m = map(int, c["time"].split(":"))
        start = local.replace(hour=h, minute=m, second=0, microsecond=0)
        day = local.strftime("%Y-%m-%d")
        if not start <= local < start + SLOT_WINDOW or self.state.get("friday_done") == day:
            return
        text = c["texts"][local.isocalendar()[1] % len(c["texts"])]
        self.state["friday_done"] = day
        self.persist(f"telegram Peel Friday {day}")  # saved before sending: never twice after a restart
        try:
            if self.flag("preview"):
                if self.admin:
                    tg.call("sendMessage", {"chat_id": self.admin, "text": f"[ANTEPRIMA PEEL FRIDAY]\n{text}"})
            else:
                self.send_telegram({"type": "text", "text": text})
        except Exception as e:
            self.alert("publish_friday", f"Peel Friday non pubblicato: {e}")

    # --- promemoria giornaliero Orange Racing (ricompensa gratuita del calendario) -----
    def reward_text(self, advance=True):
        """Varianti a rotazione; advance=False guarda la prossima senza consumarla (/reward_test)."""
        c = self.cfg["daily_reward"]
        i = (self.state.get("daily_reward_index", -1) + 1) % len(c["messages"])
        if advance:
            self.state["daily_reward_index"], self.dirty = i, True
        return c["messages"][i].format(url=c["url"])

    def send_reward(self, chat, text):
        """Foto + didascalia + pulsante; se l'immagine manca (o Telegram la rifiuta) invia solo il testo."""
        c = self.cfg["daily_reward"]
        markup = {"inline_keyboard": [[{"text": c["button_text"], "url": c["url"]}]]}
        img = ROOT / c.get("image", "assets/daily-reward.png")
        if img.is_file():
            key = f"daily_reward:{img.stat().st_size}"  # immagine cambiata = nuova chiave = nuovo caricamento
            ids = self.state.setdefault("doc_ids", {})
            fields = {"chat_id": chat, "caption": text[:1024]}
            try:
                if key in ids:
                    try:
                        return tg.call("sendPhoto", {**fields, "photo": ids[key], "reply_markup": markup})
                    except tg.TelegramError:
                        ids.pop(key)  # file_id non più valido: si ricarica l'immagine
                sent = tg.upload("sendPhoto", {**fields, "reply_markup": json.dumps(markup)}, "photo", str(img))
                ids[key], self.dirty = sent["photo"][-1]["file_id"], True
                return sent
            except tg.TelegramError as e:  # rifiutata da Telegram = non inviata: solo testo, nessun doppione
                print(f"Foto promemoria non inviata ({e.description}): invio solo testo", flush=True)
        else:
            print(f"Immagine promemoria assente ({img}): invio solo testo", flush=True)
        return tg.call("sendMessage", {"chat_id": chat, "text": text, "reply_markup": markup,
                                       "link_preview_options": {"is_disabled": True}})

    def daily_reward(self):
        """Una volta al giorno all'orario di config (default 18:00 Europe/Rome); recupera entro catch_up_hours dopo un riavvio."""
        c = self.cfg.get("daily_reward", {})
        if not c.get("enabled") or self.flag("paused"):
            return
        local = self.clock().astimezone(ZoneInfo(c.get("timezone") or self.cfg["timezone"]))
        h, m = map(int, c.get("time", "18:00").split(":"))
        slot = local.replace(hour=h, minute=m, second=0, microsecond=0)
        today = local.strftime("%Y-%m-%d")
        if self.state.get("daily_reward_date") == today or not slot <= local < slot + datetime.timedelta(hours=c.get("catch_up_hours", 3)):
            return
        text = self.reward_text()
        self.state["daily_reward_date"] = today
        self.persist(f"telegram daily reward {today}")  # salvato PRIMA dell'invio: mai due promemoria nello stesso giorno
        preview = self.flag("preview")
        target = self.admin if preview else (str(c.get("chat_id") or "") or self.chat)
        if not target:
            return
        try:
            self.send_reward(target, text)
            print(f"Promemoria giornaliero inviato ({'anteprima' if preview else 'gruppo'})", flush=True)
        except Exception as e:
            self.alert("daily_reward", f"Promemoria giornaliero Orange Racing non inviato: {e}")

    # --- ciclo -------------------------------------------------------------------
    def tick(self):
        for step in (self.commands, lambda: self.safe_points(self.points.tick), lambda: self.publish("telegram"),
                     lambda: self.publish("telegram", "poll"), self.publish_friday, self.daily_reward):
            try:
                step()
            except Exception as e:
                print(f"Errore: {e}", flush=True)
        try:
            count = self.member_count()
            self.update_countdown(count)
            self.publish_members(count)
            self.og_existing(count)
            self.ensure_pinned()
            self.milestones(count)
        except Exception as e:
            print(f"Errore countdown: {e}", flush=True)
        if self.dirty:
            self.persist()


def restart_self():
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if repo and token:
        urllib.request.urlopen(urllib.request.Request(
            f"https://api.github.com/repos/{repo}/actions/workflows/live-counter.yml/dispatches",
            json.dumps({"ref": "main"}).encode(),
            {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})).close()


def main():
    if "--preview" in sys.argv:
        print(Bot().preview_text())
        return
    start, bot = time.time(), Bot()  # config e contenuti nuovi valgono dal riavvio successivo
    next_tick, restarted = 0, False
    # Dopo RUN_SECONDS chiede il riavvio ma resta acceso: il nuovo bot lo spegne
    # (concurrency nel workflow) solo dopo che i suoi test sono passati.
    while time.time() < start + RUN_SECONDS + OVERLAP_SECONDS:
        if not restarted and time.time() >= start + RUN_SECONDS:
            restarted = True
            try:
                restart_self()
            except Exception as e:
                print(f"Errore riavvio: {e}", flush=True)
        if time.time() >= next_tick:
            bot.tick()
            next_tick = time.time() + 60
        else:
            try:
                bot.commands()
                if bot.dirty:
                    bot.persist()
            except Exception as e:
                print(f"Errore comandi: {e}", flush=True)
        time.sleep(COMMAND_POLL)
    if not restarted:
        restart_self()


if __name__ == "__main__":
    main()
