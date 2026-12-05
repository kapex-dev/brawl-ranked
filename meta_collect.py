#!/usr/bin/env python3
"""
meta_collect.py — 밴픽 AI용 경쟁전 메타 데이터 수집기

하는 일
  1. 플레이어 풀(시드 + 크롤링으로 늘어나는 태그)에서 이번 실행에 돌 사람을 고른다.
  2. 각자의 최근 전투 기록(최대 25판)을 받아 경쟁전(soloRanked/teamRanked) 3v3만 뽑는다.
  3. 6명 태그 + 시간으로 중복을 지우고 store/matches/YYYY-MM-DD.jsonl 에 한 줄씩 쌓는다.
     (원본 경기에는 양 팀 브롤러와 각자의 랭크 번호가 들어간다. 태그는 저장하지 않는다.)
  4. 최근 N일 경기 중 "6명 전원 랭크 16~21(전설 1 ~ 마스터 3)"만 골라
     store/meta.json 에 맵별 브롤러 승률 / 같은 팀 조합 / 상대 매치업 집계를 쓴다.
     (store/ = meta-data 브랜치. 워크플로가 체크아웃하고 덮어써서 푸시한다.)

랭크 번호: 경쟁전 전투 기록의 brawler.trophies 칸에 트로피 대신 랭크 번호(1~22)가
들어오는 것으로 보인다(우리 data.json에서 trophies 16 = LEGENDARY I). 확인용으로
docs/meta.json 의 rank_check 에 그 값의 분포를 남긴다.

표준 라이브러리만 쓴다. API 키는 환경변수 BS_API_KEY.
사용법:
  python3 meta_collect.py            # 수집 + 집계
  python3 meta_collect.py --build    # 수집 없이 집계만 다시
"""

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# 수집 데이터는 main이 아니라 별도 브랜치(meta-data)를 체크아웃한 폴더에 쌓는다.
# 그 브랜치는 매번 커밋 1개짜리로 덮어써서 저장소 히스토리가 불어나지 않는다.
STORE = Path(os.environ.get("META_STORE", ROOT / "store")).resolve()
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = STORE / "meta_state.json"
MATCH_DIR = STORE / "matches"
META_PATH = STORE / "meta.json"
TRACKER_DATA = ROOT / "docs" / "data.json"

DEFAULTS = {
    "ranked_types": ["soloRanked", "teamRanked"],
    "min_rank": 16,            # 전설 1
    "max_rank": 21,            # 마스터 3
    "pool_min_rank": 14,       # 풀에 남길 최소 랭크 (조금 넓게 잡아 크롤링이 끊기지 않게)
    "pool_max_rank": 22,
    "players_per_run": 1500,
    "workers": 12,
    "window_days": 14,         # 집계에 쓸 최근 일수
    "keep_days": 21,           # 원본 경기 파일 보관 일수
    "pool_cap": 60000,
    "min_pair_games": 3,       # 조합/매치업은 이 판수 이상만 meta.json에 기록
    "ranking_seeds": ["global", "KR", "JP", "TW", "HK"],
    "run_budget_seconds": 900, # 실행 하나에 쓸 최대 시간
}

API_DIRECT = "https://api.brawlstars.com/v1"
API_PROXY = "https://bsproxy.royaleapi.dev/v1"


# ---------------------------------------------------------------- utils

def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj, compact=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        if compact:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(obj, f, ensure_ascii=False, indent=1)
    tmp.replace(path)


def norm_tag(tag):
    tag = tag.strip().upper().replace("O", "0")
    return tag if tag.startswith("#") else "#" + tag


def parse_battle_time(s):
    # "20261129T071356.000Z"
    return dt.datetime.strptime(s, "%Y%m%dT%H%M%S.%fZ").replace(tzinfo=dt.timezone.utc)


def load_config():
    cfg = load_json(CONFIG_PATH, {})
    meta = dict(DEFAULTS)
    meta.update(cfg.get("meta", {}))
    meta["ranked_types"] = cfg.get("ranked_types", meta["ranked_types"])
    meta["use_proxy"] = cfg.get("use_proxy", True)
    meta["players"] = cfg.get("players", [])
    return meta


# ---------------------------------------------------------------- API

class Api:
    def __init__(self, key, use_proxy):
        self.key = key
        self.base = API_PROXY if use_proxy else API_DIRECT
        self.calls = 0
        self.errors = {}

    def get(self, path, retries=3):
        url = self.base + path
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + self.key,
            "Accept": "application/json",
        })
        for attempt in range(retries):
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    self.calls += 1
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                self.errors[e.code] = self.errors.get(e.code, 0) + 1
                if e.code == 404:
                    return None
                if e.code == 429 or e.code >= 500:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                return None
            except (urllib.error.URLError, TimeoutError, OSError):
                self.errors["net"] = self.errors.get("net", 0) + 1
                time.sleep(1.0 * (attempt + 1))
        return None

    def battlelog(self, tag):
        return self.get("/players/" + urllib.parse.quote(tag) + "/battlelog")

    def ranking(self, country):
        return self.get("/rankings/" + country.lower() + "/players?limit=200")


# ---------------------------------------------------------------- 경기 파싱

def extract_match(item, owner_tag, ranked_types):
    """전투 기록 한 줄 -> 정규화된 경기(dict) 또는 None."""
    battle = item.get("battle") or {}
    if battle.get("type") not in ranked_types:
        return None
    teams = battle.get("teams")
    if not teams or len(teams) != 2 or any(len(t) != 3 for t in teams):
        return None

    event = item.get("event") or {}
    mode = event.get("mode") or battle.get("mode")
    map_name = event.get("map")
    if not map_name or not mode:
        return None

    sides = []
    for team in teams:
        side = []
        for p in team:
            b = p.get("brawler") or {}
            if not p.get("tag") or not b.get("name"):
                return None
            side.append({
                "tag": norm_tag(p["tag"]),
                "brawler": b["name"],
                "rank": b.get("trophies"),
            })
        sides.append(side)

    # 기록 주인이 속한 팀 기준 결과 -> 팀 a/b 승패로 바꾼다
    owner_side = None
    for i, side in enumerate(sides):
        if any(p["tag"] == owner_tag for p in side):
            owner_side = i
    if owner_side is None:
        return None
    result = battle.get("result")
    if result == "victory":
        winner = owner_side
    elif result == "defeat":
        winner = 1 - owner_side
    else:
        winner = None  # 무승부

    # 팀 순서를 태그 기준으로 고정해서 누가 기록을 받든 같은 경기는 같은 모양이 되게 한다
    for side in sides:
        side.sort(key=lambda p: p["tag"])
    order = sorted(range(2), key=lambda i: sides[i][0]["tag"])
    a, b = sides[order[0]], sides[order[1]]
    w = None if winner is None else (1 if order[0] == winner else 0)

    key = item.get("battleTime", "") + "|" + ",".join(
        sorted(p["tag"] for p in a + b))

    return {
        "key": key,
        "t": item.get("battleTime"),
        "mode": mode,
        "map": map_name,
        "map_id": event.get("id"),
        "a": [p["brawler"] for p in a],
        "b": [p["brawler"] for p in b],
        "ra": [p["rank"] for p in a],
        "rb": [p["rank"] for p in b],
        "w": w,
        "_tags": [p["tag"] for p in a + b],
        "_ranks": [p["rank"] for p in a + b],
    }


# ---------------------------------------------------------------- 플레이어 풀

def seed_pool(state, cfg, api):
    pool = state.setdefault("pool", {})

    def add(tag, rank=None):
        tag = norm_tag(tag)
        p = pool.setdefault(tag, {"rank": None, "fetched": None})
        if rank is not None:
            p["rank"] = rank

    for tag in cfg["players"]:
        add(tag)

    # 트래커 data.json에 나온 팀원/상대
    tracker = load_json(TRACKER_DATA, {})
    for battle in tracker.get("battles", [])[:500]:
        for p in battle.get("teammates", []) + battle.get("opponents", []):
            if p.get("tag"):
                add(p["tag"], p.get("trophies") if isinstance(p.get("trophies"), int)
                    and p.get("trophies") <= 22 else None)

    # 랭킹 상위 (트로피 랭킹이지만 고랭크 유저가 많다) — 하루 한 번만
    last = state.get("ranking_seeded_at")
    seeds_changed = state.get("ranking_seeds_used") != cfg["ranking_seeds"]
    if seeds_changed or not last or now_utc() - dt.datetime.fromisoformat(last) > dt.timedelta(hours=24):
        for country in cfg["ranking_seeds"]:
            data = api.ranking(country)
            for item in (data or {}).get("items", []):
                if item.get("tag"):
                    add(item["tag"])
        state["ranking_seeded_at"] = now_utc().isoformat()
        state["ranking_seeds_used"] = list(cfg["ranking_seeds"])


def pick_players(state, cfg):
    lo, hi = cfg["pool_min_rank"], cfg["pool_max_rank"]
    cand = []
    for tag, p in state["pool"].items():
        r = p.get("rank")
        if r is not None and not (lo <= r <= hi):
            continue
        fetched = p.get("fetched") or ""
        in_target = r is not None and cfg["min_rank"] <= r <= cfg["max_rank"]
        # 아직 안 본 사람 -> 목표 구간 -> 오래 안 본 순
        cand.append((fetched != "", not in_target, fetched, tag))
    cand.sort()
    return [c[3] for c in cand[: cfg["players_per_run"]]]


def prune_pool(state, cfg):
    pool = state["pool"]
    lo, hi = cfg["pool_min_rank"], cfg["pool_max_rank"]
    for tag in [t for t, p in pool.items()
                if p.get("rank") is not None and not (lo <= p["rank"] <= hi)]:
        del pool[tag]
    if len(pool) > cfg["pool_cap"]:
        # 오래 안 본 사람부터 버린다(안 본 사람은 유지)
        items = sorted(pool.items(), key=lambda kv: kv[1].get("fetched") or "9999")
        for tag, _ in items[: len(pool) - cfg["pool_cap"]]:
            del pool[tag]


# ---------------------------------------------------------------- 수집

def collect(cfg, state, api):
    seed_pool(state, cfg, api)
    targets = pick_players(state, cfg)
    seen = state.setdefault("seen", {})       # key -> battleTime
    new_matches = []
    rank_hist = state.setdefault("rank_hist", {})
    start = time.time()

    def work(tag):
        if time.time() - start > cfg["run_budget_seconds"]:
            return tag, None
        return tag, api.battlelog(tag)

    with cf.ThreadPoolExecutor(max_workers=cfg["workers"]) as ex:
        for tag, log in ex.map(work, targets):
            if log is None:
                continue
            state["pool"][tag]["fetched"] = now_utc().isoformat(timespec="seconds")
            for item in log.get("items", []):
                m = extract_match(item, tag, cfg["ranked_types"])
                if not m:
                    continue
                # 이 사람의 랭크 갱신 + 같이 뛴 사람들 풀에 추가
                for t, r in zip(m["_tags"], m["_ranks"]):
                    p = state["pool"].setdefault(t, {"rank": None, "fetched": None})
                    if isinstance(r, int):
                        p["rank"] = r
                if m["key"] in seen:
                    continue
                seen[m["key"]] = m["t"]
                for r in m["_ranks"]:
                    rank_hist[str(r)] = rank_hist.get(str(r), 0) + 1
                new_matches.append(m)

    # 오래된 중복키 정리 (4일)
    cutoff = (now_utc() - dt.timedelta(days=4)).strftime("%Y%m%dT%H%M%S")
    for k in [k for k, t in seen.items() if (t or "") < cutoff]:
        del seen[k]

    prune_pool(state, cfg)
    return new_matches, len(targets)


def append_matches(matches):
    by_day = {}
    for m in matches:
        day = parse_battle_time(m["t"]).strftime("%Y-%m-%d")
        row = {k: v for k, v in m.items() if not k.startswith("_") and k != "key"}
        by_day.setdefault(day, []).append(row)
    MATCH_DIR.mkdir(parents=True, exist_ok=True)
    for day, rows in by_day.items():
        with open(MATCH_DIR / f"{day}.jsonl", "a", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def cleanup_old_files(cfg):
    cutoff = (now_utc() - dt.timedelta(days=cfg["keep_days"])).strftime("%Y-%m-%d")
    for f in MATCH_DIR.glob("*.jsonl"):
        if f.stem < cutoff:
            f.unlink()


# ---------------------------------------------------------------- 집계

def in_range(ranks, lo, hi):
    return all(isinstance(r, int) and lo <= r <= hi for r in ranks)


def build_meta(cfg, state):
    lo, hi = cfg["min_rank"], cfg["max_rank"]
    since = (now_utc() - dt.timedelta(days=cfg["window_days"])).strftime("%Y-%m-%d")

    maps = {}
    overall = {}
    total = kept = draws = 0

    def bump(d, k, win):
        s = d.setdefault(k, [0, 0])
        s[0] += 1
        s[1] += win

    for f in sorted(MATCH_DIR.glob("*.jsonl")) if MATCH_DIR.exists() else []:
        if f.stem < since:
            continue
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                try:
                    m = json.loads(line)
                except json.JSONDecodeError:
                    continue
                total += 1
                if not in_range(m["ra"] + m["rb"], lo, hi):
                    continue
                if m["w"] is None:
                    draws += 1
                    continue
                kept += 1
                mp = maps.setdefault(m["map"], {
                    "mode": m["mode"], "map_id": m.get("map_id"), "games": 0,
                    "brawlers": {}, "allies": {}, "vs": {},
                })
                mp["games"] += 1
                for side, other, won in ((m["a"], m["b"], m["w"] == 1),
                                         (m["b"], m["a"], m["w"] == 0)):
                    win = 1 if won else 0
                    for x in side:
                        bump(mp["brawlers"], x, win)
                        bump(overall, x, win)
                    s = sorted(side)
                    for i in range(3):
                        for j in range(i + 1, 3):
                            bump(mp["allies"], s[i] + "+" + s[j], win)
                    for x in side:
                        for y in other:
                            bump(mp["vs"], x + ">" + y, win)

    k = cfg["min_pair_games"]
    for mp in maps.values():
        mp["allies"] = {a: v for a, v in mp["allies"].items() if v[0] >= k}
        mp["vs"] = {a: v for a, v in mp["vs"].items() if v[0] >= k}

    meta = {
        "generated_at": now_utc().isoformat(timespec="seconds"),
        "filter": {"min_rank": lo, "max_rank": hi, "rule": "6명 전원"},
        "window_days": cfg["window_days"],
        "matches_total": total,
        "matches_used": kept,
        "draws_skipped": draws,
        "pool_size": len(state.get("pool", {})),
        "rank_check": dict(sorted(state.get("rank_hist", {}).items(),
                                  key=lambda kv: int(kv[0]))),
        "format": "[판수, 승수]. allies 'A+B' = 같은 팀, vs 'A>B' = A가 B 상대로 낸 성적",
        "overall": overall,
        "maps": dict(sorted(maps.items(), key=lambda kv: -kv[1]["games"])),
    }
    save_json(META_PATH, meta, compact=True)
    return meta


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", action="store_true", help="수집 없이 집계만")
    args = ap.parse_args()

    cfg = load_config()
    state = load_json(STATE_PATH, {})

    if not args.build:
        key = os.environ.get("BS_API_KEY")
        if not key:
            print("BS_API_KEY 환경변수가 없습니다.", file=sys.stderr)
            sys.exit(1)
        api = Api(key, cfg["use_proxy"])
        matches, n = collect(cfg, state, api)
        append_matches(matches)
        cleanup_old_files(cfg)
        state["last_run"] = {
            "at": now_utc().isoformat(timespec="seconds"),
            "players": n, "api_calls": api.calls, "errors": api.errors,
            "new_matches": len(matches),
        }
        save_json(STATE_PATH, state, compact=True)
        print(f"players={n} calls={api.calls} errors={api.errors} new_matches={len(matches)}")

    meta = build_meta(cfg, state)
    print(f"meta: used={meta['matches_used']}/{meta['matches_total']} "
          f"maps={len(meta['maps'])} pool={meta['pool_size']}")
    print("rank_check:", meta["rank_check"])


if __name__ == "__main__":
    main()
