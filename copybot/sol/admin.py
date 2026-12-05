"""Panel administratora: podgląd każdego, kto handluje (saldo, wynik, pozycje, ruchy) i rangi."""
import asyncio
import html
import json
import logging

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as KB
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ConversationHandler, MessageHandler, filters

from ..bot import S, UI_TIMEOUT, admin_ids, owner_ids, show
from ..db import now_ms
from .engine import fmt_tokens, short

log = logging.getLogger(__name__)
DAY_MS = 24 * 3600 * 1000


def display_name(u) -> str:
    """Nadana nazwa → @nick z Telegrama → numer."""
    if "nickname" in u.keys() and u["nickname"]:
        return u["nickname"]
    return f"@{u['username']}" if u["username"] else str(u["tg_id"])


def clean_nickname(name: str) -> str | None:
    name = " ".join(str(name or "").split())[:32]
    return name or None


def role_of(s, uid: int) -> str:
    return "owner" if uid in owner_ids(s) else "admin" if uid in admin_ids(s) else "user"


ROLE_TXT = {"owner": "👑 właściciel", "admin": "⭐ admin", "user": "👤 użytkownik"}


async def user_summary(s, u) -> dict:
    """Najważniejsze liczby jednej osoby (Solana)."""
    from .axiom import portfolio, sol_leaders
    se = s.sol
    uid = u["tg_id"]
    live = se.is_live(u)
    out = {"id": uid, "name": display_name(u), "username": u["username"],
           "nickname": u["nickname"] if "nickname" in u.keys() else None, "role": role_of(s, uid), "active": bool(u["active"]), "live": live,
           "has_wallet": se.has_wallet(uid), "total": None, "sol": None, "positions": 0, "result": None,
           "sol_usd": None}
    out["wallets"] = [{"id": ld["id"], "name": ld["name"], "copy": c, "wallet": ld["wallet"]} for ld, c in sol_leaders(s, uid)]
    if out["has_wallet"]:
        try:
            pf = await asyncio.wait_for(portfolio(s, u), 10)
            out.update(total=pf["total"], sol=pf["sol"], positions=len(pf["positions"]), sol_usd=pf["sol_usd"])
            start = s.sol.paper_start(uid) if not live else u["session_sol0"]
            if start:
                out["result"] = (pf["total"] / start - 1) * 100
        except Exception:  # noqa: BLE001
            log.debug("Podgląd %s", uid, exc_info=True)
        out["today_pnl"] = se.day_pnl(uid, not live)
        day = s.db._q("SELECT COUNT(*) n, MAX(ts) last FROM sol_trades WHERE tg_id = ? AND status = 'filled' "
                      "AND ts >= ?", (uid, now_ms() - DAY_MS))[0]
        out["trades24"], out["last_ts"] = day["n"], day["last"]
        series = s.db.sol_equity_series(uid, not live, now_ms() - DAY_MS)
        out["spark"] = [v for _, v in series][-40:] + ([out["total"]] if out["total"] is not None else [])
        out["session"] = bool(u["session_start"] and not u["session_end"])
    return out


async def overview(s) -> list[dict]:
    users = s.db.approved_users()
    res = await asyncio.gather(*(user_summary(s, u) for u in users), return_exceptions=True)
    return [r for r in res if isinstance(r, dict)]


def watcher_status(s) -> dict:
    """Stan nasłuchu Solany – czy bot w ogóle widzi transakcje traderów."""
    w = getattr(s.sol, "watcher", None)
    watched = len(s.sol.watched_wallets())
    if not w:
        return {"connected": False, "mode": None, "watched": watched, "stats": {}, "last_swap": None, "error": None}
    return {"connected": bool(w.connected), "mode": w.mode, "watched": watched, "stats": dict(w.stats),
            "last_swap": int(w.last_swap * 1000) if w.last_swap else None, "since": int(w.since * 1000),
            "error": w.last_error}


def global_feed(s, limit: int = 60) -> list[dict]:
    """Ostatnie ruchy wszystkich osób (bez wirtualnych portfeli wzorcowych)."""
    users = {u["tg_id"]: display_name(u) for u in s.db.approved_users()}
    rows = s.db._q("""SELECT t.*, k.symbol, l.name leader FROM sol_trades t LEFT JOIN sol_tokens k ON k.mint = t.mint
                      LEFT JOIN leaders l ON l.id = t.leader_id WHERE t.tg_id > 0 ORDER BY t.id DESC LIMIT ?""", (limit,))
    return [{"ts": r["ts"], "user": users.get(r["tg_id"], str(r["tg_id"])), "uid": r["tg_id"], "side": r["side"],
             "mint": r["mint"], "symbol": r["symbol"] or short(r["mint"]), "sol": r["sol"], "status": r["status"],
             "info": r["info"], "leader": r["leader"], "paper": bool(r["paper"]), "latency_ms": r["latency_ms"]}
            for r in rows]


def top_leaders(s, limit: int = 15) -> list[dict]:
    """Najczęściej kopiowani traderzy i ile ruchów skopiowano w 24 h."""
    rows = s.db._q("""SELECT l.id, l.name, l.wallet, SUM(f.copy) copiers, COUNT(*) followers FROM leaders l
                      JOIN follows f ON f.leader_id = l.id WHERE l.source = 'sol' AND l.status = 'active'
                      GROUP BY l.id ORDER BY copiers DESC, followers DESC LIMIT ?""", (limit,))
    since = now_ms() - DAY_MS
    out = []
    for r in rows:
        n = s.db._q("SELECT COUNT(*) n FROM sol_trades WHERE leader_id = ? AND tg_id > 0 AND status = 'filled' "
                    "AND ts >= ?", (r["id"], since))[0]["n"]
        rep = s.sol._report_cache.get(r["id"]) if hasattr(s.sol, "_report_cache") else None
        out.append({"id": r["id"], "name": r["name"], "wallet": r["wallet"], "copiers": r["copiers"] or 0,
                    "followers": r["followers"], "copies24": n,
                    "result": rep[1]["total"] * 100 if rep else None})
    return out


async def dashboard(s) -> dict:
    users = await overview(s)
    feed = global_feed(s)
    since = now_ms() - DAY_MS
    day = s.db._q("""SELECT COUNT(*) n, SUM(CASE WHEN status = 'filled' THEN 1 ELSE 0 END) ok,
                     SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) skipped,
                     SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) errors,
                     AVG(CASE WHEN status = 'filled' AND leader_id IS NOT NULL THEN latency_ms END) lat
                     FROM sol_trades WHERE tg_id > 0 AND ts >= ?""", (since,))[0]
    totals = {"users": len(users), "copying": sum(1 for u in users if u["active"]),
              "live": sum(1 for u in users if u["live"]),
              "value_demo": sum(u["total"] or 0 for u in users if not u["live"]),
              "value_live": sum(u["total"] or 0 for u in users if u["live"]),
              "today_pnl": sum(u.get("today_pnl") or 0 for u in users),
              "trades24": day["ok"] or 0, "skipped24": day["skipped"] or 0, "errors24": day["errors"] or 0,
              "latency_ms": int(day["lat"]) if day["lat"] else None}
    reasons = s.db._q("""SELECT info, COUNT(*) n FROM sol_trades WHERE tg_id > 0 AND status != 'filled' AND ts >= ?
                         GROUP BY substr(info, 1, 30) ORDER BY n DESC LIMIT 5""", (since,))
    tms = list(getattr(s.sol, "timings", []) or [])

    def avg(key, rows):
        return int(sum(r[key] for r in rows) / len(rows)) if rows else None
    timing = {k: {f: avg(f, rows) for f in ("prep", "quote", "build", "confirm")} | {"n": len(rows)}
              for k, rows in (("turbo", [r for r in tms if r["turbo"]]), ("normal", [r for r in tms if not r["turbo"]]))}
    return {"users": users, "totals": totals, "feed": feed, "leaders": top_leaders(s), "timing": timing,
            "watcher": watcher_status(s), "paused": s.db.get_state("paused") == "1",
            "skip_reasons": [{"info": (r["info"] or "")[:90], "n": r["n"]} for r in reasons]}


async def user_detail(s, uid: int) -> dict | None:
    from .axiom import portfolio
    from .ui import buy_txt
    u = s.db.get_user(uid)
    if not u:
        return None
    d = await user_summary(s, u)
    d["settings"] = buy_txt(u)
    d["positions_list"] = []
    if d["has_wallet"]:
        try:
            pf = await asyncio.wait_for(portfolio(s, u), 10)
            d["positions_list"] = [{"symbol": p["symbol"], "mint": p["mint"], "tokens": p["tokens"],
                                    "value": p["value"], "pnl": p["pnl"]} for p in pf["positions"][:15]]
            d["positions_list"] += [{"symbol": p["symbol"], "mint": p["mint"], "tokens": p["tokens"], "value": 0.0,
                                     "pnl": -100.0, "dead": True} for p in pf.get("dead", [])]
        except Exception:  # noqa: BLE001
            pass
    d["history"] = [{"ts": r["ts"], "side": r["side"], "mint": r["mint"], "symbol": r["symbol"] or short(r["mint"]),
                     "sol": r["sol"], "status": r["status"], "info": r["info"], "latency_ms": r["latency_ms"]}
                    for r in s.sol.history(uid, 25)]
    d["series"] = [[t, v] for t, v in s.db.sol_equity_series(uid, not d["live"], now_ms() - 7 * DAY_MS)]
    if d["total"] is not None:
        d["series"].append([now_ms(), d["total"]])
    stats = s.db._q("""SELECT status, COUNT(*) n FROM sol_trades WHERE tg_id = ? AND ts >= ? GROUP BY status""",
                    (uid, now_ms() - DAY_MS))
    d["day_stats"] = {r["status"]: r["n"] for r in stats}
    return d


# ---------------- widoki w bocie ----------------

def _pct(x):
    from .axiom import pct
    return pct(x)


async def users_view(s) -> tuple[str, KB]:
    d = await dashboard(s)
    rows, T, W = d["users"], d["totals"], d["watcher"]
    st = W.get("stats") or {}
    lines = ["👥 <b>Kto handluje</b> – podgląd wszystkich", "",
             f"{'🟢 Bot nasłuchuje' if W['connected'] else '🔴 Brak połączenia z Solaną'} {W['watched']} portfeli · "
             f"wykryte wymiany: {st.get('swaps', 0)} · odrzucony spam: {st.get('failed', 0)}",
             f"Kopiuje teraz: <b>{T['copying']}</b>/{T['users']} · 💰 prawdziwe: {T['live']} · kopie 24 h: {T['trades24']} · "
             f"pominięte: {T['skipped24']} · błędy: {T['errors24']}",
             f"Wynik dziś (wszyscy): <b>{T['today_pnl']:+.3f} SOL</b>"
             + (" · ⏸ <b>kopiowanie wstrzymane</b>" if d["paused"] else ""), ""]
    kb = []
    for d in rows:
        state = "▶️ kopiuje" if d["active"] else "⏸ stoi"
        mode = "💰" if d["live"] else "🧪"
        money = f"{d['total']:.3f} SOL" if d["total"] is not None else "—"
        lines.append(f"{mode} <b>{html.escape(d['name'])}</b> {ROLE_TXT[d['role']].split()[0]} · {state}")
        if d["has_wallet"]:
            lines.append(f"   {money} · wynik {_pct(d['result'])} · dziś {d['today_pnl']:+.3f} SOL · "
                         f"ruchy 24h: {d['trades24']} · traderzy: {sum(1 for w in d['wallets'] if w['copy'])}")
        else:
            lines.append("   jeszcze nie używa Solany")
        kb.append([B(f"🔍 {d['name'][:28]}", callback_data=f"adm:u:{d['id']}")])
    if not rows:
        lines.append("Nikt jeszcze nie ma dostępu.")
    lines += ["", "<i>🧪 ćwiczenia · 💰 prawdziwe SOL · 👑 właściciel · ⭐ admin</i>"]
    kb += [[B("🔄 Odśwież", callback_data="adm:users")], [B("« Admin", callback_data="admin")]]
    return "\n".join(lines), KB(kb)


async def user_view(s, viewer: int, uid: int) -> tuple[str, KB]:
    from .axiom import hhmm, in_usd, mode_label
    d = await user_detail(s, uid)
    if not d:
        return "Nie ma takiej osoby.", KB([[B("« Lista", callback_data="adm:users")]])
    lines = [f"🔍 <b>{html.escape(d['name'])}</b> · {ROLE_TXT[d['role']]}",
             f"{mode_label(d['live'])} · {'▶️ kopiuje' if d['active'] else '⏸ kopiowanie wyłączone'}", ""]
    if d["has_wallet"] and d["total"] is not None:
        lines += [f"💰 Razem: <b>{d['total']:.4f} SOL</b>{in_usd(d['total'], d['sol_usd'])} · wolne {d['sol']:.4f} SOL",
                  f"📈 Wynik: {_pct(d['result'])} · dziś {d['today_pnl']:+.4f} SOL · ruchy 24h: {d['trades24']}",
                  f"⚙️ {html.escape(d['settings'])}"]
    copied = [w["name"] for w in d["wallets"] if w["copy"]]
    watched = [w["name"] for w in d["wallets"] if not w["copy"]]
    lines.append(f"\n👥 Kopiuje: {html.escape(', '.join(copied)) if copied else '—'}"
                 + (f"\n👁 Obserwuje: {html.escape(', '.join(watched))}" if watched else ""))
    if d["positions_list"]:
        lines.append("\n🪙 <b>Tokeny</b>")
        for p in d["positions_list"][:10]:
            val = f"{p['value']:.4f} SOL" if p["value"] is not None else "brak ceny"
            lines.append(f"• {html.escape(p['symbol'])} {fmt_tokens(p['tokens'])} ≈ {val} · {_pct(p['pnl'])}")
    if d["history"]:
        lines.append("\n📜 <b>Ostatnie ruchy</b>")
        for h in d["history"][:10]:
            t = hhmm(s, h["ts"])
            if h["status"] == "filled":
                lines.append(f"{'🟢' if h['side'] == 'buy' else '🔴'} {t} {html.escape(h['symbol'])} "
                             f"{h['sol']:.4f} SOL · {html.escape(h['info'] or '')}")
            else:
                lines.append(f"⚠️ {t} {html.escape(h['symbol'])}: <i>{html.escape((h['info'] or '')[:50])}</i>")
    kb = []
    if d["active"]:
        kb.append([B("⏸ Zatrzymaj mu kopiowanie", callback_data=f"adm:stop:{uid}")])
    kb.append([B("✏️ Zmień nazwę", callback_data=f"adm:ren:{uid}")])
    if viewer in owner_ids(s) and d["role"] != "owner":
        kb.append([B("⭐ Daj rangę admina" if d["role"] == "user" else "Zabierz rangę admina",
                     callback_data=f"adm:role:{uid}")])
    kb += [[B("🔄 Odśwież", callback_data=f"adm:u:{uid}"), B("« Lista", callback_data="adm:users")]]
    return "\n".join(lines), KB(kb)


# ---------------- akcje ----------------

async def stop_user(s, uid: int, bot, by: str) -> bool:
    from . import session
    u = s.db.get_user(uid)
    if not u or not u["active"]:
        return False
    s.db.update_user(uid, active=0)
    try:
        await bot.send_message(uid, f"⏸ Administrator ({by}) zatrzymał Twoje kopiowanie. Włączysz je ponownie na "
                                    "pulpicie ▶️.")
    except Exception:  # noqa: BLE001
        pass
    await session.end(s, s.db.get_user(uid), bot, "zatrzymane przez admina")
    return True


def toggle_role(s, viewer: int, uid: int) -> str | None:
    """Tylko właściciel nadaje i zabiera rangę admina. Zwraca nową rangę albo None."""
    if viewer not in owner_ids(s) or uid in owner_ids(s):
        return None
    u = s.db.get_user(uid)
    if not u or not u["approved"]:
        return None
    new = "user" if u["role"] == "admin" else "admin"
    s.db.update_user(uid, role=new)
    return new


async def on_button(update: Update, ctx):
    s = S(ctx)
    q = update.callback_query
    viewer = update.effective_user.id
    if viewer not in admin_ids(s) or not getattr(s, "sol", None):
        return await q.answer("Tylko dla administratora", show_alert=True)
    p = q.data.split(":")
    try:
        if p[1] == "users":
            await q.answer("⏳")
            return await show(update, *await asyncio.wait_for(users_view(s), UI_TIMEOUT))
        uid = int(p[2])
        if p[1] == "stop":
            ok = await stop_user(s, uid, ctx.bot, display_name(s.db.get_user(viewer)))
            await q.answer("Zatrzymano" if ok else "Już stoi")
        elif p[1] == "role":
            new = toggle_role(s, viewer, uid)
            await q.answer({"admin": "Dano rangę admina ⭐", "user": "Zabrano rangę admina"}.get(new, "Tylko właściciel"),
                           show_alert=new is None)
            if new == "admin":
                try:
                    await ctx.bot.send_message(uid, "⭐ Dostałeś rangę administratora – w /admin widzisz podgląd "
                                                    "wszystkich, którzy handlują.")
                except Exception:  # noqa: BLE001
                    pass
        else:
            await q.answer()
        return await show(update, *await asyncio.wait_for(user_view(s, viewer, uid), UI_TIMEOUT))
    except Exception as e:  # noqa: BLE001
        log.exception("Panel admina")
        return await show(update, f"❌ {html.escape(str(e)[:200]) or 'przekroczony czas'}",
                          KB([[B("« Admin", callback_data="admin")]]))


REN = 60


async def ren_start(update: Update, ctx):
    s = S(ctx)
    q = update.callback_query
    if update.effective_user.id not in admin_ids(s):
        await q.answer("Tylko dla administratora", show_alert=True)
        return ConversationHandler.END
    uid = int(q.data.split(":")[2])
    target = s.db.get_user(uid)
    if not target:
        await q.answer("Nie ma takiej osoby", show_alert=True)
        return ConversationHandler.END
    await q.answer()
    ctx.user_data["ren_uid"] = uid
    await update.effective_chat.send_message(f"✏️ Nowa nazwa dla <b>{html.escape(display_name(target))}</b>?\n"
                                             "Napisz ją (maks. 32 znaki), „-” usuwa nazwę.\n/anuluj – przerwij",
                                             parse_mode=ParseMode.HTML)
    return REN


async def ren_text(update: Update, ctx):
    s = S(ctx)
    uid = ctx.user_data.pop("ren_uid", None)
    if uid is None:
        return ConversationHandler.END
    text = (update.message.text or "").strip()
    s.db.update_user(uid, nickname=None if text == "-" else clean_nickname(text))
    text_, kb = await user_view(s, update.effective_user.id, uid)
    await update.effective_chat.send_message("✅ Zapisano nazwę\n\n" + text_, parse_mode=ParseMode.HTML, reply_markup=kb,
                                             disable_web_page_preview=True)
    return ConversationHandler.END


async def ren_cancel(update: Update, ctx):
    ctx.user_data.pop("ren_uid", None)
    await update.message.reply_text("Anulowano.")
    return ConversationHandler.END


async def cmd_nazwa(update: Update, ctx):
    """/nazwa Twoja nazwa – ustawia własną nazwę widoczną w panelu admina."""
    s = S(ctx)
    name = clean_nickname(" ".join(ctx.args or []))
    if not s.db.get_user(update.effective_user.id):
        return
    s.db.update_user(update.effective_user.id, nickname=name)
    await update.message.reply_text(f"✅ Twoja nazwa: {name}" if name else "Usunięto nazwę. Ustaw: /nazwa Kacper")


async def cmd_czat(update: Update, ctx):
    """/czat tekst – wiadomość na czat grupowy w aplikacji (bez otwierania aplikacji)."""
    from ..bot import require_accepted
    from .api import chat_notify_others
    s = S(ctx)
    if not (u := await require_accepted(update, ctx)):
        return
    text = " ".join(ctx.args or []).strip()[:1000]
    if not text:
        last = s.db.chat_list(limit=8)
        lines = [f"<b>{html.escape(r['nickname'] or (('@' + r['username']) if r['username'] else str(r['tg_id'])))}</b>: "
                 f"{html.escape(r['text'][:200])}" for r in last] or ["Pusto – napisz pierwszy: /czat cześć"]
        return await update.message.reply_text("💬 <b>Czat grupowy</b> (ostatnie wiadomości)\n\n" + "\n".join(lines)
                                               + "\n\nNapisz: /czat treść albo otwórz 📱 aplikację → 💬 Czat",
                                               parse_mode=ParseMode.HTML)
    s.db.chat_add(u["tg_id"], text)
    await chat_notify_others(s, u, text)
    await update.message.reply_text("💬 Wysłano na czat grupowy")


def register(app: Application):
    app.add_handler(CommandHandler("czat", cmd_czat))
    text = filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE
    app.add_handler(ConversationHandler(entry_points=[CallbackQueryHandler(ren_start, pattern=r"^adm:ren:\d+$")],
                                        states={REN: [MessageHandler(text, ren_text)]},
                                        fallbacks=[CommandHandler("anuluj", ren_cancel)], allow_reentry=True,
                                        conversation_timeout=300))
    app.add_handler(CommandHandler("nazwa", cmd_nazwa))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^adm:(users|u:\d+|stop:\d+|role:\d+)$"))


# ---------- diagnostyka (do logów – ocena każdego konta bez dostępu do bazy) ----------
DIAG_KEYS = ("sol_buy_mode", "sol_pct", "sol_buy", "sol_max", "sol_min_buy", "sol_max_pos", "sol_day_limit",
             "sol_streak", "sol_sl", "sol_tp", "sol_trail", "sol_x2", "sol_time_exit", "sol_min_hold", "sol_min_lead",
             "sol_no_add", "sol_safe", "sol_slippage_bps", "sol_priority", "sol_turbo", "sol_autopilot", "sol_autocfg",
             "sol_smart", "sol_auto_rank", "sol_dev_exit", "sol_consensus", "sol_boost")


def diagnostics(s) -> list[dict]:
    """Stan każdego konta: wynik 1/3/7 dni, saldo, ustawienia, wynik na każdym traderze, powody pominięć."""
    from .api import ranking
    out = []
    now = now_ms()
    for u in s.db._q("SELECT u.* FROM users u JOIN sol_wallets w ON w.tg_id = u.tg_id WHERE u.approved = 1"):
        uid = u["tg_id"]
        paper = not s.sol.is_live(u)
        d = {"uid": uid, "name": display_name(u), "live": not paper, "active": bool(u["active"])}
        # wynik od poprawki realizmu ćwiczeń (23.11 10:25 UTC) – tylko tokeny kupione PO niej (bez fikcyjnych cen)
        fix = 1795429529000
        r = s.db._q("""SELECT COUNT(*) n, SUM(pnl > 0) w, COALESCE(SUM(pnl), 0) p, COALESCE(SUM(sol), 0) back
                       FROM sol_trades t WHERE tg_id = ? AND paper = ? AND side = 'sell' AND status = 'filled'
                       AND pnl IS NOT NULL AND ts >= ? AND NOT EXISTS (SELECT 1 FROM sol_trades b WHERE b.tg_id = t.tg_id
                       AND b.mint = t.mint AND b.paper = t.paper AND b.side = 'buy' AND b.status = 'filled' AND b.ts < ?)""",
                    (uid, int(paper), fix, fix))[0]
        b = s.db._q("""SELECT COUNT(*) n, COALESCE(SUM(sol), 0) spent, COUNT(DISTINCT mint) tokens FROM sol_trades
                       WHERE tg_id = ? AND paper = ? AND side = 'buy' AND status = 'filled' AND ts >= ?""",
                    (uid, int(paper), fix))[0]
        o = s.db._q("""SELECT COUNT(*) n, COALESCE(SUM(cost), 0) c FROM (SELECT mint,
                         SUM(CASE WHEN side = 'buy' THEN tokens ELSE -tokens END) left_tok,
                         SUM(CASE WHEN side = 'buy' THEN sol ELSE 0 END) cost, MIN(ts) first
                         FROM sol_trades WHERE tg_id = ? AND paper = ? AND status = 'filled' GROUP BY mint)
                       WHERE first >= ? AND left_tok > 1e-9""", (uid, int(paper), fix))[0]
        d["since_fix_open"] = {"positions": o["n"], "cost": round(o["c"], 4)}
        d["paper_calib"] = getattr(s.sol, "calib", None)
        d["since_fix"] = {"sells": r["n"], "wins": r["w"] or 0, "pnl": round(r["p"], 4), "buys": b["n"],
                          "spent": round(b["spent"], 4), "tokens": b["tokens"], "hours": round((now - fix) / 3600_000, 1)}
        for days in (1, 3, 7):
            r = s.db._q("""SELECT COALESCE(SUM(pnl), 0) p, COUNT(*) n, SUM(pnl > 0) w FROM sol_trades
                           WHERE tg_id = ? AND paper = ? AND side = 'sell' AND status = 'filled' AND pnl IS NOT NULL
                           AND ts >= ?""", (uid, int(paper), now - days * DAY_MS))[0]
            d[f"pnl{days}d"] = round(r["p"] or 0, 4)
            d[f"sells{days}d"] = r["n"]
            d[f"wins{days}d"] = r["w"] or 0
        eq = s.db.sol_equity_series(uid, paper, now - 7 * DAY_MS)
        d["equity"] = round(eq[-1][1], 4) if eq else None
        d["equity_7d_ago"] = round(eq[0][1], 4) if eq else None
        d["open_positions"] = s.sol.open_positions(uid, paper)
        # ćwiczenia: ile SOL dopisała podwójna sprzedaż (sprzedane więcej tokenów, niż kupione) – błąd do 19.11
        over = s.db._q("""SELECT SUM(CASE WHEN sold > bought AND sold > 0 THEN sol_out * (sold - bought) / sold ELSE 0 END) x
                          FROM (SELECT mint, SUM(CASE WHEN side = 'buy' THEN tokens ELSE 0 END) bought,
                                       SUM(CASE WHEN side = 'sell' THEN tokens ELSE 0 END) sold,
                                       SUM(CASE WHEN side = 'sell' THEN sol ELSE 0 END) sol_out
                                FROM sol_trades WHERE tg_id = ? AND paper = 1 AND status = 'filled' GROUP BY mint)""",
                       (uid,))[0]["x"]
        d["paper_oversold_sol"] = round(over or 0, 4)
        top = s.db._q("""SELECT t.mint, t.sol, t.tokens, t.pnl, t.info, t.ts, l.name FROM sol_trades t
                         LEFT JOIN leaders l ON l.id = t.leader_id WHERE t.tg_id = ? AND t.paper = ? AND t.side = 'sell'
                         AND t.status = 'filled' AND t.ts >= ? ORDER BY t.pnl DESC LIMIT 8""",
                      (uid, int(paper), now - 7 * DAY_MS))
        d["top_sells"] = []
        for r in top:
            b = s.db._q("""SELECT COUNT(*) n, SUM(sol) sol, SUM(tokens) tok, GROUP_CONCAT(DISTINCT substr(info, 1, 18)) i
                           FROM sol_trades WHERE tg_id = ? AND mint = ? AND side = 'buy' AND status = 'filled'""",
                        (uid, r["mint"]))[0]
            d["top_sells"].append({"mint": r["mint"], "sell_sol": round(r["sol"] or 0, 4), "sell_tok": r["tokens"],
                                   "pnl": round(r["pnl"] or 0, 4), "info": (r["info"] or "")[:30],
                                   "trader": (r["name"] or "")[:20], "buys": b["n"], "buy_sol": round(b["sol"] or 0, 4),
                                   "buy_tok": b["tok"], "buy_info": (b["i"] or "")[:60]})
        if not paper:
            pub, _ = s.sol.wallet(uid)
            d["wallet"] = pub  # publiczny adres – do analizy transakcji prosto z sieci
            lv = s.db._q("""SELECT side, COUNT(*) n, SUM(sol) sol FROM sol_trades WHERE tg_id = ? AND paper = 0
                            AND status = 'filled' GROUP BY side""", (uid,))
            d["live_summary"] = {r["side"]: {"n": r["n"], "sol": round(r["sol"] or 0, 4)} for r in lv}
            rows = s.db._q("""SELECT side, sig, sol, tokens, ts FROM sol_trades WHERE tg_id = ? AND paper = 0
                              AND status = 'filled' AND sig IS NOT NULL ORDER BY id DESC LIMIT 400""", (uid,))
            d["live_fills"] = [[r["side"][0], r["sig"], round(r["sol"] or 0, 6), r["tokens"]] for r in rows]
            d["slippage"] = {k: sorted(v)[len(v) // 2] if v else None for k, v in getattr(s.sol, "slips", {}).items()}
            d["live_errors"] = s.db._q("SELECT COUNT(*) n FROM sol_trades WHERE tg_id = ? AND paper = 0 AND status = 'error'",
                                       (uid,))[0]["n"]
        d["pnl_sum_all"] = round(s.db._q("SELECT COALESCE(SUM(pnl),0) p FROM sol_trades WHERE tg_id = ? AND paper = ? "
                                         "AND side = 'sell' AND status = 'filled'", (uid, int(paper)))[0]["p"], 4)
        d["paper_start"] = s.sol.paper_start(uid)
        reasons = s.db._q("""SELECT info, COUNT(*) n FROM sol_trades WHERE tg_id = ? AND status != 'filled' AND ts >= ?
                             GROUP BY substr(info, 1, 40) ORDER BY n DESC LIMIT 4""", (uid, now - 3 * DAY_MS))
        d["skips3d"] = [[(r["info"] or "")[:50], r["n"]] for r in reasons]
        d["settings"] = {k.replace("sol_", ""): u[k] for k in DIAG_KEYS if k in u.keys()}
        d["flags"] = {"accepted": u["accepted"], "approved": u["approved"], "active": u["active"],
                      "has_wallet": s.sol.has_wallet(uid), "paused_all": s.db.get_state("paused") == "1"}
        cp = s.db._q("""SELECT l.id, l.status, l.source, l.wallet IS NOT NULL w FROM follows f JOIN leaders l
                        ON l.id = f.leader_id WHERE f.tg_id = ? AND f.copy = 1""", (uid,))
        d["copy_rows"] = [[r["id"], r["status"], r["source"], bool(r["w"]),
                           any(x["tg_id"] == uid for x in s.db.active_followers(r["id"])),
                           r["id"] in {ld["id"] for ld in s.sol.leaders_for(
                               s.db.get_leader(r["id"])["wallet"] or "")}] for r in cp]
        tr = s.db._q("SELECT COUNT(*) n, MIN(ts) a, MAX(ts) b, SUM(status = 'filled') f FROM sol_trades WHERE tg_id = ?",
                     (uid,))[0]
        eqa = s.db._q("SELECT COUNT(*) n, MIN(ts) a FROM sol_equity WHERE tg_id = ?", (uid,))[0]
        d["history"] = {"trades": tr["n"], "filled": tr["f"] or 0, "first_h_ago": round((now - tr["a"]) / 3.6e6, 1) if tr["a"] else None,
                        "last_h_ago": round((now - tr["b"]) / 3.6e6, 1) if tr["b"] else None, "equity_points": eqa["n"],
                        "first_equity_h_ago": round((now - eqa["a"]) / 3.6e6, 1) if eqa["a"] else None,
                        "follows_h_ago": [round((now - r["created_at"]) / 3.6e6, 1) for r in s.db._q(
                            "SELECT created_at FROM follows WHERE tg_id = ? AND copy = 1", (uid,))]}
        d["watched"] = sum(1 for r in cp if (s.db.get_leader(r["id"])["wallet"] or "") in s.sol.watched_wallets())
        rows = [r for r in ranking(s, uid, paper) if r["status"] == "copy"]
        d["copied"] = len(rows)
        def idle_h(lid):
            if not lid:
                return None
            x = s.db._q("SELECT MAX(ts) t FROM sol_trades WHERE tg_id = ? AND status = 'filled'", (-int(lid),))[0]["t"]
            return round((now - x) / 3_600_000, 1) if x else None
        d["traders"] = sorted(([(r["name"] or "?")[:28], round(r["pnl_7d"], 4), r["sells"], r["copies"], idle_h(r["lid"])]
                               for r in rows), key=lambda x: x[1])
        out.append(d)
    return out


async def diagnostics_job(ctx):
    s = ctx.application.bot_data["svc"]
    if not getattr(s, "sol", None):
        return
    from .parser import SOL_MINT, USDC_MINT
    if getattr(s.sol, "raptor", None):  # czy druga droga wymiany działa z serwera
        try:
            q = await s.sol.raptor.quote(SOL_MINT, USDC_MINT, 10_000_000, 100)
            log.info("Raptor (druga droga wymiany): OK – 0,01 SOL = %s USDC", int(q["amountOut"]) / 1e6)
        except Exception as e:  # noqa: BLE001
            log.warning("Raptor (druga droga wymiany) niedostępny: %s", e)
    try:
        for d in diagnostics(s):
            log.info("DIAG %s", json.dumps(d, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        log.exception("Diagnostyka")
