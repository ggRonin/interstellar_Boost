// DAC Discover sim games (discover.py): runs the site's own sim module (downloaded into discover_sims/) to
//   op "plan"  — restore the Round from its closed segments, enter the released segment with its seed and
//                choose this segment's inputs with the game's strategy (STRATEGIES) -> {slice, ticks, view};
//   op "claim" — replay the whole Round as the site does before submitting -> {verdict, consistent}.
// Started by discover.py as: node --permission --allow-fs-read=<this file> --allow-fs-read=<discover_sims>
// (the sim modules are the site's code: no network, no writes, no child processes).
// stdin: JSON {op, dir, module, rng, slug, balance (raw text), loadout, closed: [{seed, ticks, slice}],
//              cur: {n, seed}, max_ticks, replay}
import { pathToFileURL } from 'node:url';
import path from 'node:path';

const chunks = [];
for await (const c of process.stdin) chunks.push(c);
const req = JSON.parse(Buffer.concat(chunks).toString('utf8'));
const load = (f) => import(pathToFileURL(path.join(req.dir, f)).href);
const mod = await load(req.module);

if (req.op === 'claim') {
  const out = mod.replay(req.replay);
  process.stdout.write(JSON.stringify({ verdict: out.verdict, consistent: out.consistent }));
  process.exit(0);
}

const rng = await load(req.rng);
const balance = JSON.parse(req.balance);
const sim = mod.createSim(balance, req.loadout || {});
const seedOf = (h) => (h === null || h === undefined ? null : rng.a(rng.i(h)));
const at = (slice, t) => slice.filter((x) => x.tick === t);

let state = sim.init();
req.closed.forEach((g, n) => {
  state = sim.enter(state, n, seedOf(g.seed));
  for (let t = 0; t < g.ticks; t++) state = sim.step(state, at(g.slice, t), n, t);
});
const n = req.cur.n;
state = sim.enter(state, n, seedOf(req.cur.seed));

// ------------------------------------------------------------------ strategies
// Each returns {inputs: [{...input, tick}], view} for the entered segment state.

const rnd = (a, b) => a + Math.floor(Math.random() * (b - a + 1));

// Collapse Bricks. A brick is a qubit: length 1 with probability p1 (= rho[0][0]), else 2; a new brick's p1 is
// uniform in [floor, 1 - floor]. Measure collapses the placed bricks in order; one longer than the space left
// in its socket is scrap. Won when every socket is exactly full; lost when the bricks (hand + budget) run out
// or the segments do. Each measure is chosen by Monte Carlo: every way to put the hand into the sockets is
// played out many times (sampled lengths, sampled future bricks, a heuristic for the later measures) and the
// placement with the best chance to finish the blueprint (then the least scrap) is taken.

function bricksHeuristic(space, hand) {
  // hand: [p1]; returns [[handIndex, socket]]. Likely-long bricks go to even spaces, likely-short to odd ones;
  // a socket keeps 2 reserved per brick so nothing can be scrap; a 1-space socket gets the most likely short
  // brick when nothing safe is left.
  const caps = [...space];
  const order = hand.map((p, i) => [p, i]).sort((a, b) => a[0] - b[0]);
  const plan = [];
  const rest = [];
  for (const [p, i] of order) {
    let best = -1, bestScore = -1e9;
    caps.forEach((c, s) => {
      if (c < 2) return;
      const fit = (c % 2 === 0 ? 1 - p : p) + c * 0.01;
      if (fit > bestScore) { bestScore = fit; best = s; }
    });
    if (best >= 0) { plan.push([i, best]); caps[best] -= 2; } else rest.push([p, i]);
  }
  rest.sort((a, b) => b[0] - a[0]);
  for (let s = 0; s < caps.length && rest.length; s++) {
    if (caps[s] === 1 && space[s] === 1 && (plan.length === 0 || rest[0][0] >= 0.75)) plan.push([rest.shift()[1], s]);
  }
  if (plan.length === 0 && hand.length) {
    const s = space.findIndex((c) => c > 0);
    if (s >= 0) plan.push([order[order.length - 1][1], s]);
  }
  return plan;
}

function bricksRollout(space, hand, left, segs, floor, handSize, rand) {
  // -> [won, scrap] for the rest of the game under the heuristic
  space = [...space]; hand = [...hand];
  let scrap = 0;
  for (; segs > 0; segs--) {
    if (space.every((c) => c === 0)) return [true, scrap];
    if (hand.length === 0) return [false, scrap];
    const plan = bricksHeuristic(space, hand);
    const used = new Set();
    for (const [i, s] of plan) {
      const len = rand() < hand[i] ? 1 : 2;
      if (len <= space[s]) space[s] -= len; else scrap += 1;
      used.add(i);
    }
    hand = hand.filter((_, i) => !used.has(i));
    if (space.every((c) => c === 0)) return [true, scrap];
    while (hand.length < handSize && left > 0) { hand.push(floor + (1 - 2 * floor) * rand()); left -= 1; }
  }
  return [space.every((c) => c === 0), scrap];
}

function mulberry(seed) {
  let a = seed >>> 0;
  return () => { a = (a + 0x6D2B79F5) | 0; let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
}

function collapseBricks(st, bal, n) {
  const p1 = (b) => { const r = Array.isArray(b.rho) ? b.rho : (b.rho.m || b.rho); return r[0].re ?? r[0]; };
  const view = { space: st.space, hand: st.hand.map((b) => [b.id, +p1(b).toFixed(3)]), scrap: st.scrap,
                 drawn: st.drawn, over: st.over, won: st.won };
  if (st.closing || st.over) return { inputs: [], view };
  const budget = bal.blueprints[st.loadout.blueprint].budget;
  const floor = bal.probability_floor_bp / 10000;
  const hand = st.hand.map(p1);
  const left = budget - st.drawn;
  const segsLeft = bal.segments - 1 - n;          // measures still possible after this one
  const handSize = st.loadout.handSize;
  // candidate placements: each hand brick to "keep" or to a socket with space
  const open = st.space.map((c, s) => [c, s]).filter(([c]) => c > 0).map(([, s]) => s);
  let cands = [[]];
  for (let i = 0; i < hand.length; i++) {
    const next = [];
    for (const c of cands) { next.push(c); for (const s of open) next.push([...c, [i, s]]); }
    cands = next;
  }
  cands = cands.filter((c) => c.length > 0 && open.every((s) => {
    const k = c.filter(([, x]) => x === s).length; return k <= Math.max(1, Math.floor(st.space[s] / 1)); }));
  const runs = Math.max(60, Math.min(400, Math.floor(120000 / Math.max(1, cands.length))));
  let best = null, bestScore = -1;
  for (const c of cands) {
    const rand = mulberry(12345);                  // common random numbers: candidates see the same luck
    let wins = 0, scraps = 0;
    for (let k = 0; k < runs; k++) {
      const space = [...st.space];
      let scrap = 0;
      for (const [i, s] of c) {
        const len = rand() < hand[i] ? 1 : 2;
        if (len <= space[s]) space[s] -= len; else scrap += 1;
      }
      const used = new Set(c.map(([i]) => i));
      const h = hand.filter((_, i) => !used.has(i));
      let l = left;
      while (h.length < handSize && l > 0) { h.push(floor + (1 - 2 * floor) * rand()); l -= 1; }
      const [w, sc] = space.every((x) => x === 0) ? [true, 0] : bricksRollout(space, h, l, segsLeft, floor, handSize, rand);
      wins += w ? 1 : 0; scraps += scrap + sc;
    }
    const score = wins / runs - 0.001 * scraps / runs;
    if (score > bestScore) { bestScore = score; best = c; }
  }
  const plan = best.map(([i, s]) => [st.hand[i].id, s]);
  view.win_chance = +bestScore.toFixed(3);
  const inputs = [];
  let t = rnd(15, 40);
  for (const [id, socket] of plan) { inputs.push({ place: id, socket, tick: t }); t += rnd(8, 25); }
  inputs.push({ measure: true, tick: t + rnd(5, 20) });
  view.plan = plan;
  return { inputs, view };
}

function cryoKeeper(st, bal) {
  // Logical qubits (3 physical each) lose fidelity to drift and to noise events; the segment's noise schedule
  // is known once it is entered. Correct (one qubit, then a cooldown) is chosen at every ready step by trying
  // each option and playing the rest of the segment out in the sim (the sim is exact given the inputs).
  const per = bal.steps_per_segment;
  const err = (c) => { let t = 0; for (let k = 0; k < c.length; k++)
    if ((k & 1) + ((k >> 1) & 1) + ((k >> 2) & 1) >= 2) t += c[k].re * c[k].re + c[k].im * c[k].im; return t; };
  const worst = (s) => Math.max(...s.codes.map(err));
  const ready = (s, d) => n * per + d >= s.readyAt;
  const greedy = (s) => s.codes.map((c, i) => [err(c), i]).sort((a, b) => b[0] - a[0])[0][1];
  const inp = (c, d) => (c === null ? [] : [{ correct: c, tick: d }]);
  const rollout = (s, d0, first) => {
    let cur = s;
    for (let d = d0; d < per; d++) {
      const c = d === d0 ? first : (ready(cur, d) ? greedy(cur) : null);
      cur = sim.step(cur, ready(cur, d) ? inp(c, d) : [], n, d);
      if (cur.over && !cur.won) return -1000 + d;
      if (cur.over) break;
    }
    return -worst(cur);
  };
  const view = { codes: st.codes.length, worst: +worst(st).toFixed(3), over: st.over, won: st.won };
  if (st.over) return { inputs: [], view };
  const inputs = [];
  let cur = st;
  for (let d = 0; d < per; d++) {
    let choice = null;
    if (ready(cur, d)) {
      let best = rollout(cur, d, null);
      for (let i = 0; i < cur.codes.length; i++) {
        const v = rollout(cur, d, i);
        if (v > best + 1e-9) { best = v; choice = i; }
      }
    }
    inputs.push(...inp(choice, d));
    cur = sim.step(cur, inp(choice, d), n, d);
    if (cur.over) break;
  }
  view.end_worst = +worst(cur).toFixed(3);
  view.corrections = inputs.length;
  return { inputs, view };
}

function twinPins(st, bal) {
  // CHSH: a round is won when a XOR b == x AND y. Classic best (always answer 0) wins 75%; the twin plan
  // with Tsirelson's angles (A 0°/45°, B 22.5°/-22.5°) wins (1 + V·cos45°)/2 ≈ 83-85%. Twin plans unlock
  // after classic matches, so those are played classic.
  const won = st.rounds.filter((r) => (r.a ^ r.b) === (r.x & r.y)).length;
  const view = { twin: !!st.loadout.twinUnlocked, plan: st.plan, over: st.over, rounds: st.rounds.length, won };
  if (n !== 0 || st.plan !== null || st.over) return { inputs: [], view };
  const lock = st.loadout.twinUnlocked
    ? { mode: 'twin', a: [0, 45000], b: [22500, -22500] }
    : { mode: 'classic', a: [0, 0], b: [0, 0] };
  return { inputs: [{ lock, tick: rnd(40, 160) }], view };
}

function contractVault(st, bal) {
  // Put the blocks in the safe order (check, then update, then interact), switch on the guard that is off by
  // default, deploy. Segment 1 only runs the attacker.
  const view = { level: st.level, order: st.order, on: st.on, safe: st.result ? st.result.safe : null };
  if (n !== 0 || st.closing || st.level === null) return { inputs: [], view };
  const level = bal.levels[st.level - 1];
  const want = level.audit_order;
  const rank = (b) => { const k = want.indexOf(b); return k < 0 ? want.length : k; };   // a SPARE block goes last
  const order = [...st.order];
  const inputs = [];
  let t = rnd(40, 90);
  for (let a = 0; a < order.length; a++) {
    for (let k = order.length - 1; k > a; k--) {
      if (rank(order[k]) < rank(order[k - 1])) {
        inputs.push({ move: k, by: -1, tick: t });
        [order[k - 1], order[k]] = [order[k], order[k - 1]];
        t += rnd(8, 20);
      }
    }
  }
  for (const b of want) if (st.on[b] !== true) { inputs.push({ toggle: b, tick: t }); t += rnd(8, 20); }
  inputs.push({ deploy: true, tick: t + rnd(10, 40) });
  view.plan = order;
  return { inputs, view };
}

function mempoolRush(st, bal) {
  // Knapsack: the subset with the most fees within the gas limit (then the fullest block, then one with a late
  // transaction). Segment 0 picks the best of the opening transactions, segment 1 corrects it and seals.
  const limit = st.loadout.gasLimit;
  let best = null;
  for (let m = 0; m < 1 << st.txs.length; m++) {
    let gas = 0, fee = 0, late = 0;
    st.txs.forEach((x, i) => { if (m >> i & 1) { gas += x.gas; fee += x.fee; late += x.late ? 1 : 0; } });
    if (gas > limit) continue;
    const key = fee * 1e6 + gas * 1e3 + late;
    if (!best || key > best.key) best = { key, m, gas, fee };
  }
  const view = { txs: st.txs.length, gas: best.gas, fee: best.fee, limit, sealed: st.sealed };
  if (st.sealed) return { inputs: [], view };
  const inputs = [];
  let t = rnd(12, 22);
  // unpick first: the block never goes over the limit on the way
  for (const want of [false, true]) st.txs.forEach((x, i) => {
    if (x.picked !== want && !!(best.m >> i & 1) === want) { inputs.push({ toggle: x.id, tick: t }); t += rnd(4, 8); }
  });
  if (n === 1) inputs.push({ seal: true, tick: t + rnd(8, 20) });
  return { inputs, view };
}

function byteAngler(st, bal) {
  // The marker's swing is known: pull near the middle of the green zone, once per crossing, until the creature is
  // landed; then pay the next cast (a Round action that ends the segment) or end the trip.
  const c = st.casts[st.casts.length - 1];
  const view = { casts: st.casts.map((x) => `${x.tier}-${x.shape}:${x.result}`), over: st.over };
  if (st.closing || st.over || !c) return { inputs: [], view };
  const off = (t) => {                     // distance from the centre, in the sim's own integers
    const i = (c.phase + (t - c.bite_tick) * bal.tick_ms * c.speed) % 1e6;
    return 2 * Math.abs(1e6 - Math.abs(2 * i - 1e6) - c.centre * 1000);
  };
  const inside = (t) => off(t) <= c.zone * 1000;
  const inputs = [];
  let t = c.bite_tick + rnd(8, 16);        // seeing the bite
  while (inside(t)) t++;                   // a whole crossing each time, not the one already half over
  for (let hit = 0; hit < bal.reel.hits_needed; hit++) {
    while (!inside(t)) t++;
    let b = t;
    for (; inside(t); t++) if (off(t) < off(b)) b = t;
    inputs.push({ pull: true, tick: b });
  }
  const last = inputs[inputs.length - 1].tick;
  if (n >= bal.max_casts_per_trip - 1) return { inputs, view };      // the last cast ends the trip itself
  const paid = (req.acts || []).find((a) => a.action_id === 'entry');
  const at = last + rnd(16, 40);
  if (paid) {                              // paid before a break: the same action, at the tick the server has
    const tick = Number.isInteger(paid.tick) ? paid.tick : at;
    return { inputs: [...inputs.filter((x) => x.tick <= tick), { tick, action_id: 'entry', n: paid.n }], view };
  }
  if (req.units_left > 0) return { inputs, act: { action_id: 'entry', tick: at }, view };
  return { inputs: [...inputs, { end: true, tick: at }], view };
}

function nonceDice(st, bal) {
  // Every die is a hash nobody can predict: the only lever is to throw as many as the cup takes each turn.
  // A die is paid from the dice left today by an "entry" Round action, one per die, before the throw.
  const view = { mode: st.mode, turns: st.turns.length, winner: st.winner, paid: st.paid, thrown: st.thrown };
  if (st.closing || st.over) return { inputs: [], view };
  const inputs = [], acts = [];
  let t = rnd(15, 30);
  if (n === 0 && st.turns.length === 0 && st.thrown === 0 && st.pending === null && req.mode) {
    inputs.push({ mode: req.mode, tick: t }); t += rnd(5, 10);
  }
  const before = (req.acts || []).filter((a) => a.action_id === 'entry');   // paid before a break, not logged yet
  for (const a of before) { inputs.push({ tick: a.tick, action_id: 'entry', n: a.n }); t = Math.max(t, a.tick + 3); }
  let have = st.paid - st.thrown + before.length;
  const want = Math.min(st.loadout.cup, have + Math.max(0, req.units_left || 0));
  for (; have < want; have++) { acts.push({ action_id: 'entry', tick: t }); t += rnd(3, 8); }
  inputs.push(have > 0 ? { throw: have, tick: t + rnd(5, 15) } : { end: true, tick: t + rnd(5, 15) });
  view.throw = have;
  return { inputs, acts, view };
}

function teleportRelay(st, bal, n) {
  // Segment n: B corrects teleport n-1 by the bits it received (known once the segment's seed is out), then A
  // sends teleport n. A checked send (2 QE) catches a single flipped bit on the bus; a fast send lets 15% per bit
  // through. Mode "daredevil" (the "fast sends only" achievement): fast sends while the mission can still be
  // perfect, checked ones once it cannot. The correction table is never opened ("No table").
  const PAULI = { '00': 'I', '01': 'X', '10': 'Z', '11': 'ZX' };
  const W = ['I', 'X', 'Z', 'ZX'];
  const T = st.teleports;
  const fid = (x, c) => (x.fidelities ? x.fidelities[W.indexOf(c)] : null);
  const view = { fidelity: T.map((x) => (x.fidelity === null ? null : Math.round(x.fidelity * 1000) / 10)),
    sends: T.map((x) => x.sent), over: st.over };
  if (st.over) return { inputs: [], view };
  const inputs = [];
  let t = rnd(15, 30);
  const prev = n >= 1 ? T[n - 1] : null;
  let prevFid = prev ? prev.fidelity : null;
  if (prev && prev.correction === null && prev.bits_received) {
    const c = PAULI[`${prev.bits_received[0]}${prev.bits_received[1]}`];
    inputs.push({ correct: c, tick: t });
    prevFid = fid(prev, c);
    view.fidelity[n - 1] = prevFid === null ? null : Math.round(prevFid * 1000) / 10;
    t += rnd(10, 20);
  }
  const cur = T[n];
  if (n >= bal.teleports || !cur || cur.sent !== null) return { inputs, view };
  const before = (req.acts || []).find((a) => a.action_id === 'checked-send');   // paid before a break
  if (before) {
    const tick = Number.isInteger(before.tick) ? before.tick : t;
    return { inputs: [...inputs.filter((x) => x.tick <= tick), { tick, action_id: 'checked-send', n: before.n }], view };
  }
  const perfect = bal.perfect_fidelity_bp / 1e4;
  const stillPerfect = T.slice(0, n).every((x, i) => x.sent === 'fast' && (i === n - 1 ? prevFid : x.fidelity) > perfect);
  t += rnd(5, 15);
  if (req.mode === 'daredevil' && stillPerfect) return { inputs: [...inputs, { send: true, tick: t }], view };
  return { inputs, act: { action_id: 'checked-send', tick: t }, view };
}

const STRATEGIES = { 'teleport-relay': teleportRelay, 'nonce-dice': nonceDice, 'mempool-rush': mempoolRush, 'byte-angler': byteAngler, 'collapse-bricks': collapseBricks, 'cryo-keeper': cryoKeeper, 'twin-pins': twinPins,
  'contract-vault': contractVault };

const strategy = STRATEGIES[req.slug];
if (!strategy) throw new Error(`no strategy for ${req.slug}`);
const { inputs, view, act, acts: paidActs } = strategy(state, balance, n);
const acts = paidActs || (act ? [act] : []);
let ticks = req.max_ticks;
let s = state;
const played = [...inputs, ...acts.map((a, i) => ({ ...a, n: 1000 + i }))]   // paid actions: real n from the server
  .sort((a, b) => a.tick - b.tick);
for (let t = 0; t < req.max_ticks; t++) {
  s = sim.step(s, at(played, t), n, t);
  if (sim.ends(s, n, t + 1)) { ticks = t + 1; break; }
}
process.stdout.write(JSON.stringify({ slice: inputs.filter((x) => x.tick < ticks), ticks, view, acts }));
