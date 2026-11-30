"""Fill a few fish slots, then flush them all in ONE save.

Two independently verified facts make this worth automating:

1. FISHING. `MSG_HANDLE_FISHING_ACTION` (70) carries a client-chosen `fishHash`,
   so a capture is free of the reel minigame. Bait is still spent 1:1 and the
   per-species cap is still enforced (answers 4405), but nothing else stops a
   call from naming any fish the bait accepts.

2. SELLING. The sell audit change (action 2) is priced by the *server*:
   declaring `credits` unchanged still stores `stored + sell_value`. Fish sell
   for `int(cost / 3)` (Balancing.COINS_COST_TO_SELL_VALUE_RATIO), so
   Friendly Carrot Buddy = 49, Fluffy Piranha = 33, Sheriff Starfish = 26.

The per-species cap counts *currently owned* fish, so it is a concurrency limit,
not a lifetime one: it is legal to hold many species at once before selling.

Where the speed actually comes from -- FISH CALLS ARE RATE LIMITED
-------------------------------------------------------------------
This is the one thing to understand before touching the loop. The server
throttles `MSG_FISH` (70) with an account-level token bucket:

    capacity  5 calls
    refill    +1 call every ~5s  (= ~12 calls/min)
    overdraw  the call gets NO REPLY; it burns the full CALL_TIMEOUT

Measured 2026-11-27 by probing a species already at its cap (those answer 4405
and consume no bait, so probing is free), bucket emptied before each reading:

    idle   answered        idle   answered
     0s      1             15s      4
     2s      2             20s      5
     6s      2             30s      5
    10s      3

which fits `1 + floor(idle/5)`, capped at 5. A 120s best-effort drain answered
25 and went silent 29 times, i.e. **12.4 answered calls/min sustained**.

Three consequences, all measured rather than assumed:

1. **A rejected fish call still spends a token.** Five `4405` (cap) responses
drained a full bucket. So never send a fish call that can fail: check the cap
against a FRESH load first, and keep the bait id valid (an already-consumed
bait id is invalid input). The old code let the server's 4405 tell it a species
was full, which burned 5 tokens to learn one fact.

2. **Saves are unlimited; loads are NOT.** 20 no-op `MSG_SAVE`s back to back all
answered (~200-545ms) with zero silence, so a save is always available. But
`MSG_LOAD` (20) has its own bucket, measured the same way:

        capacity 3, refill +1 per ~6s   (idle 5s -> 1, 15s -> 2, 20s -> 3)

That matters because this loop wants loads at three places: the pre-fill
snapshot (so a full species is skipped without spending a fish token), the
reconciliation after a flush, and the post-flush verification. Spending them
freely makes the loop wait on the load limiter instead of the fish limiter, and
since fish tokens refill on a different clock, waiting on loads is time the fish
bucket is refilling anyway -- but an *unaccounted* load stall is what made an
earlier revision report `caught 5 in 1.3s` while the wall clock advanced 43s.
So loads are paced like fish, and verification is one load per flush, not more.

3. **PURCHASES are limited too, and silently under-apply.** A save carrying N
`BUY_ITEM_COINS` changes applies far fewer than N, charges only for what applied,
and still answers 1000. Measured: 6 saves x 1 buy back to back applied 1,0,0,0,0,0;
after 60s idle a 5-buy save applied all 5; 30s later it applied 0. So the buy
budget drains with use and comes back on a long clock. The only safe way to
restock is: stock up while the bucket is fresh, then verify the count with a load,
never assume a save applied. `restock()` already loads and reports actual deltas;
the per-unit `newItemId` allocation is done in ONE save rather than N saves for
exactly this reason -- N saves would each apply about one unit and cost N round
trips. Because baits sit at the 99-per-type cap after restocking, this only bites
on the first fill of an empty stock, not during steady-state fishing.

4. **Net coins/minute is (sell - bait) per fish times tokens/minute.** With the
token budget fixed at ~12/min, the ONLY lever is sell value per call. Every one
of the 77 eat-anything species has `max: 5`, so there is no deep-fill strategy
that raises value: descending the value ranking only ever spends a token on a
cheaper fish. Fill depth has nothing to do with throughput here.

    species               sell  bait   net   net c/min at 12 tokens/min
    Friendly Carrot Buddy   49c    5c   44c    528
    Fluffy Piranha Fish     33c    5c   28c    336
    Sheriff Starfish        26c    5c   21c    252
    ... down to the 4c tier  4c    5c   -1c    negative -- do not fish

The ceiling is therefore ~528 net c/min (44c x 12), and the default policy is to
fish the single best species and sell as soon as its 5 slots fill, because a full
species blocks the call that would otherwise earn 44c. Waiting does not help and
neither does depth.

MEASURED steady state after the pacing rewrite (20 consecutive flushes, one
unattended run, 7.8 minutes):

    inter-flush gap   24-26s   (the 5-token refill clock, not the code)
    catch rate        12.7 fish/min
    net               +4400c over 7.8 min  =  563 net c/min
    errors            0 reconnects, 0 unanswered calls, 0 partial flushes

563 against a 528 model is the model being slightly conservative about the
refill (the bucket gains a little during the ~400ms of save+load per flush).
There is no headroom above this without a different scarce resource: the only
remaining lever would be a fish worth more than 49c that coin bait can catch,
and none exists (the higher-value fish all need Treasure Bait, which costs cash).

An earlier revision of this file modelled throughput from RTTs alone (fish
190ms) and concluded the ceiling was ~8454 c/min at depth 2. That model was
wrong because it assumed fish calls were latency-bound. They are token-bound.

Why one save per flush still matters
------------------------------------
Not for throughput -- saves are free. It matters because a flush is the only
place credits move, so it is the natural point to verify. Per flush: N fish
calls, one save, one load.

Verification policy -- read this before "optimising" it
-------------------------------------------------------
A `SAVE_STATUS_OK` is never treated as success, because the status codes are
provably not discriminative. Measured on the live account:

    change sent                            codes    credits
    valid sell (1 fish)                    [1000]   +49
    batch of 4 valid sells                 [1000]   +196
    sell with a bogus itemId (999999)      [1000]     0     <-- accepted, ignored
    buy with newItemId 0 (known no-op)     [1000]     0     <-- accepted, ignored
    1 valid sale + 1 bogus in one batch    [1000]     0     <-- whole batch refused

So `1000` comes back for changes that settle nothing, and for a batch refused
wholesale. A status-only check would report sales that never happened. That is
why this tool never thins verification down to codes alone.

The free confirmation channel
-----------------------------
When a save settles, the server pushes `EVT_SERVER` (114) code 8
(`SERVER_EVENT_CORRECTED`, scripts/main/net.gd:1136). Its text is five
space-separated deltas: `credits recyclePoints totalRecyclePoints stickerPoints
totalStickerPoints`. Measured against real settles and against refused batches:

    valid sell (49c)        push "49 0 0 0 0"      arrives with the save reply
    batch of 4 (196c)       push "196 0 0 0 0"     arrives with the save reply
    batch of 46 (184c)      push "184 0 0 0 0"     arrives with the save reply
    bogus itemId            no push at all         credits unchanged
    1 valid + 1 bogus       no push at all         credits unchanged

That is a discrimination the status code lacks, and it costs no extra round trip
because the push rides along with the save reply. It is used as:

  * the fast path, to catch "settled nothing" immediately (no push => reconcile);
  * not as the final word. A fresh `MSG_LOAD` confirms every flush by default
    (`--verify-every 1`), which is the repo rule and the only thing that detects
    a stale or partial local view.

`--verify-every N` skips the per-flush load down to 1-in-N. It exists so the
cost of verification is measurable and adjustable, not because the push alone is
considered sufficient. Anything larger than 1 is a deliberate accuracy trade.

MEASURED (live account, this tool)
----------------------------------
    first MSG_LOAD of a session    ~410ms
    MSG_LOAD                       ~200ms
    fish (70)                      ~190ms
    save + push confirming         ~198ms, independent of batch size (4/25/46)
    one server stall observed      25.9s on a single MSG_LOAD

What did NOT work (recorded so nobody re-tests it)
-------------------------------------------------
`containedAmount` is not a purchase quantity. A single `BUY_ITEM_COINS` change
with `containedAmount: 5` bought exactly one item and charged for one
(`melon 10 -> 11`, credits -50 on a 50c item). Setting itemHash / containedItem /
containedType instead of `token` bought nothing at all while still answering
1000. This matches the recovered source: `AuditQueue.add_buy_item` emits one
change per owned item, and `_contained()` copies only `containedItem`, never
`containedAmount`. Restocking N units therefore needs N changes -- but those N
changes fit in ONE save (10 onions in a 194ms save), so the change count was
never where restocking spent its time.

Usage
    python3 tools/fish_autofarm.py --rounds 3              # 3 fill+flush cycles
    python3 tools/fish_autofarm.py --fill-species 2        # default: 2 species, ~10 fish
    python3 tools/fish_autofarm.py --fill-species 1        # legacy: one species
    python3 tools/fish_autofarm.py --fill-species 0        # every species (~385 fish)
    python3 tools/fish_autofarm.py --dry-run               # plan only, sends nothing

Every credit movement is confirmed against a fresh MSG_LOAD. A `SAVE_STATUS_OK`
alone is never treated as success.
"""
import argparse, asyncio, json, os, signal, ssl, sys, time
from collections import Counter

from save_codec import W, R
from load_codec import decode_load
import audit_forge as A

MSG_FISH = 70
MSG_SAVE = 255
MSG_EVT_SERVER = 114
BUY_ITEM_COINS = 1
SELL_ITEM = 2
FISHING_OK = 4400
FISHING_ERROR = 4405

# EVT_SERVER code 8 -- scripts/main/net.gd: const SERVER_EVENT_CORRECTED := 8
SERVER_EVENT_CORRECTED = 8
CORRECTED_POINTS = 5  # credits + recycle/totalRecycle/sticker/totalSticker

SELL_RATIO = 0.33333333  # Balancing.COINS_COST_TO_SELL_VALUE_RATIO

# Purchases allocate the new item client-side with a NEGATIVE provisional id
# (a real browser capture showed -1, -89, -199, -200). Sending 0 is accepted
# with SAVE_STATUS_OK and silently does nothing -- that was the bug in the first
# attempt at restocking. Each unit in a save needs its OWN id.
PROVISIONAL_ID = -1

# Purchase.max_number_of_items() -> MAX_ITEM_LIMIT_PER_TYPE (fish_table.gd:20).
MAX_PER_TYPE = 99

# Fish tokens are the bottleneck and every eat-anything species caps at 5, so the
# best policy is to fish the SINGLE highest-value species and sell the moment its
# slots fill. Descending the value ranking would spend tokens on cheaper fish.
DEFAULT_FILL_SPECIES = 1

# See the token-bucket section in the docstring. Capacity 5, refill 1 per 5s.
FISH_BUCKET_CAPACITY = 5
FISH_REFILL_S = 5.0

# The server's fishing limiter answers nothing when overdrawn, so a short
# deadline is strictly better than CALL_TIMEOUT: it turns a 20s hole into a
# retryable 6s one. Only fish calls use this.
FISH_TIMEOUT = 6.0

# MSG_LOAD (20) has a smaller bucket than fish: capacity 3, refill 1 per ~6s.
# Saves are unlimited. Measured 2026-11-27; see the docstring section 2.
LOAD_BUCKET_CAPACITY = 3
LOAD_REFILL_S = 6.0

CALL_TIMEOUT = 20.0   # one RPC before the socket is declared sick

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CATALOG = os.path.join(ROOT, "out", "catalog_hashes.json")
TABLE = os.path.join(ROOT, "data", "fishing_table.json")

# Set by the first SIGINT, checked only at safe points: never mid-save, because
# a save that has been sent must be read to completion or its outcome is lost.
STOP = False


def load_tables():
    cat = json.load(open(CATALOG))
    tab = json.load(open(TABLE))
    fish = tab["fish"]
    cats = tab["categories"]
    return (cat, tab, fish, set(cats["Fishing Junk"]), set(cats["Pro Fish"]),
            set(cats["Normal Fish"]))


def sell_value(cat, entry):
    sv = cat.get(str(entry.get("hash")), {}).get("sv", -1)
    if isinstance(sv, (int, float)) and sv >= 0:
        return int(sv)
    return int((entry.get("cost") or 0) * SELL_RATIO)


def ids(u):
    return {it["item_id"]: it["item_hash"] for it in (u.get("_items") or [])}


def counts_of(u):
    return Counter(it["item_hash"] for it in (u.get("_items") or []))


def parse_save_status(resp):
    """Decode the MSG_SAVE reply's per-change status codes.

    For logging only. These are NOT evidence of settlement: a sell with a bogus
    itemId answers 1000 and moves no credits, and so does a batch the server
    refused as a whole.
    """
    if not resp:
        return None
    rr = R(resp)
    n = rr.uvar()
    codes = []
    for _ in range(n):
        st = rr.u8()
        blen = rr.uvar()
        blob = rr.d[rr.p:rr.p + blen]
        rr.p += blen
        codes.append(R(blob).u31() if blen >= 2 else f"sub{st}")
    return codes


def parse_push(body):
    """Decode an EVT_SERVER body into (code, text)."""
    if not body:
        return None, ""
    rr = R(body)
    try:
        code = rr.u31()
        text = rr.rest().decode("utf-8", "replace")
    except (IndexError, ValueError):
        return None, ""
    return code, text


def corrected_delta(text, field=0):
    """One field of a SERVER_EVENT_CORRECTED text payload.

    Layout (scripts/main/net.gd::_on_corrected): five integers, credits first.
    Returns None when the text is not that shape, so a malformed push can never
    be read as "settled zero".
    """
    parts = text.split()
    if len(parts) != CORRECTED_POINTS:
        return None
    try:
        return int(parts[field])
    except ValueError:
        return None


class SessionLost(Exception):
    """The socket died. Any save in flight has an unknown outcome."""


class FishTokens:
    """Client-side model of the server's fishing token bucket.

    Spending a token the server has not refilled costs a full silent timeout, so
    the point of this class is to *wait* instead of overdrawing. It is a model,
    not the authority: the server can be more restrictive, so a call may still go
    silent and the caller must treat that as "token spent, retry later".

    `spend()` is called ONLY for calls that were actually sent, including ones
    the server rejected with 4401/4405, because those spend a token too (measured:
    five 4405 answers drained a full bucket).
    """

    def __init__(self, capacity=FISH_BUCKET_CAPACITY, refill_s=FISH_REFILL_S):
        self.capacity = capacity
        self.refill_s = refill_s
        self.tokens = float(capacity)
        self.t = time.time()

    def _refill(self):
        now = time.time()
        gained = (now - self.t) / self.refill_s
        if gained > 0:
            self.tokens = min(self.capacity, self.tokens + gained)
            self.t = now

    def available(self):
        self._refill()
        return self.tokens

    def wait_time(self):
        """Seconds until one token is available (0 if one is available now)."""
        self._refill()
        if self.tokens >= 1.0:
            return 0.0
        return max(0.0, (1.0 - self.tokens) * self.refill_s)

    def spend(self):
        self._refill()
        self.tokens = max(0.0, self.tokens - 1.0)
        if self.tokens >= 1.0:
            self.t = time.time()

    def drain(self):
        """The server went silent: assume the bucket is empty right now."""
        self.tokens = 0.0
        self.t = time.time()


class Session:
    """The socket, plus the reconnect that keeps a long run alive.

    The server closes with 1000 "sessione sostituita" whenever another client
    logs into the same account, which happens constantly while a real browser is
    also playing. It also drops with 1000 "logout", and occasionally goes silent
    for tens of seconds (one measured stall held a MSG_LOAD for 25.9s). Callers
    get a reconnect instead of a traceback.
    """

    def __init__(self):
        self.ws = None
        self.sid = ""
        self.rid = 0
        self.ver = 1
        self.reconnects = 0
        self.loads = 0
        self.saves = 0
        self.load_ms = []
        self.save_ms = []
        # Separate bucket from the fish one: loads refill on their own clock.
        self.load_tokens = FishTokens(LOAD_BUCKET_CAPACITY, LOAD_REFILL_S)
        # Frames arrive on a background task, never inside a timeout wrapper:
        # cancelling `ws.recv()` to enforce a deadline corrupts the
        # connection's internal reader, which is what made an earlier version
        # go permanently silent after the first slow reply.
        self.inbox = asyncio.Queue()
        self.closed = None
        self.reader_task = None

    async def open(self):
        import websockets
        try:
            if self.ws is not None:
                await self.ws.close()
        except Exception:
            pass
        if self.reader_task is not None:
            self.reader_task.cancel()
            self.reader_task = None
        self.inbox = asyncio.Queue()
        self.closed = None
        c = A.credentials()
        self.ws = await websockets.connect(
            A.HOST, ssl=ssl.create_default_context(), max_size=None,
            additional_headers=dict(A.HDRS))
        self.rid = 0
        self.reader_task = asyncio.create_task(self._reader())
        b = await self.exchange(
            A.MSG_INIT, W().s(A.VER).s(f"device={c.device}&route=1&queue=1").out())
        self.sid = R(b["body"]).s()
        b = await self.exchange(
            A.MSG_LOGIN, W().s(c.user).s(c.token).s(A.VER).u8(1).out(), self.sid)
        r = R(b["body"])
        st = r.u31()
        ns = r.s()
        if ns:
            self.sid = ns
        if st != 7000:
            raise SystemExit(f"login failed: status={st}")
        return self

    async def exchange(self, mt, body=b"", sid=None, want_push=False, drain=0.0,
                       timeout=None):
        """Send one RPC and read until OUR reply lands.

        Returns {"body", "ms", "push", "push_ms", "codes"}. `body` is None when
        the server never answered; callers must read that as "outcome unknown".

        `want_push` also collects the EVT_SERVER correction that follows a save.
        It rides in the same burst as the reply, so `drain` only needs to be
        long enough to catch a straggler.
        """
        if self.ws is None:
            await self.open()
        sid = self.sid if sid is None else sid
        self.rid += 1
        mine = self.rid
        t0 = time.time()
        try:
            await self.ws.send(A.envelope(mt, body, sid, mine))
        except Exception as e:
            raise SessionLost(f"send failed: {type(e).__name__}: {e}")

        got = None
        t_got = None
        push = []
        t_push = None
        deadline = t0 + (CALL_TIMEOUT if timeout is None else timeout)
        while True:
            if got is not None and time.time() > t_got + drain:
                break
            timeout = deadline - time.time()
            if got is not None:
                timeout = max(0.0, min(timeout, t_got + drain - time.time()))
            if timeout <= 0:
                if got is not None:
                    break
                return {"body": None, "ms": None, "push": push,
                        "push_ms": None, "codes": None}
            try:
                item = await asyncio.wait_for(self.inbox.get(), timeout)
            except asyncio.TimeoutError:
                if got is not None:
                    break
                return {"body": None, "ms": None, "push": push,
                        "push_ms": None, "codes": None}
            if item is None:                      # reader ended: socket is gone
                raise SessionLost(self.closed or "socket closed")
            f = item
            if f["type"] == MSG_EVT_SERVER:
                code, text = parse_push(f["body"])
                if want_push and code == SERVER_EVENT_CORRECTED:
                    push.append(text)
                    t_push = time.time()
            elif f["req"] == mine and f["type"] == mt:
                got = f["body"]
                t_got = time.time()
        return {"body": got,
                "ms": (t_got - t0) * 1000 if t_got else None,
                "push": push,
                "push_ms": (t_push - t0) * 1000 if t_push else None,
                "codes": parse_save_status(got) if mt == MSG_SAVE else None}

    async def _reader(self):
        """Drain the socket forever, into a queue.

        Never cancelled for a deadline, so it cannot corrupt the connection. When
        the server hangs up it records why and wakes the waiting exchange.
        """
        try:
            while True:
                raw = await self.ws.recv()
                self.inbox.put_nowait(A.parse_frame(raw))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.closed = f"{type(e).__name__}: {e}"
        finally:
            self.closed = self.closed or "socket closed"
            self.inbox.put_nowait(None)

    async def call(self, mt, body=b"", sid=None, timeout=None):
        return (await self.exchange(mt, body, sid, timeout=timeout))["body"]

    async def reconnect(self, why="", quiet=False):
        self.reconnects += 1
        if not quiet:
            print(f"  ~ reconnecting (#{self.reconnects}"
                  + (f": {why}" if why else "") + ")")
        try:
            await self.open()
        except Exception as e:
            if not quiet:
                print(f"  ~ reconnect failed: {type(e).__name__}: {e}")

    async def load(self, attempts=8, quiet=False):
        """Fresh profile read. Returns the user dict, or None after retries."""
        for attempt in range(attempts):
            if self.ws is None:
                await self.reconnect("socket is down", quiet)
                if self.ws is None:
                    await asyncio.sleep(0.4 * (1 + attempt))
                    continue
            try:
                # Wait for a load token before spending one, so a load never
                # burns a 6s silence. Silent loads are what produced the 43s
                # wall clock with only 1.3s of accounted fill time.
                w = self.load_tokens.wait_time()
                if w > 0:
                    await asyncio.sleep(w)
                t0 = time.time()
                body = await self.call(A.MSG_LOAD, b"", timeout=FISH_TIMEOUT)
                self.load_tokens.spend()
                dt = (time.time() - t0) * 1000
                if not body:
                    # Silent load: the limiter was drier than the model thought.
                    self.load_tokens.drain()
                u = (decode_load(body) if body else {}).get("user")
                if u:
                    self.loads += 1
                    self.load_ms.append(dt)
                    return u
            except SessionLost as e:
                await self.reconnect(str(e), quiet)
            await asyncio.sleep(0.4 * (1 + attempt))
        return None

    async def save(self, u, changes):
        """Send one save. Raises SessionLost; never decides whether it worked."""
        bb, acc = A.audit_batches(u, self.ver, changes)
        sb = A.save_body(u, u["credits"], bb, acc)
        r = await self.exchange(MSG_SAVE, A.batch_body(sb), want_push=True,
                                drain=0.35)
        self.saves += 1
        self.ver += 1
        if r["ms"] is not None:
            self.save_ms.append(r["ms"])
        return r


def flush_plan(owned, ranked, limit=None):
    """Every sellable fish held, highest value first: [(name, item_id, value)].

    Takes an `owned` map derived from a FRESH load. Deriving it from a view
    captured before an earlier save is the stale-snapshot bug that once made
    this tool report that batching lost items.
    """
    plan = []
    for name, (h, _cap, v) in ranked:
        for iid, ih in owned.items():
            if ih == h:
                plan.append((name, iid, v))
        if limit is not None and len(plan) >= limit:
            return plan[:limit]
    return plan


async def flush(sess, u, plan, batch=0, tag=""):
    """Sell `plan` in as few saves as possible; retry whatever does not settle.

    Returns (sold_count, gross, saves_used, user_or_None).
    """
    sold = 0
    gross = 0
    saves_used = 0
    pending = list(plan)
    chunk_size = batch if batch and batch > 0 else len(pending)

    for attempt in range(4):
        if not pending:
            break
        chunk = pending[:chunk_size]
        expect = sum(v for _n, _i, v in chunk)
        changes = [{"action": SELL_ITEM, "itemId": iid, "token": n}
                   for n, iid, v in chunk]
        before = u["credits"]

        try:
            r = await sess.save(u, changes)
        except SessionLost as e:
            # Outcome unknown. Never blind-retry the same itemIds: if the save
            # did land, re-sending settles them twice. Load, then rebuild the
            # remainder from what is actually still owned.
            print(f"  ! save outcome unknown ({e}); reconciling with a load")
            u2 = await sess.load()
            if not u2:
                return sold, gross, saves_used, None
            still = ids(u2)
            applied = [c for c in chunk if c[1] not in still]
            got = u2["credits"] - before
            if applied:
                sold += len(applied)
                gross += got if got > 0 else sum(v for _n, _i, v in applied)
                print(f"  ~ {len(applied)}/{len(chunk)} had already settled "
                      f"(credits {before}->{u2['credits']})")
            u = u2
            pending = [c for c in chunk if c[1] in still] + pending[chunk_size:]
            chunk_size = max(1, min(len(pending), chunk_size))
            continue

        saves_used += 1
        codes = r["codes"]
        delta = corrected_delta(r["push"][0]) if r["push"] else None

        if delta == expect:
            # The push confirms the whole batch, and a post-flush load will still
            # confirm it against the profile. No extra round trip needed here.
            sold += len(chunk)
            gross += delta
            print(f"  - {len(chunk)} fish  +{delta}c  "
                  f"(save {r['ms'] or 0:.0f}ms, push {r['push_ms'] or 0:.0f}ms)  "
                  f"credits {before}->{before + delta}"
                  + (f"  [{tag}]" if tag else ""))
            pending = pending[chunk_size:]
            continue

        # Push absent or short: something did not apply. Ask the profile, then
        # retry only what is still owned.
        why = ("no push" if r["body"] is not None else "no save reply") \
            if delta is None else f"push said +{delta} of {expect}"
        u2 = await sess.load()
        if not u2:
            print(f"  ! {why}, and no profile to reconcile against; "
                  f"{len(pending)} fish left unsold")
            return sold, gross, saves_used, None
        actual = u2["credits"] - before
        still = ids(u2)
        applied = [c for c in chunk if c[1] not in still]
        rest = [c for c in chunk if c[1] in still]
        if actual > 0:
            sold += len(applied)
            gross += actual
        print(f"  ! flush PARTIAL: {len(applied)}/{len(chunk)} applied, "
              f"+{actual}c of {expect}c expected (codes {codes}, {why})")
        u = u2
        pending = rest + pending[chunk_size:]
        if not pending:
            break
        if attempt == 3:
            print(f"  ! giving up on {len(pending)} fish after 4 attempts")
            return sold, gross, saves_used, u
        print(f"  ~ retrying the remaining {len(pending)} fish "
              f"(already-settled ids are dropped, never re-sent)")
        chunk_size = max(1, min(len(pending), chunk_size))

    if pending:
        print(f"  ! {len(pending)} fish left unsold")
    return sold, gross, saves_used, u


async def restock(sess, u, plan, quiet=False):
    """Buy bait: one save, one change per unit, unique negative ids.

    `containedAmount` does not batch this (tested: it buys one item whatever the
    value). The N changes do all fit in one save, so a restock is one round trip.
    """
    before_have = counts_of(u)
    changes = []
    next_id = PROVISIONAL_ID
    for _name, _h, qty in plan:
        for _ in range(qty):
            changes.append({"action": BUY_ITEM_COINS, "token": _name,
                            "newItemId": next_id, "containedAmount": 0})
            next_id -= 1
    if not changes:
        return u

    credits_before = u["credits"]
    try:
        r = await sess.save(u, changes)
    except SessionLost as e:
        print(f"  ! restock outcome unknown ({e}); reloading")
        return await sess.load() or u

    # A purchase is the one operation whose *item count* matters, and the push
    # only reports credits, so this always needs a load.
    u2 = await sess.load()
    if not u2:
        return u
    if not quiet:
        after = counts_of(u2)
        print(f"  ~ restock: {sum(q for _n, _h, q in plan)} units in one save "
              f"({r['ms'] or 0:.0f}ms), credits {credits_before}->{u2['credits']}")
        for name, h, qty in plan:
            got = after.get(h, 0) - before_have.get(h, 0)
            held = after.get(h, 0)
            # "+0" is almost always the 99-per-type cap, not a broken purchase:
            # the server accepts the change (codes 1000) and simply stores
            # nothing more. Say so, because "FAILED" sent a whole debugging
            # session chasing a bug that did not exist.
            if got == qty:
                note = "ok"
            elif held >= MAX_PER_TYPE:
                note = f"at cap {held}/{MAX_PER_TYPE}, not an error"
            elif got > 0:
                note = "partial"
            else:
                # Almost always the purchase limiter, not a broken change: the
                # save answers 1000 and applies nothing. Retrying immediately is
                # pointless, so this is reported and left for the next cycle.
                note = "deferred (purchase budget empty, will retry)"
            print(f"      {name[:22]:24} +{got}/{qty}  {note}")
    return u2


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=0,
                    help="fill+flush cycles (0 = until bait out)")
    ap.add_argument("--max-sells", type=int, default=0,
                    help="hard cap on total sales across the run")
    ap.add_argument("--min-value", type=int, default=0,
                    help="only fish worth >= this")
    ap.add_argument("--fill-species", type=int, default=DEFAULT_FILL_SPECIES,
                    help=f"species to fill before flushing (default "
                         f"{DEFAULT_FILL_SPECIES}: best species only, because "
                         f"tokens are the bottleneck; <=0 = every eligible species)")
    ap.add_argument("--batch", type=int, default=0,
                    help="max sell changes per save (0 = one save per flush)")
    ap.add_argument("--verify-every", type=int, default=1,
                    help="confirm every Nth flush with a fresh MSG_LOAD "
                         "(default 1 = always; the push is a fast path, not a "
                         "substitute for the load)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--bait", default="",
                    help="comma list of bait hashes to prefer, cheapest-first default")
    ap.add_argument("--restock", action="store_true",
                    help="buy bait before a fill instead of stopping")
    ap.add_argument("--restock-qty", type=int, default=MAX_PER_TYPE,
                    help="units of each bait to hold (99 = per-type cap)")
    ap.add_argument("--min-margin", type=int, default=1,
                    help="never fish with bait costing more than "
                         "(best sell value - this). Guards against the 100c-bait "
                         "losses seen when cheap bait ran out")
    ap.add_argument("--restock-low", type=int, default=20,
                    help="restock only when the bait in use drops below this "
                         "(default 20; 0 = derive from fill capacity)")
    ap.add_argument("--restock-bait", default="",
                    help="comma list of bait names/hashes to keep stocked")
    ap.add_argument("--restock-only", action="store_true",
                    help="buy the stocked baits up to --restock-qty and exit; "
                         "no fishing, no selling")
    ap.add_argument("--delay", type=float, default=0.0,
                    help="pause between fish calls (default 0: the RPC is the limit)")
    a = ap.parse_args()

    global STOP

    def _sigint(_s, _f):
        global STOP
        if STOP:
            print("\n  ^C again: exiting now (a save may be unconfirmed)")
            raise SystemExit(130)
        STOP = True
        print("\n  ^C: will finish the save in flight and cash in what is held, "
              "then stop. ^C again to abort immediately.")

    try:
        signal.signal(signal.SIGINT, _sigint)
    except (ValueError, AttributeError):
        pass  # not the main thread; Ctrl-C still raises KeyboardInterrupt

    cat, tab, fish, junk, pro, normal = load_tables()

    # Candidate species: non-junk, not Pro, eats any bait, worth something.
    cand = {}
    for name, e in fish.items():
        if name in junk or name in pro or e.get("bait") or e.get("hash") is None:
            continue
        v = sell_value(cat, e)
        if v >= a.min_value:
            cand[name] = (int(e["hash"]), int(e.get("max", MAX_PER_TYPE)), v)
    ranked = sorted(cand.items(), key=lambda kv: -kv[1][2])
    if not ranked:
        raise SystemExit("no candidates")

    sess = Session()
    tokens = FishTokens()
    await sess.open()
    u = await sess.load()
    if not u:
        raise SystemExit("no profile")
    start_credits = u["credits"]
    owned = ids(u)

    # Bait is a ranked preference, cheapest catalog cost first. Every
    # coin-buyable bait accepts the same 77 "eat anything" fish, so only price
    # matters. --bait pins one.
    foods = {int(h) for h, e in cat.items()
             if "food" in (e.get("p") or []) or "fishFood" in (e.get("p") or [])}

    def cost_of(h):
        c = cat.get(str(h), {}).get("c")
        return c if isinstance(c, (int, float)) and c > 0 else 9999.0

    pref = [int(x) for x in a.bait.split(",") if x.strip()] if a.bait else []
    stacks = Counter(h for h in owned.values() if h in foods)

    # Bait is only "any food item" up to a price. Every fish this loop targets
    # sells for <= 49c, so bait costing more than that is fished at a LOSS: a
    # live run fell through to Pineapple (30c), Melon (50c) and BBQ Chicken
    # (100c) once the cheap stock ran out, producing flushes of net -5c, -1c and
    # **-51c** each. Restrict the fallback to baits that cannot lose money, and
    # leave expensive owned food out of the pool entirely rather than fishing it.
    top_value = max(v for _n, (_h, _c, v) in ranked) if ranked else 0
    affordable = top_value - a.min_margin
    if affordable <= 0:
        affordable = 5

    def usable(h):
        return cost_of(h) <= affordable

    # --restock-bait: keep several baits topped up, by name OR hash. Resolved
    # BEFORE bait selection on purpose: a cold start (the bag holds only the
    # expensive food a previous run refused to fish) must be able to BUY its way
    # out. Selecting bait first made that fatal -- the run died with "no bait
    # owned" on the very line that was supposed to prevent it, so a farm that
    # finished its stock could never restart itself.
    stock_plan = []
    if a.restock_bait:
        for tok in (x.strip() for x in a.restock_bait.split(",") if x.strip()):
            h = None
            if tok.isdigit():
                h = int(tok)
                if str(h) not in cat:
                    print(f"  ! unknown bait hash {h}")
                    continue
            else:
                for hh, e in cat.items():
                    if (e.get("n") or "").lower() == tok.lower() and \
                            ("food" in (e.get("p") or [])
                             or "fishFood" in (e.get("p") or [])):
                        h = int(hh)
                        break
                if h is None:
                    print(f"  ! {tok!r} is not a known food item")
                    continue
            stock_plan.append((cat.get(str(h), {}).get("n", tok), h))

    def bait_order():
        if pref:
            o = [h for h in pref if stacks.get(h) and usable(h)]
            o += [h for h, _ in stacks.most_common()
                  if h not in o and usable(h)]
        else:
            o = sorted((h for h in stacks if usable(h)),
                       key=lambda h: (cost_of(h), -stacks[h]))
        return o

    def shortfalls():
        """Units to buy per stocked bait to reach --restock-qty."""
        want = min(a.restock_qty, MAX_PER_TYPE)
        need = [(nm, h, want - stacks.get(h, 0)) for nm, h in stock_plan]
        return [x for x in need if x[2] > 0]

    order = bait_order()
    priced_out = [h for h in stacks if not usable(h)]

    if a.restock_only:
        need = shortfalls()
        if not need:
            print("  ~ restock-only: every stocked bait is already full")
        else:
            print("  ~ restock-only: " + ", ".join(
                f"{nm} +{q}" for nm, _h, q in need))
            u = await restock(sess, u, need)
        print(f"  credits -> {u['credits']}")
        return

    # Cold start: nothing affordable in the bag. `--restock` can buy the way out,
    # so try exactly once before treating it as fatal. Retrying here is pointless
    # when the purchase budget is empty (the save answers 1000 and applies
    # nothing), and a loop would spin on it.
    if not order and a.restock and stock_plan:
        need = shortfalls()
        if need:
            print("  ~ no usable bait on hand; cold-start restock: "
                  + ", ".join(f"{nm} +{q}" for nm, _h, q in need))
            u = await restock(sess, u, need)
            owned = ids(u)
            stacks = Counter(h for h in owned.values() if h in foods)
            order = bait_order()
            priced_out = [h for h in stacks if not usable(h)]

    if priced_out and not order:
        raise SystemExit(
            "bait is too expensive to profit from: "
            + ", ".join(f"{cat.get(str(h), {}).get('n', '?')} "
                        f"({cost_of(h):g}c)" for h in priced_out)
            + f"\nthe best target sells for {top_value}c, so bait must cost "
              f"<= {affordable:g}c. Buy cheap bait (Onion/Leek/Corn, 5c)"
            + (", or wait for the purchase budget to refill and rerun "
               "with --restock: the cold-start buy was accepted but applied "
               "nothing." if a.restock and stock_plan else "."))
    if not order:
        raise SystemExit("no bait owned; pass --restock --restock-bait to buy some")
    bait = order[0]

    # Real coin cost per catch. Reporting a hardcoded 5c made a Leek/Corn run look
    # better than it is, and net c/min is the metric that drives every decision here.
    bait_cost = cost_of(bait)
    if bait_cost >= 9999:
        bait_cost = 0.0

    fill_species = len(ranked) if a.fill_species <= 0 else a.fill_species
    fill_species = min(fill_species, len(ranked))
    targets = ranked[:fill_species]
    capacity = sum(cap for _n, (_h, cap, _v) in targets)
    gross_capacity = sum(cap * v for _n, (_h, cap, v) in targets)

    print(f"credits={start_credits}  species={len(ranked)}  items={len(owned)}")
    print("bait preference (cheapest first):")
    for h in order[:6]:
        nm = cat.get(str(h), {}).get("n", "?")
        print(f"  {nm[:24]:26} x{stacks[h]:<4} cost={cost_of(h):<6} hash={h}"
              + ("  <- using" if h == bait else ""))
    print(f"fill plan: {fill_species} species, capacity {capacity} fish, "
          f"gross {gross_capacity}c, bait on hand {sum(stacks.values())}")
    print("targets: " + ", ".join(f"{n}({v}c)" for n, (_h, _c, v) in targets))

    if a.dry_run:
        print("\n(dry run: nothing sent)")
        return
    if a.batch:
        print(f"note: --batch {a.batch} chunks each flush into several saves, "
              f"which is the per-round overhead this loop exists to remove. "
              f"Use --batch 0 for one save per flush.")

    tot_caught = tot_sold = tot_gross = tot_saves = 0
    flushes = 0
    t_start = time.time()
    bail_out = False

    try:
        while not STOP:
            if a.rounds and flushes >= a.rounds:
                break
            if a.max_sells and tot_sold >= a.max_sells:
                break

            # ---- 1. BAIT. Top up EVERY stocked bait to --restock-qty before the
            # fill, not merely enough for one fill. Restocking to the fill
            # capacity instead was a real throughput bug: with capacity 5 it
            # bought 5 units at a time, so a 20-bait buffer drained to nothing in
            # four flushes and each refill cost a round trip for almost no bait.
            # Units are cheap and the save count is what matters, so buy big.
            owned = ids(u)
            if a.restock and stock_plan:
                # LOW-WATER MARK, not a top-up. Topping every bait back to 99 on
                # every flush is a trap: purchases under-apply (see docstring
                # section 3) and each attempt costs a save plus a limited load,
                # which stalled this loop for ~18s per flush while buying items
                # that were already at the per-type cap. Restock only when the
                # bait we are actually fishing with runs low, then buy the whole
                # buffer at once and let the loads that follow absorb it.
                held = counts_of(u)
                low = max(capacity * 2, a.restock_low)
                current = held.get(bait, 0)
                if current < low:
                    need = [(nm, h, min(a.restock_qty, MAX_PER_TYPE)
                             - held.get(h, 0)) for nm, h in stock_plan]
                    need = [x for x in need if x[2] > 0]
                    if need:
                        print(f"  ~ bait low ({current} < {low}): restocking "
                              + ", ".join(f"{nm} +{q}" for nm, _h, q in need))
                        u = await restock(sess, u, need)
                        owned = ids(u)

            bait_ids = sorted(i for i, h in owned.items() if h == bait)
            if not bait_ids:
                alt = next((h for h in order
                            if any(ih == h for ih in owned.values())), None)
                if alt is not None and alt != bait:
                    bait = alt
                    bait_cost = cost_of(bait)
                    if bait_cost >= 9999:
                        bait_cost = 0.0
                    bait_ids = sorted(i for i, h in owned.items() if h == bait)
                    print(f"  ~ switching bait to "
                          f"{cat.get(str(bait), {}).get('n')} "
                          f"({bait_cost:g}c each)")
            if not bait_ids and a.restock and stock_plan and not STOP:
                # The bait drained past the low-water mark inside one flush (a
                # deferred purchase applies nothing, so the branch above can be
                # skipped entirely and the fill then runs the bag dry). One
                # emergency buy, then re-derive: if it also applies nothing the
                # budget really is empty and waiting is the only fix.
                held = counts_of(u)
                need = [(nm, h, min(a.restock_qty, MAX_PER_TYPE)
                         - held.get(h, 0)) for nm, h in stock_plan]
                need = [x for x in need if x[2] > 0]
                if need:
                    print("  ~ bait drained to zero; emergency restock: "
                          + ", ".join(f"{nm} +{q}" for nm, _h, q in need))
                    u = await restock(sess, u, need)
                    owned = ids(u)
                    bait_ids = sorted(i for i, h in owned.items() if h == bait)
            if not bait_ids:
                # Do NOT fall through to an expensive bait to "keep going": the
                # purchase limiter will refuse most restocks, and fishing a 49c
                # fish with 100c bait is worse than idling. Stop and say why.
                print("\nout of usable bait. Expensive food left in the bag is "
                      "deliberately not used -- it would fish at a loss.")
                print("   the purchase budget is empty (saves answer 1000 and "
                      "apply nothing); wait ~30s and rerun:")
                print("   make autofarm-stock   # then: make autofarm-run")
                break
            if len(bait_ids) < capacity:
                print(f"  ~ bait short: {len(bait_ids)} available against "
                      f"capacity {capacity}; filling what the bait allows")

            # ---- 2. FILL: one species at a time, up to its cap, never past
            # the bait we actually hold, and never faster than the token bucket.
            #
            # Two rules make this cheap, both measured (see the token-bucket
            # section of the docstring):
            #   * `have_n` comes from the load taken just above, so a species
            #     that is already full is skipped WITHOUT spending a token.
            #   * every call waits for `tokens` first, so the server never has
            #     to answer with the 20s silence that an overdraw produces.
            caught = 0
            token_waits = 0.0
            t_fill = time.time()
            fish_ms = []
            for name, (h, cap, v) in targets:
                if STOP or not bait_ids:
                    break
                # The cap counts CURRENTLY OWNED fish, so a species is only
                # skipped when it is full right now.
                have_n = sum(1 for ih in owned.values() if ih == h)
                while have_n < cap and bait_ids:
                    w = tokens.wait_time()
                    if w > 0:
                        token_waits += w
                        await asyncio.sleep(w)
                    bid = bait_ids[0]
                    t0 = time.time()
                    try:
                        resp = await sess.call(
                            MSG_FISH, W().uvar(h).uvar(bait).i32(bid).out(),
                            timeout=FISH_TIMEOUT)
                    except SessionLost as e:
                        # A silent socket is not a stop signal: reconnect,
                        # re-read the profile, retry with what still exists.
                        # Carry the real reason through: "sessione sostituita"
                        # (another client on the account) and a plain timeout
                        # need different responses, and the old message hid both.
                        tokens.spend()
                        await sess.reconnect(f"fish call: {e}")
                        u2 = await sess.load()
                        if not u2:
                            bail_out = True
                            break
                        u, owned = u2, ids(u2)
                        bait_ids = sorted(i for i, hh in owned.items()
                                          if hh == bait)
                        have_n = sum(1 for ih in owned.values() if ih == h)
                        continue
                    dt = (time.time() - t0) * 1000
                    st = R(resp).u31() if resp else None
                    # The call went out, so a token is gone whatever the answer.
                    tokens.spend()
                    if a.delay:
                        await asyncio.sleep(a.delay)

                    if st == FISHING_OK:
                        fish_ms.append(dt)
                        caught += 1
                        have_n += 1
                        owned.pop(bid, None)
                        bait_ids.pop(0)
                    elif st == FISHING_ERROR:
                        break                    # server's cap: species done
                    elif st is None:
                        # No reply means the limiter was empty despite our
                        # model, so believe the server and reset the estimate.
                        tokens.drain()
                        print("  ! fish call went unanswered (limiter); "
                              "re-reading the profile and retrying")
                        u2 = await sess.load()
                        if not u2:
                            bail_out = True
                            break
                        u, owned = u2, ids(u2)
                        bait_ids = sorted(i for i, hh in owned.items()
                                          if hh == bait)
                        have_n = sum(1 for ih in owned.values() if ih == h)
                        if bid in owned:
                            continue             # bait still there: same call
                        continue
                    else:
                        print(f"  ! {name}: status {st}; next species")
                        break
                if bail_out:
                    break
            dt_fill = time.time() - t_fill
            avg_fish = (sum(fish_ms) / len(fish_ms)) if fish_ms else 0.0

            # ---- 3. FLUSH. The plan comes from a FRESH load, never from the
            # `owned` view mutated during the fill: that stale view is what made
            # an earlier version think batching lost items.
            u = await sess.load()
            if not u:
                print("  ! no profile before flush; stopping rather than "
                      "selling unverified")
                break
            room = None
            if a.max_sells:
                room = max(0, a.max_sells - tot_sold)
                if room == 0:
                    break
            plan = flush_plan(ids(u), ranked, limit=room)
            if not plan:
                print("\nnothing sellable held")
                if not a.rounds or flushes + 1 >= a.rounds:
                    break
                flushes += 1
                continue

            saves_before = sess.saves
            sold, gross, _saves, u_after = await flush(
                sess, u, plan, batch=a.batch)
            saves_used = sess.saves - saves_before
            flushes += 1
            tot_caught += caught
            tot_sold += sold
            tot_gross += gross
            tot_saves += saves_used
            if u_after:
                u = u_after

            # Ground truth. The push already confirmed each save, but a load is
            # the only check that cannot be fooled by a stale local view, so it
            # runs every flush unless --verify-every says otherwise.
            if a.verify_every <= 1 or flushes % max(1, a.verify_every) == 0:
                u_v = await sess.load()
                if u_v:
                    u = u_v
            spent = bait_cost * sold
            net = gross - spent
            # Full date, not HH:MM:SS: a log that outlives midnight (or a
            # restart days later) cannot be timed from clock-only stamps, and the
            # status tool silently reported a NEGATIVE span across midnight.
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            print(f"{stamp} = flush #{flushes}: caught {caught} in {dt_fill:.1f}s "
                  f"({avg_fish:.0f}ms/fish), sold {sold}, saves {saves_used}, "
                  f"gross +{gross}c, bait cost {spent}c @{bait_cost:g}c, "
                  f"net +{net}c, balance {u['credits']}")

            if bail_out:
                break

        # ---- summary
        wall = time.time() - t_start
        u_final = await sess.load()
        bait_left = sum(1 for h in (ids(u_final).values() if u_final else [])
                        if h == bait)
        tot_spent = bait_cost * tot_sold
        print(f"\ncaught={tot_caught} sold={tot_sold} gross={tot_gross}c "
              f"net={tot_gross - tot_spent}c saves={tot_saves} "
              f"flushes={flushes} wall={wall:.1f}s")
        if tot_sold and wall > 0:
            gross_net = tot_gross - tot_spent
            print(f"averages: {tot_saves / tot_sold * 50:.2f} saves per 50 fish, "
                  f"{wall / tot_sold * 1000:.0f}ms per fish, "
                  f"{tot_gross / tot_sold:.1f}c gross per fish")
            print(f"throughput: {gross_net / wall * 60:.0f} net c/min "
                  f"({tot_gross / wall * 60:.0f} gross c/min)")
        print(f"loads={sess.loads} saves={sess.saves} "
              f"reconnects={sess.reconnects}")
        if sess.load_ms:
            print(f"load rtt: avg {sum(sess.load_ms)/len(sess.load_ms):.0f}ms "
                  f"over {len(sess.load_ms)} "
                  f"(min {min(sess.load_ms):.0f}, max {max(sess.load_ms):.0f})")
        if sess.save_ms:
            print(f"save rtt: avg {sum(sess.save_ms)/len(sess.save_ms):.0f}ms "
                  f"over {len(sess.save_ms)} "
                  f"(min {min(sess.save_ms):.0f}, max {max(sess.save_ms):.0f})")
        if u_final:
            print(f"credits {start_credits} -> {u_final['credits']} "
                  f"({u_final['credits'] - start_credits:+})")
            print(f"bait left={bait_left}")
    finally:
        try:
            await sess.ws.close()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\ninterrupted while no save was in flight; state is consistent")
