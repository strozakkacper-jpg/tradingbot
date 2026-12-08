"""Nasłuch portfeli Solany w czasie rzeczywistym.

Szybka ścieżka (z HELIUS_API_KEY): Helius Enhanced WebSocket `transactionSubscribe` na statusie „processed” –
pełna transakcja przychodzi w powiadomieniu, więc nie ma dodatkowego zapytania getTransaction.
Zapasowa ścieżka: `logsSubscribe` (processed) + getTransaction (confirmed) z szybkimi ponowieniami.
"""
import asyncio
import json
import logging
import os
import time
from collections import OrderedDict
from typing import Awaitable, Callable

import aiohttp

from .chain import TX_VERSION, Rpc
from .parser import Swap, parse_swap

log = logging.getLogger(__name__)
OnSwap = Callable[[str, Swap, float], Awaitable[None]]  # (portfel, wymiana, czas wykrycia – time.monotonic())

# Programy giełd Solany. Transakcję pobieramy tylko wtedy, gdy w logach widać któryś z nich (albo instrukcję
# wymiany) – portfele botów robią setki innych transakcji, a każde pobranie to zapytanie do RPC i milisekundy.
SWAP_PROGRAMS = {
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4",  # Jupiter v6
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",  # Pump.fun (bonding curve)
    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",  # PumpSwap
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",  # Raydium AMM v4
    "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK",  # Raydium CLMM
    "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C",  # Raydium CPMM
    "LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj",  # Raydium LaunchLab
    "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo",  # Meteora DLMM
    "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB",  # Meteora DAMM v1
    "cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG",  # Meteora DAMM v2
    "dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4DuSMaqN",  # Meteora DBC
    "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",  # Orca Whirlpool
    "MoonCVVNZFSYkqNXP6bxHLPL6QQJiMagDL3qcqUQTrG",  # Moonshot
}
SWAP_WORDS = ("Instruction: Swap", "Instruction: Buy", "Instruction: Sell", "Instruction: Route", "Log truncated")


def looks_like_swap(logs: list[str] | None) -> bool:
    if not logs:
        return True  # brak logów – nie ryzykujemy pominięcia
    for line in logs:
        if line.startswith("Program ") and line.split(" ")[1] in SWAP_PROGRAMS:
            return True
        if any(w in line for w in SWAP_WORDS):
            return True
    return False


class SolWatcher:
    def __init__(self, ws_url: str, enhanced_url: str, rpc: Rpc, session: aiohttp.ClientSession,
                 get_wallets: Callable[[], set[str]], on_swap: OnSwap):
        self.ws_url, self.enhanced_url, self.rpc, self.session = ws_url, enhanced_url, rpc, session
        self.get_wallets, self.on_swap = get_wallets, on_swap
        self.is_followed: Callable[[str], bool] = lambda w: True  # main podpina: czy ktoś go naprawdę kopiuje
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        self.mode = "start"  # enhanced | logs
        self.connected = False
        self.enhanced_failed = not enhanced_url
        self.last_error: str | None = None
        self.stats = {"events": 0, "swaps": 0, "filtered": 0, "failed": 0}
        self.last_swap: float | None = None  # time.time() ostatniej wykrytej wymiany
        self.since = time.time()
        self._fetch_sem = asyncio.Semaphore(10)  # nie zalewamy RPC przy portfelach z setkami transakcji
        self.disconnected_at: float | None = None  # kiedy zerwało połączenie – po powrocie nadrabiamy ruchy
        self.backfilled = 0

    FALLBACK_WS_LIST = [u.strip() for u in os.getenv(
        "SOL_WS_FALLBACK", "wss://api.mainnet-beta.solana.com,wss://solana-rpc.publicnode.com").split(",") if u.strip()]
    FALLBACK_WS = FALLBACK_WS_LIST[0] if FALLBACK_WS_LIST else ""

    async def _poll_loop(self):
        """🛟 Gdy nasłuch idzie przez zapasowy (publiczny) węzeł albo nie ma połączenia: co ~10 s ostatnie transakcje
        każdego KOPIOWANEGO tradera. Publiczny WebSocket przyjmuje subskrypcje, ale gubi większość powiadomień
        (8.12: 6–13 ruchów/h zamiast ~160) – odpytywanie nie zgubi żadnego (duplikaty odpadają w _first)."""
        while True:
            try:
                if self.mode != "zapasowy" and self.connected:
                    await asyncio.sleep(5)
                    continue
                wallets = [w for w in self.get_wallets() if self.is_followed(w)]
                t_cycle = time.monotonic()
                errs = 0
                for w in wallets:
                    try:
                        sigs = await self.rpc.call("getSignaturesForAddress",
                                                   [w, {"limit": 5, "commitment": "confirmed"}], background=True)
                    except Exception as e:  # noqa: BLE001
                        sigs, errs = [], errs + 1
                        self._poll_err = str(e)[:140]
                    now = time.time()
                    for x in reversed(sigs or []):
                        bt = x.get("blockTime")
                        if x.get("err") is None and bt and now - bt < 300 and (w, x["signature"]) not in self._seen:
                            self.polled += 1
                            asyncio.create_task(self._handle_sig(w, x["signature"],
                                                                 time.monotonic() - max(now - bt, 0)))
                    await asyncio.sleep(0.25)
                if time.monotonic() - getattr(self, "_poll_logged", 0) > 300:
                    self._poll_logged = time.monotonic()
                    log.info("🛟 Odpytywanie traderów: %d portfeli, nowe ruchy łącznie %d, błędy w cyklu %d%s, "
                             "nieudane pobrania transakcji %d", len(wallets), self.polled, errs,
                             f" ({getattr(self, '_poll_err', '')})" if errs else "", self.stats.get("fetch_failed", 0))
                await asyncio.sleep(max(10 - (time.monotonic() - t_cycle), 1))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.debug("Odpytywanie traderów: %s", e)
                await asyncio.sleep(10)

    async def run(self):
        self.polled = 0
        asyncio.create_task(self._poll_loop())
        backoff = 1
        refused = 0  # odmowy z rzędu (429) głównego węzła
        self.fallback_until = 0.0
        self.fallback_streak = 0
        while True:
            try:
                if time.monotonic() < self.fallback_until:
                    # 🛟 główny węzeł odmawia (np. wyczerpany limit planu Helius) – nasłuch przez publiczny węzeł Solany
                    self.mode = "zapasowy"
                    await self._session(self.FALLBACK_WS, enhanced=False)
                elif not self.enhanced_failed:
                    self.mode = "enhanced"
                    await self._session(self.enhanced_url, enhanced=True)
                else:
                    self.mode = "logs"
                    await self._session(self.ws_url, enhanced=False)
                    self.fallback_streak = 0  # główny działał – następna awaria zaczyna od 15 min
                backoff = 1
            except asyncio.CancelledError:
                raise
            except aiohttp.WSServerHandshakeError as e:
                self.last_error = str(e)[:200]
                if self.mode == "enhanced" and e.status in (401, 403, 404):
                    # darmowy plan Helius nie ma Enhanced WebSocket – od razu przechodzimy na logsSubscribe
                    self.enhanced_failed = True
                    log.warning("Helius Enhanced WebSocket niedostępny w Twoim planie (HTTP %s) – używam logsSubscribe",
                                e.status)
                    continue
                log.warning("Solana WebSocket (%s): odmowa połączenia %s – ponawiam za %ss", self.mode, e.status, backoff)
                if self.mode == "zapasowy" and len(self.FALLBACK_WS_LIST) > 1:
                    # zapasowy też odmawia – następny z listy
                    self.FALLBACK_WS_LIST.append(self.FALLBACK_WS_LIST.pop(0))
                    self.FALLBACK_WS = self.FALLBACK_WS_LIST[0]
                    log.warning("Solana: zapasowy nasłuch → %s", self.FALLBACK_WS.split("//")[-1].split("/")[0])
                if self.mode != "zapasowy":
                    refused += 1
                    if refused >= 3 and self.FALLBACK_WS and self.FALLBACK_WS != self.ws_url:
                        # główny nie wraca – coraz rzadziej sprawdzamy (każdy powrót to krótka przerwa w nasłuchu)
                        mins = (15, 30, 60, 120)[min(self.fallback_streak, 3)]
                        self.fallback_streak += 1
                        log.warning("Solana: główny węzeł odmawia %d× z rzędu – nasłuch przez zapasowy (publiczny) "
                                    "węzeł na %d min", refused, mins)
                        self.fallback_until = time.monotonic() + mins * 60
                        refused, backoff = 0, 1
                        continue
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)[:200]
                if self.connected:
                    backoff = 1  # połączenie działało – po zerwaniu wracamy od razu, nie po 10 s jak po serii porażek
                log.warning("Solana WebSocket (%s) rozłączony: %s – ponawiam za %ss", self.mode, e, backoff)
            if self.connected or not self.disconnected_at:
                self.disconnected_at = self.disconnected_at or time.time()
            self.connected = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 10)

    async def _session(self, url: str, enhanced: bool):
        if not self.get_wallets():
            await asyncio.sleep(5)  # nikogo nie śledzimy – nie trzymamy połączenia
            return
        proxy = os.getenv("WSS_PROXY") or os.getenv("HTTPS_PROXY") or os.getenv("https_proxy") or None
        # krótki limit na samo połączenie – zawieszona próba nie może trzymać bota bez podglądu traderów
        ws = await asyncio.wait_for(self.session.ws_connect(url, heartbeat=20, max_msg_size=0, proxy=proxy), 10)
        async with ws:
            self.connected = True
            log.info("Solana: połączono (%s)", "Helius Enhanced – pełne transakcje" if enhanced else "logsSubscribe")
            if self.disconnected_at:
                gap, since = time.time() - self.disconnected_at, self.disconnected_at - 5
                self.disconnected_at = None
                if gap < 1800:
                    asyncio.create_task(self._backfill(since))
            subs: dict[int, str] = {}
            pending: dict[int, str] = {}
            req_id = 0

            sub_fail: dict[str, tuple[float, int]] = {}  # portfel → (kiedy ostatnio nie wyszło, ile razy z rzędu)
            failed_here = 0

            async def sync():
                nonlocal req_id
                want = self.get_wallets()
                if self.mode == "zapasowy":
                    # darmowy węzeł nie uniesie wszystkich subskrypcji – tylko traderzy, których ktoś naprawdę kopiuje
                    want = {w for w in want if self.is_followed(w)}
                have = set(subs.values()) | set(pending.values())
                now = time.monotonic()
                # najpierw kopiowani przez ludzi, potem 🧪 laboratorium; nieudane – coraz rzadziej (1 → 10 min)
                todo = sorted(want - have, key=lambda w: not self.is_followed(w))
                for w in todo:
                    at, n = sub_fail.get(w, (0.0, 0))
                    if n and now - at < min(60 * 2 ** (n - 1), 600):
                        continue
                    req_id += 1
                    pending[req_id] = w
                    if enhanced:
                        params = [{"accountInclude": [w], "vote": False, "failed": False},
                                  {"commitment": "processed", "encoding": "jsonParsed", "transactionDetails": "full",
                                   "showRewards": False, "maxSupportedTransactionVersion": TX_VERSION}]
                        await ws.send_json({"jsonrpc": "2.0", "id": req_id, "method": "transactionSubscribe",
                                            "params": params})
                    else:
                        # „confirmed”: powiadomienie przychodzi, gdy transakcję da się już pobrać – 1 zapytanie
                        # zamiast kilkunastu ponowień przy „processed” (które zjadały limit RPC i dodawały opóźnienie)
                        await ws.send_json({"jsonrpc": "2.0", "id": req_id, "method": "logsSubscribe",
                                            "params": [{"mentions": [w]}, {"commitment": "confirmed"}]})
                for sid, w in list(subs.items()):
                    if w not in want:
                        req_id += 1
                        del subs[sid]
                        await ws.send_json({"jsonrpc": "2.0", "id": req_id,
                                            "method": "transactionUnsubscribe" if enhanced else "logsUnsubscribe",
                                            "params": [sid]})

            await sync()
            loop = asyncio.get_running_loop()
            next_sync = loop.time() + 5
            while True:
                try:
                    msg = await ws.receive(timeout=max(next_sync - loop.time(), 0.1))
                except asyncio.TimeoutError:
                    if self.mode == "zapasowy" and time.monotonic() > self.fallback_until:
                        log.info("Solana: sprawdzam, czy główny węzeł już działa (powrót z zapasowego)")
                        return
                    await sync()
                    next_sync = loop.time() + 5
                    continue
                t_recv = time.monotonic()
                if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    raise ConnectionError(f"zamknięte ({msg.type.name})")
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                data = json.loads(msg.data)
                if "id" in data and data["id"] in pending:
                    w = pending.pop(data["id"])
                    if data.get("result") is not None:
                        subs[data["result"]] = w
                        sub_fail.pop(w, None)
                    elif enhanced:  # plan Helius bez Enhanced WebSocket – przechodzimy na zapasową ścieżkę
                        self.enhanced_failed = True
                        raise ConnectionError(f"Helius Enhanced WebSocket niedostępny: {data.get('error')}")
                    else:
                        n = sub_fail.get(w, (0.0, 0))[1] + 1
                        sub_fail[w] = (time.monotonic(), n)
                        failed_here += 1
                        if n == 1:
                            log.warning("Nie zasubskrybowano %s: %s", w[:8], str(data.get("error") or data)[:160])
                        if self.mode == "zapasowy" and failed_here >= 10 and len(self.FALLBACK_WS_LIST) > 1:
                            # ten zapasowy węzeł odrzuca subskrypcje – następny z listy
                            self.FALLBACK_WS_LIST.append(self.FALLBACK_WS_LIST.pop(0))
                            self.FALLBACK_WS = self.FALLBACK_WS_LIST[0]
                            raise ConnectionError("zapasowy węzeł odrzuca subskrypcje – przechodzę na "
                                                  + self.FALLBACK_WS.split("//")[-1].split("/")[0])
                    continue
                method = data.get("method")
                if method == "transactionNotification":
                    p = data["params"]
                    w = subs.get(p["subscription"])
                    res = p["result"]
                    if w:
                        asyncio.create_task(self._handle_tx(w, res["signature"], res["transaction"], t_recv))
                elif method == "logsNotification":
                    p = data["params"]
                    value = p["result"]["value"]
                    w = subs.get(p["subscription"])
                    if w and value.get("err") is not None:
                        self.stats["failed"] += 1  # nieudane transakcje (spam botów) – nie kopiujemy
                    if w and value.get("err") is None:
                        if looks_like_swap(value.get("logs")):
                            asyncio.create_task(self._handle_sig(w, value["signature"], t_recv))
                        else:
                            self.stats["filtered"] += 1

    async def _backfill(self, since: float):
        """Po zerwaniu połączenia: ruchy traderów z czasu przerwy. Spóźnione zakupy silnik i tak odrzuci
        (cena uciekła), ale SPRZEDAŻE wykona – nie zostaniesz z tokenem, z którego trader już wyszedł."""
        n = 0
        for w in list(self.get_wallets()):
            try:
                sigs = await self.rpc.call("getSignaturesForAddress", [w, {"limit": 15, "commitment": "confirmed"}])
            except Exception:  # noqa: BLE001
                continue
            for x in reversed(sigs or []):
                bt = x.get("blockTime")
                if x.get("err") is None and bt and bt >= since and (w, x["signature"]) not in self._seen:
                    # t_recv „cofnięty” do chwili ruchu tradera – silnik wie, jak bardzo jesteśmy spóźnieni
                    asyncio.create_task(self._handle_sig(w, x["signature"], time.monotonic() - max(time.time() - bt, 0)))
                    n += 1
            await asyncio.sleep(0.05)
        self.backfilled += n
        if n:
            log.info("Solana: po przerwie w połączeniu nadrabiam %d ruchów traderów", n)

    def _first(self, wallet: str, sig: str) -> bool:
        key = (wallet, sig)
        if key in self._seen:
            return False
        self._seen[key] = None
        while len(self._seen) > 10_000:
            self._seen.popitem(last=False)
        self.stats["events"] += 1
        return True

    async def _handle_tx(self, wallet: str, sig: str, tx: dict, t_recv: float):
        if not self._first(wallet, sig):
            return
        await self._emit(wallet, parse_swap(tx, wallet), t_recv)

    async def _handle_sig(self, wallet: str, sig: str, t_recv: float):
        if not self._first(wallet, sig):
            return
        tx = None
        last_err = None
        async with self._fetch_sem:
            for delay in (0, 0.1, 0.2, 0.3, 0.5, 0.8, 1.2):  # zwykle wystarcza pierwsza próba
                if delay:
                    await asyncio.sleep(delay)
                try:
                    # portfel tylko z 🧪 laboratorium → zapytanie przez darmowe węzły (limit Helius dla prawdziwych kopii)
                    tx = await self.rpc.transaction(sig, background=not self.is_followed(wallet))
                except Exception as e:  # noqa: BLE001
                    last_err = e
                    log.debug("getTransaction %s: %s", sig, e)
                if tx:
                    break
        if not tx:
            self.stats["fetch_failed"] = self.stats.get("fetch_failed", 0) + 1
            if self.is_followed(wallet):
                # ruch kopiowanego tradera przepadł – to MUSI być widać w logach (wcześniej ginął po cichu)
                log.warning("Solana %s: nie pobrano transakcji %s (%s)", wallet[:6], sig[:10],
                            str(last_err)[:140] if last_err else "brak w węźle")
        await self._emit(wallet, parse_swap(tx, wallet), t_recv)

    async def _emit(self, wallet: str, swap: Swap | None, t_recv: float):
        if not swap:
            return
        self.stats["swaps"] += 1
        self.last_swap = time.time()
        log.info("Solana %s: %s %s (%.4g %s, %.1f%%) – wykryto w %.0f ms od sygnału", wallet[:6], swap.side,
                 swap.mint[:6], swap.quote_amount, swap.quote_symbol, swap.fraction * 100,
                 (time.monotonic() - t_recv) * 1000)
        try:
            await self.on_swap(wallet, swap, t_recv)
        except Exception:  # noqa: BLE001
            log.exception("Błąd kopiowania %s", swap.signature)
