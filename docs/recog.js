/* recog.js — 경쟁전 밴픽 화면 인식 (v1, 2576x1189 화면 기준 좌표)
 *
 *  const rg = new Recognizer(); await rg.init(brawlerIds);   // {"COLT":16000001, ...}
 *  const st = rg.analyze(imageBitmap, {cropW, cropH, screenH});
 *    -> { draft, ally:[slot], enemy:[slot], bans:[{name,score,sure,cands}] }
 *       slot = { state:'empty'|'hover'|'locked', name, sure, cands }
 *  rg.learn(kind, index, name)   // 사용자가 고친 결과를 템플릿으로 기억 (localStorage)
 *
 * 매칭: Brawlify 그림(초상화/이모지)과 색 분포 + 위치 상관을 섞어서 점수.
 *       사용자가 한 번 고쳐 준 브롤러는 게임 화면 그대로의 템플릿으로 거의 확실히 맞춘다.
 */
(function (global) {
  "use strict";

  const BASE_H = 1189;
  const LAYOUT = {
    ally: [
      { face: [100, 145, 330, 355], ban: [785, 188, 872, 268], check: [845, 282, 925, 348] },
      { face: [105, 370, 340, 578], ban: [782, 398, 862, 478], check: [830, 508, 910, 572] },
      { face: [100, 595, 340, 803], ban: [752, 622, 835, 705], check: [820, 735, 900, 800] },
    ],
    enemy: [
      { face: [188, 908, 358, 1072], ban: [232, 1062, 312, 1140], check: [318, 1030, 370, 1078] },
      { face: [410, 908, 580, 1072], ban: [452, 1062, 532, 1140], check: [540, 1030, 592, 1078] },
      { face: [632, 908, 802, 1072], ban: [676, 1062, 756, 1140], check: [762, 1030, 814, 1078] },
    ],
    enemyPanel: [20, 830, 170, 1180],
    banner: [1075, 12, 1460, 122],
  };

  const N = 24, HB = 4, HN = 32;
  const ICON = id => `https://cdn.brawlify.com/brawlers/borderless/${id}.png`;
  const EMOJI = id => `https://cdn.brawlify.com/brawlers/emoji/${id}.png`;
  const LS_KEY = "draft:learned:v1";
  const LS_MAPS = "draft:maps:v1";
  const BW = 64, BH = 18;   // 맵 배너 비교 해상도

  function canvas(w, h) {
    if (typeof OffscreenCanvas !== "undefined") return new OffscreenCanvas(w, h);
    const c = document.createElement("canvas"); c.width = w; c.height = h; return c;
  }
  function px(src, sx, sy, sw, sh, n = N) {
    const c = canvas(n, n), x = c.getContext("2d", { willReadFrequently: true });
    x.drawImage(src, sx, sy, sw, sh, 0, 0, n, n);
    return x.getImageData(0, 0, n, n).data;
  }
  function makeMask(fn, n = N) {
    const m = new Float32Array(n * n);
    for (let y = 0; y < n; y++) for (let x = 0; x < n; x++) m[y * n + x] = fn((x + .5) / n, (y + .5) / n) ? 1 : 0;
    return m;
  }
  // 겹치는 표시(번호·체크, 금지 표시, 배지)를 빼는 영역
  const KEEP = {
    enemy: (u, v) => !(u > 0.70 && v > 0.68) && v < 0.92,
    ally: (u, v) => !(u < 0.33 && v < 0.38),
    ban: (u, v) => !(u > 0.52 && v > 0.52),
  };
  const MASK = { enemy: makeMask(KEEP.enemy), ally: makeMask(KEEP.ally), ban: makeMask(KEEP.ban) };

  // 참조 창(window)을 평균 뺀 형태로 준비 → 정규화 상관
  function prep(d, m, useAlpha) {
    const n = N * N, w = new Float32Array(n);
    let s = 0; const mu = [0, 0, 0];
    for (let i = 0; i < n; i++) {
      let wi = m[i]; if (useAlpha) wi *= d[i * 4 + 3] / 255;
      w[i] = wi; s += wi; for (let c = 0; c < 3; c++) mu[c] += d[i * 4 + c] * wi;
    }
    if (s < n * 0.15) return null;
    for (let c = 0; c < 3; c++) mu[c] /= s;
    const z = new Float32Array(n * 3); let ss = 0;
    for (let i = 0; i < n; i++) for (let c = 0; c < 3; c++) {
      const v = (d[i * 4 + c] - mu[c]) * w[i]; z[i * 3 + c] = v; if (w[i]) ss += v * v / w[i];
    }
    return { w, z, s, norm: Math.sqrt(ss) };
  }
  function corr(a, R) {
    const n = N * N; const mu = [0, 0, 0];
    for (let i = 0; i < n; i++) { const wi = R.w[i]; if (!wi) continue; for (let c = 0; c < 3; c++) mu[c] += a[i * 4 + c] * wi; }
    for (let c = 0; c < 3; c++) mu[c] /= R.s;
    let num = 0, da = 0;
    for (let i = 0; i < n; i++) {
      const wi = R.w[i]; if (!wi) continue;
      for (let c = 0; c < 3; c++) { const p = a[i * 4 + c] - mu[c]; num += p * R.z[i * 3 + c]; da += p * p * wi; }
    }
    return num / Math.sqrt(da * R.norm * R.norm + 1e-9);
  }
  function hist(d, keep, alpha) {
    const h = new Float32Array(HB * HB * HB); let s = 0; const n = d.length / 4;
    for (let i = 0; i < n; i++) {
      let wi = keep ? keep[i] : 1; if (alpha) wi *= d[i * 4 + 3] > 128 ? 1 : 0; if (!wi) continue;
      const k = (((d[i * 4] * HB) >> 8) * HB + ((d[i * 4 + 1] * HB) >> 8)) * HB + ((d[i * 4 + 2] * HB) >> 8);
      h[k] += wi; s += wi;
    }
    if (s) for (let k = 0; k < h.length; k++) h[k] /= s;
    return h;
  }
  function inter(a, b) { let s = 0; for (let k = 0; k < a.length; k++) s += Math.min(a[k], b[k]); return s; }
  function meanRGB(d) { const m = [0, 0, 0], n = d.length / 4; for (let i = 0; i < n; i++) for (let c = 0; c < 3; c++) m[c] += d[i * 4 + c]; return m.map(v => v / n); }
  function frac(d, test) { let k = 0; const n = d.length / 4; for (let i = 0; i < n; i++) if (test(d[i * 4], d[i * 4 + 1], d[i * 4 + 2])) k++; return k / n; }
  const isBg = (R, G, B) => (B > 150 && R < 70 && G < 120) || (R > 60 && G < 40 && B < 40);
  const isGreen = (R, G, B) => G > 160 && R < 150 && B < 120;
  const isSil = (R, G, B) => B > 150 && R < 80 && G < 130;

  // 밴 아이콘은 우리 쪽(파랑)/상대 쪽(빨강) 배경이 달라서 배경을 회색으로 지운 뒤 비교
  function neutral(d) {
    const o = new Uint8ClampedArray(d);
    for (let i = 0; i < o.length; i += 4) if (isBg(o[i], o[i + 1], o[i + 2])) { o[i] = o[i + 1] = o[i + 2] = 128; }
    return o;
  }
  function pxWH(src, sx, sy, sw, sh, w, h) {
    const c = canvas(w, h), x = c.getContext("2d", { willReadFrequently: true });
    x.drawImage(src, sx, sy, sw, sh, 0, 0, w, h);
    const d = x.getImageData(0, 0, w, h).data, g = new Uint8ClampedArray(w * h);
    for (let i = 0; i < w * h; i++) g[i] = (d[i * 4] * 3 + d[i * 4 + 1] * 5 + d[i * 4 + 2] * 2) / 10;
    return g;
  }
  function corrGray(a, b) {
    const n = a.length; let ma = 0, mb = 0; for (let i = 0; i < n; i++) { ma += a[i]; mb += b[i]; } ma /= n; mb /= n;
    let num = 0, da = 0, db = 0; for (let i = 0; i < n; i++) { const p = a[i] - ma, q = b[i] - mb; num += p * q; da += p * p; db += q * q; }
    return num / Math.sqrt(da * db + 1e-9);
  }
  function toB64(u8) { let s = ""; for (let i = 0; i < u8.length; i++) s += String.fromCharCode(u8[i]); return btoa(s); }
  function fromB64(b) { const s = atob(b), u = new Uint8ClampedArray(s.length); for (let i = 0; i < s.length; i++) u[i] = s.charCodeAt(i); return u; }
  function rgbOnly(d) { const n = d.length / 4, o = new Uint8ClampedArray(n * 3); for (let i = 0; i < n; i++) for (let c = 0; c < 3; c++) o[i * 3 + c] = d[i * 4 + c]; return o; }
  function rgba(u3) { const n = u3.length / 3, o = new Uint8ClampedArray(n * 4); for (let i = 0; i < n; i++) { for (let c = 0; c < 3; c++) o[i * 4 + c] = u3[i * 3 + c]; o[i * 4 + 3] = 255; } return o; }

  function loadImg(u) {
    return new Promise(res => { const i = new Image(); i.crossOrigin = "anonymous"; i.onload = () => res(i); i.onerror = () => res(null); i.src = u; });
  }

  class Recognizer {
    constructor() {
      this.ref = {}; this.hist = { face: {}, ban: {} }; this.win = { enemy: {}, ally: {}, ban: {} };
      this.ready = false; this.cache = new Map(); this.last = { ally: [], enemy: [], ban: [] };
      try { this.learned = JSON.parse(localStorage.getItem(LS_KEY) || "{}"); } catch (e) { this.learned = {}; }
      try { this.maps = JSON.parse(localStorage.getItem(LS_MAPS) || "{}"); } catch (e) { this.maps = {}; }
      this.lastBanner = null;
      this.learnedPrep = {};
    }

    async init(ids) {
      if (this.ready || this._init) return this._init;
      this._init = (async () => {
        const entries = Object.entries(ids);
        await Promise.all(entries.map(async ([name, id]) => {
          const [b, e] = await Promise.all([loadImg(ICON(id)), loadImg(EMOJI(id))]);
          if (!b || !e) return;
          this.ref[name] = { b, e };
          this.hist.face[name] = hist(px(b, b.naturalWidth * .1, b.naturalHeight * .1, b.naturalWidth * .8, b.naturalHeight * .8, HN), null, false);
          this.hist.ban[name] = hist(px(e, 0, 0, e.naturalWidth, e.naturalHeight, HN), null, true);
        }));
        this.ready = true;
      })();
      return this._init;
    }

    // 참조 창은 필요할 때만 만든다 (메모리 절약)
    windows(kind, name) {
      const c = this.win[kind]; if (c[name]) return c[name];
      const r = this.ref[name], out = [];
      if (kind === "ban") {
        const e = r.e, ew = e.naturalWidth, eh = e.naturalHeight;
        for (const s of [1, 1.12, 1.25, 1.4, 1.6]) for (const ox of [.35, .5, .65]) for (const oy of [0, .3, .6]) {
          const side = Math.max(ew, eh) * s; const R = prep(px(e, (ew - side) * ox, (eh - side) * oy, side, side), MASK.ban, true); if (R) out.push(R);
        }
      } else if (kind === "enemy") {
        const b = r.b, bw = b.naturalWidth, bh = b.naturalHeight;
        for (const s of [1, .92, .84, .76, .68]) for (const ox of [0, .5, 1]) for (const oy of [0, .5, 1]) {
          if (s === 1 && (ox !== .5 || oy !== .5)) continue;
          const R = prep(px(b, (bw - bw * s) * ox, (bh - bh * s) * oy, bw * s, bh * s), MASK.enemy, false); if (R) out.push(R);
        }
      } else {
        const b = r.b, bw = b.naturalWidth, bh = b.naturalHeight;
        for (const s of [.95, .85, .75, .65, .55]) for (const ox of [0, .25, .5, .75, 1]) for (const oy of [0, .5, 1]) {
          const ww = bw * s, hh = Math.min(bh, ww * 0.92);
          const R = prep(px(b, (bw - ww) * ox, (bh - hh) * oy, ww, hh), MASK.ally, false); if (R) out.push(R);
        }
      }
      c[name] = out; return out;
    }

    learnedFor(kind) {
      if (this.learnedPrep[kind]) return this.learnedPrep[kind];
      const L = [], src = this.learned[kind] || {};
      for (const [name, list] of Object.entries(src)) for (const b64 of list) {
        const R = prep(rgba(fromB64(b64)), MASK[kind], false); if (R) L.push([name, R]);
      }
      return (this.learnedPrep[kind] = L);
    }

    learn(kind, index, name) {
      const d = this.last[kind] && this.last[kind][index]; if (!d || !name) return false;
      const k = (this.learned[kind] ||= {}); const list = (k[name] ||= []);
      list.unshift(toB64(rgbOnly(d))); if (list.length > 3) list.length = 3;
      try { localStorage.setItem(LS_KEY, JSON.stringify(this.learned)); } catch (e) {}
      this.learnedPrep[kind] = null; this.cache.clear();
      return true;
    }

    // 맵 배너 그림으로 맵 맞히기 (사용자가 한 번 고른 맵을 기억)
    matchMap() {
      if (!this.lastBanner) return null;
      let best = null;
      for (const [name, list] of Object.entries(this.maps)) for (const b64 of list) {
        const v = corrGray(this.lastBanner, fromB64(b64)); if (!best || v > best[1]) best = [name, v];
      }
      return best && best[1] > 0.9 ? best[0] : null;
    }
    learnMap(name) {
      if (!this.lastBanner || !name) return false;
      const list = (this.maps[name] ||= []);
      list.unshift(toB64(this.lastBanner)); if (list.length > 3) list.length = 3;
      try { localStorage.setItem(LS_MAPS, JSON.stringify(this.maps)); } catch (e) {}
      return true;
    }

    learnedCount() { let n = 0; for (const k of Object.values(this.learned)) for (const l of Object.values(k)) n += l.length; return n; }

    classify(src, box, kind, slotKey) {
      let a = px(src, box[0], box[1], box[2] - box[0], box[3] - box[1]);
      if (kind === "ban") a = neutral(a);
      this.last[kind][slotKey] = a;
      // 같은 그림이면 지난 결과 재사용
      const sig = kind + ":" + Array.from(px(src, box[0], box[1], box[2] - box[0], box[3] - box[1], 6)).filter((_, i) => i % 4 !== 3).map(v => v >> 5).join("");
      if (this.cache.has(sig)) return this.cache.get(sig);

      // 1) 사용자가 가르쳐 준 템플릿 (게임 그림 그대로)
      let bestL = null;
      for (const [name, R] of this.learnedFor(kind)) { const v = corr(a, R); if (!bestL || v > bestL[1]) bestL = [name, v]; }
      if (bestL && bestL[1] > (kind === "ban" ? 0.86 : 0.9)) {
        const r = { name: bestL[0], score: +bestL[1].toFixed(3), sure: true, learned: true, cands: [bestL[0]] };
        this.cache.set(sig, r); return r;
      }

      // 2) 색 분포로 후보 좁히기 → 위치 상관으로 정밀 비교
      const d = px(src, box[0], box[1], box[2] - box[0], box[3] - box[1], HN);
      const keep = new Float32Array(HN * HN);
      for (let y = 0; y < HN; y++) for (let x = 0; x < HN; x++) {
        const i = y * HN + x; let ok = KEEP[kind]((x + .5) / HN, (y + .5) / HN);
        if (kind === "ban" && isBg(d[i * 4], d[i * 4 + 1], d[i * 4 + 2])) ok = false;
        keep[i] = ok ? 1 : 0;
      }
      const h = hist(d, keep, false), H = kind === "ban" ? this.hist.ban : this.hist.face;
      const pre = Object.keys(H).map(n => [n, inter(h, H[n])]).sort((p, q) => q[1] - p[1]).slice(0, 14);
      const scored = pre.map(([n, hi]) => {
        let c = -1; for (const R of this.windows(kind, n)) { const v = corr(a, R); if (v > c) c = v; }
        return [n, c + 1.5 * hi];
      }).sort((p, q) => q[1] - p[1]);
      const margin = scored[0][1] - (scored[1] ? scored[1][1] : 0);
      const r = { name: scored[0][0], score: +scored[0][1].toFixed(3), sure: margin > 0.12, cands: scored.slice(0, 4).map(x => x[0]), alt: scored.slice(0, 4) };
      this.cache.set(sig, r);
      if (this.cache.size > 400) this.cache.clear();
      return r;
    }

    analyze(src, info = {}) {
      const cropW = info.cropW || src.width, screenH = info.screenH || BASE_H;
      const f = screenH / BASE_H, k = src.width / cropW;
      const B = b => [b[0] * f * k, b[1] * f * k, b[2] * f * k, b[3] * f * k];
      const grab = (b, n = 16) => { const q = B(b); return px(src, q[0], q[1], q[2] - q[0], q[3] - q[1], n); };

      const bb = B(LAYOUT.banner);
      this.lastBanner = pxWH(src, bb[0], bb[1], bb[2] - bb[0], bb[3] - bb[1], BW, BH);
      const panel = meanRGB(grab(LAYOUT.enemyPanel));
      const draft = panel[0] > 75 && panel[1] < 30 && panel[2] < 30;
      const out = { draft, ally: [], enemy: [], bans: [] };
      if (!draft || !this.ready) return out;

      for (const side of ["ally", "enemy"]) {
        LAYOUT[side].forEach((s, i) => {
          const g = grab(s.face), m = meanRGB(g);
          // 우리 팀 빈칸 = 파란 실루엣(+ '다음' 말풍선·배지), 상대 빈칸 = 어두운 빨강
          const empty = side === "ally" ? frac(g, isSil) > 0.33 : (m[1] < 22 && m[2] < 28);
          const locked = frac(grab(s.check), isGreen) > 0.06;
          if (empty) { out[side].push({ state: "empty" }); this.last[side][i] = null; return; }
          const r = this.classify(src, B(s.face), side, i);
          out[side].push({ state: locked ? "locked" : "hover", ...r });
        });
      }
      const banBoxes = [...LAYOUT.ally.map(s => s.ban), ...LAYOUT.enemy.map(s => s.ban)];
      banBoxes.forEach((b, i) => {
        if (frac(grab(b), isBg) > 0.7) { this.last.ban[i] = null; return; }
        out.bans.push({ slot: i, ...this.classify(src, B(b), "ban", i) });
      });

      // 같은 브롤러가 두 칸에 나오면 점수 낮은 쪽을 다음 후보로
      const fix = (list) => {
        const used = new Map();
        list.filter(x => x && x.name).sort((p, q) => q.score - p.score).forEach(x => {
          let n = x.name;
          if (used.has(n) && x.cands) { const alt = x.cands.find(c => !used.has(c)); if (alt) { x.name = alt; x.sure = false; n = alt; } }
          used.set(n, true);
        });
      };
      fix([...out.ally, ...out.enemy].filter(x => x.state === "locked"));
      // 밴은 두 팀이 같은 브롤러를 밴할 수 있어서 중복을 허용한다
      return out;
    }
  }

  Recognizer.LAYOUT = LAYOUT;
  global.Recognizer = Recognizer;
})(typeof window !== "undefined" ? window : self);
