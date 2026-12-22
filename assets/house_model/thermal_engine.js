"use strict";
// The hourly step of src/energy/house_thermal/simulate.py, with thermostats added.
// tests/energy/house_thermal runs both on the same house and compares them.

function invert(matrix) {
  const n = matrix.length;
  const work = matrix.map((row, i) => [...row, ...row.map((_, j) => (i === j ? 1 : 0))]);
  for (let col = 0; col < n; col++) {
    const pivot = work[col][col];
    for (let j = 0; j < 2 * n; j++) work[col][j] /= pivot;
    for (let row = 0; row < n; row++) {
      const factor = work[row][col];
      if (row === col || factor === 0) continue;
      for (let j = 0; j < 2 * n; j++) work[row][j] -= factor * work[col][j];
    }
  }
  return work.map((row) => row.slice(n));
}

// `scale(link)` multiplies a link's conductance; each unit has `on` (24 flags), `target_c` in
// sensor degrees and `max_heat_w`. Returns every node's temperature and each unit's heat, per hour.
function simulateHouse(model, units, scale) {
  const n = model.nodes.length;
  const at = new Map(model.nodes.map((node, i) => [node, i]));
  const inner = model.nodes.map(() => new Array(n).fill(0));
  const boundary = model.nodes.map(() => new Array(model.boundaries.length).fill(0));
  model.capacity.forEach((c, i) => { inner[i][i] += c; });
  for (const link of model.links) {
    const ua = link.ua * scale(link);
    const a = at.get(link.a);
    const outside = model.boundaries.indexOf(link.b);
    inner[a][a] += ua;
    if (outside >= 0) { boundary[a][outside] += ua; continue; }
    const b = at.get(link.b);
    inner[b][b] += ua;
    inner[a][b] -= ua;
    inner[b][a] -= ua;
  }
  const step = invert(inner);
  const places = units.map((unit) => at.get(`${unit.room}.air`));
  const temperatures = [], heats = [];
  let state = model.start;
  for (let h = 0; h < model.outside.length; h++) {
    const right = state.map((t, i) => model.capacity[i] * t + boundary[i].reduce((sum, ua, j) => sum + ua * model.outside[h][j], 0)
      + (model.heat[model.nodes[i]] ? model.heat[model.nodes[i]][h] : 0));
    const free = step.map((row) => row.reduce((sum, v, j) => sum + v * right[j], 0));
    const heat = thermostats(step, free, places, units, model.hour[h]);
    state = free.map((t, i) => t + heat.reduce((sum, w, k) => sum + step[i][places[k]] * w, 0));
    temperatures.push(state);
    heats.push(heat);
  }
  return { temperatures, heats };
}

// One room's heat warms the others, so the units are settled in turn until none moves.
function thermostats(step, free, places, units, hour) {
  const heat = units.map(() => 0);
  for (let round = 0; round < 50; round++) {
    let moved = 0;
    units.forEach((unit, k) => {
      if (!unit.on[hour]) return;
      const others = heat.reduce((sum, w, j) => (j === k ? sum : sum + step[places[k]][places[j]] * w), free[places[k]]);
      const needed = (unit.target_c - unit.sensor_offset_c - others) / step[places[k]][places[k]];
      const next = Math.min(unit.max_heat_w, Math.max(0, needed));
      moved = Math.max(moved, Math.abs(next - heat[k]));
      heat[k] = next;
    });
    if (moved < 0.1) break;
  }
  return heat;
}

// Per unit, over the hours after the settling week: electricity a day, the daytime mean the
// sensor would show without its running error, and daytime hours a day below `comfort`.
function summarize(model, units, run, comfort) {
  const days = (model.outside.length - model.settle_h) / 24;
  return units.map((unit, k) => {
    const place = model.nodes.indexOf(`${unit.room}.air`);
    let kwh = 0, sum = 0, count = 0, cold = 0;
    for (let h = model.settle_h; h < model.outside.length; h++) {
      kwh += run.heats[h][k] / unit.heat_per_w[h] / 1000;
      if (model.hour[h] < 7 || model.hour[h] >= 23) continue;
      const t = run.temperatures[h][place];
      sum += t;
      count += 1;
      if (t < comfort) cold += 1;
    }
    return { room: unit.room, kwhPerDay: kwh / days, dayMean: sum / count, coldHours: cold / days };
  });
}
