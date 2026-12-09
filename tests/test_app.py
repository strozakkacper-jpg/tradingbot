"""Mini aplikacja (Telegram Mini App): API Solany, bezpieczniki, zwrot wkładu, rangi i podgląd admina."""
import asyncio
import hashlib
import hmac
import json
import sys
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).parent))
from test_private import FRIEND, OWNER, onboard, upd  # noqa: E402
from test_sol import TOKEN, WALLET, sol_setup, swap  # noqa: E402
from copybot.sol.parser import SOL_MINT  # noqa: E402

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from copybot.sol import admin as ADM  # noqa: E402
from copybot.sol import axiom as AX  # noqa: E402
from copybot.web import build_app  # noqa: E402

W2 = "Wa11et2222222222222222222222222222222222222"


def init_data(uid: int, token: str = "1:X") -> str:
    data = {"auth_date": str(int(time.time())), "user": json.dumps({"id": uid, "first_name": "X"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    data["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(data)


def ready(tmp_path):
    s, ctx, sent = sol_setup(tmp_path)
    onboard(s, ctx, OWNER)
    onboard(s, ctx, FRIEND)
    s.db.update_user(FRIEND, approved=1, accepted=1)
    return s, ctx, sent


def run(s, steps):
    """Uruchamia serwer panelu i podaje funkcji `steps` klienta (get/post jako dany użytkownik)."""
    async def go():
        client = TestClient(TestServer(build_app(s)))
        await client.start_server()

        async def call(uid, path, body=None):
            h = {"X-Init-Data": init_data(uid)} if uid else {}
            r = await (client.post(path, json=body, headers=h) if body is not None else client.get(path, headers=h))
            return r.status, await r.json()
        try:
            await steps(call)
        finally:
            await client.close()
    asyncio.run(go())


def test_app_page_and_auth(tmp_path):
    s, _, _ = ready(tmp_path)

    async def steps(call):
        st, j = await call(None, "/api/sol/state")
        assert st == 401
        st, j = await call(OWNER, "/api/sol/state")
        assert st == 200 and j["user"]["admin"] and j["total"] == 5.0 and j["help"] and not j["active"]
    run(s, steps)


def test_app_full_flow(tmp_path):
    s, _, sent = ready(tmp_path)

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/action", {"action": "toggle"})
        assert st == 400 and "Najpierw dodaj" in j["error"]
        st, j = await call(OWNER, "/api/sol/action", {"action": "add_wallets", "text": f"{WALLET} Kowal\n{W2} Wieloryb"})
        assert st == 200 and len(j["ids"]) == 2
        lid = j["ids"][0]
        st, j = await call(OWNER, "/api/sol/action", {"action": "amount", "lid": lid, "pct": 25})
        assert st == 200 and s.db.follow_row(OWNER, lid)["sol_pct"] == 25
        st, j = await call(OWNER, "/api/sol/action", {"action": "settings", "field": "sol_live", "value": 1})
        assert st == 400  # spoza listy – nie da się przełączyć na prawdziwe pieniądze bokiem
        st, j = await call(OWNER, "/api/sol/action", {"action": "settings", "field": "sol_slippage_bps", "value": 1})
        assert st == 400
        st, j = await call(OWNER, "/api/sol/action", {"action": "mode", "live": True})
        assert st == 400 and not s.db.get_user(OWNER)["sol_live"]  # bez potwierdzenia
        st, j = await call(OWNER, "/api/sol/action", {"action": "toggle"})
        assert st == 200 and s.db.get_user(OWNER)["active"] == 1
        await s.sol.on_swap(WALLET, swap("buy", 0.1), time.monotonic())  # trader kupił za 1 SOL → my za 25%
        assert s.sol.paper(OWNER)[TOKEN] == 250_000_000
        st, j = await call(OWNER, "/api/sol/state")
        assert j["active"] and len(j["wallets"]) == 2 and j["feed"][0]["symbol"] == "MEME" and len(j["positions"]) == 1
        assert j["wallets"][0]["own"]["pct"] == 25
        st, j = await call(OWNER, f"/api/sol/wallet/{lid}")
        assert st == 200 and j["status"] == "copy" and j["mine"]["buy"]["n"] == 1 and j["stats"]
        st, j = await call(OWNER, f"/api/sol/token/{TOKEN}")
        assert st == 200 and j["risk"]["level"].startswith("🟢") and j["mine"]["tokens"] == 250
        st, j = await call(OWNER, "/api/sol/action", {"action": "sell", "mint": TOKEN, "pct": 100})
        assert st == 200 and "Sprzedano" in j["msg"] and TOKEN not in s.sol.paper(OWNER)
        st, j = await call(OWNER, "/api/sol/action", {"action": "buy", "mint": TOKEN, "sol": 0.1})
        assert st == 200 and "Kupiono" in j["msg"]
        st, j = await call(OWNER, "/api/sol/trending")
        assert j["items"][0]["symbol"] == "MEME"
        st, j = await call(OWNER, "/api/sol/report")
        assert "Raport sesji" in j["html"]
        st, j = await call(OWNER, "/api/sol/action", {"action": "follow", "lid": lid, "mode": "remove"})
        assert st == 200 and lid not in s.db.follows_of(OWNER)
    run(s, steps)


def test_safety_filter_and_day_limit(tmp_path):
    s, _, sent = ready(tmp_path)
    lid = s.db.create_leader("K", "sol", OWNER, "active", wallet=WALLET)
    s.db.follow(OWNER, lid, True)
    s.sol.wallet(OWNER)
    s.db.update_user(OWNER, active=1, sol_safe=1)
    good = s.sol.jup.token_full

    async def risky(mint):
        d = await good(mint)
        d["audit"] = {"mintAuthorityDisabled": True, "freezeAuthorityDisabled": False, "topHoldersPercentage": 70}
        return d
    s.sol.jup.token_full = risky
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1), time.monotonic()))
    assert res["skipped"] == 1 and any("🛡 pułapka" in t and "zamrozić" in t for _, t in sent)
    s.sol.jup.token_full = good
    asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "s2"), time.monotonic()))
    assert TOKEN in s.sol.paper(OWNER)

    # dzienny limit straty: sprzedaż ze stratą 50% → następne zakupy pominięte
    s.sol.record(OWNER, None, None, "buy", "Other1111111111111111111111111111111111111", 0.1, 100, "filled", "ręcznie",
                 True)
    s.sol.record(OWNER, None, None, "sell", "Other1111111111111111111111111111111111111", 0.05, 100, "filled",
                 "ręcznie", True)
    assert abs(s.sol.day_pnl(OWNER, True) + 0.05) < 1e-9
    s.db.update_user(OWNER, sol_day_limit=0.02)
    sent.clear()
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "s4"), time.monotonic()))
    assert res["skipped"] == 1 and any("dzienny limit straty" in t for _, t in sent)


def test_x2_sells_half_once(tmp_path):
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    asyncio.run(AX.buy(s, s.db.get_user(OWNER), TOKEN, 0.5))
    s.db.update_user(OWNER, sol_x2=1)
    s.sol.jup.token_usd = 0.25  # ×2,5
    jctx = SimpleNamespace(application=ctx.application, bot=AsyncMock())
    asyncio.run(AX.tpsl_job(jctx))
    assert s.sol.paper(OWNER)[TOKEN] == 250_000_000 and any("ZWROT WKŁADU" in t for _, t in sent)
    asyncio.run(AX.tpsl_job(jctx))
    assert s.sol.paper(OWNER)[TOKEN] == 250_000_000  # drugi raz nie sprzedaje


def test_admin_overview_and_roles(tmp_path):
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(FRIEND)
    lid = s.db.create_leader("K", "sol", FRIEND, "active", wallet=WALLET)
    s.db.follow(FRIEND, lid, True)
    s.db.update_user(FRIEND, active=1)
    asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1), time.monotonic()))

    async def steps(call):
        st, j = await call(FRIEND, "/api/sol/admin/users")
        assert st == 400  # zwykły użytkownik nie widzi innych
        st, j = await call(OWNER, "/api/sol/admin/users")
        friend = next(x for x in j["users"] if x["id"] == FRIEND)
        assert j["owner"] and friend["active"] and friend["trades24"] == 1 and friend["positions"] == 1
        st, j = await call(OWNER, f"/api/sol/admin/user/{FRIEND}")
        assert j["history"][0]["symbol"] == "MEME" and j["positions_list"][0]["symbol"] == "MEME"
        st, j = await call(OWNER, "/api/sol/action", {"action": "admin_role", "uid": FRIEND})
        assert st == 200 and s.db.get_user(FRIEND)["role"] == "admin"
        st, j = await call(FRIEND, "/api/sol/admin/users")
        assert st == 200  # teraz jest adminem
        st, j = await call(FRIEND, "/api/sol/action", {"action": "admin_role", "uid": OWNER})
        assert st == 400  # admin nie nadaje rang – tylko właściciel
        st, j = await call(FRIEND, "/api/sol/action", {"action": "admin_stop", "uid": FRIEND})
        assert st == 200 and not s.db.get_user(FRIEND)["active"]
    run(s, steps)

    # w bocie: lista i podgląd
    u = upd(OWNER, data="adm:users")
    asyncio.run(ADM.on_button(u, ctx))
    assert "Kto handluje" in u.callback_query.edit_message_text.call_args.args[0]
    u = upd(OWNER, data=f"adm:u:{FRIEND}")
    asyncio.run(ADM.on_button(u, ctx))
    text = u.callback_query.edit_message_text.call_args.args[0]
    assert "⭐ admin" in text and "MEME" in text
    u = upd(FRIEND + 1, data="adm:users")
    asyncio.run(ADM.on_button(u, ctx))
    u.callback_query.answer.assert_called()


AXIOM = json.dumps([
    {"trackedWalletAddress": WALLET, "name": "mils", "emoji": "👻", "alertsOnToast": True, "groups": ["Main"]},
    {"trackedWalletAddress": W2, "name": "Cupsey", "emoji": "🐐", "alertsOnToast": False, "groups": ["Main"]},
])


def test_axiom_import_switch_and_priority(tmp_path):
    from copybot.sol.importer import parse_wallets
    # ucięty eksport (za długie wklejenie) – bierzemy to, co się da
    cut = AXIOM[:AXIOM.index("Cupsey") + 12]
    assert [w for w, *_ in parse_wallets(cut)] == [WALLET, W2] and parse_wallets(cut)[0][3] is True
    s, _, sent = ready(tmp_path)

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/action", {"action": "import", "text": AXIOM})
        assert st == 200 and j["count"] == 2
        st, j = await call(OWNER, "/api/sol/saved")
        assert [i["name"] for i in j["items"]] == ["mils", "Cupsey"] and j["items"][0]["priority"]
        assert all(i["status"] is None for i in j["items"])  # import niczego nie włącza
        assert s.sol.watched_wallets() == set()  # i nie nasłuchuje (oszczędza limit RPC)
        st, j = await call(OWNER, "/api/sol/action", {"action": "switch", "wallet": W2, "on": True})
        assert st == 200 and s.sol.watched_wallets() == {W2}
        lead = next(ld for ld in s.db.leaders("active") if ld["wallet"] == W2)
        assert lead["name"] == "🐐 Cupsey"
        st, j = await call(OWNER, "/api/sol/action", {"action": "priority", "wallet": W2, "on": True})
        st, j = await call(OWNER, "/api/sol/saved")
        assert j["items"][0]["status"] == "copy" and j["items"][0]["priority"]  # ⭐ + włączony = na samej górze
        st, j = await call(OWNER, "/api/sol/state")
        assert j["wallets"][0]["priority"]
        st, j = await call(OWNER, "/api/sol/action", {"action": "switch", "wallet": W2, "on": False})
        st, j = await call(OWNER, "/api/sol/saved")
        assert len(j["items"]) == 2 and all(i["status"] is None for i in j["items"])  # wyłączony zostaje na liście
        # ręcznie dodany i wyłączony też nie znika
        st, j = await call(OWNER, "/api/sol/action", {"action": "add_wallets", "text": "Wa11et3333333333333333333333333333333333333 Nowy"})
        st, j = await call(OWNER, "/api/sol/action", {"action": "switch", "wallet": "Wa11et3333333333333333333333333333333333333", "on": False})
        st, j = await call(OWNER, "/api/sol/saved")
        assert any(i["name"] == "Nowy" and i["status"] is None for i in j["items"])
    run(s, steps)


def test_copy_limit(tmp_path):
    from copybot.sol import api
    s, _, _ = ready(tmp_path)
    s.db.save_wallets(OWNER, [(f"Wa11et{i:037d}", None, None) for i in range(3)], "t")
    api.MAX_COPIED, old = 2, api.MAX_COPIED
    try:
        for it in api.saved_list(s, OWNER)[:2]:
            api.switch(s, OWNER, it["wallet"], True)
        try:
            api.switch(s, OWNER, api.saved_list(s, OWNER)[2]["wallet"], True)
            raise AssertionError("limit nie zadziałał")
        except api.ApiError as e:
            assert "maks. 2" in str(e)
    finally:
        api.MAX_COPIED = old


def test_bot_import_file_and_toggle(tmp_path):
    s, ctx, _ = ready(tmp_path)
    u = upd(OWNER, text=AXIOM)
    asyncio.run(AX.on_paste(u, ctx))
    assert "Zapisano 2 portfeli" in u.effective_chat.send_message.call_args.args[0]
    u = upd(OWNER, data="sv:p:0")
    asyncio.run(AX.on_saved_button(u, ctx))
    text = u.callback_query.edit_message_text.call_args.args[0]
    assert "⭐👻 mils" in text and "Cupsey" in text
    asyncio.run(AX.on_saved_button(upd(OWNER, data=f"sv:t:{WALLET}"), ctx))
    assert s.sol.watched_wallets() == {WALLET}
    asyncio.run(AX.on_saved_button(upd(OWNER, data=f"sv:s:{W2}"), ctx))
    from copybot.sol.api import saved_list
    assert [i["wallet"] for i in saved_list(s, OWNER) if i["priority"]] == [WALLET, W2]


def test_admin_pause_stops_solana_copies(tmp_path):
    s, _, _ = ready(tmp_path)
    lid = s.db.create_leader("K", "sol", OWNER, "active", wallet=WALLET)
    s.db.follow(OWNER, lid, True)
    s.sol.wallet(OWNER)
    s.db.update_user(OWNER, active=1)

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/action", {"action": "admin_pause", "on": True})
        assert st == 200
        res = await s.sol.on_swap(WALLET, swap("buy", 0.1), time.monotonic())
        assert not res.get("filled") and TOKEN not in s.sol.paper(OWNER)
        st, j = await call(OWNER, "/api/sol/action", {"action": "admin_pause", "on": False})
        await s.sol.on_swap(WALLET, swap("buy", 0.1, "s2"), time.monotonic())
        assert TOKEN in s.sol.paper(OWNER)
        st, j = await call(OWNER, "/api/sol/admin/users")
        assert j["totals"]["trades24"] == 1 and j["feed"][0]["symbol"] == "MEME" and j["leaders"][0]["copiers"] == 1
        assert "watcher" in j and j["totals"]["copying"] == 1
        st, j = await call(OWNER, "/api/sol/state")
        assert "watcher" in j and j["last_leader_move"]
    run(s, steps)


def test_reference_uses_trader_price_without_jupiter(tmp_path):
    """Portfel wzorcowy liczy po cenie tradera – nie zużywa limitu Jupitera."""
    s, _, _ = ready(tmp_path)
    lid = s.db.create_leader("K", "sol", OWNER, "active", wallet=WALLET)
    s.db.follow(OWNER, lid, False)
    before = s.sol.jup.calls
    asyncio.run(s.sol._reference(s.db.get_leader(lid), swap("buy", 0.1)))  # trader: 1 SOL → 1000 jednostek
    from copybot.db import ref_id
    bal = s.sol.paper(ref_id(lid))
    assert s.sol.jup.calls == before and bal[TOKEN] == 500  # 10% z 5 SOL = 0,5 SOL → 500 jednostek
    asyncio.run(s.sol._reference(s.db.get_leader(lid), swap("sell", 1.0, "s2")))
    assert TOKEN not in s.sol.paper(ref_id(lid)) and s.sol.jup.calls == before


def test_notify_retries_network_errors():
    from telegram.error import NetworkError
    from copybot.bot import make_notify
    bot = AsyncMock()
    bot.send_message.side_effect = [NetworkError("x"), None]
    app = SimpleNamespace(bot=bot, bot_data={})

    async def go():
        import copybot.bot as BM
        real = BM.asyncio.sleep
        BM.asyncio.sleep = AsyncMock()
        try:
            await (await make_notify(app))(1, "hej")
        finally:
            BM.asyncio.sleep = real
    asyncio.run(go())
    assert bot.send_message.call_count == 2


def _two_leaders(s):
    a = s.db.create_leader("A", "sol", OWNER, "active", wallet=WALLET)
    b = s.db.create_leader("B", "sol", OWNER, "active", wallet=W2)
    for lid in (a, b):
        s.db.follow(OWNER, lid, True)
    s.sol.wallet(OWNER)
    s.db.update_user(OWNER, active=1)
    return a, b


def test_sell_only_tokens_bought_for_that_trader(tmp_path):
    """Dwóch traderów kupiło ten sam token – sprzedaż jednego nie zrzuca pozycji kupionej za drugim."""
    s, _, _ = ready(tmp_path)
    _two_leaders(s)
    from dataclasses import replace
    sw_b = replace(swap("buy", 0.1, "b1"), wallet=W2)
    asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "a1"), time.monotonic()))
    asyncio.run(s.sol.on_swap(W2, sw_b, time.monotonic()))
    assert s.sol.paper(OWNER)[TOKEN] == 100_000_000  # 2 × 0,05 SOL
    asyncio.run(s.sol.on_swap(WALLET, swap("sell", 1.0, "a2"), time.monotonic()))  # A sprzedaje wszystko
    assert s.sol.paper(OWNER)[TOKEN] == 50_000_000  # część kupiona za B zostaje
    # ręczny zakup też nie jest sprzedawany przez tradera
    asyncio.run(AX.buy(s, s.db.get_user(OWNER), TOKEN, 0.05))
    sw_b2 = replace(swap("sell", 1.0, "b2"), wallet=W2)
    asyncio.run(s.sol.on_swap(W2, sw_b2, time.monotonic()))
    assert s.sol.paper(OWNER)[TOKEN] == 50_000_000


def test_filters_no_add_small_buys_and_flippers(tmp_path):
    s, _, sent = ready(tmp_path)
    a, _ = _two_leaders(s)
    s.db.update_user(OWNER, sol_no_add=1)
    asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "x1"), time.monotonic()))
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "x2"), time.monotonic()))
    assert res["skipped"] == 1 and any("nie dokupuję" in t for _, t in sent)
    s.db.update_user(OWNER, sol_no_add=0, sol_min_lead=2)  # trader kupuje za 1 SOL < 2 SOL
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "x3"), time.monotonic()))
    assert res["skipped"] == 1 and any("mały zakup tradera" in t for _, t in sent)
    # flipper: 5 pozycji zamkniętych po 3 s w portfelu wzorcowym
    from copybot.db import ref_id
    for i in range(5):
        s.db._q("INSERT INTO sol_trades (tg_id, leader_id, side, mint, sol, tokens, status, paper, ts) VALUES "
                "(?, ?, 'buy', ?, 1, 100, 'filled', 1, ?)", (ref_id(a), a, f"M{i}", 1000 * i * 10))
        s.db._q("INSERT INTO sol_trades (tg_id, leader_id, side, mint, sol, tokens, status, paper, ts) VALUES "
                "(?, ?, 'sell', ?, 1, 100, 'filled', 1, ?)", (ref_id(a), a, f"M{i}", 1000 * i * 10 + 3000))
    assert s.sol.hold_stats(a)["median_s"] == 3 and s.sol.hold_stats(a)["n"] == 5
    s.db.update_user(OWNER, sol_min_lead=0, sol_min_hold=10)
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "x4"), time.monotonic()))
    assert res["skipped"] == 1 and any("flipper" in t for _, t in sent)


def test_demo_fallback_at_trader_price_when_no_route(tmp_path):
    from copybot.sol.chain import ChainError
    s, _, sent = ready(tmp_path)
    _two_leaders(s)

    async def no_route(*a, **kw):
        raise ChainError("Jupiter: Could not find any route")
    s.sol.jup.quote = no_route
    import dataclasses
    PUMP = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgpump"
    # zwykły token bez trasy – na ćwiczeniach też pomijamy (na prawdziwych SOL nie dałoby się go kupić)
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1), time.monotonic()))
    assert res.get("skipped") == 1 and TOKEN not in s.sol.paper(OWNER)
    # token z Pump.fun bez trasy, a PumpPortal nie działa – na prawdziwych SOL nie da się kupić, więc i tu pomijamy
    res = asyncio.run(s.sol.on_swap(WALLET, dataclasses.replace(swap("buy", 0.1, "pX"), mint=PUMP), time.monotonic()))
    assert res.get("skipped") == 1 and PUMP not in s.sol.paper(OWNER)
    # nawet gdy PumpPortal działa – ćwiczenia NIGDY po cenie tradera (jego cena jest dla kopii nieosiągalna)
    s.sol._pump_ok = time.time()
    res = asyncio.run(s.sol.on_swap(WALLET, dataclasses.replace(swap("buy", 0.1, "p0"), mint=PUMP), time.monotonic()))
    assert res.get("skipped") == 1 and PUMP not in s.sol.paper(OWNER)
    s.db.update_user(OWNER, sol_live=1)  # na prawdziwych SOL bez trasy – pomijamy
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "s2"), time.monotonic()))
    assert res.get("skipped") == 1 or res.get("error") == 1


def test_session_report_counts_tokens_bought_before_session(tmp_path):
    from copybot.sol import session
    s, ctx, _ = ready(tmp_path)
    _two_leaders(s)
    asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "p1"), time.monotonic()))  # przed sesją
    asyncio.run(session.start(s, s.db.get_user(OWNER)))
    s.sol.jup.token_usd = 0.2
    asyncio.run(s.sol.on_swap(WALLET, swap("sell", 1.0, "p2"), time.monotonic()))
    rep = asyncio.run(session.build(s, s.db.get_user(OWNER)))
    assert "Sprzedane tokeny: 1" in rep and "z zyskiem 1" in rep


def test_import_axiom_wallet_and_restore(tmp_path):
    from solders.keypair import Keypair
    from copybot.sol import ui as SU
    s, ctx, _ = ready(tmp_path)
    s.sol.wallet(OWNER)
    bot_pub = s.sol.wallet(OWNER)[0]
    kp = Keypair()
    # formaty: base58 (Axiom/Phantom) i lista 64 liczb (solana-keygen)
    assert str(s.sol.parse_secret(str(kp)).pubkey()) == str(kp.pubkey())
    assert str(s.sol.parse_secret(json.dumps(list(bytes(kp)))).pubkey()) == str(kp.pubkey())

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/action", {"action": "import_wallet", "secret": "zły klucz"})
        assert st == 400 and "klucz prywatny" in j["error"]
        st, j = await call(OWNER, "/api/sol/action", {"action": "import_wallet", "secret": str(kp)})
        assert st == 200 and j["confirm_needed"] and j["address"] == str(kp.pubkey())
        assert s.sol.wallet(OWNER)[0] == bot_pub  # bez potwierdzenia nic się nie zmienia
        st, j = await call(OWNER, "/api/sol/action", {"action": "import_wallet", "secret": str(kp),
                                                      "address": str(kp.pubkey()), "confirm": True})
        assert st == 200 and s.sol.wallet(OWNER)[0] == str(kp.pubkey())
        st, j = await call(OWNER, "/api/sol/deposit")
        assert j["source"] == "axiom" and j["previous"]["pubkey"] == bot_pub
        st, j = await call(OWNER, "/api/sol/action", {"action": "restore_wallet"})
        assert st == 200 and s.sol.wallet(OWNER)[0] == bot_pub
    run(s, steps)

    # w bocie: wiadomość z kluczem jest usuwana, potem potwierdzenie
    async def chat():
        assert await SU.imp_start(upd(OWNER, data="sx:imp"), ctx) == SU.IMP
        u = upd(OWNER, text=str(kp))
        await SU.imp_text(u, ctx)
        u.message.delete.assert_called()
        await SU.on_sol_button(upd(OWNER, data="sx:impok"), ctx)
    asyncio.run(chat())
    assert s.sol.wallet(OWNER)[0] == str(kp.pubkey())


def test_live_no_route_uses_pumpportal(tmp_path):
    from copybot.sol.chain import ChainError
    from copybot.sol.engine import Fill
    s, _, _ = ready(tmp_path)
    s.sol.wallet(OWNER)
    s.db.update_user(OWNER, sol_live=1, sol_priority=300_000)

    async def no_route(*a, **kw):
        raise ChainError("Jupiter: Could not find any route")
    s.sol.jup.quote = no_route
    calls = {}

    async def fake_pump(u, side, mint, amount_raw, t0, t_recv, decimals):
        calls["args"] = (side, amount_raw, s.sol.priority(u))
        return Fill(amount_raw / 1e9, 1.0, "sig", 5, 1.0, note="przez Pump.fun")
    s.sol.pump = object()
    s.sol._live_pumpportal = fake_pump
    fill = asyncio.run(s.sol.execute(s.db.get_user(OWNER), "buy", TOKEN, 50_000_000, decimals=6))
    assert fill.note == "przez Pump.fun" and calls["args"] == ("buy", 50_000_000, 300_000)


def test_demo_start_real_costs_and_auto_settings(tmp_path):
    from copybot.sol.api import recommended
    from copybot.sol.engine import ATA_RENT
    s, _, _ = ready(tmp_path)
    s.sol.wallet(OWNER)

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/action", {"action": "settings", "field": "sol_paper_start", "value": 0.6})
        st, j = await call(OWNER, "/api/sol/action", {"action": "reset_demo"})
        assert st == 200 and s.sol.paper(OWNER)[SOL_MINT] == 600_000_000
        st, j = await call(OWNER, "/api/sol/state")
        assert j["demo_start"] == 0.6 and abs(j["result"]) < 1e-9
        safety = {k: s.db.get_user(OWNER)[k] for k in ("sol_safe", "sol_min_buy", "sol_max_pos", "sol_streak",
                                                           "sol_max", "sol_day_limit")}
        st, j = await call(OWNER, "/api/sol/action", {"action": "auto_settings"})
        u = s.db.get_user(OWNER)
        assert st == 200 and u["sol_buy_mode"] == "pct" and u["sol_pct"] == 4.7 and u["sol_trail"] == 40
        # 🛡 bezpieczniki zostają dokładnie takie, jakie były
        assert {k: u[k] for k in safety} == safety
        assert u["sol_autocfg"] == 1 and j["text"].startswith("Saldo 0.600 SOL") and "🛡 Bezpieczniki bez zmian" in j["text"]
    run(s, steps)
    # depozyt za konto tokena: pobrany przy pierwszym zakupie, wraca po sprzedaży całości
    asyncio.run(AX.buy(s, s.db.get_user(OWNER), TOKEN, 0.047))
    after_buy = s.sol.paper(OWNER)[SOL_MINT]
    assert after_buy == 600_000_000 - 47_000_000 - s.sol.paper_fee(s.db.get_user(OWNER)) - ATA_RENT
    asyncio.run(s.sol.sell_manual(s.db.get_user(OWNER), TOKEN, 100))
    assert s.sol.paper(OWNER)[SOL_MINT] > after_buy + 47_000_000  # depozyt wrócił
    r = recommended(0.6, typical_buy=2.0, live=True)
    assert r["sol_pct"] == 1.8 and r["sol_day_limit"] == 0.15 and r["sol_priority"] == 200_000 and r["sol_turbo"] == 1
    assert recommended(50, 2.0)["sol_max_pos"] == 15 and recommended(0.15)["sol_min_buy"] <= 0.15 * 0.06


def test_research_scoring_and_list_tools(tmp_path):
    from copybot.sol import api
    from copybot.sol.parser import Swap
    from copybot.sol.research import label, summarize
    now = time.time()

    def sw(side, mint, sol, raw, frac=1.0):
        return Swap("x", WALLET, side, mint, raw, 6, "SOL", sol, frac, 0)
    good = summarize(WALLET, [(now - 900, sw("buy", "A", 1, 100)), (now - 600, sw("sell", "A", 1.5, 100)),
                              (now - 500, sw("buy", "B", 1, 100)), (now - 200, sw("sell", "B", 1.2, 100)),
                              (now - 150, sw("buy", "C", 1, 100)), (now - 100, sw("sell", "C", 0.9, 100))], 3)
    assert good["closed"] == 3 and abs(good["pnl"] - 0.6) < 1e-9 and label(good) == "🏆 dobry"
    flip = summarize(W2, [(now - 10, sw("buy", "A", 1, 100)), (now - 5, sw("sell", "A", 1.1, 100))], 3)
    assert label(flip) == "⚡ flipper" and flip["score"] < good["score"]
    s, _, _ = ready(tmp_path)
    s.db.save_wallets(OWNER, [(WALLET, "Dobry", None), (W2, "Flip", None),
                              ("Wa11et3333333333333333333333333333333333333", "Śpioch", None)], "t")
    s.db.set_research(WALLET, good)
    s.db.set_research(W2, flip)
    s.db.set_research("Wa11et3333333333333333333333333333333333333", summarize("x", [], 3))
    items = api.saved_list(s, OWNER)
    assert items[0]["name"] == "Dobry" and items[0]["label"] == "🏆 dobry"
    assert api.enable_best(s, OWNER) == ["Dobry"] and s.sol.watched_wallets() == {WALLET}
    assert api.remove_inactive(s, OWNER) == 1  # śpioch usunięty, flipper (aktywny) zostaje
    assert [i["name"] for i in api.saved_list(s, OWNER)] == ["Dobry", "Flip"]


def test_clear_notifications_with_pnl_buttons_and_preference(tmp_path):
    s, ctx, _ = ready(tmp_path)
    got = []

    async def rich_notify(uid, text, html=False, buttons=None):
        got.append((uid, text, html, buttons))
    s.sol.notify = rich_notify
    lid = s.db.create_leader("Kowal", "sol", OWNER, "active", wallet=WALLET)
    s.db.follow(OWNER, lid, True)
    s.sol.wallet(OWNER)
    s.db.update_user(OWNER, active=1)
    asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1), time.monotonic()))
    uid, text, is_html, buttons = got[-1]
    assert is_html and "🟢 <b>KUPNO · MEME</b>" in text and "👤 Kowal kupił za 1 SOL" in text
    assert buttons[0][0] == ("📊 Token", f"tkn:{TOKEN}") and buttons[0][1][1] == f"tsn:100:{TOKEN}"
    s.sol.jup.token_usd = 0.2  # cena ×2
    asyncio.run(s.sol.on_swap(WALLET, swap("sell", 1.0, "s2"), time.monotonic()))
    text = got[-1][1]
    assert "🔴 <b>SPRZEDAŻ · MEME</b>" in text and "💰 <b>Zysk +" in text
    assert s.sol.history(OWNER)[0]["pnl"] > 0  # wynik zapisany w historii
    # tylko wyniki: kupna nie przychodzą, sprzedaże tak
    s.db.update_user(OWNER, sol_notify="sells")
    n = len(got)
    asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "b3"), time.monotonic()))
    assert len(got) == n
    asyncio.run(s.sol.on_swap(WALLET, swap("sell", 1.0, "s4"), time.monotonic()))
    assert len(got) == n + 1 and "SPRZEDAŻ" in got[-1][1]

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/state")
        assert j["today"]["buys"] == 2 and j["today"]["sells"] == 2 and j["today"]["wins"] >= 1
        assert any(f["pnl"] is not None for f in j["feed"])
        st, j = await call(OWNER, "/api/sol/action", {"action": "settings", "field": "sol_notify", "value": "zle"})
        assert st == 400
    run(s, steps)
    # przycisk 📊 Token pod powiadomieniem wysyła NOWĄ wiadomość (powiadomienie zostaje)
    u = upd(OWNER, data=f"tkn:{TOKEN}")
    asyncio.run(AX.on_button(u, ctx))
    assert "MEME" in u.effective_chat.send_message.call_args.args[0]
    u.callback_query.edit_message_text.assert_not_called()


def test_consensus_boost_trailing_and_auto_rank(tmp_path):
    from dataclasses import replace
    from copybot.sol import api
    from copybot.sol.research import summarize
    s, ctx, sent = ready(tmp_path)
    a, b = _two_leaders(s)
    sw_b = lambda side, sig: replace(swap(side, 0.1, sig), wallet=W2)  # noqa: E731
    # tylko przy potwierdzeniu 2 traderów
    s.db.update_user(OWNER, sol_consensus=2)
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "c1"), time.monotonic()))
    assert res["skipped"] == 1 and any("czekam na potwierdzenie" in t for _, t in sent)
    res = asyncio.run(s.sol.on_swap(W2, sw_b("buy", "c2"), time.monotonic()))
    assert res["filled"] == 1 and "sygnał zbiorowy" in s.sol.history(OWNER)[0]["info"]
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "c3"), time.monotonic()))  # 3. zakup – już kupione
    assert res["skipped"] == 1
    # zawsze kupuj, a przy potwierdzeniu dołóż do ×2
    s.sol.paper_reset(OWNER)
    s.sol._recent_buys.clear()
    s.db._q("DELETE FROM state WHERE key LIKE 'boost:%'")
    s.db.update_user(OWNER, sol_consensus=0, sol_boost=2, sol_no_add=1, sol_buy=0.05)
    asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "d1"), time.monotonic()))
    first = s.sol.paper(OWNER)[TOKEN]
    asyncio.run(s.sol.on_swap(W2, sw_b("buy", "d2"), time.monotonic()))  # potwierdzenie → dokładka mimo „nie dokupuj”
    assert s.sol.paper(OWNER)[TOKEN] == 2 * first
    # ruchomy stop: ×3, potem spadek o >30% od szczytu → sprzedaż całości
    s.db.update_user(OWNER, sol_trail=30, sol_x2=0)
    jctx = SimpleNamespace(application=ctx.application, bot=AsyncMock())
    s.sol.jup.token_usd = 0.3
    asyncio.run(AX.tpsl_job(jctx))
    assert TOKEN in s.sol.paper(OWNER)
    s.sol.jup.token_usd = 0.19
    asyncio.run(AX.tpsl_job(jctx))
    assert TOKEN not in s.sol.paper(OWNER) and any("RUCHOMY STOP" in t for _, t in sent)
    # automatyczna ocena: tracący trader wyłączony, najlepszy włączony
    s.db.save_wallets(OWNER, [(WALLET, "A", None), (W2, "B", None), ("Wa11et3333333333333333333333333333333333333", "C", None)], "t")
    now = time.time()
    from copybot.sol.parser import Swap as SW

    def x(side, mint, sol):
        return (now - 100, SW("x", "w", side, mint, 100, 6, "SOL", sol, 1.0, 0))
    good = summarize("C", [x("buy", "A", 1), (now - 30, x("sell", "A", 2)[1]), x("buy", "B", 1), (now - 20, x("sell", "B", 1.5)[1]),
                           x("buy", "C", 1), (now - 10, x("sell", "C", 1.2)[1])], 3)
    bad = summarize("A", [x("buy", "A", 1), (now - 30, x("sell", "A", 0.5)[1]), x("buy", "B", 1), (now - 20, x("sell", "B", 0.4)[1]),
                          x("buy", "C", 1), (now - 10, x("sell", "C", 0.6)[1])], 3)
    s.db.set_research("Wa11et3333333333333333333333333333333333333", good)
    s.db.set_research(WALLET, bad)
    s.db.set_research(W2, good)
    off, on = api.apply_rank(s, OWNER)
    assert off == ["A"] and on == ["C"] and s.sol.watched_wallets() == {W2, "Wa11et3333333333333333333333333333333333333"}


def test_sell_retry_and_friendly_errors(tmp_path):
    from copybot.sol.chain import ChainError
    from copybot.sol.engine import Fill, friendly_error
    s, _, _ = ready(tmp_path)
    s.sol.wallet(OWNER)
    s.db.update_user(OWNER, sol_live=1, sol_slippage_bps=1500)
    tries = []

    async def flaky(u, side, mint, amount, t_recv=None, decimals=None, fallback=None):
        tries.append(u["sol_slippage_bps"])
        if len(tries) < 3:
            raise ChainError("transakcja odrzucona przez sieć: {'InstructionError': [3, {'Custom': 6001}]}")
        return Fill(0.05, 1.0, "sig", 5, 1.0)

    async def bal(u, mint):
        return 1000
    s.sol.execute, s.sol.token_raw = flaky, bal
    import copybot.sol.engine as E
    real = E.asyncio.sleep
    E.asyncio.sleep = AsyncMock()
    try:
        fill = asyncio.run(s.sol.sell_with_retry(s.db.get_user(OWNER), TOKEN, 1000))
    finally:
        E.asyncio.sleep = real
    assert fill.sig == "sig" and tries == [1500, 3000, 4900]  # tolerancja rośnie przy ponowieniach
    u = s.db.get_user(OWNER)
    assert "cena uciekła" in friendly_error(ChainError("{'InstructionError': [3, {'Custom': 6001}]}"), u)
    assert "przeszedł z Pump.fun" in friendly_error(ChainError("{'InstructionError': [3, {'Custom': 6005}]}"), u)
    assert "limit zapytań" in friendly_error(ChainError("Jupiter swap: {'code': 429}"), u)


def test_nicknames(tmp_path):
    s, ctx, _ = ready(tmp_path)

    async def steps(call):
        st, j = await call(FRIEND, "/api/sol/action", {"action": "nickname", "uid": OWNER, "name": "Szef"})
        assert st == 400  # zwykły użytkownik nie zmienia nazw innym
        st, j = await call(FRIEND, "/api/sol/action", {"action": "nickname", "name": "  Ziomek   z   bloku "})
        assert st == 200 and s.db.get_user(FRIEND)["nickname"] == "Ziomek z bloku"
        st, j = await call(OWNER, "/api/sol/action", {"action": "nickname", "uid": FRIEND, "name": "Kumpel"})
        assert st == 200
        st, j = await call(OWNER, "/api/sol/admin/users")
        assert any(x["name"] == "Kumpel" for x in j["users"])
    run(s, steps)
    # w bocie: admin zmienia nazwę przez przycisk, każdy sobie przez /nazwa
    async def chat():
        u = upd(OWNER, data=f"adm:ren:{FRIEND}")
        assert await ADM.ren_start(u, ctx) == ADM.REN
        await ADM.ren_text(upd(OWNER, text="Bratan"), ctx)
        ctx.args = ["Kacper"]
        await ADM.cmd_nazwa(upd(OWNER, text="/nazwa Kacper"), ctx)
    asyncio.run(chat())
    assert s.db.get_user(FRIEND)["nickname"] == "Bratan" and s.db.get_user(OWNER)["nickname"] == "Kacper"


def test_group_chat(tmp_path):
    from copybot.sol import api
    s, ctx, sent = ready(tmp_path)
    s.db.update_user(OWNER, nickname="Kacper")
    api._CHAT_PING.clear()

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/action", {"action": "chat_send", "text": "siema, patrzcie " + TOKEN})
        assert st == 200
        await asyncio.sleep(0.05)
        st, j = await call(OWNER, "/api/sol/action", {"action": "chat_send", "text": "spam"})
        assert st == 400  # za szybko
        st, j = await call(FRIEND, "/api/sol/chat")
        m = j["messages"][0]
        assert m["name"] == "Kacper" and m["role"] == "owner" and not m["mine"] and TOKEN in m["text"]
        st, j = await call(FRIEND, "/api/sol/action", {"action": "chat_send", "text": "<b>xd</b>"})
        st, j = await call(OWNER, f"/api/sol/chat?after={m['id']}")
        assert len(j["messages"]) == 1 and j["messages"][0]["text"] == "<b>xd</b>"  # tekst surowy, escapowany w UI
        st, j = await call(FRIEND, "/api/sol/action", {"action": "chat_delete", "id": m["id"]})
        assert st == 400  # cudzej nie usunie
        st, j = await call(OWNER, "/api/sol/action", {"action": "chat_delete", "id": m["id"]})
        st, j = await call(OWNER, "/api/sol/chat")
        assert [x["text"] for x in j["messages"]] == ["<b>xd</b>"]
        st, j = await call(OWNER, "/api/sol/state")
        assert j["chat_last_id"] >= 2
    run(s, steps)
    assert any(uid == FRIEND and "Kacper na czacie" in t for uid, t in sent)  # powiadomienie dla reszty

    async def chat_cmd():
        ctx.args = ["hej", "z", "telegrama"]
        await ADM.cmd_czat(upd(FRIEND, text="/czat hej z telegrama"), ctx)
    asyncio.run(chat_cmd())
    assert s.db.chat_list()[-1]["text"] == "hej z telegrama"


def test_turbo_jito_prequote_and_timings(tmp_path):
    from copybot.sol.engine import Fill  # noqa: F401
    s, _, _ = ready(tmp_path)
    lid = s.db.create_leader("K", "sol", OWNER, "active", wallet=WALLET)
    s.db.follow(OWNER, lid, True)
    s.sol.wallet(OWNER)
    s.db.update_user(OWNER, active=1, sol_turbo=1, sol_priority=200_000)
    quotes = []
    real_quote = s.sol.jup.quote

    async def q(*a, **kw):
        quotes.append(a)
        return await real_quote(*a, **kw)
    s.sol.jup.quote = q
    # ćwiczenia: turbo puszcza wycenę równolegle – jedna wycena, zakup działa
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1), time.monotonic()))
    assert res["filled"] == 1 and len(quotes) == 1
    # prawdziwe SOL: napiwek Jito w budowie transakcji i wysyłka także przez Jito
    s.db.update_user(OWNER, sol_live=1)
    calls = {}

    async def swap_tx(quote, kp, prio, jito_tip=None):
        calls["tip"] = jito_tip
        return b"tx"

    async def send_and_confirm(tx, timeout=45, also=None):
        calls["also"] = also
        return "sig", 0.8

    class FakeJito:
        async def send(self, b):
            return "sig"
    s.sol.jup.swap, s.sol.rpc.send_and_confirm, s.sol.jito = swap_tx, send_and_confirm, FakeJito()

    async def bal(pk):
        return 5 * 10 ** 9
    s.sol.rpc.balance = bal
    fill = asyncio.run(s.sol.execute(s.db.get_user(OWNER), "buy", TOKEN, 50_000_000, decimals=6))
    assert calls["tip"] == 200_000 and calls["also"] and fill.note == "⚡ turbo"
    assert s.sol.timings[-1]["turbo"] and s.sol.timings[-1]["confirm"] == 800


def test_ranking_table(tmp_path):
    s, _, _ = ready(tmp_path)
    a, b = _two_leaders(s)
    s.db.save_wallets(OWNER, [(WALLET, "A", "👻"), (W2, "B", None)], "t")
    asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "r1"), time.monotonic()))
    s.sol.jup.token_usd = 0.2
    asyncio.run(s.sol.on_swap(WALLET, swap("sell", 1.0, "r2"), time.monotonic()))

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/ranking")
        rows = {r["name"]: r for r in j["rows"]}
        assert st == 200 and rows["A"]["pnl_7d"] > 0 and rows["A"]["copies"] == 1 and rows["A"]["wins"] == 1
        assert rows["B"]["pnl_all"] == 0 and not j["live"]
    run(s, steps)


def test_live_events_and_gzip(tmp_path):
    s, _, _ = ready(tmp_path)
    lid = s.db.create_leader("K", "sol", OWNER, "active", wallet=WALLET)
    s.db.follow(OWNER, lid, True)
    s.sol.wallet(OWNER)
    s.db.update_user(OWNER, active=1)

    async def steps(call):
        st, snap = await call(OWNER, "/api/sol/live")
        assert st == 200 and "v" in snap

        async def later():
            await asyncio.sleep(0.2)
            await s.sol.on_swap(WALLET, swap("buy", 0.1), time.monotonic())
        t0 = time.monotonic()
        task = asyncio.create_task(later())
        st, j = await call(OWNER, f"/api/sol/live?v={snap['v']}&c={snap['c']}")
        await task
        assert j["v"] > snap["v"] and time.monotonic() - t0 < 5  # obudzony od razu po kupnie
        s.db.chat_add(FRIEND, "hej")
        st, j2 = await call(OWNER, f"/api/sol/live?v={j['v']}&c={j['c']}")
        assert j2["c"] > j["c"]
    run(s, steps)

    async def gz():
        from aiohttp.test_utils import TestClient, TestServer
        from copybot.web import build_app
        client = TestClient(TestServer(build_app(s)))
        await client.start_server()
        try:
            r = await client.get("/app", headers={"Accept-Encoding": "gzip"})
            assert r.status == 200 and r.headers.get("Content-Encoding") == "gzip" and r.headers.get("ETag")
            r2 = await client.get("/app", headers={"If-None-Match": r.headers["ETag"]})
            assert r2.status == 304
        finally:
            await client.close()
    asyncio.run(gz())


def test_bulk_select_actions(tmp_path):
    s, _, _ = ready(tmp_path)
    w3 = "Wa11et3333333333333333333333333333333333333"
    s.db.save_wallets(OWNER, [(WALLET, "A", None), (W2, "B", None), (w3, "C", None)], "t")
    s.sol.wallet(OWNER)

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/action", {"action": "bulk", "op": "on", "wallets": [WALLET, W2]})
        assert st == 200 and j["done"] == 2 and s.sol.watched_wallets() == {WALLET, W2}
        st, j = await call(OWNER, "/api/sol/action", {"action": "bulk", "op": "star", "wallets": [w3]})
        st, j = await call(OWNER, "/api/sol/action", {"action": "bulk", "op": "delete", "wallets": [WALLET, w3]})
        assert j["done"] == 2
        st, j = await call(OWNER, "/api/sol/saved")
        assert [i["name"] for i in j["items"]] == ["B"] and s.sol.watched_wallets() == {W2}
        st, j = await call(OWNER, "/api/sol/action", {"action": "bulk", "op": "off", "wallets": [W2]})
        assert s.sol.watched_wallets() == set()
        st, j = await call(OWNER, "/api/sol/action", {"action": "bulk", "op": "zle", "wallets": [W2]})
        assert st == 400
    run(s, steps)


def test_sensible_safeguards(tmp_path):
    from copybot.sol.risk import trap_reason
    fresh = {"liquidity": 6000, "holderCount": 40,
             "audit": {"mintAuthorityDisabled": True, "freezeAuthorityDisabled": True, "topHoldersPercentage": 85}}
    assert trap_reason(fresh) is None  # świeży token z Pump.fun to nie pułapka
    assert "zamrozić" in trap_reason({**fresh, "audit": {"freezeAuthorityDisabled": False}})
    assert "prawie nie ma" in trap_reason({**fresh, "liquidity": 500})
    s, ctx, sent = ready(tmp_path)
    _two_leaders(s)
    # minimalna kwota zakupu
    s.db.update_user(OWNER, sol_buy=0.004, sol_min_buy=0.01)
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "m1"), time.monotonic()))
    assert res["skipped"] == 1 and any("za mała kwota" in t for _, t in sent)
    # limit otwartych pozycji
    s.db.update_user(OWNER, sol_buy=0.05, sol_min_buy=0, sol_max_pos=1)
    asyncio.run(AX.buy(s, s.db.get_user(OWNER), "Other1111111111111111111111111111111111111", 0.05))
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "m2"), time.monotonic()))
    assert res["skipped"] == 1 and any("otwartych pozycji" in t for _, t in sent)
    # przerwa po serii strat
    s.db.update_user(OWNER, sol_max_pos=0, sol_streak=2)
    for i in range(2):
        s.sol.record(OWNER, None, None, "sell", f"L{i}", 0.01, 1, "filled", "x", True, pnl=-0.01)
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "m3"), time.monotonic()))
    assert res["skipped"] == 1 and any("przerwa po 2 stratach" in t for _, t in sent)
    # ruchomy stop przy zwrocie wkładu włącza się dopiero od ×2
    s.db.update_user(OWNER, sol_streak=0, sol_trail=40, sol_x2=1)
    s.sol.paper_reset(OWNER)
    asyncio.run(AX.buy(s, s.db.get_user(OWNER), TOKEN, 0.1))
    jctx = SimpleNamespace(application=ctx.application, bot=AsyncMock())
    s.sol.jup.token_usd = 0.18  # ×1,8 – szczyt
    asyncio.run(AX.tpsl_job(jctx))
    s.sol.jup.token_usd = 0.1  # spadek o 44% od szczytu, ale szczyt < ×2 → trzymamy
    asyncio.run(AX.tpsl_job(jctx))
    assert TOKEN in s.sol.paper(OWNER)


def test_optimizer_on_reference_moves(tmp_path):
    from copybot.db import ref_id
    from copybot.sol import optimizer as OPT
    s, _, _ = ready(tmp_path)
    a, b = _two_leaders(s)
    t0 = int(time.time() * 1000) - 3600_000

    def ref(lid, side, mint, sol, tok, trader, dt):
        s.db._q("INSERT INTO sol_trades (tg_id, leader_id, side, mint, sol, tokens, status, info, paper, ts) "
                "VALUES (?, ?, ?, ?, ?, ?, 'filled', ?, 1, ?)", (ref_id(lid), lid, side, mint, sol, tok, trader, t0 + dt))
    # A: kupuje dużo i trzyma minutami → zysk ×2;  B: flipper (5 s) ze stratą
    for i in range(4):
        ref(a, "buy", f"A{i}", 0.5, 100, "2", i * 600_000)
        ref(a, "sell", f"A{i}", 1.0, 100, "4", i * 600_000 + 300_000)
        ref(b, "buy", f"B{i}", 0.5, 100, "0.2", i * 600_000)
        ref(b, "sell", f"B{i}", 0.4, 100, "0.16", i * 600_000 + 5_000)
    res = OPT.optimize(s, s.db.get_user(OWNER), 5.0, [a, b], 1.0)
    assert res["events"] == 16 and res["results"][0]["pnl_pct"] > res["current"]["pnl_pct"]
    assert res["leaders"][0]["id"] == a and res["leaders"][0]["pnl"] > 0
    best = res["results"][0]["settings"]
    assert "sol_buy_mode" in best and best.get("sol_min_hold", 0) >= 0

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/action", {"action": "optimize"})
        assert st == 200 and j["events"] == 16
        st, j = await call(OWNER, "/api/sol/action", {"action": "apply_settings", "settings": best})
        assert st == 200 and s.db.get_user(OWNER)["sol_buy_mode"] == best["sol_buy_mode"]
    run(s, steps)


def test_backup_csv_pin_health_report(tmp_path):
    import gzip as gz
    import sqlite3 as sq
    from copybot.sol import extras as EX
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    asyncio.run(AX.buy(s, s.db.get_user(OWNER), TOKEN, 0.05))
    asyncio.run(s.sol.sell_manual(s.db.get_user(OWNER), TOKEN, 100))
    # kopia zapasowa: poprawna baza SQLite z portfelami
    raw = gz.decompress(EX.make_backup(s.db))
    p = tmp_path / "kopia.db"
    p.write_bytes(raw)
    assert sq.connect(p).execute("SELECT COUNT(*) FROM sol_wallets").fetchone()[0] == 1
    # CSV
    txt = EX.history_csv(s, OWNER).decode("utf-8-sig")
    assert "kupno" in txt and "sprzedaż" in txt and "ćwiczenia" in txt
    # raport dnia
    rep = EX.period_report(s, s.db.get_user(OWNER), 1)
    assert "RAPORT DNIA" in rep and "sprzedaże 1" in rep
    # alerty: zły klucz Jupitera
    s.sol.jup.auth_error = "401: bad key"
    assert any(k == "jup" for k, _ in EX.health_problems(s))

    # PIN: wypłata wymaga PIN-u
    async def steps(call):
        st, j = await call(OWNER, "/api/sol/action", {"action": "set_pin", "pin": "12a"})
        assert st == 400
        st, j = await call(OWNER, "/api/sol/action", {"action": "set_pin", "pin": "4821"})
        assert st == 200 and s.db.get_user(OWNER)["pin_hash"]
        st, j = await call(OWNER, "/api/sol/action", {"action": "withdraw", "address": WALLET, "amount": "0.1",
                                                      "confirm": True, "pin": "0000"})
        assert st == 400 and "PIN" in j["error"]
        st, j = await call(OWNER, "/api/sol/action", {"action": "set_pin", "pin": "", "old_pin": "4821"})
        assert s.db.get_user(OWNER)["pin_hash"] is None
    run(s, steps)
    u = s.db.get_user(OWNER)
    s.db.update_user(OWNER, pin_hash=EX.hash_pin("1234"))
    u = s.db.get_user(OWNER)
    assert not EX.unlocked(u) and EX.pin_ok(u, "1234") and not EX.pin_ok(u, "9999")


def test_token_filters_time_and_dev_exit_and_smart(tmp_path):
    from datetime import datetime, timedelta, timezone
    from copybot.sol import extras as EX
    s, ctx, sent = ready(tmp_path)
    a, b = _two_leaders(s)
    good = s.sol.jup.token_full

    async def fresh(mint):
        d = await good(mint)
        d["firstPool"] = {"createdAt": (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()}
        d["audit"] = dict(d["audit"], devBalancePercentage=10.0)
        return d
    s.sol.jup.token_full = fresh
    s.db.update_user(OWNER, sol_max_mcap=1_000_000)  # MEME ma $1,2M
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "f1"), time.monotonic()))
    assert res["skipped"] == 1 and any("wart już" in t for _, t in sent)
    s.db.update_user(OWNER, sol_max_mcap=0, sol_min_age=10)
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "f2"), time.monotonic()))
    assert res["skipped"] == 1 and any("ma dopiero" in t for _, t in sent)
    # zakup z zapamiętaniem udziału twórcy, potem twórca wyprzedaje → sprzedaż
    s.db.update_user(OWNER, sol_min_age=0, sol_dev_exit=1)
    asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "f3"), time.monotonic()))
    assert TOKEN in s.sol.paper(OWNER)

    async def dumped(mint):
        d = await fresh(mint)
        d["audit"]["devBalancePercentage"] = 0.5
        return d
    s.sol.jup.token_full = dumped
    jctx = SimpleNamespace(application=ctx.application, bot=AsyncMock())
    asyncio.run(AX.tpsl_job(jctx))
    assert TOKEN not in s.sol.paper(OWNER) and any("TWÓRCA UCIEKA" in t for _, t in sent)
    # wyjście po czasie: pozycja bez ruchu od 2 h
    s.sol.jup.token_full = good
    s.db.update_user(OWNER, sol_dev_exit=0, sol_time_exit=60)
    asyncio.run(AX.buy(s, s.db.get_user(OWNER), TOKEN, 0.05))
    s.db._q("UPDATE sol_trades SET ts = ts - 7200000 WHERE tg_id = ? AND mint = ?", (OWNER, TOKEN))
    asyncio.run(AX.tpsl_job(jctx))
    assert TOKEN not in s.sol.paper(OWNER) and any("WYJŚCIE PO CZASIE" in t for _, t in sent)
    # inteligentne kwoty: A zarabia, B traci
    s.db.update_user(OWNER, sol_buy_mode="pct", sol_pct=10)
    for lid, p in ((a, 0.05), (b, -0.05)):
        for i in range(3):
            s.sol.record(OWNER, lid, None, "sell", f"S{lid}{i}", 0.1, 1, "filled", "x", True, pnl=p)
    s.db.save_wallets(OWNER, [(WALLET, "A", None), (W2, "B", None)], "t")
    ch = EX.smart_allocation(s, s.db.get_user(OWNER))
    assert any("⬆️ A" in c for c in ch) and any("⬇️ B" in c for c in ch)
    assert s.db.follow_row(OWNER, a)["sol_pct"] == 15 and s.db.follow_row(OWNER, b)["sol_pct"] == 5


def test_leaderboard(tmp_path):
    import json as js
    from copybot.sol import leaderboard as LB
    s, _, _ = ready(tmp_path)
    good = {"pnl": 12.5, "roi": 80, "win_rate": 0.6, "closed": 10, "swaps": 25, "hold_s": 300, "green_days": 5,
            "active_days": 6, "avg_buy": 1.2, "partial": False, "last": time.time()}
    flip = dict(good, pnl=3, roi=20, hold_s=8)
    for w, a, sc in ((WALLET, good, 90.0), (W2, flip, 10.0)):
        s.db._q("INSERT INTO leaderboard VALUES (?, 7, ?, ?, ?, 'kupował MEME')", (w, js.dumps(a), sc, int(time.time() * 1000)))
    assert [r["wallet"] for r in LB.top(s, 7)] == [WALLET, W2]
    assert LB.top(s, 7, "roi")[0]["roi"] == 80

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/leaderboard?period=7")
        assert st == 200 and j["rows"][0]["wallet"] == WALLET and not j["rows"][0]["in_list"]
        st, j = await call(OWNER, "/api/sol/action", {"action": "lb_add", "wallet": W2})
        st, j = await call(OWNER, "/api/sol/action", {"action": "lb_add", "wallet": WALLET, "copy": True})
        assert s.sol.watched_wallets() == {WALLET}
        st, j = await call(OWNER, "/api/sol/leaderboard?period=7")
        assert j["rows"][0]["status"] == "copy" and j["rows"][1]["in_list"]
        st, j = await call(FRIEND, "/api/sol/action", {"action": "lb_refresh"})
        assert st == 400  # tylko admin
    run(s, steps)


def test_leaderboard_world(tmp_path, monkeypatch):
    from copybot.sol import leaderboard as LB
    s, _, _ = ready(tmp_path)
    W3 = "So11111111111111111111111111111111111111112"
    st_top = {"traders": [
        {"wallet": WALLET, "period": {"realized": 52000, "roi": 140, "tradingDays": 6,
                                      "days": {"profitable": 5, "losing": 1, "maxSinglePnl": 9000}},
         "counts": {"trades": 400, "tokensTraded": 60}, "tokens": {"closed": 55}, "winRate": 61,
         "averages": {"buy": 300}, "timing": {"lastTrade": 1_776_000_000_000}, "identity": {"name": None}},
        {"wallet": W2, "period": {"realized": 90000, "roi": 30, "tradingDays": 5, "days": {"profitable": 2, "losing": 3}},
         "counts": {"trades": 20000}, "winRate": 50}]}  # 4000 transakcji / dzień → bot
    st_kols = {"traders": [{"wallet": W3, "period": {"realized": 8000, "tradingDays": 4},
                            "identity": {"name": "Ziomek", "twitter": "ziomek"}}]}
    vybe = {"data": [{"accountAddress": WALLET, "accountLabels": ["KOL"], "accountName": "Mistrz",
                      "metrics": {"realizedPnlUsd": 50000, "unrealizedPnlUsd": 10, "winRate": 60, "tradesVolumeUsd": 1,
                                  "tradesCount": 380, "sevenDayPnl": [[1, 5], [2, -1], [3, 7], [4, 2]]}}]}
    calls = []

    async def fake_get(session, url, params, headers):
        calls.append((url, params, headers))
        if "kols" in url:
            return st_kols
        return vybe if "vybenetwork" in url else st_top

    async def fake_prices(mints):
        return {LB.SOL_MINT: 200.0}

    async def no_holds(s_, wallets):
        return None
    monkeypatch.setattr(LB, "_get", fake_get)
    monkeypatch.setattr(LB, "check_holds", no_holds)
    s.sol.jup.prices = fake_prices
    s.sol.jup.session = None
    # bez kluczy – nic nie pobiera
    assert asyncio.run(LB.rebuild_world(s)) == 0 and not calls
    LB.set_key(s, "st", "st-key-123456789012")
    LB.set_key(s, "vybe", "vy-key-123456789012")
    assert LB.key_status(s) == {"st": "app", "vybe": "app"}
    assert asyncio.run(LB.rebuild_world(s)) == 9
    assert any(h.get("x-api-key") == "st-key-123456789012" for _, _, h in calls)
    assert any(h.get("X-API-KEY") == "vy-key-123456789012" for _, _, h in calls)
    rows = LB.top(s, 7, kind="world")
    by = {r["wallet"]: r for r in rows}
    assert rows[0]["wallet"] == WALLET  # stabilny, mniejszy zysk > bot z większym
    assert by[W2]["bot"] and not by[WALLET]["bot"]
    assert by[WALLET]["name"] == "Mistrz" and by[WALLET]["kol"] and by[WALLET]["pnl"] == 260
    assert by[WALLET]["series"] == [5, -1, 7, 2] and by[WALLET]["green_days"] == 5
    assert by[W3]["kol"] and by[W3]["name"] == "Ziomek"
    assert LB.top(s, 7, "green", kind="world")[0]["wallet"] == WALLET
    assert LB.top(s, 7, kind="chain") == []

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/leaderboard?period=30")
        assert st == 200 and j["kind"] == "world" and j["counts"]["world"] == 3 and j["keys"]["st"] == "app"
        st, j = await call(FRIEND, "/api/sol/leaderboard?period=30")
        assert j["keys"] is None and j["has_world"]
        st, j = await call(FRIEND, "/api/sol/action", {"action": "lb_keys", "st": "x" * 30})
        assert st == 400
        st, j = await call(OWNER, "/api/sol/action", {"action": "lb_keys", "vybe": "zły klucz"})
        assert st == 400
        LB.STATE["running"] = True  # nie uruchamiaj liczenia w teście
        st, j = await call(OWNER, "/api/sol/action", {"action": "lb_keys", "vybe": ""})
        LB.STATE["running"] = False
        assert st == 200 and j["keys"]["vybe"] is None
    run(s, steps)



def test_autocfg_plan_and_names(tmp_path):
    import json as js
    from copybot.db import ref_id
    from copybot.sol import autocfg as AC, leaderboard as LB
    s, _, _ = ready(tmp_path)
    # dwóch traderów: jeden kupuje po ~0,5 SOL, drugi po ~10 SOL → osobne %, ta sama zwykła pozycja u Ciebie
    a = s.db.create_leader("Portfel " + WALLET[:4] + "…" + WALLET[-4:], "sol", OWNER, "active", wallet=WALLET)
    b = s.db.create_leader("Wieloryb", "sol", OWNER, "active", wallet=W2)
    s.db.follow(OWNER, a, True)
    s.db.follow(OWNER, b, True)
    for lid, amt in ((a, 0.5), (b, 10.0)):
        for i in range(5):
            s.sol.record(ref_id(lid), lid, None, "buy", f"M{lid}{i}", amt, 1000, "filled", str(amt), True)
    tr = {t["lid"]: t for t in AC.trader_profiles(s, OWNER)}
    assert tr[a]["median"] == 0.5 and tr[b]["median"] == 10.0 and tr[a]["src"] == "7 dni jego zakupów"
    p = AC.plan(5.0, list(tr.values()), live=True)
    target = p["target"]
    assert abs(p["per_trader"][a] / 100 * 0.5 - target) / target < 0.06
    assert abs(p["per_trader"][b] / 100 * 10 - target) / target < 0.06
    v = p["values"]
    assert v["sol_max"] == AC.r2(target * 2) and v["sol_max_pos"] >= 4 and v["sol_min_buy"] * 0.025 >= p["fees"] * 0.9
    assert v["sol_max_pos"] * target <= 5.0 * 0.9  # nie wydaje więcej niż ma
    # małe saldo: mniej pozycji, ale zakup nie mniejszy niż minimum opłacalności
    small = AC.plan(0.08, list(tr.values()), live=True)
    assert small["target"] >= small["values"]["sol_min_buy"] * 0.99 and small["warn"]
    assert AC.plan(0.005, [], live=True)["values"]["sol_max_pos"] == 0
    # duże saldo: pojedynczy zakup ograniczony (memecoiny mają małą płynność)
    assert AC.plan(500, list(tr.values()), live=True)["values"]["sol_buy"] <= AC.MAX_ONE_BUY
    # zastosowanie: osobne % na kartach traderów, ręczna stała kwota zostaje
    s.db.set_follow_amount(OWNER, b, sol=0.2)
    u = s.db.get_user(OWNER)
    AC.apply(s, u, 5.0)
    assert s.db.follow_row(OWNER, a)["sol_pct"] == p["per_trader"][a] and s.db.follow_row(OWNER, b)["sol_buy"] == 0.2
    u = s.db.get_user(OWNER)
    assert AC.needs_update(u, 5.2, AC.trader_profiles(s, OWNER)) is None
    assert "saldo" in AC.needs_update(u, 6.0, AC.trader_profiles(s, OWNER))
    s.db.unfollow(OWNER, b)
    assert "lista" in AC.needs_update(u, 5.0, AC.trader_profiles(s, OWNER))
    # nazwy z rankingu
    assert LB.rank_name("win", 5, 7) == "🎯 Top 5 skuteczność 7d"
    assert LB.is_generic("🌍 9rXz…B2jJ") and LB.is_generic("Portfel 9rXz…B2jJ") and not LB.is_generic("Kowal")
    now = int(time.time() * 1000)
    for w, pnl, wr in ((WALLET, 50000, 0.9), (W2, 90000, 0.5)):
        st = {"kind": "world", "pnl_usd": pnl, "pnl": pnl / 200, "win_rate": wr, "src": ["X"], "green_days": 3, "active_days": 5}
        st["score"] = LB.world_score(st, 7)
        s.db._q("INSERT INTO leaderboard VALUES (?, 7, ?, ?, ?, '🌍 X')", (w, js.dumps(st), st["score"], now))
    s.db.save_wallets(OWNER, [(WALLET, "🌍 " + WALLET[:4] + "…" + WALLET[-4:], None), (W2, "Wieloryb", None)], "t")
    assert LB.auto_name(s, OWNER) == 1
    names = {r["wallet"]: r["name"] for r in s.db._q("SELECT wallet, name FROM sol_saved WHERE tg_id = ?", (OWNER,))}
    assert names[WALLET] == "🏆 Top 1 ocena 7d" and names[W2] == "Wieloryb"  # własnej nazwy nie rusza
    assert s.db.get_leader(a)["name"] == "🏆 Top 1 ocena 7d"

    async def steps(call):
        W3 = "So11111111111111111111111111111111111111112"
        st, j = await call(OWNER, "/api/sol/action", {"action": "lb_add", "wallet": W3, "rank": 20, "sort": "score",
                                                       "period": 30, "kol": "Cented"})
        assert st == 200, j
        n = s.db._q("SELECT name FROM sol_saved WHERE tg_id = ? AND wallet = ?", (OWNER, W3))[0]["name"]
        assert n == "⭐ Cented · 🏆 Top 20 ocena 30d"
        st, j = await call(OWNER, "/api/sol/action", {"action": "autocfg_preview", "balance": 2})
        assert st == 200 and "zwykła pozycja" in j["text"]
    run(s, steps)


def test_admin_copy_traders(tmp_path):
    s, _, _ = ready(tmp_path)
    a = s.db.create_leader("Kowal", "sol", FRIEND, "active", wallet=WALLET)
    b = s.db.create_leader("Wieloryb", "sol", FRIEND, "active", wallet=W2)
    s.db.follow(FRIEND, a, True)
    s.db.follow(FRIEND, b, False)

    async def steps(call):
        st, j = await call(FRIEND, "/api/sol/action", {"action": "admin_copy_traders", "uid": OWNER})
        assert st == 400  # tylko admin
        st, j = await call(OWNER, "/api/sol/admin/user/%d" % FRIEND)
        assert {w["wallet"] for w in j["wallets"]} == {WALLET, W2}
        st, j = await call(OWNER, "/api/sol/action", {"action": "admin_copy_traders", "uid": FRIEND, "copy": True})
        assert st == 200 and j["turned"] == 1 and s.sol.watched_wallets() >= {WALLET}
        assert s.db.follow_row(OWNER, a)["copy"] == 1 and not s.db.follow_row(OWNER, b)  # obserwowany nie skopiowany
        st, j = await call(OWNER, "/api/sol/action", {"action": "admin_copy_traders", "uid": FRIEND,
                                                       "only_copied": False})
        assert st == 200 and j["added"] == 1
        names = {r["wallet"]: r["name"] for r in s.db.saved_wallets(OWNER)}
        assert names[W2] == "Wieloryb"
    run(s, steps)


def test_name_everyone(tmp_path):
    import json as js
    from copybot.sol import leaderboard as LB
    s, _, _ = ready(tmp_path)
    now = int(time.time() * 1000)
    for w, pnl in ((WALLET, 50000), (W2, 90000)):
        st = {"kind": "world", "pnl_usd": pnl, "pnl": pnl / 200, "win_rate": .6, "src": ["X"], "name": "Cented" if w == W2 else None}
        st["score"] = LB.world_score(st, 7)
        s.db._q("INSERT INTO leaderboard VALUES (?, 7, ?, ?, ?, '🌍 X')", (w, js.dumps(st), st["score"], now))
    s.db.save_wallets(OWNER, [(WALLET, "Cupsey", None), (W2, "🌍 " + W2[:4] + "…" + W2[-4:], None)], "t")
    s.db.save_wallets(FRIEND, [(WALLET, "kumpel", None)], "t")
    lid = s.db.create_leader("Kowal", "sol", OWNER, "active", wallet=WALLET)
    assert LB.auto_name(s, everyone=True) >= 3
    names = {(r["tg_id"], r["wallet"]): r["name"] for r in s.db._q("SELECT tg_id, wallet, name FROM sol_saved")}
    assert names[(OWNER, W2)] == "⭐ Cented · 🏆 Top 1 ocena 7d"
    assert names[(OWNER, WALLET)].endswith(" · Cupsey") and "Top 2" in names[(OWNER, WALLET)]
    assert names[(FRIEND, WALLET)].endswith(" · kumpel")
    assert s.db.get_leader(lid)["name"].endswith(" · Kowal")
    # drugi raz nie dokleja kolejnych dopisków
    before = dict(names)
    LB.auto_name(s, everyone=True)
    after = {(r["tg_id"], r["wallet"]): r["name"] for r in s.db._q("SELECT tg_id, wallet, name FROM sol_saved")}
    assert after == before
    assert LB.custom_part("⭐ Cented · 🏆 Top 1 ocena 7d") is None


def test_late_sell_still_runs_and_day_limit_not_shrinking(tmp_path):
    import pytest
    from copybot.sol import autocfg as AC
    from copybot.sol.engine import Skip
    s, _, _ = ready(tmp_path)
    s.sol._fresh(time.monotonic() - 60, "sell")  # sprzedaż spóźniona o minutę – nie odrzucamy
    with pytest.raises(Skip):
        s.sol._fresh(time.monotonic() - 60, "buy")
    u = s.db.get_user(OWNER)
    AC.apply(s, u, 1.0)
    lim = s.db.get_user(OWNER)["sol_day_limit"]
    AC.apply(s, s.db.get_user(OWNER), 0.6)  # saldo spadło w ciągu dnia
    assert s.db.get_user(OWNER)["sol_day_limit"] == lim


def test_open_positions_count_only_real_holdings(tmp_path):
    s, _, _ = ready(tmp_path)
    u = s.db.get_user(OWNER)
    s.sol.wallet(OWNER)
    paper = not s.sol.is_live(u)
    for m in ("MINTA", "MINTB", "MINTC"):
        s.sol.record(OWNER, None, None, "buy", m, 0.1, 1000, "filled", "x", paper)
    # w portfelu został tylko A (B sprzedany ręcznie poza botem, C to martwy token bez trasy)
    s.sol.paper_apply(OWNER, {"MINTA": 1000, "MINTC": 5})
    s.sol._unvaluable = {"MINTC": time.monotonic()}
    assert s.sol.open_positions(OWNER, paper) == 3  # stary sposób – liczył wszystkie
    assert asyncio.run(s.sol.open_positions_now(u)) == 1
    # 🧊 zamrożony token (sieć odrzuca sprzedaż) też nie zajmuje miejsca – także po restarcie (z bazy)
    s.sol.record(OWNER, None, None, "buy", "MINTD", 0.1, 1000, "filled", "x", paper)
    s.sol.paper_apply(OWNER, {"MINTD": 1000})
    s.sol._pos_cache = {}
    assert asyncio.run(s.sol.open_positions_now(u)) == 2
    s.sol.record(OWNER, None, None, "sell", "MINTD", 0, 0, "error", "🧊 token zamrożony – twórca", paper)
    s.sol._pos_cache = {}
    assert asyncio.run(s.sol.open_positions_now(u)) == 1


def test_pct_rounds_up_to_minimum_and_autocfg_trusts_real_buys(tmp_path):
    import pytest
    from copybot.db import ref_id
    from copybot.sol import autocfg as AC
    s, _, _ = ready(tmp_path)
    s.sol.wallet(OWNER)
    s.db.update_user(OWNER, sol_buy_mode="pct", sol_pct=2, sol_min_buy=0.016, sol_max=1)
    u = s.db.get_user(OWNER)

    async def his(sw):
        return his.v
    s.sol.trader_sol = his
    his.v = 0.4  # 2% = 0.008 SOL → połowa minimum → kupuje za minimum
    assert asyncio.run(s.sol.buy_amount(u, swap("buy", 0.4, "x1"))) == 16_000_000
    his.v = 0.1  # 2% = 0.002 SOL → zakup testowy → pomija
    with pytest.raises(Exception):
        asyncio.run(s.sol.buy_amount(u, swap("buy", 0.1, "x2")))
    # „średni zakup” z rankingu 100 SOL nie wygrywa z prawdziwymi zakupami tradera
    import json as js
    lid = s.db.create_leader("🏆 Top 1 ocena 7d", "sol", OWNER, "active", wallet=WALLET)
    s.db.follow(OWNER, lid, True)
    s.db._q("INSERT INTO leaderboard VALUES (?, 7, ?, 1, ?, '🌍 X')", (WALLET, js.dumps({"avg_buy": 100}), int(time.time() * 1000)))
    assert AC.trader_profiles(s, OWNER)[0]["median"] == AC.HINT_CAP
    s.sol.record(ref_id(lid), lid, None, "buy", "M1", 0.3, 1000, "filled", "0.3", True)
    p = AC.trader_profiles(s, OWNER)[0]
    assert p["median"] == 0.3 and "1 jego" in p["src"]


def test_leaderboard_activity(tmp_path):
    import json as js
    from copybot.sol import leaderboard as LB
    s, _, _ = ready(tmp_path)
    now = time.time()
    W3 = "So11111111111111111111111111111111111111112"
    base = {"kind": "world", "pnl_usd": 20000, "roi": 60, "win_rate": .55, "src": ["X"], "green_days": 4}
    rows = {WALLET: dict(base, active_days=7, trades=420, last=now - 600),        # codziennie, ~60/dzień, przed chwilą
            W2: dict(base, pnl_usd=60000, active_days=2, green_days=2, trades=12, last=now - 4 * 86400),  # więcej zysku, ale rzadko
            W3: dict(base, active_days=7, trades=7 * 3000, last=now - 60)}          # bot
    for w, a in rows.items():
        s.db._q("INSERT INTO leaderboard VALUES (?, 7, ?, 0, ?, '🌍 X')", (w, js.dumps(a), int(now * 1000)))
    act = {r["wallet"]: r for r in LB.top(s, 7, "active", kind="world")}
    assert LB.top(s, 7, "active", kind="world")[0]["wallet"] == WALLET
    assert act[W3]["activity"] == 0 and act[WALLET]["activity"] > 90 and act[WALLET]["tpd"] == 60
    assert LB.top(s, 7, "score", kind="world")[0]["wallet"] == WALLET  # aktywność liczy się też w ocenie
    assert LB.rank_name("active", 2, 7) == "🔥 Top 2 aktywność 7d" and LB.is_generic("🔥 Top 2 aktywność 7d")


def test_leaderboard_combined_sorts(tmp_path):
    import json as js
    from copybot.sol import leaderboard as LB
    s, _, _ = ready(tmp_path)
    now = time.time()
    W3 = "So11111111111111111111111111111111111111112"
    base = {"kind": "world", "roi": 50, "win_rate": .5, "src": ["X"], "green_days": 4}
    rows = {WALLET: dict(base, pnl_usd=200000, active_days=2, trades=10, last=now - 3 * 86400),  # najlepsza ocena, mało aktywny
            W2: dict(base, pnl_usd=3000, active_days=7, trades=500, last=now - 60),           # bardzo aktywny, mały zysk
            W3: dict(base, pnl_usd=250000, active_days=7, trades=600, last=now - 600)}        # najlepszy w obu
    for w, a in rows.items():
        s.db._q("INSERT INTO leaderboard VALUES (?, 7, ?, 0, ?, '🌍 X')", (w, js.dumps(a), int(now * 1000)))
    both = LB.top(s, 7, "pnl,active", kind="world")
    assert both[0]["wallet"] == W3 and both[0]["combo"] == 100.0 and "combo" not in LB.top(s, 7, "pnl")[0]
    assert LB.top(s, 7, "zle,,active")[0]["wallet"] == W3 and len(LB.top(s, 7, "zle")) == 3  # nieznane pomija
    assert LB.rank_name("score,active", 3, 7) == "🏆🔥 Top 3 ocena+aktywność 7d"
    assert LB.is_generic("🏆🔥 Top 3 ocena+aktywność 7d")

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/leaderboard?period=7&sort=pnl,active")
        assert st == 200 and j["rows"][0]["wallet"] == W3
    run(s, steps)


def test_autopilot(tmp_path):
    import json as js
    from copybot.db import ref_id
    from copybot.sol import autopilot as AP, leaderboard as LB
    s, _, _ = ready(tmp_path)
    now = time.time()
    good = {"kind": "world", "roi": 80, "win_rate": .55, "src": ["X"], "green_days": 5, "active_days": 7,
            "trades": 280, "last": now - 1800, "pnl_usd": 30000, "pnl": 150}
    W = [f"Good{i}" + "1" * (38 - len(str(i))) for i in range(8)]
    rows = {w: dict(good, pnl_usd=30000 - i * 1000, pnl=150 - i * 5) for i, w in enumerate(W)}
    rows["Bot" + "2" * 40] = dict(good, pnl_usd=90000, trades=7 * 5000)
    rows["Flip" + "3" * 39] = dict(good, pnl_usd=80000, hold_s=6)
    rows["Idle" + "4" * 39] = dict(good, pnl_usd=70000, last=now - 4 * 86400)
    rows["Lucky" + "5" * 38] = dict(good, pnl_usd=60000)
    for w, a in rows.items():
        s.db._q("INSERT INTO leaderboard VALUES (?, 7, ?, 0, ?, '🌍 X')", (w, js.dumps(a), int(now * 1000)))
    s.db._q("INSERT INTO leaderboard VALUES (?, 30, ?, 0, ?, '🌍 X')",
            ("Lucky" + "5" * 38, js.dumps(dict(good, pnl_usd=-5000, pnl=-25)), int(now * 1000)))
    c = [r["wallet"] for r in AP.candidates(s)]
    assert c[:3] == W[:3] and not any(x.startswith(("Bot", "Flip", "Idle", "Lucky")) for x in c)
    # użytkownik kopiuje: przegrywającego (na nim traci), nieaktywnego i jednego z dobrych
    los = s.db.create_leader("Przegryw", "sol", OWNER, "active", wallet=WALLET)
    idle = s.db.create_leader("Śpioch", "sol", OWNER, "active", wallet=W2)
    g0 = s.db.create_leader("Mój dobry", "sol", OWNER, "active", wallet=W[5])
    for lid in (los, idle, g0):
        s.db.follow(OWNER, lid, True)
    s.db._q("UPDATE follows SET created_at = ? WHERE tg_id = ?", (int((now - 5 * 86400) * 1000), OWNER))
    paper = not s.sol.is_live(s.db.get_user(OWNER))
    for i in range(6):
        s.sol.record(OWNER, los, None, "sell", f"L{i}", 0.05, 10, "filled", "x", paper, pnl=-0.01)
    for lid in (los, g0):
        s.sol.record(ref_id(lid), lid, None, "buy", "MX", 0.3, 10, "filled", "0.3", True)
    res = asyncio.run(AP.enable(s, s.db.get_user(OWNER), 2.0))  # saldo 2 SOL → 5 traderów
    assert any("Przegryw" in o and "tracisz" in o for o in res["off"])
    assert any("Śpioch" in o and "nie handluje" in o for o in res["off"])
    copied = {it["wallet"] for it in __import__("copybot.sol.api", fromlist=["x"]).saved_list(s, OWNER) if it["status"] == "copy"}
    assert len(copied) == 5 and W[5] in copied and WALLET not in copied and W2 not in copied
    assert "Mój dobry" in res["kept"] and len(res["on"]) == 4 and res["on"][0].startswith("🏆🔥📅 Top 1")
    u = s.db.get_user(OWNER)
    assert u["sol_autopilot"] == 1 and u["sol_autocfg"] == 1 and u["sol_time_exit"] == 90 and u["sol_min_lead"] == 0
    assert u["sol_auto_rank"] == 0 and u["sol_dev_exit"] == 1
    # druga rotacja bez zmian
    res2 = AP.rotate(s, u, 2.0)
    assert not res2["on"] and not res2["off"]


def test_reports_list_and_safety_untouched_by_autopilot(tmp_path):
    from copybot.sol import autopilot as AP, extras as EX
    s, _, _ = ready(tmp_path)
    s.sol.wallet(OWNER)
    u = s.db.get_user(OWNER)
    paper = not s.sol.is_live(u)
    # historia: sprzedaże wczoraj i przedwczoraj → raporty odtworzone z historii
    day = 24 * 3600 * 1000
    for back, pnl in ((1, 0.05), (2, -0.02)):
        s.sol.record(OWNER, None, None, "sell", f"H{back}", 0.1, 10, "filled", "x", paper, pnl=pnl)
        s.db._q("UPDATE sol_trades SET ts = ? WHERE mint = ?", (int(time.time() * 1000) - back * day, f"H{back}"))
    EX.save_report(s, OWNER, "sesja", "📊 <b>Raport sesji</b>\nWynik: <b>+0.1234 SOL</b> (+2.5%)")
    items = EX.report_list(s, s.db.get_user(OWNER))
    assert items[0]["kind"] == "sesja" and items[0]["summary"] == "+0.1234 SOL · +2.5%"
    rebuilt = [r for r in items if r["id"] is None]
    assert len(rebuilt) >= 2 and all("z historii" in r["title"] or "dziś" in r["title"] for r in rebuilt)
    txt = EX.report_text(s, s.db.get_user(OWNER), day=rebuilt[0]["day"])
    assert "RAPORT DNIA" in txt and "odtworzony" in txt
    text, kb = EX.reports_view(s, s.db.get_user(OWNER))
    assert "Ostatnie raporty" in text and kb.inline_keyboard[0][0].callback_data.startswith("rp:")
    for i in range(70):
        s.db.add_report(OWNER, "dzień", f"R{i}", "x")
    assert len(s.db.reports(OWNER, 100)) == 60  # trzymamy 60 ostatnich
    # autopilot nie rusza bezpieczników
    s.db.update_user(OWNER, sol_safe=0, sol_min_buy=0.2, sol_max_pos=2, sol_streak=0, sol_max=0.3, sol_day_limit=0)
    asyncio.run(AP.enable(s, s.db.get_user(OWNER), 3.0))
    u = s.db.get_user(OWNER)
    assert (u["sol_safe"], u["sol_min_buy"], u["sol_max_pos"], u["sol_streak"], u["sol_max"], u["sol_day_limit"]) == \
        (0, 0.2, 2, 0, 0.3, 0) and u["sol_autopilot"] == 1


def test_diagnostics(tmp_path):
    from copybot.sol import admin as ADM
    s, _, _ = ready(tmp_path)
    s.sol.wallet(OWNER)
    u = s.db.get_user(OWNER)
    s.sol.record(OWNER, None, None, "sell", "D1", 0.1, 10, "filled", "x", not s.sol.is_live(u), pnl=0.02)
    d = next(x for x in ADM.diagnostics(s) if x["uid"] == OWNER)
    assert d["pnl1d"] == 0.02 and d["sells7d"] == 1 and "day_limit" in d["settings"] and "traders" in d


def test_autopilot_cuts_low_hit_rate_and_best_settings_once(tmp_path):
    import json as js
    from copybot.sol import autopilot as AP
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    paper = not s.sol.is_live(s.db.get_user(OWNER))
    lid = s.db.create_leader("Pechowiec", "sol", OWNER, "active", wallet=WALLET)
    s.db.follow(OWNER, lid, True)
    for i, p in enumerate((-0.01, -0.02, 0.005)):  # 3 sprzedaże, 1 z zyskiem, razem na minusie
        s.sol.record(OWNER, lid, None, "sell", f"P{i}", 0.05, 10, "filled", "x", paper, pnl=p)
    s.sol.record(-lid, lid, None, "buy", "MX", 0.3, 10, "filled", "0.3", True)
    now = time.time()
    good = {"kind": "world", "roi": 80, "win_rate": .55, "src": ["X"], "green_days": 5, "active_days": 7,
            "trades": 280, "last": now - 1800, "pnl_usd": 30000, "pnl": 150}
    s.db._q("INSERT INTO leaderboard VALUES (?, 7, ?, 0, ?, '🌍 X')", (W2, js.dumps(good), int(now * 1000)))
    res = AP.rotate(s, s.db.get_user(OWNER), 2.0)
    assert any("Pechowiec" in o and "1/3" in o for o in res["off"]) and res["on"]
    # jednorazowe najlepsze ustawienia: konto bez autopilota go dostaje, drugi raz nic się nie dzieje
    s.db.update_user(OWNER, sol_autopilot=0)
    jctx = SimpleNamespace(application=ctx.application, bot=AsyncMock())
    asyncio.run(AP.best_settings_once(jctx))
    assert s.db.get_user(OWNER)["sol_autopilot"] == 1 and s.db.get_state("best_settings_v1")
    s.db.update_user(OWNER, sol_autopilot=0)
    asyncio.run(AP.best_settings_once(jctx))
    assert s.db.get_user(OWNER)["sol_autopilot"] == 0


def test_risk_mode(tmp_path):
    from copybot.sol import autocfg as AC
    s, _, _ = ready(tmp_path)
    s.sol.wallet(OWNER)
    lid = s.db.create_leader("Trader", "sol", OWNER, "active", wallet=WALLET)
    s.db.follow(OWNER, lid, True)
    s.db.set_follow_amount(OWNER, lid, pct=7)
    s.db.update_user(OWNER, sol_max=0.3, sol_day_limit=0.2, sol_max_pos=14)

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/action", {"action": "risk_mode", "level": 0.75})
        assert st == 200 and j["level"] == 0.75 and j["math"] == {"wins4": 3806, "rug": 68}
        u = s.db.get_user(OWNER)
        assert u["sol_buy_mode"] == "ratio" and u["sol_mult"] == 0.75 and s.db.follow_row(OWNER, lid)["sol_pct"] is None
        assert {b["key"] for b in j["blockers"]} == {"sol_max", "sol_day_limit", "sol_max_pos"}
        assert u["sol_max"] == 0.3  # bot sam bezpieczników nie zmienia
        # 🤖 Auto nie przełącza z powrotem na % kwoty tradera
        AC.apply(s, u, 5.0)
        assert s.db.get_user(OWNER)["sol_buy_mode"] == "ratio" and s.db.follow_row(OWNER, lid)["sol_pct"] is None
        st, j = await call(OWNER, "/api/sol/action", {"action": "risk_safety"})
        u = s.db.get_user(OWNER)
        assert u["sol_max"] == 0 and u["sol_max_pos"] == 3 and u["sol_day_limit"] >= 2
        st, j = await call(OWNER, "/api/sol/action", {"action": "risk_mode", "level": 0.6})
        assert st == 400
        st, j = await call(OWNER, "/api/sol/action", {"action": "risk_mode", "level": 0})
        u = s.db.get_user(OWNER)
        assert u["sol_risk"] == 0 and u["sol_buy_mode"] == "pct" and s.db.follow_row(OWNER, lid)["sol_pct"]
    run(s, steps)
    # kwota w trybie „Jak trader”: trader wydał 80% swojego SOL → Ty 80% wolnego SOL
    import dataclasses
    s.db.update_user(OWNER, sol_risk=1, sol_buy_mode="ratio", sol_mult=1, sol_max=0, sol_min_buy=0)
    s.db._q("UPDATE follows SET sol_pct = NULL WHERE tg_id = ?", (OWNER,))
    u = s.db.get_user(OWNER)
    sw = dataclasses.replace(swap("buy", 0.8, "r1"), fraction=0.8)
    bal = asyncio.run(s.sol.sol_lamports(u))
    assert abs(asyncio.run(s.sol.buy_amount(u, sw)) - bal * 0.8) < 2


def test_demo_realism_unroutable_tokens(tmp_path):
    import pytest
    from copybot.sol.parser import SOL_MINT
    import dataclasses
    from copybot.sol.chain import ChainError
    from copybot.sol import autopilot as AP
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    u = s.db.get_user(OWNER)
    STOCK = "XsDoVfqeBukxuZHWhdvWHBhgEHjGNst4MLodqsJHzoB"  # nie z platformy startowej
    PUMP = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgpump"

    async def no_route(*a, **k):
        raise ChainError("Jupiter: No routes found")
    s.sol.jup.quote = no_route

    async def px(mints):
        return {STOCK: 2.0, SOL_MINT: 100.0}
    s.sol.jup.prices = px
    buy = dataclasses.replace(swap("buy", 0.5, "z1"), mint=STOCK)
    with pytest.raises(Exception, match="brak trasy"):
        asyncio.run(s.sol.execute(u, "buy", STOCK, 50_000_000, decimals=6, fallback=buy))
    pbuy = dataclasses.replace(swap("buy", 0.5, "z2"), mint=PUMP)
    with pytest.raises(Exception, match="brak trasy"):  # PumpPortal nie działa – jak na prawdziwych SOL
        asyncio.run(s.sol.execute(u, "buy", PUMP, 50_000_000, decimals=6, fallback=pbuy))
    import time as _t
    s.sol._pump_ok = _t.time()
    with pytest.raises(Exception, match="brak trasy"):  # ćwiczenia nigdy po cenie tradera
        asyncio.run(s.sol.execute(u, "buy", PUMP, 50_000_000, decimals=6, fallback=pbuy))
    # portfel wzorcowy tradera (ujemne id) – tak, po jego cenie (to jego wynik, nie kopii)
    ref = {"tg_id": -12345, "sol_live": 0, "sol_slippage_bps": 1500}
    s.sol.paper_apply(-12345, {SOL_MINT: 10 * 10**9})
    f = asyncio.run(s.sol.execute(ref, "buy", PUMP, 50_000_000, decimals=6, fallback=pbuy))
    assert f.note == "po cenie tradera"
    # zablokowana pozycja w tokenie bez trasy → zamknięta po cenie rynkowej (jednorazowo)
    s.sol.paper_apply(OWNER, {STOCK: 3_000_000})
    s.sol.record(OWNER, None, None, "buy", STOCK, 0.05, 3, "filled", "x", True)
    s.sol.jup.prices = px
    s.sol._dec[STOCK] = 6
    jctx = SimpleNamespace(application=ctx.application, bot=AsyncMock())
    asyncio.run(AP.demo_unstick_once(jctx))
    assert s.sol.paper(OWNER).get(STOCK, 0) == 0
    r = s.db._q("SELECT pnl, info FROM sol_trades WHERE tg_id = ? AND mint = ? AND side = 'sell'", (OWNER, STOCK))[0]
    assert "bez trasy" in r["info"] and r["pnl"] is not None


def test_autopilot_drops_no_route_trader(tmp_path):
    from copybot.sol import autopilot as AP
    s, _, _ = ready(tmp_path)
    s.sol.wallet(OWNER)
    lid = s.db.create_leader("Akcje", "sol", OWNER, "active", wallet=WALLET)
    s.db.follow(OWNER, lid, True)
    s.sol.record(-lid, lid, None, "buy", "MX", 0.3, 10, "filled", "0.3", True)
    for i in range(6):
        s.sol.record(OWNER, lid, None, "buy", f"S{i}", 0, 0, "skipped",
                     "brak trasy wymiany – Jupiter jeszcze nie obsługuje tego tokena", True)
    assert AP._no_route_share(s, OWNER, lid) == 1.0
    res = AP.rotate(s, s.db.get_user(OWNER), 2.0)
    assert any("Akcje" in o and "brak trasy" in o for o in res["off"])


def test_paper_double_sell_does_not_mint_sol(tmp_path):
    from copybot.sol.parser import SOL_MINT
    s, _, _ = ready(tmp_path)
    s.sol.wallet(OWNER)
    u = s.db.get_user(OWNER)
    s.sol.paper_apply(OWNER, {TOKEN: 1000})
    sol0 = s.sol.paper(OWNER)[SOL_MINT]
    # dwie sprzedaże policzone od pełnego stanu (600 + 1000 przy 1000 w portfelu)
    a1, o1 = s.sol.paper_trade(u, "sell", TOKEN, 600, 60_000_000)
    a2, o2 = s.sol.paper_trade(u, "sell", TOKEN, 1000, 100_000_000)
    assert (a1, a2) == (600, 400) and o2 == 40_000_000
    gained = s.sol.paper(OWNER)[SOL_MINT] - sol0
    assert gained < 100_000_000 + 3_000_000  # najwyżej za 1000 tokenów, nie za 1600
    import pytest
    from copybot.sol.engine import Skip
    with pytest.raises(Skip):
        s.sol.paper_trade(u, "sell", TOKEN, 100, 10_000_000)


def test_max_buys_per_token(tmp_path):
    s, _, sent = ready(tmp_path)
    _two_leaders(s)
    s.db.update_user(OWNER, sol_max_adds=2, sol_no_add=0, sol_min_buy=0)
    r1 = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "a1"), time.monotonic()))
    r2 = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "a2"), time.monotonic()))
    r3 = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "a3"), time.monotonic()))
    assert r1["filled"] == 1 and r2["filled"] == 1 and r3.get("skipped") == 1
    assert "kupiłeś już 2×" in s.sol.history(OWNER)[0]["info"]


def test_ladder_chase_reserve(tmp_path):
    import dataclasses
    import pytest
    from copybot.sol.engine import Skip
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    asyncio.run(AX.buy(s, s.db.get_user(OWNER), TOKEN, 0.5))  # 500 mln jednostek
    s.db.update_user(OWNER, sol_ladder=1, sol_x2=0, sol_trail=0, sol_sl=0, sol_tp=0, sol_time_exit=0, sol_dev_exit=0)
    jctx = SimpleNamespace(application=ctx.application, bot=AsyncMock())
    s.sol.jup.token_usd = 0.6  # ×6 → 25%
    asyncio.run(AX.tpsl_job(jctx))
    assert s.sol.paper(OWNER)[TOKEN] == 375_000_000 and any("DRABINKA ZYSKU" in t for _, t in sent)
    asyncio.run(AX.tpsl_job(jctx))
    assert s.sol.paper(OWNER)[TOKEN] == 375_000_000  # ten sam szczebel drugi raz – nic
    s.sol.jup.token_usd = 1.2  # ×12 → kolejne 25% reszty
    asyncio.run(AX.tpsl_job(jctx))
    assert s.sol.paper(OWNER)[TOKEN] == 281_250_000
    s.sol.jup.token_usd = 0.6  # spadek o 50% od szczytu ×12 → ruchomy stop sprzedaje resztę
    asyncio.run(AX.tpsl_job(jctx))
    assert s.sol.paper(OWNER).get(TOKEN, 0) == 0 and any("RUCHOMY STOP" in t for _, t in sent)
    # nie goń ceny: trader płacił 1 SOL / 1000 tokenów, a wycena daje dwa razy mniej tokenów (+100%)
    s.db.update_user(OWNER, sol_chase=30)
    u = s.db.get_user(OWNER)
    orig = s.sol.jup.quote

    async def pricey(i, o, amount, slip, **kw):
        q = await orig(i, o, amount, slip, **kw)
        return {"outAmount": str(int(q["outAmount"]) // 2)}
    s.sol.jup.quote = pricey
    # cena tradera zgodna z testowym Jupiterem: 1 SOL = 1e9 jednostek (1 lamport za jednostkę)
    his = dataclasses.replace(swap("buy", 1.0, "c1"), token_raw=1_000_000_000)
    with pytest.raises(Skip, match="cena uciekła"):
        asyncio.run(s.sol.execute(u, "buy", TOKEN, 50_000_000, decimals=6, fallback=his))
    s.sol.jup.quote = orig
    asyncio.run(s.sol.execute(u, "buy", TOKEN, 50_000_000, decimals=6, fallback=his))
    # rezerwa: przy 90% rezerwy prawie nic nie zostaje na zakup
    s.db.update_user(OWNER, sol_reserve_pct=90, sol_buy_mode="fixed", sol_buy=3, sol_max=0, sol_min_buy=0)
    u = s.db.get_user(OWNER)
    bal = asyncio.run(s.sol.sol_lamports(u))
    amt = asyncio.run(s.sol.buy_amount(u, dataclasses.replace(swap("buy", 1.0, "r1"))))
    assert amt < bal * 0.15


def test_reports_api(tmp_path):
    from copybot.sol import extras as EX
    s, _, _ = ready(tmp_path)
    s.sol.wallet(OWNER)
    EX.save_report(s, OWNER, "sesja", "📊 <b>Raport sesji</b>\nWynik: <b>+0.5 SOL</b>")

    async def steps(call):
        st, j = await call(OWNER, "/api/sol/reports")
        assert st == 200 and j["items"][0]["kind"] == "sesja"
        rid = j["items"][0]["id"]
        st, j = await call(OWNER, f"/api/sol/reports?id={rid}")
        assert st == 200 and "Raport sesji" in j["html"]
        st, j = await call(FRIEND, f"/api/sol/reports?id={rid}")
        assert st == 400  # cudzego raportu nie widać
        st, j = await call(OWNER, "/api/sol/reports?day=zle")
        assert st == 400
    run(s, steps)


def test_frozen_tokens_and_no_spam(tmp_path):
    from copybot.sol.chain import ChainError
    from copybot.sol.engine import friendly_error, is_frozen_error
    s, _, sent = ready(tmp_path)
    _two_leaders(s)
    err = "transakcja odrzucona przez sieć: {'InstructionError': [5, {'Custom': 17}]}"
    assert is_frozen_error(err) and "zamrożony" in friendly_error(ChainError(err))
    calls = {"n": 0}

    async def frozen_exec(*a, **k):
        calls["n"] += 1
        raise ChainError(err)
    s.sol.execute = frozen_exec
    r1 = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "f1"), time.monotonic()))
    r2 = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "f2"), time.monotonic()))
    r3 = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "f3"), time.monotonic()))
    assert r1.get("error") == 1 and r2.get("skipped") == 1 and r3.get("skipped") == 1
    assert calls["n"] == 1  # po pierwszym „zamrożonym” nie wysyłamy już transakcji
    # ten sam powód pominięcia – jedno powiadomienie, nie dwa
    assert sum("zamrożony (twórca blokuje konta)" in t for _, t in sent) == 1
    # inny token: 2 odrzucenia w 30 min → dalej nie próbujemy
    s.sol._frozen = {}
    s.db._q("UPDATE sol_trades SET status = 'error', info = 'sieć odrzuciła' WHERE tg_id = ?", (OWNER,))
    r4 = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "f4"), time.monotonic()))
    assert r4.get("skipped") == 1 and calls["n"] == 1


def test_live_always_blocks_freeze_authority(tmp_path):
    s, _, sent = ready(tmp_path)
    _two_leaders(s)
    s.db.update_user(OWNER, sol_safe=0, sol_live=1)

    async def freezable(mint):
        return {"id": mint, "audit": {"freezeAuthorityDisabled": False}, "liquidity": 50000}
    s.sol.jup.token_full = freezable

    async def none_held(u, mint):
        return 0
    s.sol.token_raw = none_held  # testowe RPC nie zna sald tokenów
    res = asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "z1"), time.monotonic()))
    assert res.get("skipped") == 1 and any("może zamrozić" in t for _, t in sent)


def test_tiny_partial_sells_are_batched(tmp_path):
    s, _, sent = ready(tmp_path)
    _two_leaders(s)
    s.db.update_user(OWNER, sol_buy_mode="fixed", sol_buy=0.02, sol_min_buy=0)
    asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "b1"), time.monotonic()))
    import dataclasses
    held0 = s.sol.paper(OWNER)[TOKEN]

    def sell(frac, sig):  # cena tradera zgodna z testowym Jupiterem: 1 SOL = 1e9 jednostek
        return dataclasses.replace(swap("sell", frac, sig), token_raw=1_000_000_000)
    # trader sprzedaje po 5% – kopia warta grosze → czekamy
    r = asyncio.run(s.sol.on_swap(WALLET, sell(0.05, "s1"), time.monotonic()))
    assert r.get("batched") == 1 and s.sol.paper(OWNER)[TOKEN] == held0
    for i in range(12):
        asyncio.run(s.sol.on_swap(WALLET, sell(0.05, f"s{i + 2}"), time.monotonic()))
    # po uzbieraniu ~połowy pozycji sprzedaje razem
    left = s.sol.paper(OWNER).get(TOKEN, 0)
    assert 0 < left < held0 * 0.6
    # pełne wyjście tradera – sprzedaje wszystko od razu
    r = asyncio.run(s.sol.on_swap(WALLET, swap("sell", 1.0, "s99"), time.monotonic()))
    assert r.get("filled") == 1 and s.sol.paper(OWNER).get(TOKEN, 0) == 0


def test_live_fill_uses_real_balance_change_and_paper_slip(tmp_path):
    from copybot.sol.chain import Rpc
    from copybot.sol.engine import ATA_RENT, Fill
    s, _, _ = ready(tmp_path)
    OWNERW = "Own3r111111111111111111111111111111111111111"
    tx = {"meta": {"preBalances": [1_000_000_000, 5], "postBalances": [1_000_000_000 - 100_000_000 - 205_000 - ATA_RENT, 5],
                   "preTokenBalances": [],
                   "postTokenBalances": [{"owner": OWNERW, "mint": TOKEN, "uiTokenAmount": {"amount": "45000000"}}]},
          "transaction": {"message": {"accountKeys": [{"pubkey": OWNERW}, {"pubkey": "X"}]}}}

    class R(Rpc):
        def __init__(self):
            pass

        async def call(self, method, params=None):
            return tx
    ch = asyncio.run(R().balance_change("sig", OWNERW, TOKEN))
    assert ch == (-(100_000_000 + 205_000 + ATA_RENT), 45_000_000, True)
    # kupno: wynik z prawdziwej zmiany salda (z opłatą, bez zwrotnego depozytu), poślizg do statystyk
    s.sol.rpc.balance_change = lambda *a: asyncio.sleep(0, ch)
    f = asyncio.run(s.sol._actual(Fill(0.1, 50.0, "sig", 1), OWNERW, TOKEN, "buy", 6, 100_000_000, 50_000_000))
    assert abs(f.sol - 0.100205) < 1e-9 and f.tokens == 45.0
    assert abs(s.sol.slips["buy"][-1] + 0.1) < 1e-9  # 10% mniej tokenów niż w wycenie
    # ćwiczenia: bez danych 2%, z danymi – mediana z prawdziwych (min. 1%, maks. 15%)
    eng = type(s.sol)
    assert eng.paper_slip(s.sol, "sell") == 0.02
    for _ in range(6):
        s.sol.note_slip("buy", -0.08)
    assert abs(eng.paper_slip(s.sol, "buy") - 0.08) < 1e-9


def test_live_costs_tip_floor_and_dust(tmp_path):
    import dataclasses
    from copybot.sol.engine import LIVE_MIN_BUY
    s, _, _ = ready(tmp_path)
    s.sol.wallet(OWNER)
    s.db.update_user(OWNER, sol_priority=200_000)
    u = s.db.get_user(OWNER)
    # napiwek ~0,5% kwoty: sprzedaż za 0,002 SOL – 10 000 lamportów (a nie 200 000)
    assert s.sol.trade_tip(u, 2_000_000) == 10_000
    assert s.sol.trade_tip(u, 20_000_000) == 100_000 and s.sol.trade_tip(u, 5 * 10 ** 9) == 200_000
    # prawdziwe SOL: zakup poniżej 0,01 SOL podniesiony do minimum (gdy blisko) albo pominięty (gdy groszowy)
    s.db.update_user(OWNER, sol_live=1, sol_buy_mode="pct", sol_pct=1, sol_min_buy=0, sol_max=0)
    u = s.db.get_user(OWNER)

    async def bal(uu, max_age=0):
        return 10 ** 9
    s.sol.sol_lamports = bal

    async def his(sw):
        return his.v
    s.sol.trader_sol = his
    his.v = 0.5  # 1% = 0,005 SOL → do minimum 0,01 SOL
    assert asyncio.run(s.sol.buy_amount(u, swap("buy", 0.5, "l1"))) == LIVE_MIN_BUY
    his.v = 0.1  # 1% = 0,001 SOL – groszowe, pomijamy
    import pytest
    with pytest.raises(Exception):
        asyncio.run(s.sol.buy_amount(u, swap("buy", 0.1, "l2")))
    # pył: resztka warta < 0,0005 SOL i puste konto → spalone i zamknięte; zamrożone i świeże – nie
    accs = [{"account": "A1", "program": "P", "mint": "DUST", "raw": 1000, "decimals": 6, "frozen": False},
            {"account": "A2", "program": "P", "mint": "EMPTY", "raw": 0, "decimals": 6, "frozen": False},
            {"account": "A3", "program": "P", "mint": "BIG", "raw": 10 ** 9, "decimals": 6, "frozen": False},
            {"account": "A4", "program": "P", "mint": "ICE", "raw": 5, "decimals": 6, "frozen": True}]
    burned = []

    async def full(pub):
        return accs

    async def burn(kp, items):
        burned.extend(i["mint"] for i in items)
        return len(items)

    async def px(mints):
        from copybot.sol.parser import SOL_MINT
        return {"DUST": 0.01, "BIG": 1.0, SOL_MINT: 100.0}
    s.sol.rpc.token_accounts_full = full
    s.sol.rpc.burn_and_close = burn
    s.sol.jup.prices = px
    n, back = asyncio.run(s.sol.clean_dust(s.db.get_user(OWNER)))
    assert sorted(burned) == ["DUST", "EMPTY"] and n == 2 and back > 0.004


def test_raptor_fallback_pumpportal_down_and_trader_left(tmp_path):
    from copybot.db import ref_id
    from copybot.sol.chain import ChainError
    s, ctx, sent = ready(tmp_path)
    _two_leaders(s)
    u = s.db.get_user(OWNER)

    async def no_route(*a, **k):
        raise ChainError("Jupiter: No routes found")
    s.sol.jup.quote = no_route

    class FakeRaptor:
        calls = 0

        async def quote(self, i, o, amount, slip):
            FakeRaptor.calls += 1
            return {"amountOut": str(amount * 1000 // 10 ** 6 if i.startswith("So111") else amount // 1000)}
    s.sol.raptor = FakeRaptor()
    # ćwiczenia: brak trasy w Jupiterze → wycena z Raptora (ta sama droga co na prawdziwych)
    f = asyncio.run(s.sol.execute(u, "buy", TOKEN, 50_000_000, decimals=6))
    assert FakeRaptor.calls == 1 and f.tokens > 0
    # PumpPortal niedostępny → czytelne pominięcie, nie błąd aplikacji
    s.sol.raptor = None

    class DeadPump:
        async def tx(self, *a, **k):
            raise ChainError("PumpPortal niedostępny (ClientConnectorError)")
    s.sol.pump = DeadPump()
    s.db.update_user(OWNER, sol_live=1)

    async def zero(*a, **k):
        return 0
    orig_raw = s.sol.token_raw
    s.sol.token_raw = zero
    s.sol.rpc.balance = lambda pub: asyncio.sleep(0, 10 ** 9)
    import pytest
    from copybot.sol.engine import Skip
    with pytest.raises(Skip, match="brak trasy"):
        asyncio.run(s.sol.execute(s.db.get_user(OWNER), "sell", TOKEN, 1000, decimals=6))
    s.db.update_user(OWNER, sol_live=0)
    s.sol.token_raw = orig_raw
    # trader wyszedł: on sprzedał wszystko > 90 s temu, a u Ciebie coś zostało → tpsl sprzedaje resztę
    from copybot.sol import axiom as AXm
    lids = [r["id"] for r in s.db._q("SELECT id FROM leaders WHERE wallet = ?", (WALLET,))]
    s.sol.jup.quote = __import__("test_sol").FakeJup().quote
    asyncio.run(s.sol.on_swap(WALLET, swap("buy", 0.1, "tl1"), time.monotonic()))
    assert s.sol.paper(OWNER).get(TOKEN, 0) > 0
    assert not AXm.trader_left(s, s.db.get_user(OWNER), TOKEN)  # trader dalej trzyma
    for lid in lids:
        rid = ref_id(lid)
        s.sol.paper_apply(rid, {TOKEN: -s.sol.paper(rid).get(TOKEN, 0)})
        s.sol.record(rid, lid, None, "sell", TOKEN, 1.0, 1000, "filled", "1", True)
        s.db._q("UPDATE sol_trades SET ts = ts - 200000 WHERE tg_id = ? AND side = 'sell'", (rid,))
    assert AXm.trader_left(s, s.db.get_user(OWNER), TOKEN)
    jctx = SimpleNamespace(application=ctx.application, bot=AsyncMock())
    asyncio.run(AXm.tpsl_job(jctx))
    assert s.sol.paper(OWNER).get(TOKEN, 0) == 0 and any("TRADER WYSZEDŁ" in t for _, t in sent)


def test_wikix_setup_once(tmp_path):
    from copybot.sol import autopilot as AP
    s, ctx, sent = ready(tmp_path)
    s.db.ensure_user(AP.WIKIX, "wikix", 0.0, "USDT")
    s.sol.wallet(AP.WIKIX)
    bad = s.db.create_leader("🏆💰📈 Top 14 ocena+zysk+zwrot 30d DOBRY PO", "sol", AP.WIKIX, "active", wallet=WALLET)
    s.db.follow(AP.WIKIX, bad, True)
    jctx = SimpleNamespace(application=ctx.application, bot=AsyncMock())
    asyncio.run(AP.wikix_setup_once(jctx))
    u = s.db.get_user(AP.WIKIX)
    assert u["sol_safe"] == 1 and u["sol_max_pos"] == 8 and u["sol_min_buy"] == 0.015 and u["sol_max"] == 0.12
    assert u["sol_autopilot"] == 1 and u["sol_ladder"] == 1 and u["sol_risk"] == 0 and u["sol_reserve_pct"] == 20
    assert not (s.db.follow_row(AP.WIKIX, bad) or {"copy": 0})["copy"]
    assert s.db.get_state("wikix_setup_v1")


def test_planned_balance_and_wikix_plan(tmp_path):
    from copybot.sol import autocfg as AC, autopilot as AP
    s, ctx, sent = ready(tmp_path)
    assert AC.planned_balance(s, OWNER, 0.02) == 0.02
    AC.set_planned_balance(s, OWNER, 0.75)
    assert AC.planned_balance(s, OWNER, 0.02) == 0.75   # przed wpłatą – liczy jak przy 200 zł
    assert AC.planned_balance(s, OWNER, 0.7) == 0.7      # wpłacone – znów prawdziwe saldo
    assert AC.planned_balance(s, OWNER, 0.02) == 0.02    # plan zdjęty
    s.db.ensure_user(AP.WIKIX, "wikix", 0.0, "USDT")
    s.sol.wallet(AP.WIKIX)
    jctx = SimpleNamespace(application=ctx.application, bot=AsyncMock())
    asyncio.run(AP.wikix_plan_once(jctx))
    u = s.db.get_user(AP.WIKIX)
    assert u["sol_max_pos"] == 8 and u["sol_max"] == 0.12 and u["sol_autopilot"] == 1
    assert u["sol_autocfg_bal"] == 0.75
    assert AC.planned_balance(s, AP.WIKIX, 0.02) == 0.75


def test_speed_raptor_when_jupiter_busy_cheap_guards_first_and_jito_regions(tmp_path):
    import pytest
    from copybot.sol.chain import ChainError, Jito, Jupiter
    from copybot.sol.engine import Skip
    s, ctx, sent = ready(tmp_path)
    u = s.db.get_user(OWNER)
    calls = {"jup": 0, "raptor": 0}
    orig = s.sol.jup.quote

    async def jq(*a, **k):
        calls["jup"] += 1
        return await orig(*a, **k)
    s.sol.jup.quote = jq

    class FakeRaptor:
        async def quote(self, i, o, amount, slip):
            calls["raptor"] += 1
            return {"amountOut": "123"}
    s.sol.raptor = FakeRaptor()
    s.sol.jup.busy = lambda: True   # okno Jupitera pełne → od razu Raptor, bez stania w kolejce
    q = asyncio.run(s.sol.fast_quote("So11111111111111111111111111111111111111112", TOKEN, 10_000_000, 1500))
    assert "_raptor" in q and calls == {"jup": 0, "raptor": 1}
    s.sol.jup.busy = lambda: False
    asyncio.run(s.sol.fast_quote("So11111111111111111111111111111111111111112", TOKEN, 10_000_000, 1500))
    assert calls["jup"] == 1

    # tanie filtry (baza) odrzucają zakup bez żadnej wyceny
    s.db.update_user(OWNER, sol_max_adds=1)
    s.sol.record(OWNER, None, None, "buy", TOKEN, 0.1, 1000, "filled", "x", not s.sol.is_live(u))
    with pytest.raises(Skip):
        s.sol.guard_db(s.db.get_user(OWNER), swap("buy", 0.1, "gd1"))

    # Jito: jeden adres block-engine → wysyłka do kilku regionów naraz, wygrywa pierwszy udany
    j = Jito("https://amsterdam.mainnet.block-engine.jito.wtf/api/v1/transactions", None)
    assert len(j.urls) == 4 and j.urls[0].startswith("https://amsterdam.") and any("frankfurt" in x for x in j.urls)
    assert all(x.endswith("/api/v1/transactions") for x in j.urls)

    async def one(url, body):
        if "amsterdam" in url:
            raise ChainError("Jito: rate limited")
        return "SIG"
    j._send_one = one
    assert asyncio.run(j.send(b"tx")) == "SIG"
    assert len(Jito("https://example.com/tx", None).urls) == 1

    # ceny: DexScreener najpierw, Jupiter tylko dla brakujących
    jup = Jupiter("https://api.jup.ag", "", None)

    class Dex:
        async def prices(self, mints):
            return {"A": 1.5}
    jup.dex = Dex()
    asked = []

    async def req(method, path, bg=False, **kw):
        asked.append(kw["params"]["ids"])
        return 200, {"B": {"usdPrice": 2.0}}
    jup._request = req
    assert asyncio.run(jup.prices(["A", "B"])) == {"A": 1.5, "B": 2.0} and asked == ["B"]


def test_dead_tokens_rug_pull_zero_value_hidden_and_cleanable(tmp_path):
    from copybot.sol import axiom as AX, extras as EX
    from copybot.sol.chain import ChainError
    s, ctx, sent = ready(tmp_path)
    u = s.db.get_user(OWNER)
    s.sol.wallet(OWNER)
    paper = not s.sol.is_live(u)
    RUG, OK = "RUGmint1111111111111111111111111111111111111", TOKEN
    for m in (RUG, OK):
        s.sol.record(OWNER, None, None, "buy", m, 0.1, 1000, "filled", "x", paper)
    s.sol.paper_apply(OWNER, {RUG: 1_000_000_000, OK: 1_000_000_000})
    s.db._q("INSERT OR REPLACE INTO sol_tokens (mint, symbol, decimals) VALUES (?, 'RUG', 6)", (RUG,))

    class Raptor:
        async def quote(self, i, o, amount, slip):
            if i == RUG:
                raise ChainError("Raptor: Failed to get quote: No multi-hop route found")
            return {"amountOut": "1"}
    s.sol.raptor = Raptor()
    orig = s.sol.jup.quote

    async def jq(i, o, amount, slip, restrict=True):
        if i == RUG:
            raise ChainError("Jupiter: No routes found")
        return await orig(i, o, amount, slip)
    s.sol.jup.quote = jq
    jctx = SimpleNamespace(application=ctx.application, bot=AsyncMock())
    asyncio.run(EX.dead_job(jctx))
    assert not s.sol.is_dead(RUG)            # 1. sprawdzenie – dopiero podejrzany (świeży token bez trasy)
    reg = s.sol._dead_reg()
    reg[RUG]["t"] -= 6 * 60_000              # minęło 5 min
    asyncio.run(EX.dead_job(jctx))
    assert s.sol.is_dead(RUG) and not s.sol.is_dead(OK)
    assert any("RUG PULL" in t for _, t in sent)
    # po restarcie – z bazy
    s.sol.__dict__.pop("_dead", None)
    assert s.sol.is_dead(RUG)
    pf = asyncio.run(AX.portfolio(s, s.db.get_user(OWNER)))
    assert RUG not in [p["mint"] for p in pf["positions"]] and [p["mint"] for p in pf["dead"]] == [RUG]
    assert RUG not in asyncio.run(s.sol.values_sol({RUG: 1_000_000_000}))
    s.sol._pos_cache = {}
    assert asyncio.run(s.sol.open_positions_now(s.db.get_user(OWNER))) == 1
    n, back, names = asyncio.run(s.sol.clean_dead(s.db.get_user(OWNER)))
    assert n == 1 and s.sol.paper(OWNER).get(RUG, 0) == 0 and s.sol.paper(OWNER).get(OK, 0) > 0
    assert asyncio.run(AX.portfolio(s, s.db.get_user(OWNER)))["dead"] == []



def test_rpc_token_balance_light_query_and_cached_full_list():
    import base64 as b64
    from copybot.sol.chain import Rpc, ata_address
    owner, mint = "GJY7jKMHWjtZCesQJdVGykWAaE4affdXJdH4geesLMmu", "2cHbrFdA3qHPA6gcoeg9qxs5CrWCkSZ7DbuE91zCZYWM"
    r = Rpc("http://x", None, 0)
    calls = []
    data = bytes(64) + (935305020454).to_bytes(8, "little") + bytes(93)

    async def call(method, params=None):
        calls.append(method)
        if method == "getMultipleAccounts":
            assert params[0][0] == ata_address(owner, mint, "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
            return {"value": [{"data": [b64.b64encode(data).decode(), "base64"]}, None]}
        return {"value": []}
    r.call = call
    assert asyncio.run(r.token_balance(owner, mint)) == 935305020454
    assert calls == ["getMultipleAccounts"]          # bez ciężkiego getTokenAccountsByOwner

    async def both():
        return await asyncio.gather(r.token_accounts(owner), r.token_accounts(owner))
    calls.clear()
    asyncio.run(both())
    assert calls.count("getTokenAccountsByOwner") == 2   # 2 programy tokenów, ale jedno pobranie dla obu wywołań


def test_trader_pause_after_3_losses_and_chase_v2(tmp_path):
    import pytest
    from copybot.sol import autopilot as AP
    from copybot.sol.engine import Skip
    s, ctx, sent = ready(tmp_path)
    u = s.db.get_user(OWNER)
    paper = not s.sol.is_live(u)
    lid = s.db.create_leader("Wieloryb", "sol", OWNER, "active", wallet=WALLET)
    lead = {"id": lid, "name": "Wieloryb"}
    sw = swap("buy", 0.1, "p1")
    for i in range(2):
        s.sol.record(OWNER, lid, f"x{i}", "sell", TOKEN, 0.05, 100, "filled", "x", paper, pnl=-0.02)
    s.sol.guard_db(u, sw, lead)                      # 2 straty – jeszcze kopiujemy
    s.sol.record(OWNER, lid, "x3", "sell", TOKEN, 0.05, 100, "filled", "x", paper, pnl=-0.01)
    with pytest.raises(Skip, match="pauza tradera"):
        s.sol.guard_db(u, sw, lead)
    s.sol.record(OWNER, lid, "x4", "sell", TOKEN, 0.05, 100, "filled", "x", paper, pnl=0.03)
    s.sol.guard_db(u, sw, lead)                      # zysk przerywa serię
    s.db.update_user(OWNER, sol_chase=30, sol_min_hold=30)
    asyncio.run(AP.chase_v2_once(SimpleNamespace(application=ctx.application)))
    u = s.db.get_user(OWNER)
    assert u["sol_chase"] == 10 and u["sol_min_hold"] == 45
    s.db.update_user(OWNER, sol_chase=50)
    asyncio.run(AP.chase_v2_once(SimpleNamespace(application=ctx.application)))  # tylko raz
    assert s.db.get_user(OWNER)["sol_chase"] == 50


def test_safety_v3_once_sets_limits_for_everyone(tmp_path):
    from copybot.sol import autopilot as AP
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    s.db.update_user(OWNER, sol_day_limit=0, sol_streak=0)
    s.sol.paper_apply(OWNER, {"So11111111111111111111111111111111111111112": 400 * 10**9})  # zawyżone demo
    asyncio.run(AP.safety_v3_once(SimpleNamespace(application=ctx.application)))
    u = s.db.get_user(OWNER)
    start = u["sol_paper_start"] or 5.0
    assert u["sol_streak"] == 5 and abs(u["sol_day_limit"] - round(start * 0.18, 3)) < 1e-9
    assert any("NOWE BEZPIECZNIKI" in t for _, t in sent)


def test_fastswap_pump_template_build_and_paper_curve(tmp_path):
    import base64 as b64
    import struct
    from solders.keypair import Keypair
    from solders.transaction import VersionedTransaction
    from copybot.sol import fastswap as F
    from copybot.sol.parser import parse_swap
    tx = json.load(open(Path(__file__).parent / "fixtures" / "pump_buy_tx.json"))
    trader, mint = "GLSCB2DeQAKcSD79nSSXm4F4qAheWDuJswiT8xXUZ6TN", "B6CP6Edh4rGKKH7Q9KUQUSKX8UU614nW3sfWmh92pump"
    sw = parse_swap(tx, trader)
    assert sw and sw.side == "buy" and sw.mint == mint and sw.slot == 472881317
    tpl = sw.pump
    assert tpl["kind"] == "buy_exact_sol_in" and len(tpl["accounts"]) == 18
    kp = Keypair()
    me = str(kp.pubkey())
    accs = F._swap_accounts(tpl, me)
    keys = [str(a.pubkey) for a in accs]
    assert trader not in keys and me in keys
    assert str(F.ata(me, mint, tpl["token_program"])) in keys and str(F.user_volume(me)) in keys
    assert keys[16] == tpl["accounts"][16] and keys[17] == tpl["accounts"][17]  # konta niezależne od portfela – bez zmian
    raw = F.build(tpl, kp, "buy", 10_000_000, 1, "11111111111111111111111111111111", tip_lamports=50_000,
                  tip_account="96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5")
    vt = VersionedTransaction.from_bytes(raw)
    ixs = vt.message.instructions
    assert len(ixs) == 5  # 2× compute budget, konto tokena, Pump.fun, napiwek
    assert bytes(ixs[3].data)[:8] == F.BUY_EXACT_SOL and struct.unpack_from("<Q", bytes(ixs[3].data), 8)[0] == 10_000_000
    assert F.build(tpl, kp, "sell", 1, 1, "11111111111111111111111111111111") is None  # zła strona szablonu
    # cena z krzywej: więcej SOL → więcej tokenów, ale drożej za sztukę
    c = {"vt": 891236679678553, "vs": 36118352779, "rt": 611336679678553, "rs": 6118352779, "complete": False}
    a, b = F.tokens_for_sol(c, 10**8), F.tokens_for_sol(c, 10**9)
    assert 0 < a < b and 10**9 / b > 10**8 / a
    # ćwiczenia: ta sama cena z krzywej co na prawdziwych SOL
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    data = bytes(8) + struct.pack("<5Q", c["vt"], c["vs"], c["rt"], c["rs"], 10**15) + b"\x00" + bytes(117)

    async def call(method, params=None):
        assert method == "getAccountInfo"
        return {"value": {"data": [b64.b64encode(data).decode(), "base64"]}}
    s.sol.rpc.call = call
    s.db.update_user(OWNER, sol_chase=0)
    f = asyncio.run(s.sol.execute(s.db.get_user(OWNER), "buy", mint, 50_000_000, decimals=6, fallback=sw))
    exp = F.tokens_for_sol(c, 50_000_000)
    assert f.note == "⚡ Pump.fun w bocie" and abs(f.tokens * 10**6 - exp * (1 - s.sol.paper_slip("buy"))) / exp < 0.001


def test_trader_health_overview_states_and_issues(tmp_path):
    from copybot.db import ref_id
    from copybot.sol import health as HL
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    u = s.db.get_user(OWNER)
    paper = not s.sol.is_live(u)
    a = s.db.create_leader("Top 5 ocena", "sol", OWNER, "active", wallet=WALLET)
    b = s.db.create_leader("Top 5 ocena", "sol", OWNER, "active", wallet=W2)
    s.db.follow(OWNER, a, True)
    s.db.follow(OWNER, b, False)
    for i in range(3):  # 3 straty z rzędu na A → pauza
        s.sol.record(OWNER, a, f"l{i}", "sell", TOKEN, 0.05, 100, "filled", "x", paper, pnl=-0.01)
    s.sol.record(ref_id(a), a, "r1", "buy", TOKEN, 1, 100, "filled", "x", True)  # jego świeży ruch
    for i in range(4):
        s.sol.record(OWNER, a, f"k{i}", "buy", TOKEN, 0, 0, "skipped", f"🛡 ten token kupiłeś już {i}× w 24 h – x", paper)
    h = HL.overview(s, u, [a, b])
    assert h[a]["state"] == "paused" and any("pauza" in i["text"] for i in h[a]["issues"])
    assert any("tracisz" in i["text"] for i in h[a]["issues"]) and h[a]["me"]["sells"] == 3
    assert h[a]["skipped"]["n"] == 4 and h[a]["skipped"]["top"][0][1] == 4   # „3×”, „4×” liczone jako jeden powód
    assert h[b]["state"] == "watch"
    items = [{"name": "Top 5 ocena", "wallet": WALLET}, {"name": "Top 5 ocena", "wallet": W2}]
    HL.unique_names(items)
    assert items[0]["name"] != items[1]["name"] and items[0]["name"].endswith(WALLET[-4:])


def test_reset_demo_2sol_once(tmp_path):
    from copybot.db import now_ms
    from copybot.sol import autopilot as AP
    from copybot.sol.parser import SOL_MINT
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    s.sol.paper_apply(OWNER, {SOL_MINT: 400 * 10**9, TOKEN: 5000})
    s.sol.record(OWNER, None, None, "sell", TOKEN, 29.0, 1, "filled", "fikcja", True, pnl=28.0)
    s.db._q("INSERT INTO sol_equity VALUES (?,?,?,1)", (OWNER, now_ms() - 3600_000, 438.0))
    asyncio.run(AP.reset_demo_2sol_once(SimpleNamespace(application=ctx.application)))
    u = s.db.get_user(OWNER)
    assert s.sol.paper(OWNER) == {SOL_MINT: 2 * 10**9}
    assert not s.db._q("SELECT 1 FROM sol_trades WHERE tg_id = ? AND paper = 1 AND info = 'fikcja'", (OWNER,))
    assert not s.db._q("SELECT 1 FROM sol_equity WHERE tg_id = ? AND paper = 1", (OWNER,))
    assert u["sol_paper_start"] == 2.0 and u["sol_autopilot"] == 1 and u["sol_day_limit"] == 0.36 and u["sol_streak"] == 5
    assert any("OD NOWA" in t for _, t in sent)


def test_rebuild_demo_traders_once(tmp_path, monkeypatch):
    from copybot.sol import autopilot as AP
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    idle = s.db.create_leader("Stary", "sol", OWNER, "active", wallet=W2)
    s.db.follow(OWNER, idle, True)
    good = [{"wallet": WALLET, "name": "Dobry", "pnl": 10.0, "pnl_usd": None, "activity": 90}]
    monkeypatch.setattr(AP, "candidates", lambda s, why=None: good)
    asyncio.run(AP.rebuild_demo_traders_once(SimpleNamespace(application=ctx.application)))
    from copybot.sol.api import saved_list
    copy = [it["wallet"] for it in saved_list(s, OWNER) if it["status"] == "copy"]
    assert WALLET in copy and W2 not in copy
    assert any("NOWY SKŁAD" in t for _, t in sent)


def test_candidates_skip_traders_bot_sees_idle(tmp_path, monkeypatch):
    from copybot.db import now_ms
    from copybot.sol import autopilot as AP
    s, ctx, sent = ready(tmp_path)
    rows = [{"wallet": WALLET, "pnl": 5.0, "pnl_usd": None, "activity": 90, "last": None},
            {"wallet": W2, "pnl": 5.0, "pnl_usd": None, "activity": 90, "last": None}]
    monkeypatch.setattr(AP.LB, "top", lambda s, period, sort, kind=None, limit=None: rows if period == 7 else [])
    lid = s.db.create_leader("Cichy", "sol", OWNER, "active", wallet=W2)
    s.db.follow(OWNER, lid, True)
    s.db._q("UPDATE follows SET created_at = ? WHERE leader_id = ?", (now_ms() - 5 * 86_400_000, lid))
    why = AP.Counter()
    out = [r["wallet"] for r in AP.candidates(s, why)]
    assert out == [WALLET] and why["bot nie widzi ruchów >48h"] == 1   # śledzony 5 dni, zero ruchów


def test_lab_shadow_copy_metrics_and_verdicts(tmp_path, monkeypatch):
    from copybot.sol import autopilot as AP
    from copybot.sol import lab as LABM
    from copybot.sol.parser import SOL_MINT
    s, ctx, sent = ready(tmp_path)
    lab = s.sol.lab = LABM.Lab(s)
    lab.sync([{"wallet": WALLET, "name": "Test", "source": "ranking"}])
    assert WALLET in lab.wallets() and WALLET in s.sol.watched_wallets()   # laboratorium jest nasłuchiwane
    asyncio.run(lab.on_swap(WALLET, swap("buy", 0.5, "lb1")))
    m = lab.member(WALLET)
    uid = LABM.lab_uid(m["id"])
    assert uid < -LABM.LAB_BASE and s.sol.paper(uid).get(TOKEN, 0) > 0
    s.sol.jup.token_usd = 0.2   # cena rośnie
    asyncio.run(lab.on_swap(WALLET, swap("sell", 1.0, "ls1")))
    tr = s.db._q("SELECT side, pnl FROM sol_trades WHERE tg_id = ? ORDER BY id", (uid,))
    assert [r["side"] for r in tr] == ["buy", "sell"] and tr[1]["pnl"] is not None
    ev = s.db._q("SELECT status, gap FROM lab_events WHERE lab_id = ?", (m["id"],))
    assert [e["status"] for e in ev] == ["filled", "filled"]
    res = asyncio.run(lab.compute())
    d = res["members"][0]
    assert d["buys"] == 1 and d["closed"] == 1 and d["verdict"] == "testing"   # za mało danych na werdykt
    assert not any(u_id == uid for u_id, _ in sent)                          # konto testowe nie dostaje wiadomości
    # werdykty
    base = {"limited": 0, "his_buys": 10, "chase_rate": 0.1, "buys": 10, "gap_in": 0.03, "tokens": 10, "rug_rate": 0.1,
            "closed": 8, "gap_out": -0.05, "roi": 0.2, "hours": 48}
    assert LABM.verdict(base)[0] == "best"
    assert LABM.verdict({**base, "chase_rate": 0.6})[1].startswith("cena ucieka")
    assert "drożej" in LABM.verdict({**base, "gap_in": 0.3})[1]
    assert "rug pull" in LABM.verdict({**base, "rug_rate": 0.5})[1]
    assert "traci" in LABM.verdict({**base, "roi": -0.3})[1]
    assert LABM.verdict({**base, "hours": 5})[0] == "testing"
    # dobór: odrzucony przez laboratorium odpada, sprawdzony idzie na początek
    rows = [{"wallet": W2, "pnl": 9.0, "pnl_usd": None, "activity": 90, "last": None},
            {"wallet": WALLET, "pnl": 1.0, "pnl_usd": None, "activity": 90, "last": None},
            {"wallet": "Bad1111111111111111111111111111111111111111", "pnl": 5.0, "pnl_usd": None, "activity": 90, "last": None}]
    monkeypatch.setattr(AP.LB, "top", lambda s, period, sort, kind=None, limit=None: rows if period == 7 else [])
    lab.stats_cache = {"updated": 1, "members": [
        {"wallet": WALLET, "verdict": "best", "score": 15.0, "roi": 0.15, "active": True, "name": "Test"},
        {"wallet": "Bad1111111111111111111111111111111111111111", "verdict": "reject", "reason": "x", "score": -5,
         "roi": -0.3, "active": True}]}
    out = [r["wallet"] for r in AP.candidates(s)]
    assert out == [WALLET, W2]
    assert [r["wallet"] for r in AP.candidates(s, use_lab=False)][0] == W2


def test_rotate_swaps_weak_trader_for_lab_proven(tmp_path, monkeypatch):
    from copybot.sol import autopilot as AP
    from copybot.sol import lab as LABM
    from copybot.sol.api import saved_list
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    ws = ["Aaa1111111111111111111111111111111111111111", "Bbb1111111111111111111111111111111111111111",
          "Ccc1111111111111111111111111111111111111111"]
    for w in ws:
        s.db.follow(OWNER, s.db.create_leader("Stary " + w[:3], "sol", OWNER, "active", wallet=w), True)
    lab = s.sol.lab = LABM.Lab(s)
    lab.stats_cache = {"updated": 1, "members": [
        {"wallet": WALLET, "verdict": "best", "score": 20.0, "roi": 0.25, "active": True, "name": "Gwiazda"},
        {"wallet": ws[1], "verdict": "testing", "score": -3.0, "roi": -0.05, "active": True}]}
    monkeypatch.setattr(AP.LB, "top", lambda s, period, sort, kind=None, limit=None: [])
    res = AP.rotate(s, s.db.get_user(OWNER), 0.1)   # cel: 3 traderów – skład pełny
    copy = {it["wallet"] for it in saved_list(s, OWNER) if it["status"] == "copy"}
    assert WALLET in copy and len(copy) == 3 and any("laboratorium" in o for o in res["off"])
    assert any(n.startswith("🧪 Lab #") for n in res["on"])


def test_close_skips_vanished_accounts_and_lab_stops_bots(tmp_path):
    from solders.keypair import Keypair
    from copybot.sol import lab as LABM
    from copybot.sol.chain import Rpc
    r = Rpc("http://x", None, 0)
    sent_tx = []

    async def call(method, params=None):
        if method == "getMultipleAccounts":   # pierwsze konto już zamknięte (np. przez samą wymianę)
            return {"value": [None, {"owner": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"}]}
        if method == "getLatestBlockhash":
            return {"value": {"blockhash": "11111111111111111111111111111111"}}
        raise AssertionError(method)

    async def sac(tx, timeout=45, also=None):
        sent_tx.append(tx)
        return "sig", 0.1
    r.call, r.send_and_confirm = call, sac
    accs = [(str(Keypair().pubkey()), "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"),
            (str(Keypair().pubkey()), "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")]
    assert asyncio.run(r.close_token_accounts(Keypair(), accs)) == 1 and len(sent_tx) == 1
    # laboratorium: trader z > PER_HOUR ruchami/h przestaje być nasłuchiwany i jest odrzucony
    s, ctx, sent = ready(tmp_path)
    lab = s.sol.lab = LABM.Lab(s)
    lab.sync([{"wallet": WALLET, "name": "Bot", "source": "ranking"}])
    lab._rate[WALLET] = __import__("collections").deque([time.monotonic()] * LABM.PER_HOUR)
    asyncio.run(lab.on_swap(WALLET, swap("buy", 0.5, "bx")))
    assert WALLET not in lab.wallets()
    lab.sync([{"wallet": WALLET, "name": "Bot", "source": "ranking"}])   # nie wraca przy kolejnym składzie
    assert WALLET not in lab.wallets()
    d = asyncio.run(lab.compute())["members"][0]
    assert d["verdict"] == "reject" and "bot" in d["reason"]


def test_rpc_and_watcher_fallback_when_helius_refuses(tmp_path):
    from copybot.sol import lab as LABM
    from copybot.sol.chain import Rpc
    calls = []

    class Resp:
        def __init__(self, status, data=None):
            self.status, self._d = status, data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def json(self, content_type=None):
            return self._d

    class Sess:
        def post(self, url, json=None):
            calls.append(url)
            return Resp(429) if "helius" in url else Resp(200, {"result": {"value": 7}})

    r = Rpc("https://mainnet.helius-rpc.com/?api-key=x", Sess(), 0)
    r.fallbacks, r.fallback = ["https://public.example"], "https://public.example"
    import copybot.sol.chain as C
    orig = C.asyncio.sleep

    async def fast(_):
        return None
    C.asyncio.sleep = fast
    try:
        assert asyncio.run(r.balance("x")) == 7 and r.degraded            # główny 429 → zapasowy
        n = len(calls)
        assert asyncio.run(r.balance("x")) == 7 and calls[n:] == ["https://public.example"]  # od razu zapasowy
    finally:
        C.asyncio.sleep = orig
    # laboratorium działa na zapasowym węźle; czeka tylko, gdy przeciążony jest i zapasowy
    s, ctx, sent = ready(tmp_path)
    lab = s.sol.lab = LABM.Lab(s)
    lab.sync([{"wallet": WALLET, "name": "T", "source": "ranking"}])
    s.sol.rpc.degraded = True
    assert WALLET in lab.wallets()
    s.sol.rpc.fallback_limited_until = time.monotonic() + 60
    assert lab.wallets() == set()



def test_rpc_probe_in_background_and_escalating_window():
    from copybot.sol.chain import Rpc
    calls = []

    class Resp:
        def __init__(self, status, data=None):
            self.status, self._d = status, data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def json(self, content_type=None):
            return self._d

    class Sess:
        def post(self, url, json=None):
            calls.append((url, json["method"]))
            return Resp(429) if "helius" in url else Resp(200, {"result": {"value": 5}})

    import copybot.sol.chain as C
    orig = C.asyncio.sleep

    async def fast(_):
        return None

    async def scenario():
        r = Rpc("https://mainnet.helius-rpc.com/?api-key=x", Sess(), 0)
        r.fallbacks, r.fallback = ["https://public.example"], "https://public.example"
        assert await r.balance("x") == 5 and r.degraded and r.degraded_streak == 1
        r.degraded_until = 0  # okno minęło
        calls.clear()
        assert await r.balance("x") == 5                        # to zapytanie od razu zapasowym
        for _ in range(5):
            await orig(0)
        assert calls[0] == ("https://public.example", "getBalance")
        assert ("https://mainnet.helius-rpc.com/?api-key=x", "getSlot") in calls   # próba głównego w tle, 1 zapytanie
        assert calls.count(("https://mainnet.helius-rpc.com/?api-key=x", "getSlot")) == 1
        assert r.degraded_streak == 2                            # okno rośnie
    C.asyncio.sleep = fast
    try:
        asyncio.run(scenario())
    finally:
        C.asyncio.sleep = orig


def test_fix_dec3_caps_demo_buys_and_rotates_flippers(tmp_path, monkeypatch):
    from copybot.sol import autopilot as AP
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    s.db.update_user(OWNER, sol_max=0.5, sol_reserve_pct=0, sol_paper_start=2.0, sol_autopilot=1)
    monkeypatch.setattr(AP, "candidates", lambda s, why=None, use_lab=True: [])
    asyncio.run(AP.fix_dec3_once(SimpleNamespace(application=ctx.application)))
    u = s.db.get_user(OWNER)
    assert u["sol_max"] == 0.2 and u["sol_reserve_pct"] == 20



def test_rpc_rotates_through_fallbacks():
    from copybot.sol.chain import Rpc

    class Resp:
        def __init__(self, status, data=None):
            self.status, self._d = status, data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def json(self, content_type=None):
            return self._d

    calls = []

    class Sess:
        def post(self, url, json=None):
            calls.append(url)
            return Resp(200, {"result": {"value": 9}}) if "good" in url else Resp(429)

    import copybot.sol.chain as C
    orig = C.asyncio.sleep

    async def fast(_):
        return None

    async def scenario():
        r = Rpc("https://mainnet.helius-rpc.com/?api-key=x", Sess(), 0)
        r.fallbacks = ["https://bad.example", "https://good.example"]
        r.fallback = r.fallbacks[0]
        assert await r.balance("x") == 9 and r.fallback == "https://good.example"   # przeskok na działający
        calls.clear()
        assert await r.balance("x") == 9 and calls == ["https://good.example"]       # od razu działający
    C.asyncio.sleep = fast
    try:
        asyncio.run(scenario())
    finally:
        C.asyncio.sleep = orig


def test_background_queries_use_free_nodes_first():
    from copybot.sol.chain import Rpc

    class Resp:
        def __init__(self, status, data=None):
            self.status, self._d = status, data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def json(self, content_type=None):
            return self._d

    calls = []

    class Sess:
        def post(self, url, json=None):
            calls.append(url)
            return Resp(200, {"result": {"slot": 1}})

    async def scenario():
        r = Rpc("https://mainnet.helius-rpc.com/?api-key=x", Sess(), 0)
        r.fallbacks, r.fallback = ["https://free.example"], "https://free.example"
        await r.transaction("sig", background=True)     # 🧪 laboratorium → darmowy węzeł
        await r.transaction("sig")                      # prawdziwa kopia → Helius
        assert calls == ["https://free.example", "https://mainnet.helius-rpc.com/?api-key=x"]
    asyncio.run(scenario())


def test_stale_quote_and_insider_are_skipped_on_demo(tmp_path):
    import dataclasses
    import pytest
    from copybot.sol.engine import Skip
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    u = s.db.get_user(OWNER)
    sw = dataclasses.replace(swap("buy", 0.5, "ins1"), slot=1000, ts=1_800_000_010)
    orig = s.sol.jup.quote

    async def stale(i, o, amount, slip, restrict=True, fresh=False):
        q = dict(await orig(i, o, amount, slip))
        q["contextSlot"] = 990          # wycena sprzed bloku tradera (świeża pula)
        return q
    s.sol.jup.quote = stale
    import copybot.sol.engine as E
    real_sleep = E.asyncio.sleep

    async def fast(_):
        return None
    E.asyncio.sleep = fast
    try:
        with pytest.raises(Skip, match="sprzed ruchu tradera"):
            asyncio.run(s.sol.execute(u, "buy", TOKEN, 50_000_000, decimals=6, fallback=sw))
    finally:
        E.asyncio.sleep = real_sleep
    s.sol.jup.quote = orig
    # insider: zakup 1 s po utworzeniu tokena
    async def full(mint):
        return {"firstPool": {"createdAt": "2027-01-15T08:00:09Z"}}
    s.sol.jup.token_full = full
    import datetime
    t0 = datetime.datetime(2027, 1, 15, 8, 0, 10, tzinfo=datetime.UTC).timestamp()
    why = asyncio.run(s.sol.insider_reason(dataclasses.replace(sw, ts=int(t0))))
    assert why and why.startswith("🚩 insider")
    assert asyncio.run(s.sol.insider_reason(dataclasses.replace(sw, ts=int(t0) + 600))) is None
    from copybot.sol import lab as LABM
    d = {"limited": 0, "insider": 3, "his_buys": 5, "chase_rate": 0, "buys": 2, "gap_in": 0, "tokens": 2,
         "rug_rate": 0, "closed": 2, "gap_out": 0, "roi": 1.7, "hours": 48}
    assert LABM.verdict(d)[0] == "reject" and "insider" in LABM.verdict(d)[1]


def test_credibility_calibration_and_stale_sell(tmp_path):
    import dataclasses
    import pytest
    from copybot.db import now_ms
    from copybot.sol import health as HL
    from copybot.sol.engine import Skip
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    FR = 777000111
    s.db.ensure_user(FR, "live", 0.0, "USDT")
    t = now_ms()
    for i in range(6):   # ćwiczenia kupują 20% taniej niż prawdziwe SOL na tych samych tokenach
        m = f"MINT{i}"
        s.db._q("INSERT INTO sol_trades (tg_id, side, mint, sol, tokens, status, info, paper, ts) VALUES "
                "(?, 'buy', ?, 0.08, 100, 'filled', 'x', 1, ?)", (OWNER, m, t))
        s.db._q("INSERT INTO sol_trades (tg_id, side, mint, sol, tokens, status, info, paper, ts) VALUES "
                "(?, 'buy', ?, 0.10, 100, 'filled', 'x', 0, ?)", (FR, m, t + 30_000))
    pv = HL.paper_vs_live(s)
    assert pv["buy"]["n"] == 6 and pv["buy"]["median"] == 0.8
    s.sol.paper_slip = type(s.sol).paper_slip.__get__(s.sol)
    asyncio.run(HL.calibrate_job(SimpleNamespace(application=ctx.application)))
    assert s.sol.calib == {"buy": 0.2} and abs(s.sol.paper_slip("buy") - 0.22) < 1e-9
    # sprzedaż po wycenie sprzed sprzedaży tradera → ćwiczenia pomijają
    s.sol.paper_slip = lambda side: 0.0
    s.sol.paper_apply(OWNER, {TOKEN: 1000})
    orig = s.sol.jup.quote

    async def stale(i, o, amount, slip, restrict=True, fresh=False):
        q = dict(await orig(i, o, amount, slip))
        q["contextSlot"] = 5
        return q
    s.sol.jup.quote = stale
    import copybot.sol.engine as E
    real = E.asyncio.sleep

    async def fast(_):
        return None
    E.asyncio.sleep = fast
    try:
        with pytest.raises(Skip, match="sprzed ruchu tradera"):
            asyncio.run(s.sol.execute(s.db.get_user(OWNER), "sell", TOKEN, 1000, decimals=6,
                                      fallback=dataclasses.replace(swap("sell", 1.0, "ss1"), slot=10)))
    finally:
        E.asyncio.sleep = real


def test_reset_demo_v4_disables_fake_lab_trader(tmp_path, monkeypatch):
    from copybot.sol import autopilot as AP
    from copybot.sol.api import saved_list
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    s.db.save_wallets(OWNER, [(WALLET, "🧪 Lab #1 (+170% kopia)", None)], "lab")
    s.db.follow(OWNER, s.db.create_leader("🧪 Lab #1 (+170% kopia)", "sol", OWNER, "active", wallet=WALLET), True)
    monkeypatch.setattr(AP, "candidates", lambda s, why=None, use_lab=True: [])
    asyncio.run(AP.reset_demo_v4_once(SimpleNamespace(application=ctx.application)))
    it = [x for x in saved_list(s, OWNER) if x["wallet"] == WALLET][0]
    assert it["status"] != "copy" and it["name"].startswith("🚩 insider")
    assert s.sol.paper(OWNER).get("So11111111111111111111111111111111111111112") == 2 * 10**9


def test_holdings_without_full_token_list(tmp_path):
    import base64 as b64
    from copybot.sol.chain import ChainError, ata_address
    s, ctx, sent = ready(tmp_path)
    s.sol.wallet(OWNER)
    s.db.update_user(OWNER, sol_live=1)
    u = s.db.get_user(OWNER)
    pub, _ = s.sol.wallet(OWNER)
    mint = "2cHbrFdA3qHPA6gcoeg9qxs5CrWCkSZ7DbuE91zCZYWM"
    s.sol.record(OWNER, None, None, "buy", mint, 0.1, 5, "filled", "x", False)

    async def blocked(owner, max_age=3.0):
        raise ChainError("getTokenAccountsByOwner: Request blocked")
    ata = ata_address(pub, mint, "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")

    async def call(method, params=None, background=False):
        assert method == "getMultipleAccounts"
        data = bytes(64) + (5_000_000).to_bytes(8, "little") + bytes(93)
        return {"value": [{"data": [b64.b64encode(data).decode(), "base64"]} if a == ata else None for a in params[0]]}
    s.sol.rpc.token_accounts = blocked
    s.sol.rpc.call = call
    from copybot.sol.chain import Rpc
    s.sol.rpc.token_balances = Rpc.token_balances.__get__(s.sol.rpc)
    assert asyncio.run(s.sol.holdings(u)) == {mint: 5_000_000}


def test_watcher_polls_followed_wallets_on_fallback():
    from copybot.sol.watcher import SolWatcher
    handled = []

    class R:
        async def call(self, method, params=None, background=False):
            assert method == "getSignaturesForAddress" and background
            return [{"signature": "S1", "err": None, "blockTime": int(time.time()) - 5}]
    w = SolWatcher("wss://x", "", R(), None, lambda: {"A", "LAB"}, None)
    w.is_followed = lambda x: x == "A"
    w.mode, w.connected, w.polled = "zapasowy", True, 0

    async def hs(wallet, sig, t):
        handled.append((wallet, sig))
    w._handle_sig = hs

    async def scenario():
        task = asyncio.create_task(w._poll_loop())
        for _ in range(20):
            await asyncio.sleep(0.05)
            if handled:
                break
        task.cancel()
    asyncio.run(scenario())
    assert handled == [("A", "S1")]   # tylko kopiowany przez ludzi, laboratorium nie


def test_admin_showcase_demo_account(tmp_path, monkeypatch):
    from copybot.sol import api as API
    from copybot.sol.parser import SOL_MINT
    s, _, _ = ready(tmp_path)
    s.sol.wallet(OWNER)

    async def trending(s_):
        return [{"mint": TOKEN, "symbol": "MEME"}]
    monkeypatch.setattr(API, "trending", trending)

    async def prices(mints):
        return {SOL_MINT: 100.0}
    s.sol.jup.prices = prices

    async def steps(call):
        st, j = await call(FRIEND, "/api/sol/action", {"action": "admin_showcase", "usd": 20000})
        assert st == 400  # tylko admin
        st, j = await call(OWNER, "/api/sol/action", {"action": "admin_showcase", "usd": 20000, "tokens": 1})
        assert st == 200 and "MEME" in j["msg"]
        u = s.db.get_user(OWNER)
        assert u["sol_paper_start"] == 200.0 and not u["sol_live"]       # $20 000 / $100 = 200 SOL ćwiczeń
        assert s.sol.paper(OWNER).get(TOKEN, 0) > 0                       # pozycja kupiona po cenie rynkowej
    run(s, steps)
