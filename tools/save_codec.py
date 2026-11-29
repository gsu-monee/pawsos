"""Save-profile wire codec, ported from the recovered 4.7.2 source.

Step 1 of the overflow experiment: prove the codec is faithful by
decode -> re-encode -> byte-identical on a real captured save.
"""
import json, base64, sys

# ---------------------------------------------------------------- primitives
class W:
    def __init__(self): self.b = bytearray()
    def u8(self, v):
        if not (0 <= v <= 255): raise ValueError(f"u8 out of range: {v}")
        self.b.append(v); return self
    def uvar(self, v):
        if v < 0 or v > 0xFFFFFFFF: raise ValueError(f"uvar32 out of range: {v}")
        shift = 0
        if v & 4026531840: shift = 28
        elif v & 266338304: shift = 21
        elif v & 2080768: shift = 14
        elif v & 16256: shift = 7
        while shift > 0:
            self.b.append(((v >> shift) & 127) | 128); shift -= 7
        self.b.append(v & 127); return self
    def u31(self, v):
        if v < 0 or v & 0x80000000:
            raise ValueError(f"uintvar31 out of range: {v}")
        return self.uvar(v & 0x7FFFFFFF)
    def i32(self, n):
        if n < 0: return self.uvar(((~n) << 1) | 1)
        return self.uvar(n << 1)
    def s(self, text):
        raw = text.encode()
        n = len(text)
        if len(raw) != n: n += sum(1 for b in raw if b >= 240)
        self.uvar(n); self.b.extend(raw); return self
    def bits(self, v: bytes):
        self.uvar(len(v)); self.b.extend(v); return self
    def boolean(self, v): return self.u8(1 if v else 0)
    def uid(self, u=None):
        if not u: return self.u31(0)
        return self.u31(u["network"]).s(u["uid"]).u31(u["playfish"])
    def mtmap(self, m):
        if not m:
            return self.boolean(True)
        self.boolean(False)
        u = m.get("uint", {})
        self.u31(len(u))
        for k, v in u.items(): self.u31(int(k)).u31(int(v))
        b = m.get("bool", {})
        self.u31(len(b))
        for k, v in b.items(): self.u31(int(k)).boolean(bool(v))
        st = m.get("str", {})
        self.u31(len(st))
        for k, v in st.items(): self.u31(int(k)).s(str(v))
        return self
    def raw(self, d): self.b.extend(d); return self
    def out(self): return bytes(self.b)


class R:
    def __init__(self, d): self.d = d; self.p = 0
    def u8(self):
        v = self.d[self.p]; self.p += 1; return v
    def uvar(self):
        v = 0
        while True:
            b = self.d[self.p]; self.p += 1
            v = ((v << 7) | (b & 127)) & 0xFFFFFFFF
            if not b & 128: return v
    def u31(self): return self.uvar()
    def i32(self):
        u = self.uvar()
        return ~(u >> 1) if u & 1 else u >> 1
    def s(self):
        n = self.uvar(); raw = self.d[self.p:self.p + n]; self.p += n
        return raw.decode("utf-8", "surrogateescape")
    def bits(self):
        n = self.uvar(); raw = self.d[self.p:self.p + n]; self.p += n
        return raw
    def boolean(self): return self.u8() > 0
    def uid(self):
        net = self.u31()
        if net == 0: return {}
        return {"network": net, "uid": self.s(), "playfish": self.u31()}
    def mtmap(self):
        if self.boolean(): return {}
        out = {"uint": {}, "bool": {}, "str": {}}
        for _ in range(self.u31()):
            k = self.u31(); out["uint"][k] = self.u31()
        for _ in range(self.u31()):
            k = self.u31(); out["bool"][k] = self.boolean()
        for _ in range(self.u31()):
            k = self.u31(); out["str"][k] = self.s()
        return out
    def rest(self):
        v = self.d[self.p:]; self.p = len(self.d); return v
    def left(self): return len(self.d) - self.p


SAVE_COUNTERS = ["newsletterIndex", "highScoreBall", "highScoreFrisbee",
                 "highScoreJumpRope", "numHatsBought", "numShirtsBought",
                 "numTrousersBought", "numShoesBought", "numArmAccessoriesBought",
                 "numGiftsSent", "numCoinsSpent", "numVisit",
                 "numArenaHurdlesRaceWins", "numArenaHurdlesBetWins",
                 "numArenaHurdlesRacesLeftToday", "numProHurdlesRaceWins",
                 "numProHurdlesRacesLeftToday", "dailyArenaHurdlesBetProfit",
                 "numPlantsGrown", "checkoutVersion"]

# ------------------------------------------------------------------- userinfo
def read_user_save(r: R) -> dict:
    u = {}
    u["petName"] = r.s()
    u["credits"] = r.u31()
    u["recyclePoints"] = r.u31()
    u["totalRecyclePoints"] = r.u31()
    u["stickerPoints"] = r.u31()
    u["totalStickerPoints"] = r.u31()
    u["status"] = r.s()
    u["petPoints"] = r.u31()
    u["petLevel"] = r.u8(); u["health"] = r.u8()
    u["happiness"] = r.u8(); u["hygiene"] = r.u8()
    u["primaryColour"] = r.u31()
    u["preferencesMask"] = r.u8()
    u["achievementsMask"] = r.bits()
    u["tutorialMask"] = r.bits()
    for k in SAVE_COUNTERS: u[k] = r.u31()
    u["extraRooms"] = r.u8()
    u["defaultRoomIndex"] = r.u8()
    u["lastBookmarkPopupTime"] = r.u31()
    u["cookingPoints"] = r.u31()
    u["recipesMask"] = r.bits()
    u["petBirthday"] = r.u31()
    u["playCount"] = r.u31()
    u["coinShovels"] = r.u31()
    u["cashShovels"] = r.u31()
    u["userProperties"] = r.mtmap()
    return u


def write_user_save(w: W, u: dict) -> None:
    w.s(u["petName"]); w.u31(u["credits"]); w.u31(u["recyclePoints"])
    w.u31(u["totalRecyclePoints"]); w.u31(u["stickerPoints"])
    w.u31(u["totalStickerPoints"]); w.s(u["status"]); w.u31(u["petPoints"])
    w.u8(u["petLevel"]); w.u8(u["health"]); w.u8(u["happiness"]); w.u8(u["hygiene"])
    w.u31(u["primaryColour"]); w.u8(u["preferencesMask"])
    w.bits(u["achievementsMask"]); w.bits(u["tutorialMask"])
    for k in SAVE_COUNTERS: w.u31(u[k])
    w.u8(u["extraRooms"]); w.u8(u["defaultRoomIndex"])
    w.u31(u["lastBookmarkPopupTime"]); w.u31(u["cookingPoints"])
    w.bits(u["recipesMask"]); w.u31(u["petBirthday"]); w.u31(u["playCount"])
    w.u31(u["coinShovels"]); w.u31(u["cashShovels"]); w.mtmap(u["userProperties"])


# ------------------------------------------------------------------ checksum
POLY, SEED = 3945912366, 987654321
USER_FIELDS = [("credits",32),("recyclePoints",32),("totalRecyclePoints",32),
    ("petPoints",32),("petLevel",8),("health",8),("happiness",8),("hygiene",8),
    ("primaryColour",24),("preferencesMask",8),("newsletterIndex",32),
    ("highScoreBall",32),("highScoreFrisbee",32),("highScoreJumpRope",32),
    ("numHatsBought",32),("numShirtsBought",32),("numTrousersBought",32),
    ("numShoesBought",32),("numArmAccessoriesBought",32),("numGiftsSent",32),
    ("numCoinsSpent",32),("numVisit",32),("numArenaHurdlesRaceWins",32),
    ("numArenaHurdlesBetWins",32),("numArenaHurdlesRacesLeftToday",32),
    ("numProHurdlesRacesLeftToday",32),("numProHurdlesRaceWins",32),
    ("dailyArenaHurdlesBetProfit",32),("numPlantsGrown",32),
    ("checkoutVersion",32),("extraRooms",8),("defaultRoomIndex",8)]
AUDIT_FIELDS = [("action",8),("newCredits",32),("creditsDelta",32),
    ("newItemId",32),("itemId",32),("itemHash",32),("containedItem",32),
    ("containedType",32),("containedAmount",32)]


def csum(acc, value, nbits):
    if nbits < 32: value &= (1 << nbits) - 1
    acc = (acc ^ (value & 0xFFFFFFFF)) & 0xFFFFFFFF
    for _ in range(nbits):
        acc = ((acc >> 1) ^ POLY) & 0xFFFFFFFF if acc & 1 else acc >> 1
    return acc


def for_save(user, batches):
    acc = SEED
    for key, nbits in USER_FIELDS:
        acc = csum(acc, int(user.get(key, 0)), nbits)
    for batch in batches:
        sv = int(batch.get("saveVersion", 0))
        for ch in batch.get("auditChanges", []):
            for key, nbits in AUDIT_FIELDS:
                acc = csum(acc, int(ch.get(key, 0)) & 0xFFFFFFFF, nbits)
            acc = csum(acc, sv, 32)
    return acc


# --------------------------------------------------------------- save payload
def split_save(body: bytes):
    """returns (user, checksum_bytes, remainder) and the offset of checksum."""
    r = R(body)
    user = read_user_save(r)
    off = r.p
    if r.left() < 4: raise ValueError("checksum truncated")
    cbytes = body[off:off + 4]
    return user, cbytes, body[off + 4:], off


def mtmap_read(r): return r.mtmap()
def mtmap_write(w, m): return w.mtmap(m)


if __name__ == "__main__":
    frames = [base64.b64decode(b) for b in json.load(open("/tmp/ws_sent2_b64.json"))]

    def hdr(d):
        r = R(d)
        enc = r.u8()
        rid = r.uvar() if enc == 1 else -1
        mt = r.u8()
        n = r.uvar(); r.p += n
        return rid, mt, r.p

    for i, d in enumerate(frames):
        rid, mt, off = hdr(d)
        print(f"[{i}] type={mt} body={len(d)-off}")
        if mt != 255:
            continue
        # BATCH: array of {msg_type u8, body bytearray}
        br = R(d[off:])
        mode = br.u8()
        n = br.uvar()
        print(f"    batch mode={mode} entries={n}")
        for j in range(n):
            sub_type = br.u8()
            sub_len = br.uvar()
            sub = d[off + br.p: off + br.p + sub_len]
            br.p += sub_len
            print(f"    sub[{j}] type={sub_type} len={len(sub)}")
            if sub_type != 23:
                continue
            user, cbytes, rest, coff = split_save(sub)
            print(f"      >> SAVE credits={user['credits']} "
                  f"petName={user['petName']!r} items-bits left={len(rest)}")
            print(f"      >> checksum_on_wire=0x{cbytes.hex()}")
            expect = for_save(user, [])
            print(f"      >> recomputed      ={expect.to_bytes(4,'big').hex()} "
                  f"(match={cbytes == expect.to_bytes(4,'big')})")
            # re-encode and compare byte-for-byte
            w = W(); write_user_save(w, user)
            print(f"      >> re-encode userinfo identical="
                  f"{w.out() == sub[:coff]}")
