# Browser-game red-team toolkit — fish farm

Black-box security testing of a Godot/WebSocket browser game. The question was
narrow: **can a client mint in-game currency?** The answer is yes, in several
distinct ways, and the interesting part is how little the server checks.

The target is not named here on purpose. Everything that needs a host reads it
from `GAME_HOST`, so point that at whatever instance you are authorised to
test. Credentials are never committed; see `.env.example`.

This repository now contains **only the fishing autofarm**, plus the two build
steps it needs. The arena, digging and RNG findings are written up below as
results; their scripts were removed along with the decompiled client, because
they are not needed to run the farm.

## Environment variables

Every tool reads these from the environment first, then from `.env`. They are
all `GAME_`-prefixed on purpose: bare `HOST` and `USER` are already set in most
shells (`HOST` is often the machine hostname), so an unprefixed name would
silently point the tools at the wrong place.

| variable | meaning |
|---|---|
| `GAME_HOST` | origin under test, e.g. `https://example.com` |
| `GAME_USER` | account display name |
| `GAME_TOKEN` | bearer token (required) |
| `GAME_DEVICE` | 32-hex session tag (optional; generated if unset) |
| `GAME_VER` | client version string (optional override) |

## Quick start

```bash
make tables          # carve the game data (needs Godot; see below)
make token           # capture credentials from a browser tab into .env
make autofarm        # fish, sell, restock, until you stop it
```

`make help` lists every target. `make autofarm-run` runs it in the background
with a log, and `make autofarm-status` reports net coins/minute.

### When the bag runs dry

A run can end up holding only expensive food (King Burger, Teal Rococo Cake).
The farm refuses to fish that because it would lose coins, so it needs to buy
cheap bait before it can do anything. Three targets cover that, and none of them
require a working bait stock first:

```bash
make autofarm-dry       # print the plan the real run would use, send nothing
make autofarm-stock     # buy the STOCK list up to RESTOCK_QTY, then exit
make autofarm-restock   # restock, then start the farm
```

`make autofarm-run` also handles the cold start itself: if nothing affordable is
on hand and `--restock` is set, it makes one purchase attempt before giving up.
A save carrying buys answers `1000` and may apply nothing, so that attempt can
legitimately fail; the message then says to wait ~30s for the purchase budget
and rerun `make autofarm-stock`.

## What the farm does

`tools/fish_autofarm.py` fills a few fish slots, then sells the whole catch in
**one** save, then tops the bait back up. Two facts make it worth automating:

1. **Fishing.** `MSG_HANDLE_FISHING_ACTION` (70) carries a client-chosen
   `fishHash`, so a capture does not involve the reel minigame. Bait is spent
   1:1 and the per-species cap still applies, but nothing else stops a call
   from naming any fish the bait accepts.
2. **Selling.** The sell audit change is priced by the *server*, so declaring
   `credits` unchanged still stores `stored + sell_value`. Fish sell for
   `int(cost / 3)`.

The per-species cap counts *currently owned* fish, so it is a concurrency limit,
not a lifetime one: it is legal to hold many species at once before selling.

### The limiters, measured

Four independent throttles, found by bursting each RPC against a deterministic
responder (a species already at cap answers 4405 and consumes no bait, so
probing is free):

| RPC | capacity | refill | overshoot |
|---|---|---|---|
| `MSG_FISH` (70) | 5 | +1 / 5s | 20s silence |
| `MSG_LOAD` (20) | 3 | +1 / ~6s | 20s silence |
| `MSG_SAVE` (255) | unlimited | — | none (~200ms) |
| `BUY_ITEM_COINS` | ~5 per save | >30s | answers 1000, applies nothing |

Three consequences drive the whole design:

- **A rejected fish call still spends a token.** So the cap is pre-checked from
  a fresh load instead of being discovered from a `4405`. The old loop burned
  five tokens to learn one fact.
- **Purchases silently under-apply.** A save carrying N buys applies fewer than
  N, charges only for what applied, and still answers `1000`. Restocking must
  verify with a load and is only worth doing at a low-water mark.
- **Status codes are not evidence.** A sell with a bogus `itemId` answers
  `[1000]` and moves nothing; so does a batch the server refuses wholesale. The
  only free confirmation is the `EVT_SERVER` (114) code-8 push, which carries
  the credit delta, and even that is backed by a fresh `MSG_LOAD`.

### Net coins/minute

`net c/min = T x (sell - bait)`, where T is answered fish calls per minute.

| species | sell | bait | net/call | at 12 tokens/min |
|---|---|---|---|---|
| Friendly Carrot Buddy | 49c | 5c | +44c | **528** |
| Fluffy Piranha Fish | 33c | 5c | +28c | 336 |
| Sheriff Starfish | 26c | 5c | +21c | 252 |
| 4c tier | 4c | 5c | -1c | fish at a loss |

Measured steady state: **528-570 net c/min**, with a flat 24-26s gap between
flushes. That gap *is* the refill clock, so the farm is limiter-bound and there
is no code-side headroom left.

Higher-value fish exist (833c for a Volcano, 783c Sea Castle) but all require
Treasure Bait, which is 6 **cash**. At the verified exchange rate cash costs
500 coins, so that bait is 3,000 coins against an 833c fish: sell/bait 0.28x
versus 9.8x for a coin-bait fish. Treasure Bait is a coin *sink*, not income.

The one remaining lever is free bait: "eat anything" is a property of the fish,
not the bait, so any food works, and a repeatable 0c source would give
`12 x 49 = 588` (+11%).

## Other findings (scripts no longer in this repo)

Recorded because the measurements stand on their own.

- **The stadium's 10-races-per-day limit is not enforced server-side.** It is
  one line of UI code (`_race.disabled = races <= 0`); the payout path never
  consults the counter. Action 132 is on the server's own "settle this later"
  allow-lists, so replaying it settles rather than being rejected. Measured:
  credits `501 -> 801 -> 1101` with `racesLeft=0`. The server re-prices the
  action, so declaring `creditsDelta=100000` still yields exactly 300 — the
  *rate* is exploitable, the *amount* is not.
- **The fishing minigame is entirely bypassable.** `FishTable.validate_catch()`
  checks category membership and `_eats_bait()`; nothing proves a cast happened,
  there is no nonce, and the fish is not rolled server-side. Four replays of one
  captured Dogfish frame produced four Dogfish and consumed four apples.
- **Selling is not rate-limited at all**: 20 back-to-back no-op saves, all
  answered in ~200-545ms.

## Getting a token

```bash
make token          # opens the game in a fresh ego-browser space, writes .env
make token-check    # logs in and prints the balance, never the token
```

No space id and no manual login. The script creates its own space, arms a
WebSocket hook with `Page.addScriptToEvaluateOnNewDocument` *before* navigating,
and waits: the client restores its own session on load, so `MSG_LOGIN` goes out
unprompted. `KEEP=1 make token` leaves the window open.

Nothing needs typing because the login UI is canvas-based — there are no DOM
inputs at all — which is also why capturing the handshake is the only automation
route. Doing it by hand is fine too; see the top of `.env.example`.

## The game data

`data/fishing_table.json` and `out/catalog_hashes.json` are carved from the
game's PCK and are **not committed**: they are large, and they are the game's
data rather than this project's.

```bash
make tables          # carve + decode, end to end
make tables-check    # exit non-zero if the checked-in lock is stale
make catalog         # just the item-catalog decode
```

`data/tables.lock.json` *is* committed: it records which PCK the tables came
from, so a stale checkout is detectable instead of silently forging items that
no longer exist.

`make catalog` needs Godot on `PATH` (or `GODOT_BIN`), for one reason:
`catalog_compact.bin` is decoded by the game's own `CatalogCompact.unpack()`,
which is a `class_name` global. Godot only registers those during an import
pass, so the target runs `--import` first — without it, a fresh clone fails with
`Identifier "CatalogCompact" not declared`. `project.godot` exists solely so
Godot will start; it defines no main scene.

## Layout

```
tools/fish_autofarm.py        the farm
tools/save_codec.py           save / audit-change encoder
tools/load_codec.py           profile decoder
tools/audit_forge.py          audit-batch forging, credentials, target resolution
tools/carve_pck.py            MD5-verified PCK carver + lock stamping
tools/dump_catalog.gd         Godot-side item catalog decoder
tools/capture-session-token.js  reads the login handshake out of a browser tab
tools/check_creds.py          login check behind `make token-check`
tools/farm_status.py          net c/min and error count from a farm log
rules/data/catalog_compact.gd the game's catalog container format
```

For research and reporting, against an account whose owner authorised the work.
