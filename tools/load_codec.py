"""Load-profile decoder + item reader, ported from the recovered source."""
import json, base64
from save_codec import W, R, mtmap_read, mtmap_write  # noqa

STAT_COUNTERS = ["highScoreBall", "highScoreFrisbee", "highScoreJumpRope",
                 "numHatsBought", "numShirtsBought", "numTrousersBought",
                 "numShoesBought", "numArmAccessoriesBought", "numGiftsSent",
                 "numCoinsSpent", "numVisit", "numArenaHurdlesRaceWins",
                 "numArenaHurdlesBetWins", "numProHurdlesRaceWins",
                 "numPlantsGrown", "coinsWon", "cookingPoints"]

F_FACEBOOK, F_STATS, F_ITEMS, F_INACTIVE, F_EXT, F_TRACK, F_PROPS = 1, 2, 4, 8, 16, 32, 64


def read_item(r):
    it = {}
    it["item_id"] = r.i32()
    it["item_hash"] = r.uvar()
    it["active"] = r.boolean()
    it["room_index"] = r.u31()
    it["px"] = r.i32(); it["py"] = r.i32(); it["pz"] = r.i32()
    it["create_time"] = r.u31()
    it["contained_item"] = r.uvar()
    it["contained_item2"] = r.uvar()
    it["contained_type"] = r.uvar()
    it["contained_amount"] = r.uvar()
    it["sender"] = r.uid()
    it["message"] = r.s()
    it["props"] = r.mtmap()
    it["cprops"] = r.mtmap()
    it["cprops2"] = r.mtmap()
    return it


def write_item(w, it):
    w.i32(it["item_id"]); w.uvar(it["item_hash"]); w.boolean(it["active"])
    w.u31(it["room_index"]); w.i32(it["px"]); w.i32(it["py"]); w.i32(it["pz"])
    w.u31(it["create_time"]); w.uvar(it["contained_item"])
    w.uvar(it["contained_item2"]); w.uvar(it["contained_type"])
    w.uvar(it["contained_amount"]); w.uid(it["sender"]); w.s(it["message"])
    w.mtmap(it["props"]); w.mtmap(it["cprops"]); w.mtmap(it["cprops2"])


def read_user(r):
    u = {}
    u["id"] = r.uid()
    fields = r.u31(); u["profileFields"] = fields
    if fields & F_FACEBOOK:
        u["usernameShort"] = r.s(); u["usernameFull"] = r.s()
        u["imageUrl"] = r.s(); u["profileUrl"] = r.s()
    if fields & F_STATS:
        u["unavailable"] = r.boolean()
        u["petName"] = r.s()
        u["credits"] = r.u31()
        u["petPoints"] = r.u31()
        u["petLevel"] = r.u8(); u["health"] = r.u8()
        u["happiness"] = r.u8(); u["hygiene"] = r.u8()
        u["primaryColour"] = r.u31(); u["preferencesMask"] = r.u8()
        u["achievementsMask"] = r.bits()
        u["lastSaveTime"] = r.u31(); u["lastVisitTime"] = r.u31()
        u["streetPosition"] = r.u31()
        u["recyclePoints"] = r.u31(); u["totalRecyclePoints"] = r.u31()
        u["stickerPoints"] = r.u31(); u["totalStickerPoints"] = r.u31()
        u["status"] = r.s()
        u["extraRooms"] = r.u8(); u["defaultRoomIndex"] = r.u8()
        for k in STAT_COUNTERS: u[k] = r.u31()
        u["recipesMask"] = r.bits()
        u["petBirthday"] = r.u31(); u["playCount"] = r.u31()
        u["coinShovels"] = r.u31(); u["cashShovels"] = r.u31()
        u["plotTopLeftX"] = r.i32(); u["plotTopLeftY"] = r.i32()
        u["plotBottomRightX"] = r.i32(); u["plotBottomRightY"] = r.i32()
    u["_items"] = []
    if fields & F_ITEMS or fields & F_EXT:
        n = r.uvar()
        u["_items"] = [read_item(r) for _ in range(n)]
    if fields & F_INACTIVE:
        n = r.uvar()
        u["completedSets"] = [r.uvar() for _ in range(n)]
        u["tutorialMask"] = r.bits()
        u["newsletterIndex"] = r.u31()
        u["numArenaHurdlesRacesLeftToday"] = r.u31()
        u["numProHurdlesRacesLeftToday"] = r.u31()
        u["dailyArenaHurdlesBetProfit"] = r.u31()
        u["checkoutVersion"] = r.u31()
        u["lastPurchaseTime"] = r.u31()
        u["lastBookmarkPopupTime"] = r.u31()
        u["consecutiveLoginDays"] = r.u31()
        u["lastLotteryTime"] = r.u31()
    if fields & F_TRACK:
        n = r.uvar()
        u["questTrackers"] = [{"questId": r.u31(), "stepsCompleted": r.u31()}
                              for _ in range(n)]
    if fields & F_PROPS:
        u["userProperties"] = r.mtmap()
    return u


def decode_load(body: bytes):
    r = R(body)
    if len(body) < 2:
        return {"status": -1, "error": f"short body {len(body)}B"}
    status = r.u31()
    out = {"status": status}
    if status != 900:
        out["error"] = r.s() if r.left() else ""
        return out
    try:
        out["user"] = read_user(r)
    except (IndexError, KeyError, ValueError) as e:
        out["status"] = -2
        out["error"] = f"decode failed: {e}"
        return out
    out["region"] = r.s()
    n = r.uvar(); out["friends"] = [read_user(r) for _ in range(n)]
    n = r.uvar(); out["invitedFriends"] = [read_user(r) for _ in range(n)]
    out["serverTime"] = r.u31()
    out["lastDailyActionNum"] = r.u31()
    out["canSpinLotteryWheel"] = r.boolean()
    out["_tail"] = r.left()
    return out
