// Animated examples and charts. One clock drives each scene, so its parts overlap and a reader
// can pause or jump. Without this file the pages still hold every fact, under "Details".
(() => {
  const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const OUT = "cubic-bezier(.16,1,.3,1)";
  const IN = "cubic-bezier(.5,0,.9,.4)";
  const NS = "http://www.w3.org/2000/svg";
  const el = (tag, attrs, parent, text) => {
    const node = document.createElementNS(NS, tag);
    for (const k in attrs) node.setAttribute(k, attrs[k]);
    if (text != null) node.textContent = text;
    parent?.append(node);
    return node;
  };
  const clock = (length, { hold = 1400, loop = true, tick } = {}) => {
    const parts = [];
    let t = 0, last = 0, on = false, id = 0;
    const draw = () => { parts.forEach((a) => (a.currentTime = Math.min(t, length))); tick?.(Math.min(t, length)); };
    const step = (now) => {
      if (!on) return;
      t += Math.min(now - last, 50); last = now;
      if (t > length + hold) { if (loop) t = 0; else { t = length; draw(); on = false; return; } }
      draw(); id = requestAnimationFrame(step);
    };
    return {
      add(node, frames, at, ms, easing = OUT) {
        const a = node.animate(frames, { delay: at, duration: ms, easing, fill: "both" }); a.pause(); parts.push(a);
      },
      play() { if (on) return; on = true; last = performance.now(); id = requestAnimationFrame(step); },
      pause() { on = false; cancelAnimationFrame(id); },
      seek(v) { t = v; draw(); }, get at() { return t; }, get on() { return on; }, get ended() { return t >= length; }, length,
      clear() { this.pause(); parts.forEach((a) => a.cancel()); parts.length = 0; },
    };
  };
  const fade = (a = 0, b = 1) => [{ opacity: a }, { opacity: b }];
  const rise = (y = 14) => [{ opacity: 0, transform: `translateY(${y}px)` }, { opacity: 1, transform: "none" }];
  const pop = [{ opacity: 0, transform: "scale(.3)" }, { opacity: 1, transform: "scale(1.15)", offset: 0.6 }, { opacity: 1, transform: "none" }];
  const arc = (x1, y1, cx, cy, x2, y2, n = 10) =>
    Array.from({ length: n + 1 }, (_, i) => {
      const k = i / n, q = 1 - k;
      return { transform: `translate(${q * q * x1 + 2 * q * k * cx + k * k * x2}px,${q * q * y1 + 2 * q * k * cy + k * k * y2}px)` };
    });
  const rnd = (i) => { const v = Math.sin(i * 127.1) * 43758.5; return v - Math.floor(v); };

  // A reader who scrolls past before a scene starts finds it finished, never half drawn.
  const passed = [];
  addEventListener("scroll", () => {
    for (let i = passed.length; i--; ) {
      const [node, ran, end] = passed[i];
      if (ran()) passed.splice(i, 1);
      else if (node.getBoundingClientRect().bottom < 0) { passed.splice(i, 1); end(); }
    }
  }, { passive: true });

  // ---- the task, as one worked example
  const see = (node, enter, leave, amount = 0.35) =>
    new IntersectionObserver(([e]) => (e.isIntersecting ? enter() : leave?.()), { threshold: amount }).observe(node);

  const task = document.querySelector("#task-scene");
  if (task) {
  const PHASES = [["Ask", 0], ["Search", 750], ["Check", 1900], ["Approve", 3150], ["Write", 4250], ["Verify", 5900]];
  const buildTask = () => {
    const wide = task.clientWidth > 720;
    const L = wide
      ? { w: 1200, h: 520, ask: [40, 20, 1120], cell: [40, 110, 400, 380], cols: 6, wall: [500, 90, 10, 420], grid: [580, 150], gauge: [660, 400], card: [830, 90, 330, 420] }
      : { w: 400, h: 900, ask: [10, 10, 380], cell: [10, 80, 380, 210], cols: 8, wall: [10, 315, 380, 10], grid: [14, 368], gauge: [330, 425], card: [10, 490, 380, 400] };
    const svg = el("svg", { viewBox: `0 0 ${L.w} ${L.h}`, class: "scene", "aria-hidden": "true" });
    task.replaceChildren(svg);
    const c = clock(7600, { tick: (t) => bar(t) });
    // ask
    const [ax, ay, aw] = L.ask;
    el("rect", { x: ax, y: ay, width: aw, height: 50, class: "ink" }, svg);
    const words = wide ? "/.plan add rate limiting to the login endpoint" : "/.plan rate-limit the login";
    const said = el("text", { x: ax + 18, y: ay + 32, class: "mono on" }, svg, words);
    const caret = el("rect", { x: ax + 18, y: ay + 14, width: 10, height: 23, class: "caret" }, svg);
    const len = said.getComputedTextLength();
    c.add(said, [{ clipPath: "inset(0 100% 0 0)" }, { clipPath: "inset(0 0% 0 0)" }], 0, 650, `steps(${words.length})`);
    c.add(caret, [{ transform: "none" }, { transform: `translateX(${len + 3}px)` }], 0, 650, `steps(${words.length})`);
    c.add(caret, fade(1, 0), 700, 80);
    // search: pages in the second agent, a beam, then the cited lines leave
    const [x, y, w, h] = L.cell;
    const cell = el("rect", { x, y, width: w, height: h, rx: 32, class: "cell" }, svg);
    c.add(cell, [{ strokeDashoffset: 0 }, { strokeDashoffset: -300 }], 0, 7600, "linear");
    el("text", { x: x + 24, y: y + 36, class: "label llm" }, svg, "Second agent");
    const rows = wide ? 4 : 2, pw = (w - 48) / L.cols, ph = (h - 70) / rows, pages = [];
    for (let i = 0; i < L.cols * rows; i++) {
      const px = x + 24 + (i % L.cols) * pw, py = y + 54 + Math.floor(i / L.cols) * ph;
      const g = el("g", {}, svg), s = Math.min(pw - 12, ph - 14);
      const sheet = el("path", { d: `M${px} ${py}h${s * 0.56}l${s * 0.2} ${s * 0.2}v${s * 0.8}h${-s * 0.76}z`, class: "page" }, g);
      [0.38, 0.56, 0.74].forEach((k, j) => el("path", { d: `M${px + s * 0.14} ${py + s * k}h${s * (0.3 + 0.18 * rnd(i * 3 + j))}`, class: "line" }, g));
      const seen = 800 + (i % L.cols) * 110 + Math.floor(i / L.cols) * 35;
      c.add(g, [{ transform: "none" }, { transform: "translateY(-5px)", offset: 0.4 }, { transform: "none" }], seen, 320);
      c.add(sheet, [{ fill: "var(--panel)" }, { fill: "var(--glow)", offset: 0.35 }, { fill: "var(--panel)" }], seen, 480);
      pages.push([px + s * 0.38, py + s * 0.5]);
    }
    // check: each cited line crosses the wall and turns square; one cannot be found
    const [wx, wy, ww, wh] = L.wall;
    const wall = el("rect", { x: wx, y: wy, width: ww, height: wh, class: "gatewall" }, svg);
    c.add(wall, [{ transform: wide ? "scaleY(0)" : "scaleX(0)" }, { transform: "none" }], 300, 500);
    const [gx, gy] = L.grid, N = 20, gc = wide ? 4 : 7;
    el("text", { x: gx - 4, y: gy - 22, class: "label rt" }, svg, "Exoma");
    for (let i = 0; i < N; i++) {
      const [sx, sy] = pages[Math.floor(rnd(i + 5) * pages.length)];
      const tx = gx + (i % gc) * (wide ? 42 : 33) + 12, ty = gy + Math.floor(i / gc) * (wide ? 38 : 34) + 12;
      const at = 1250 + i * 55, ms = 620, miss = i === 13;
      const mx = wide ? wx + 5 : (sx + tx) / 2, my = wide ? (sy + ty) / 2 + (rnd(i) - 0.5) * 160 : wy + 5;
      const way = arc(sx, sy, mx, my, tx, ty);
      const dot = el("circle", { r: 8, class: "dot" }, svg);
      const sq = el("rect", { x: -9, y: -9, width: 18, height: 18, class: miss ? "square miss" : "square" }, svg);
      c.add(dot, way, at, ms, "cubic-bezier(.45,0,.2,1)"); c.add(sq, way, at, ms, "cubic-bezier(.45,0,.2,1)");
      c.add(dot, [{ opacity: 0 }, { opacity: 1, offset: 0.08 }, { opacity: 1, offset: 0.5 }, { opacity: 0, offset: 0.56 }, { opacity: 0 }], at, ms, "linear");
      c.add(sq, [{ opacity: 0 }, { opacity: 0, offset: 0.5 }, { opacity: 1, offset: 0.56 }, { opacity: 1 }], at, ms, "linear");
      const ring = el("circle", { cx: wide ? wx + 5 : mx, cy: wide ? (sy + ty) / 2 : wy + 5, r: 16, class: "ring" }, svg);
      c.add(ring, [{ opacity: 0, transform: "scale(.2)" }, { opacity: 0.8, transform: "scale(.7)", offset: 0.3 }, { opacity: 0, transform: "scale(1.5)" }], at + ms * 0.45, 380);
    }
    // confidence drops because of the miss
    const [cx, cy] = L.gauge, r = wide ? 58 : 46, a = Math.PI * r;
    const d = `M${cx - r} ${cy}A${r} ${r} 0 0 1 ${cx + r} ${cy}`;
    el("path", { d, class: "track" }, svg);
    const hi = el("path", { d, class: "high", "stroke-dasharray": a }, svg), mid = el("path", { d, class: "mid", "stroke-dasharray": a }, svg);
    c.add(hi, [{ strokeDashoffset: a }, { strokeDashoffset: a * 0.06 }], 1500, 900);
    c.add(hi, fade(1, 0), 2850, 160);
    c.add(mid, [{ opacity: 0, strokeDashoffset: a * 0.06 }, { opacity: 1, strokeDashoffset: a * 0.06, offset: 0.2 }, { opacity: 1, strokeDashoffset: a * 0.42 }], 2800, 520);
    const t1 = el("text", { x: cx, y: cy + 4, class: "mono big mid-a" }, svg, "high"), t2 = el("text", { x: cx, y: cy + 4, class: "mono big mid-a warn" }, svg, "medium");
    c.add(t1, fade(), 1500, 200); c.add(t1, [{ opacity: 1, transform: "none" }, { opacity: 0, transform: "translateY(-14px)" }], 2800, 180); c.add(t2, rise(16), 2900, 320);
    // the plan
    const [kx, ky, kw, kh] = L.card;
    const card = el("g", {}, svg);
    el("rect", { x: kx, y: ky, width: kw, height: kh, class: "card" }, card);
    c.add(card, [{ opacity: 0, clipPath: "inset(0 100% 0 0)" }, { opacity: 1, clipPath: "inset(0 0% 0 0)" }], 2950, 480);
    el("text", { x: kx + 20, y: ky + 36, class: "label" }, card, "Plan");
    const files = ["auth/login.py", "auth/limits.py", "tests/test_login.py"], rowH = wide ? 62 : 56;
    files.forEach((name, i) => {
      const fy = ky + 60 + i * rowH, g = el("g", {}, card);
      el("text", { x: kx + 20, y: fy + 14, class: "mono small" }, g, name);
      c.add(g, rise(12), 3100 + i * 70, 300);
      // write: the lines each file gains
      for (let j = 0; j < 9; j++) {
        const bx = kx + 20 + j * ((kw - 40) / 9);
        el("rect", { x: bx, y: fy + 26, width: (kw - 40) / 9 - 4, height: 12, class: "slot" }, g);
        const add = el("rect", { x: bx, y: fy + 26, width: (kw - 40) / 9 - 4, height: 12, class: "plus" }, g);
        c.add(add, [{ transform: "scaleX(0)" }, { transform: "none" }], 4350 + i * 300 + j * 40, 200);
      }
    });
    // approve
    const by = ky + 60 + 3 * rowH + 4, btn = el("g", {}, card);
    el("rect", { x: kx + 20, y: by, width: 158, height: 46, class: "go-box" }, btn);
    el("text", { x: kx + 99, y: by + 30, class: "mono go-text mid-a" }, btn, "/.execute -y");
    c.add(btn, pop, 3350, 320);
    const burst = el("rect", { x: kx + 20, y: by, width: 158, height: 46, class: "burst" }, svg);
    c.add(burst, [{ opacity: 0, transform: "none" }, { opacity: 1, transform: "none", offset: 0.1 }, { opacity: 0, transform: "scale(1.35,1.9)" }], 4150, 520);
    c.add(btn, [{ transform: "none" }, { transform: "scale(.93)", offset: 0.4 }, { transform: "none" }], 4080, 200);
    const hand = el("path", { d: "M0 0l0 25 6-6 5 11 5-2-5-11 9 0z", class: "hand" }, svg);
    c.add(hand, arc(kx + kw + 20, by + 150, kx + 220, by + 110, kx + 120, by + 26), 3500, 560, "cubic-bezier(.3,0,.2,1)");
    c.add(hand, [{ opacity: 0 }, { opacity: 1, offset: 0.15 }, { opacity: 1, offset: 0.8 }, { opacity: 0 }], 3500, 1000, "linear");
    // verify: checks land one by one, one stays open
    const vy = by + 66;
    for (let i = 0; i < 8; i++) {
      const s = el("rect", { x: kx + 20 + i * 27, y: vy, width: 20, height: 20, class: i === 7 ? "square miss" : "square" }, card);
      c.add(s, pop, 5950 + i * 70, 260);
    }
    const stamp = el("text", { x: kx + 20, y: vy + 54, class: "mono stamp warn" }, card, "incomplete");
    c.add(stamp, [{ opacity: 0, transform: "scale(1.7)" }, { opacity: 1, transform: "none" }], 6600, 260, IN);
    const left = el("text", { x: kx + kw - 20, y: vy + 54, class: "small end" }, card, "1 left for you");
    c.add(left, fade(), 6850, 250);
    return c;
  };
  const tabs = document.querySelector("#task-tabs");
  const bar = (t) => tabs.querySelectorAll("button").forEach((b, i) => {
    const from = PHASES[i][1], to = PHASES[i + 1]?.[1] ?? 7600;
    b.style.setProperty("--p", Math.max(0, Math.min(1, (t - from) / (to - from))));
    const now = t >= from && (t < to || i === PHASES.length - 1);
    if (now === b.classList.contains("on")) return;
    b.classList.toggle("on", now);
    if (now) b.setAttribute("aria-current", "step"); else b.removeAttribute("aria-current");
  });

  let tc = buildTask(), wide = task.clientWidth > 720, held = still;
  const pause = document.querySelector("#task-pause");
  const name = () => (pause.textContent = held ? "Play" : "Pause");
  PHASES.forEach(([label, at], i) => {
    const b = tabs.appendChild(document.createElement("button"));
    b.type = "button"; b.textContent = label;
    b.onclick = () => { tc.seek(held ? (PHASES[i + 1]?.[1] ?? 7601) - 1 : at + 1); if (!held) tc.play(); };
  });
  pause.onclick = () => { held = !held; held ? tc.pause() : tc.play(); name(); };
  name();
  task.parentNode.hidden = false;
  const fresh = () => { const t = tc.at; tc.clear(); wide = task.clientWidth > 720; tc = buildTask(); tc.seek(t); };
  tc.seek(still ? 7600 : 0);
  fresh();
  new ResizeObserver(() => { if (task.clientWidth > 720 === wide) return; const run = tc.on; fresh(); if (run) tc.play(); }).observe(task);
  document.fonts.ready.then(() => { const run = tc.on; fresh(); if (run) tc.play(); });
  see(task, () => held || tc.play(), () => tc.pause());
  }

  // ---- charts: bars grow at the same pace, so the shorter one really finishes first
  document.querySelectorAll("[data-race]").forEach((race) => {
    const rows = JSON.parse(race.dataset.race);
    const views = [...race.parentNode.querySelectorAll("[data-view]")];
    const max = (pick) => Math.max(...rows.map(pick));
    const top = max((d) => Math.max(...d.time)), pace = 1700 / top;
    // One pair of bars per view. `part` is the hatched end of a bar: test time, or the second agent.
    const pair = (kind, full, bars) => `<span class="pair" data-kind="${kind}">${bars.map(([who, size, part, label]) => `<i class="${who}" style="--v:${size / full};--x:${(part / size) * 100}%">${label}</i>`).join("")}</span>`;
    const fullCost = max((d) => Math.max(d.cost[0], d.cost[1] + d.second)), fullContext = max((d) => Math.max(...d.context));
    const usd = (n) => `$${n.toFixed(2)}`;
    race.innerHTML = rows.map((d) => `<div class="row"><span class="name">${d.name}${d.note ? `<small>${d.note}</small>` : ""}</span>${
      pair("time", top, [["alone", d.time[0], d.tests], ["with", d.time[1], 0]].map(([w, n, p]) => [w, n, p, `<b data-n="${n}"></b>`]))}${
      pair("cost", fullCost, [["alone", d.cost[0], 0, `<b>${usd(d.cost[0])}</b>`], ["with", d.cost[1] + d.second, d.second, `<b>${usd(d.cost[1])} + ${usd(d.second)}</b>`]])}${
      pair("context", fullContext, ["alone", "with"].map((w, i) => [w, d.context[i], 0, `<b>${d.context[i]}k</b>`]))}</div>`).join("");
    const counts = [...race.querySelectorAll("[data-n]")];
    const c = clock(2300, { loop: false, tick: (t) => counts.forEach((b, i) => {
      const n = +b.dataset.n, now = Math.min(n, Math.max(0, t - (i >> 1) * 45) * 1 / pace);
      b.textContent = `${n < 5 ? now.toFixed(1) : Math.round(now)} min`;
      b.parentNode.style.setProperty("--g", now / n);
    }) });
    c.seek(still ? 2300 : 0);
    race.parentNode.hidden = false;
    views.forEach((b) => b.addEventListener("click", () => {
      views.forEach((o) => o.setAttribute("aria-pressed", o === b));
      race.dataset.show = b.dataset.view;
      if (b.dataset.view === "time" && !still) { c.seek(0); c.play(); }
    }));
    let ran = still;
    see(race, () => { if (!ran) { ran = true; c.play(); } }, null, 0.3);
    passed.push([race, () => ran, () => { ran = true; c.seek(2300); }]);
  });

  // ---- commit: the same wall, two messages
  const hit = document.querySelector("#commit-scene");
  if (hit) {
  let cc;
  const buildCommit = (ok, run = true) => {
    cc?.clear();
    const wide = hit.clientWidth > 620, W = wide ? 1000 : 400, H = wide ? 210 : 250, wx = wide ? 600 : 250, y = wide ? 105 : 165;
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, class: "scene", "aria-hidden": "true" });
    hit.replaceChildren(svg);
    cc = clock(ok ? 2100 : 2000, { loop: false });
    const msg = el("g", {}, svg);
    const words = ok ? ["Fix the login bug ", "and commit"] : ["Fix the login bug", ""];
    el("rect", { x: 10, y: wide ? y - 32 : 20, width: wide ? 330 : 320, height: 64, rx: 0, class: "ink" }, msg);
    const tx = el("text", { x: 30, y: (wide ? y : 52) + 7, class: "on body" }, msg, words[0]);
    const key = el("tspan", { class: "hit" }, tx, words[1]);
    cc.add(msg, [{ opacity: 0, transform: "translateX(-30px)" }, { opacity: 1, transform: "none" }], 0, 320);
    const top = el("rect", { x: wx, y: y - 80 < 90 && !wide ? 100 : 5, width: 12, height: wide ? 100 : 65, class: "gatewall" }, svg);
    const bot = el("rect", { x: wx, y: wide ? 105 : 165, width: 12, height: wide ? 100 : 65, class: "gatewall" }, svg);
    const at = 420, from = wide ? 370 : 30;
    const node = el("g", {}, svg);
    el("path", { d: "M-34 0H34", class: "stem" }, node); el("circle", { r: 15, class: "commit" }, node);
    if (ok) {
      cc.add(key, [{ fill: "currentColor" }, { fill: "#3dd68c" }], 300, 250);
      cc.add(top, [{ transform: "none" }, { transform: "translateY(-34px)" }], 620, 260); cc.add(bot, [{ transform: "none" }, { transform: "translateY(34px)" }], 620, 260);
      cc.add(node, [{ transform: `translate(${from}px,${y}px)` }, { transform: `translate(${W - 70}px,${y}px)` }], at, 760, "cubic-bezier(.5,0,.2,1)");
      cc.add(top, [{ transform: "none" }, { transform: "translateY(34px)" }], 1180, 300); cc.add(bot, [{ transform: "none" }, { transform: "translateY(-34px)" }], 1180, 300);
      const g = el("circle", { cx: W - 70, cy: y, r: 30, class: "ring" }, svg); cc.add(g, [{ opacity: 0, transform: "scale(.4)" }, { opacity: 1, offset: 0.2 }, { opacity: 0, transform: "scale(1.7)" }], 1150, 600);
    } else {
      const stop = wx - 36;
      cc.add(node, [{ transform: `translate(${from}px,${y}px)`, easing: IN }, { transform: `translate(${stop}px,${y}px)`, offset: 0.42, easing: OUT }, { transform: `translate(${stop - 95}px,${y}px)`, offset: 0.72, easing: "ease-in-out" }, { transform: `translate(${stop - 62}px,${y}px)` }], at, 1050, "linear");
      [top, bot].forEach((b) => { cc.add(b, [0, 7, -5, 3, 0].map((v) => ({ transform: `translateX(${v}px)` })), 860, 340); cc.add(b, [{ fill: "var(--runtime)" }, { fill: "#ffc53d", offset: 0.15 }, { fill: "#ffc53d" }], 860, 300); });
      for (let i = 0; i < 8; i++) { const a = Math.PI * (0.6 + 0.8 * (i / 7)), s = el("rect", { x: wx - 4, y: y - 4, width: 8, height: 8, class: "spark" }, svg); cc.add(s, [{ opacity: 0, transform: "none" }, { opacity: 1, offset: 0.1 }, { opacity: 0, transform: `translate(${Math.cos(a) * 90}px,${Math.sin(a) * 70}px) rotate(200deg)` }], 860, 520); }
    }
    if (still) cc.seek(2100); else { cc.seek(0); if (run) cc.play(); }
  };
  document.querySelectorAll("[data-msg]").forEach((b) => b.addEventListener("click", () => {
    document.querySelectorAll("[data-msg]").forEach((o) => o.setAttribute("aria-pressed", o === b)); buildCommit(b.dataset.msg === "yes"); outcome(b.dataset.msg === "yes");
  }));
  const outcome = (ok) => (document.querySelector(".outcome").textContent = ok ? "Allowed: the message mentions a commit." : "Refused: the message does not mention a commit.");
  outcome(false);

  hit.parentNode.hidden = false;
  let met = false;
  buildCommit(false, false);
  see(hit, () => { if (!met) { met = true; cc.play(); } });
  passed.push([hit, () => met, () => { met = true; cc.seek(cc.length); }]);
  let size = hit.clientWidth > 620;
  new ResizeObserver(() => { if (hit.clientWidth > 620 === size) return; size = !size; buildCommit(document.querySelector("[data-msg=yes]").getAttribute("aria-pressed") === "true", met); }).observe(hit);
  }

  // ---- safety: what each second agent can reach, read from the table so the two never differ
  const lanes = document.querySelector("[data-lanes]");
  if (lanes) {
    const choices = lanes.querySelector(".choices");
    let run = 0, picked = null, seen = false;
    const show = (row, button) => {
      picked = [row, button];
      const mine = ++run;
      choices.querySelectorAll("button").forEach((o) => o.setAttribute("aria-pressed", o === button));
      [...row.querySelectorAll(".state")].forEach((state, i) => {
        const lane = lanes.querySelectorAll(".lane")[i], open = state.classList.contains("no");
        const track = lane.querySelector(".track"), wall = lane.querySelector(".wall");
        lane.classList.toggle("through", open);
        const result = lane.querySelector(".result");
        result.textContent = state.textContent;
        if (!still && seen) result.animate([{ opacity: 0, transform: "translateX(-10px)" }, { opacity: 1, transform: "none" }], { duration: 280, delay: 330 + i * 90, easing: OUT, fill: "backwards" });
        track.querySelectorAll(".dot").forEach((d) => d.remove());
        for (let k = 0; k < 4; k++) {
          const dot = track.appendChild(document.createElement("i"));
          dot.className = "dot";
          const rest = open ? `calc(100% - ${k * 1.5}rem - 1.25rem)` : `calc(62% - ${1.5 + k * 1.5}rem)`;
          dot.style.left = rest;
          if (still || !seen) continue;
          const at = i * 90 + k * 110;
          dot.animate(open
            ? [{ left: "-1.25rem", opacity: 0 }, { left: "0%", opacity: 1, offset: 0.1 }, { left: rest, opacity: 1 }]
            : [{ left: "-1.25rem", opacity: 0, easing: IN }, { left: "calc(62% - 1.25rem)", opacity: 1, offset: 0.5, easing: OUT }, { left: `calc(62% - ${4 + k * 1.5}rem)`, opacity: 1, offset: 0.75 }, { left: rest, opacity: 1 }],
            { duration: open ? 620 : 760, delay: at, easing: open ? "cubic-bezier(.4,0,.2,1)" : "linear", fill: "backwards" });
          if (!open) setTimeout(() => mine === run && wall.animate([0, 4, -3, 0].map((v) => ({ transform: `translateX(${v}px)` })), 180), at + 380);
        }
      });
    };
    document.querySelectorAll(".providers tbody tr").forEach((row) => {
      const b = choices.appendChild(document.createElement("button"));
      b.type = "button"; b.textContent = row.querySelector("th").textContent;
      b.onclick = () => show(row, b);
      if (!picked) show(row, b);
    });
    lanes.hidden = false;
    see(lanes, () => { if (!seen) { seen = true; show(...picked); } });
  }

  // ---- first screens
  const again = document.querySelector(".again");
  if (again && !still) {
    again.hidden = false;
    again.onclick = () => again.closest(".record").getAnimations({ subtree: true }).forEach((a) => { a.cancel(); a.play(); });
  }
  if (still) return;
  document.querySelectorAll(".verdicts rect").forEach((rect, i) => rect.animate(
    [{ opacity: 0, transform: `translate(-${90 + 60 * rnd(i)}px, ${60 * rnd(i + 9) - 30}px)` }, { opacity: 1, offset: 0.4 }, { opacity: 1, transform: "none" }],
    { duration: 520, delay: 150 + i * 13, easing: OUT, fill: "backwards" }));

  // ---- details open and close by height; a second click turns the move around midway
  document.querySelectorAll("details").forEach((box) => {
    const summary = box.querySelector("summary");
    let move = null, opening;
    summary.addEventListener("click", (event) => {
      event.preventDefault();
      const from = box.offsetHeight;
      move?.cancel();
      opening = !box.open || box.classList.contains("closing");
      box.open = opening;
      const to = box.offsetHeight;
      box.open = true;
      box.classList.toggle("closing", !opening);
      box.style.overflow = "clip";
      move = box.animate({ height: [`${from}px`, `${to}px`] }, { duration: Math.min(480, 220 + Math.abs(to - from) * 0.35), easing: "cubic-bezier(.45,0,.15,1)" });
      const mine = move;
      move.onfinish = () => {
        if (mine !== move) return;
        box.open = opening;
        box.classList.remove("closing");
        box.style.overflow = "";
        move = null;
      };
    });
  });

  // ---- entrances: each kind of content arrives its own way, once
  const KINDS = { title: "h2", wipe: ".chart, .fit", rise: ".claim, .card, .intro, .findings > div, .install ol > li, .changes > *, .limits li, .hosts tr, .more li, .aside, .last", drop: ".units > *" };
  let waiting = [];
  for (const kind in KINDS) document.querySelectorAll(`main section:not(#top) :is(${KINDS[kind]}), footer :is(${KINDS[kind]})`).forEach((n) => { n.dataset.in = kind; waiting.push(n); });
  waiting.sort((a, b) => (a.compareDocumentPosition(b) & 4 ? -1 : 1));
  document.documentElement.classList.add("motion");
  const count = (n) => {
    const end = +n.textContent, from = performance.now();
    const step = (now) => { const k = Math.min(1, (now - from) / 800); n.textContent = Math.round(end * (1 - (1 - k) ** 3)); if (k < 1) requestAnimationFrame(step); };
    requestAnimationFrame(step);
  };
  let due = false;
  const arrive = () => {
    due = false;
    let order = 0;
    waiting = waiting.filter((n) => {
      const box = n.getBoundingClientRect();
      if (!box.width || box.top > innerHeight * 0.88) return true;
      n.style.setProperty("--d", `${Math.min(order++, 6) * 55}ms`);
      n.classList.add("in");
      n.querySelectorAll("[data-count]").forEach(count);
      return false;
    });
  };
  const soon = () => { if (!due && waiting.length) { due = true; requestAnimationFrame(arrive); } };
  addEventListener("scroll", soon, { passive: true });
  addEventListener("resize", soon);
  document.addEventListener("toggle", soon, true);
  arrive();
})();
