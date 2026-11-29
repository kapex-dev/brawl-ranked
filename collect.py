#!/usr/bin/env python3
"""
GitHub Actions에서 주기적으로 실행되는 수집기.
- 키는 환경변수 BS_API_KEY (GitHub Secret)에서 읽음
- 경쟁전만 골라 docs/data.json에 누적 저장
- 새 기록이 없고 상태도 그대로면 파일을 안 건드림 (불필요한 커밋 방지)
표준 라이브러리만 사용.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
DATA_PATH = os.path.join(BASE, "docs", "data.json")
DIRECT = "https://api.brawlstars.com/v1"
PROXY = "https://bsproxy.royaleapi.dev/v1"  # 키 IP를 45.79.218.79로 만들 것


def normalize_tag(tag):
    tag = tag.strip().upper().replace("O", "0")
    return tag if tag.startswith("#") else "#" + tag


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def slim(p):
    b = p.get("brawler") or {}
    return {"tag": p.get("tag"), "name": p.get("name"), "brawler": b.get("name"), "brawler_id": b.get("id"),
            "power": b.get("power"), "trophies": b.get("trophies")}


def parse_battle(item, tag, ranked_types):
    b = item.get("battle") or {}
    if b.get("type") not in ranked_types or not b.get("teams"):
        return None
    my_team, opponents = None, []
    for i, team in enumerate(b["teams"]):
        if any(p.get("tag") == tag for p in team):
            my_team = team
            opponents = [p for j, t in enumerate(b["teams"]) if j != i for p in t]
            break
    if my_team is None:
        return None
    me = next(p for p in my_team if p.get("tag") == tag)
    br = me.get("brawler") or {}
    ev = item.get("event") or {}
    return {
        "player_tag": tag,
        "battle_time": item.get("battleTime"),
        "type": b.get("type"),
        "mode": b.get("mode") or ev.get("mode"),
        "map": ev.get("map"),
        "result": b.get("result"),
        "duration": b.get("duration"),
        "brawler": br.get("name"),
        "brawler_id": br.get("id"),
        "map_id": ev.get("id"),
        "brawler_power": br.get("power"),
        "brawler_trophies": br.get("trophies"),
        "star_player": 1 if (b.get("starPlayer") or {}).get("tag") == tag else 0,
        "teammates": [slim(p) for p in my_team if p.get("tag") != tag],
        "opponents": [slim(p) for p in opponents],
    }


def api_get(base, path, key):
    req = urllib.request.Request(base + path, headers={"Authorization": "Bearer " + key,
                                                       "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def main():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    players = [normalize_tag(t) for t in cfg["players"]]
    ranked_types = cfg.get("ranked_types", ["soloRanked", "teamRanked"])
    base = PROXY if cfg.get("use_proxy", True) else DIRECT
    key = os.environ.get("BS_API_KEY", "").strip()

    if os.path.exists(DATA_PATH):
        with open(DATA_PATH, encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = {}
    data.setdefault("battles", [])
    data.setdefault("fetches", [])
    data.setdefault("names", {})
    data.setdefault("profiles", {})

    data.setdefault("elo", {})          # tag -> [{at, elo, rank, rank_name}] (변할 때만 추가)
    data.setdefault("brawler_ids", {})  # 영어 이름 -> 브롤러 id (한국어 이름 매칭용)

    seen = {(b["player_tag"], b["battle_time"]) for b in data["battles"]}
    prev_ok = {f["player_tag"]: f["ok"] for f in reversed(data["fetches"])}
    log, new_total, status_changed, elo_changed = [], 0, False, False

    if key:
        try:
            items = api_get(base, "/brawlers", key).get("items", [])
            ids = {b["name"]: b["id"] for b in items if b.get("name")}
            if ids and ids != data["brawler_ids"]:
                data["brawler_ids"] = ids
                status_changed = True
        except Exception as e:
            print("브롤러 목록 가져오기 실패:", e)

    for tag in players:
        q = urllib.parse.quote(tag, safe="")
        try:
            if not key:
                raise RuntimeError("BS_API_KEY Secret이 비어 있어")
            profile = api_get(base, f"/players/{q}", key)
            items = api_get(base, f"/players/{q}/battlelog", key).get("items", [])
            types = sorted({(i.get("battle") or {}).get("type") or "?" for i in items})
            rows = [r for r in (parse_battle(i, tag, ranked_types) for i in items) if r]
            new = [r for r in rows if (tag, r["battle_time"]) not in seen]
            data["battles"].extend(new)
            new_total += len(new)
            data["names"][tag] = profile.get("name") or tag
            profile.pop("brawlers", None)  # 용량 절약
            data["profiles"][tag] = profile
            elo = profile.get("rankedElo")
            if elo is not None:
                hist = data["elo"].setdefault(tag, [])
                if not hist or hist[-1]["elo"] != elo:
                    hist.append({"at": now_iso(), "elo": elo, "rank": profile.get("rankedRank"),
                                 "rank_name": profile.get("rankedRankName")})
                    elo_changed = True
            msg = f"최근 {len(items)}판 중 경쟁전 {len(rows)}판, 새로 저장 {len(new)}판 (로그 타입: {', '.join(types)})"
            ok = 1
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:200]
            hint = {403: " → 키 오타이거나 키 IP가 45.79.218.79가 아님",
                    404: " → 태그 확인", 503: " → 게임 점검 중일 수 있음"}.get(e.code, "")
            msg, ok = f"HTTP {e.code}: {body}{hint}", 0
        except Exception as e:
            msg, ok = f"{type(e).__name__}: {e}", 0
        print(("OK " if ok else "FAIL ") + tag + " " + msg)
        if prev_ok.get(tag) != ok:
            status_changed = True
        log.append({"at": now_iso(), "player_tag": tag, "ok": ok, "message": msg})

    if new_total == 0 and not status_changed and not elo_changed and os.path.exists(DATA_PATH):
        print("변경 없음 — 저장 안 함")
        return

    next_id = max([f.get("id", 0) for f in data["fetches"]] + [0]) + 1
    for i, entry in enumerate(log):
        entry["id"] = next_id + i
    data["fetches"] = (list(reversed(log)) + data["fetches"])[:20]
    data["battles"].sort(key=lambda b: b["battle_time"], reverse=True)
    data["tracked"] = [{"tag": t, "name": data["names"].get(t, t)} for t in players]
    data["poll_minutes"] = cfg.get("poll_minutes", 10)
    data["key_set"] = bool(key)
    data["updated_at"] = now_iso()

    os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    print(f"저장 완료: 새 경쟁전 {new_total}판, 총 {len(data['battles'])}판")


if __name__ == "__main__":
    sys.exit(main())
