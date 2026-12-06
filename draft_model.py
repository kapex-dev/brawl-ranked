#!/usr/bin/env python3
"""
draft_model.py — 밴픽 승률 예측 모델 (학습 + 추천)

모델
  P(팀 A 승) = sigmoid( Σ_A 점수 − Σ_B 점수 + 카운터 + 시너지 )
    점수(x)  = 전체 강함[x] + 모드 보정[mode][x] + 맵 보정[map][x]
    카운터   = Σ_{x∈A, y∈B} c(x,y)     (c(x,y) = −c(y,x))
    시너지   = Σ_{A 안의 쌍} s(x,y) − Σ_{B 안의 쌍} s(x,y)
  팀 A/B를 바꾸면 값이 정확히 뒤집히는 구조라 절편이 없다.
  항목마다 L2 규제를 따로 줘서 판수가 적은 맵 보정·조합은 0 쪽으로 눌린다
  (= 베이지안 평균과 같은 효과).

학습: 최근 경기의 마지막 15%를 시간순으로 떼어 검증하고, 지표를 남긴 뒤
      전체 데이터로 다시 학습해 store/model.json 에 저장한다.

사용법
  python3 draft_model.py train
  python3 draft_model.py recommend --map "Hideout" --ally SPIKE --enemy PIPER,GENE --ban MAX
"""

import argparse
import datetime as dt
import json
import math
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STORE = Path(os.environ.get("META_STORE", ROOT / "store")).resolve()
MATCH_DIR = STORE / "matches"
MODEL_PATH = STORE / "model.json"

MIN_RANK, MAX_RANK = 16, 21
WINDOW_DAYS = 14

# 항목별 L2 세기 (클수록 0 쪽으로 강하게 누름)
L2 = {"base": 1.0, "mode": 3.0, "map": 6.0, "vs": 8.0, "syn": 8.0}

# 계층형 상성: 상성(x, y) = 역할 상성(역할x, 역할y) + 개별 보정(x, y)
# 표본이 적은 조합은 개별 보정이 0으로 눌려 역할 상성을 기본값으로 쓰고,
# 데이터가 쌓이면 개별 보정이 역할 규칙을 덮어쓴다. (출처: 게임 내 7개 클래스)
ROLE_LIST = {
    "대미지 딜러": "8-BIT,BUZZ LIGHTYEAR,CARL,CHESTER,CHUCK,CLANCY,COLETTE,COLT,EVE,LOLA,LUMI,MINA,MOE,NAJIA,NITA,PEARL,R-T,RICO,SHELLY,SPIKE,SURGE,TARA,VINCE",
    "탱커": "ASH,BIBI,BOLT,BULL,BUSTER,DAMIAN,DARRYL,DRACO,EL PRIMO,FRANK,HANK,JACKY,MEG,OLLIE,ROSA,TRUNK",
    "저격수": "ANGELO,BEA,BELLE,BONNIE,BROCK,JANET,MAISIE,MANDY,NANI,PIERCE,PIPER",
    "투척수": "BARLEY,DYNAMIKE,GROM,JUJU,LARRY & LAWRIE,PENNY,SPROUT,TICK",
    "컨트롤러": "AMBER,BO,CHARLIE,COSMO,EMZ,FINX,GALE,GENE,GRIFF,JESSIE,LOU,MEEPLE,MR. P,OTIS,SANDY,SIRIUS,SQUEAK,WILLOW,ZIGGY",
    "어쌔신": "ALLI,BUZZ,CORDELIUS,CROW,EDGAR,FANG,GIGI,KAZE,KENJI,LEON,LILY,MELODIE,MICO,MORTIS,NORI,SAM,SHADE,STARR NOVA,STU",
    "서포터": "BERRY,BYRON,DOUG,GLOWY,GRAY,GUS,JAE-YONG,KIT,MAX,PAM,POCO,RUFFS,WENDY",
}
ROLE = {n: r for r, names in ROLE_LIST.items() for n in names.split(",")}


# ---------------------------------------------------------------- 데이터

def load_matches(window_days=WINDOW_DAYS):
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=window_days)).strftime("%Y-%m-%d")
    rows = []
    if not MATCH_DIR.exists():
        return rows
    for f in sorted(MATCH_DIR.glob("*.jsonl")):
        if f.stem < since:
            continue
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                try:
                    m = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if m.get("w") is None:
                    continue
                ranks = m["ra"] + m["rb"]
                if not all(isinstance(r, int) and MIN_RANK <= r <= MAX_RANK for r in ranks):
                    continue
                rows.append(m)
    rows.sort(key=lambda m: m["t"])
    return rows


class Space:
    """특징(feature) 이름 -> 번호."""

    def __init__(self):
        self.index = {}
        self.group = []   # 번호별 그룹 이름 (L2용)
        self.name = []

    def get(self, group, key, create):
        k = (group, key)
        i = self.index.get(k)
        if i is None and create:
            i = len(self.name)
            self.index[k] = i
            self.group.append(group)
            self.name.append(k)
        return i


def pair(x, y):
    return (x, y) if x < y else (y, x)


def features(space, mode, map_name, a, b, create=False, rank_diff=0.0):
    """한 경기의 (특징 번호, 값) 목록. 없는 특징은 건너뛴다."""
    out = {}

    def add(group, key, v):
        i = space.get(group, key, create)
        if i is not None:
            out[i] = out.get(i, 0.0) + v

    # 팀 평균 랭크 차이: 실력 차이로 이긴 몫을 브롤러 강함에서 빼 준다
    # (실시간 추천에서는 상대 랭크를 모르므로 0으로 두고 계산)
    if rank_diff:
        add("rank", "diff", rank_diff)
    for team, sign in ((a, 1.0), (b, -1.0)):
        for x in team:
            add("base", x, sign)
            add("mode", (mode, x), sign)
            add("map", (map_name, x), sign)
        for i in range(len(team)):
            for j in range(i + 1, len(team)):
                add("syn", pair(team[i], team[j]), sign)
    for x in a:
        for y in b:
            if x == y:
                continue
            p = pair(x, y)
            add("vs", p, 1.0 if p[0] == x else -1.0)   # c(p0,p1) 기준으로 부호
            rx, ry = ROLE.get(x), ROLE.get(y)
            if rx and ry and rx != ry:                  # 역할 상성 (같은 역할끼리는 0)
                q = pair(rx, ry)
                add("role", q, 1.0 if q[0] == rx else -1.0)
    return list(out.items())


def to_arrays(np, rows_feats):
    k = max((len(f) for f in rows_feats), default=1)
    n = len(rows_feats)
    idx = np.zeros((n, k), dtype=np.int64)
    val = np.zeros((n, k), dtype=np.float64)
    for r, f in enumerate(rows_feats):
        for c, (i, v) in enumerate(f):
            idx[r, c] = i
            val[r, c] = v
    return idx, val


# ---------------------------------------------------------------- 학습

def fit(np, idx, val, y, l2vec, epochs=400, lr=0.05):
    """희소 로지스틱 회귀, Adam 전체배치."""
    d = len(l2vec)
    on = l2vec < 1e9                      # 1e9 = 그 항목은 아예 끈다
    l2 = np.where(on, l2vec, 0.0)
    w = np.zeros(d)
    m = np.zeros(d)
    v = np.zeros(d)
    n = len(y)
    b1, b2, eps = 0.9, 0.999, 1e-8
    for t in range(1, epochs + 1):
        z = (w[idx] * val).sum(1)
        p = 1.0 / (1.0 + np.exp(-z))
        g = np.zeros(d)
        np.add.at(g, idx, ((p - y)[:, None] * val))
        g = g / n + l2 * w / n
        m = b1 * m + (1 - b1) * g
        v = b2 * v + (1 - b2) * g * g
        step = lr * (1.0 - (t - 1) / epochs) + 1e-4   # 학습률을 0 근처까지 줄여서 흔들림 없이 수렴
        w -= step * (m / (1 - b1 ** t)) / (np.sqrt(v / (1 - b2 ** t)) + eps)
        w *= on
    return w


def evaluate(np, w, idx, val, y):
    z = (w[idx] * val).sum(1)
    p = np.clip(1.0 / (1.0 + np.exp(-z)), 1e-6, 1 - 1e-6)
    logloss = float(-(y * np.log(p) + (1 - y) * np.log(1 - p)).mean())
    acc = float(((p > 0.5) == (y > 0.5)).mean())
    conf = p >= 0.6
    conf_n = int((conf | (p <= 0.4)).sum())
    conf_mask = conf | (p <= 0.4)
    conf_acc = float(((p > 0.5) == (y > 0.5))[conf_mask].mean()) if conf_n else None
    return {"logloss": round(logloss, 4), "accuracy": round(acc, 4),
            "confident_share": round(conf_n / len(y), 3),
            "confident_accuracy": None if conf_acc is None else round(conf_acc, 4)}


def build(np, rows, space, create):
    rd = lambda m: (sum(m["ra"]) - sum(m["rb"])) / 3.0
    feats = [features(space, m["mode"], m["map"], m["a"], m["b"], create, rd(m)) for m in rows]
    y = np.array([float(m["w"]) for m in rows])
    return feats, y


def train():
    import numpy as np

    rows = load_matches()
    if len(rows) < 500:
        print(f"경기가 너무 적어요 ({len(rows)}판). 학습 건너뜀.")
        return

    # 1) 시간순 검증 + 규제 세기 자동 탐색
    #    판수가 늘면 약한 규제가 이기고, 적으면 강한 규제(= 단순한 모델)가 이긴다.
    cut = int(len(rows) * 0.85)
    sp = Space()
    tr_f, tr_y = build(np, rows[:cut], sp, True)
    te_f, te_y = build(np, rows[cut:], sp, False)
    tr_a, te_a = to_arrays(np, tr_f), to_arrays(np, te_f)
    groups = np.array(sp.group)

    def l2_vec(lam):
        return np.array([lam[g] for g in sp.group])

    best = None
    # 1단계: 브롤러 강함 세기
    for b in (3, 10, 30, 100):
        lam = {"base": b, "mode": 1e9, "map": 1e9, "vs": 1e9, "syn": 1e9, "role": 1e9, "rank": 1}
        w = fit(np, *tr_a, tr_y, l2_vec(lam), epochs=250)
        met = evaluate(np, w, *te_a, te_y)
        if best is None or met["logloss"] < best[1]["logloss"]:
            best = (lam, met)
    base_metrics = best[1]
    # 2단계: 맵/모드 보정, 3단계: 카운터/시너지 (안 쓰는 게 낫다면 1e9 = 끔)
    # 순서가 중요: 역할 상성(기본값)을 먼저 정하고, 그 위에 개별 보정(vs/syn)의 세기를 고른다
    for keys, grid in ((("mode", "map"), (10, 30, 100, 300, 1000, 1e9)),
                       (("role",), (0.3, 1, 3, 10, 30, 100, 1e9)),
                       (("vs", "syn"), (30, 100, 300, 1000, 3000, 1e9))):
        cur = best
        for k in grid:
            lam = dict(cur[0])
            for key in keys:
                lam[key] = k * (2 if key == "map" else 1)
            w = fit(np, *tr_a, tr_y, l2_vec(lam), epochs=250)
            met = evaluate(np, w, *te_a, te_y)
            if met["logloss"] < best[1]["logloss"]:
                best = (lam, met)
    chosen, val_metrics = best

    # 2) 고른 세기로 전체 데이터 다시 학습
    sp = Space()
    all_f, all_y = build(np, rows, sp, True)
    w = fit(np, *to_arrays(np, all_f), all_y, np.array([chosen[g] for g in sp.group]))

    model = {"base": {}, "mode": {}, "map": {}, "vs": {}, "syn": {}, "role": {}, "rank": {}}
    for (group, key), i in sp.index.items():
        val = round(float(w[i]), 4)
        if abs(val) < 0.002:
            continue
        if group == "base":
            model["base"][key] = val
        elif group in ("mode", "map"):
            model[group].setdefault(key[0], {})[key[1]] = val
        elif group == "vs":
            model["vs"][key[0] + ">" + key[1]] = val
        elif group == "role":
            model["role"][key[0] + ">" + key[1]] = val
        elif group == "rank":
            model["rank"]["per_rank"] = val
        else:
            model["syn"][key[0] + "+" + key[1]] = val

    games = {}
    for m in rows:
        for x in m["a"] + m["b"]:
            games[x] = games.get(x, 0) + 1
    maps = {}
    for m in rows:
        maps.setdefault(m["map"], {"mode": m["mode"], "games": 0})["games"] += 1

    out = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "matches": len(rows),
        "filter": {"min_rank": MIN_RANK, "max_rank": MAX_RANK, "window_days": WINDOW_DAYS},
        "validation": {"model": val_metrics, "brawler_strength_only": base_metrics,
                       "coin_flip_logloss": 0.6931, "test_matches": len(te_y)},
        "l2": {k: (None if v >= 1e9 else v) for k, v in chosen.items()},
        "how_to_use": "logit(A승) = Σ_A score − Σ_B score + Σ_{x∈A,y∈B} (vs + role) + Σ_A syn − Σ_B syn; "
                      "score = base[x]+mode[mode][x]+map[map][x]; vs['X>Y'] = −vs['Y>X'], role['R1>R2'] 도 같은 방식 (roles = 브롤러→역할)",
        "roles": ROLE,
        "maps": maps,
        "games": games,
        **model,
    }
    STORE.mkdir(parents=True, exist_ok=True)
    with open(MODEL_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))

    # 파워 랭킹 페이지용 쌩 전적 (보정값과 나란히 보여 주려고): [판수, 승수]
    raw = {"all": {}, "mode": {}, "map": {}}
    def bump(d, x, won):
        g = d.setdefault(x, [0, 0]); g[0] += 1; g[1] += 1 if won else 0
    for m in rows:
        for team, won in ((m["a"], m["w"] == 1), (m["b"], m["w"] == 0)):
            for x in team:
                bump(raw["all"], x, won)
                bump(raw["mode"].setdefault(m["mode"], {}), x, won)
                bump(raw["map"].setdefault(m["map"], {}), x, won)
    with open(STORE / "raw.json", "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, separators=(",", ":"))
    write_power_history(out)
    print(f"train: matches={len(rows)} l2={chosen} val={val_metrics} base_only={base_metrics}")


def write_power_history(model, keep_hours=30, every_min=55, compare_hours=24, min_games=30):
    """파워 랭킹 순위 기록. 1시간마다 한 장씩 남기고, 24시간 전 기록을 비교 기준(power_prev.json)으로 낸다.
    순위 = 보정 점수(base+모드+맵) 순서. 페이지와 같은 기준(전체 판수 30판 이상)."""
    names = sorted(x for x, g in model["games"].items() if g >= min_games)
    mode_of = {k: v["mode"] for k, v in model["maps"].items()}
    def ranks(mode=None, mp=None):
        sc = {x: model["base"].get(x, 0) + (model["mode"].get(mode, {}).get(x, 0) if mode else 0)
                 + (model["map"].get(mp, {}).get(x, 0) if mp else 0) for x in names}
        order = sorted(names, key=lambda x: -sc[x])
        pos = {x: i + 1 for i, x in enumerate(order)}
        return [pos[x] for x in names]
    now = dt.datetime.now(dt.timezone.utc)
    snap = {"t": now.isoformat(timespec="seconds"), "names": names, "all": ranks(),
            "mode": {m: ranks(m) for m in sorted(set(mode_of.values()))},
            "map": {k: ranks(mode_of[k], k) for k in sorted(mode_of)}}
    path = STORE / "power_hist.json"
    try:
        hist = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        hist = []
    ts = lambda h: dt.datetime.fromisoformat(h["t"])
    hist = [h for h in hist if now - ts(h) <= dt.timedelta(hours=keep_hours)]
    if not hist or now - ts(hist[-1]) >= dt.timedelta(minutes=every_min):
        hist.append(snap)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, separators=(",", ":"))
    # 비교 기준: 24시간 전 이전 것 중 가장 최근, 없으면 가장 오래된 것
    older = [h for h in hist if now - ts(h) >= dt.timedelta(hours=compare_hours)]
    base = older[-1] if older else hist[0]
    with open(STORE / "power_prev.json", "w", encoding="utf-8") as f:
        json.dump(base, f, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------- 추천

class Draft:
    def __init__(self, model):
        self.m = model
        self.mode_of = {k: v["mode"] for k, v in model["maps"].items()}

    def score(self, x, mode, map_name):
        m = self.m
        return (m["base"].get(x, 0.0) + m["mode"].get(mode, {}).get(x, 0.0)
                + m["map"].get(map_name, {}).get(x, 0.0))

    def vs(self, x, y):
        if x == y:
            return 0.0
        p = pair(x, y)
        c = self.m["vs"].get(p[0] + ">" + p[1], 0.0)
        c = c if p[0] == x else -c
        roles = self.m.get("roles", {})
        rx, ry = roles.get(x), roles.get(y)
        if rx and ry and rx != ry:
            q = pair(rx, ry)
            r = self.m.get("role", {}).get(q[0] + ">" + q[1], 0.0)
            c += r if q[0] == rx else -r
        return c

    def syn(self, x, y):
        p = pair(x, y)
        return self.m["syn"].get(p[0] + "+" + p[1], 0.0)

    def win_prob(self, map_name, a, b):
        mode = self.mode_of.get(map_name)
        z = sum(self.score(x, mode, map_name) for x in a)
        z -= sum(self.score(y, mode, map_name) for y in b)
        z += sum(self.vs(x, y) for x in a for y in b)
        z += sum(self.syn(a[i], a[j]) for i in range(len(a)) for j in range(i + 1, len(a)))
        z -= sum(self.syn(b[i], b[j]) for i in range(len(b)) for j in range(i + 1, len(b)))
        return 1.0 / (1.0 + math.exp(-z))

    def pool(self, taken):
        return [x for x, g in self.m["games"].items() if x not in taken and g >= 30]

    def recommend_pick(self, map_name, ally, enemy, bans=(), top=8):
        taken = set(ally) | set(enemy) | set(bans)
        base = self.win_prob(map_name, ally, enemy)
        res = []
        for x in self.pool(taken):
            p = self.win_prob(map_name, ally + [x], enemy)
            # 상대가 다음에 고를 수 있는 최선의 카운터를 한 수 내다본다
            worst = p
            if len(enemy) < 3:
                rest = self.pool(taken | {x})
                worst = min((self.win_prob(map_name, ally + [x], enemy + [y]) for y in rest),
                            default=p)
            res.append({"brawler": x, "win": round(p, 4), "after_enemy_reply": round(worst, 4),
                        "gain": round(p - base, 4)})
        res.sort(key=lambda r: -(0.5 * r["win"] + 0.5 * r["after_enemy_reply"]))
        return res[:top]

    def recommend_ban(self, map_name, ally, enemy, bans=(), top=8):
        """상대가 가져가면 우리 승률을 가장 많이 깎는 브롤러."""
        taken = set(ally) | set(enemy) | set(bans)
        res = []
        for x in self.pool(taken):
            p = self.win_prob(map_name, ally, enemy + [x])
            res.append({"brawler": x, "our_win_if_enemy_takes": round(p, 4)})
        res.sort(key=lambda r: r["our_win_if_enemy_takes"])
        return res[:top]


def recommend(args):
    with open(MODEL_PATH, encoding="utf-8") as f:
        d = Draft(json.load(f))
    split = lambda s: [x.strip().upper() for x in s.split(",") if x.strip()] if s else []
    ally, enemy, bans = split(args.ally), split(args.enemy), split(args.ban)
    print(json.dumps({
        "map": args.map,
        "current_win": round(d.win_prob(args.map, ally, enemy), 4),
        "picks": d.recommend_pick(args.map, ally, enemy, bans),
        "bans": d.recommend_ban(args.map, ally, enemy, bans),
    }, ensure_ascii=False, indent=1))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("train")
    r = sub.add_parser("recommend")
    r.add_argument("--map", required=True)
    r.add_argument("--ally", default="")
    r.add_argument("--enemy", default="")
    r.add_argument("--ban", default="")
    args = ap.parse_args()
    if args.cmd == "train":
        train()
    else:
        recommend(args)


if __name__ == "__main__":
    main()
