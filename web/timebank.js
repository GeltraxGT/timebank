"use strict";
/*
 * TimeBank demo — in-browser simulation mirroring the Python core rules
 * (CONTRACT.md); simulated credits only.
 *
 * Tick order is exactly the contract order:
 *   1. interest -> 2. default check -> 3. bids / affordability cap ->
 *   4. uniform-price clearing -> 5. service -> 6. patience.
 * Arrivals are external to the tick (seeded, same trace for FIFO).
 */

var FREEZE_TICKS = 50;
var MIN_PRICE = 0;
var BANK_ID = "__bank__";
var reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

/* Client archetypes: urgency = default bid basis (credits per slot). */
var CLIENTS = [
  { id: "ada",  name: "Ada",  kind: "urgent",   urgency: 6.0, arriveP: 0.34, balance: 12,  limit: 100 },
  { id: "ben",  name: "Ben",  kind: "patient",  urgency: 0.8, arriveP: 0.30, balance: 30,  limit: 100 },
  { id: "cleo", name: "Cleo", kind: "bursty",   urgency: 3.2, arriveP: 0.20, balance: 5,   limit: 100 },
  { id: "dev",  name: "Dev",  kind: "saver",    urgency: 1.6, arriveP: 0.24, balance: 64,  limit: 100 },
  { id: "eli",  name: "Eli",  kind: "borrower", urgency: 9.0, arriveP: 0.42, balance: -96, limit: 100 },
  { id: "fay",  name: "Fay",  kind: "steady",   urgency: 2.4, arriveP: 0.32, balance: 18,  limit: 100 },
  { id: "gus",  name: "Gus",  kind: "patient",  urgency: 1.1, arriveP: 0.26, balance: 8,   limit: 100 },
  { id: "hana", name: "Hana", kind: "urgent",   urgency: 4.6, arriveP: 0.28, balance: -20, limit: 100 }
];

/* Deterministic RNG so Reset replays the identical arrival trace. */
function mulberry32(seed) {
  var a = seed >>> 0;
  return function () {
    a = (a + 0x6D2B79F5) >>> 0;
    var t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

var state = null;
var timer = null;

function params() {
  return {
    interestRate: parseFloat(document.getElementById("slider-interest").value),
    patienceRate: parseFloat(document.getElementById("slider-patience").value),
    capacity: parseInt(document.getElementById("slider-capacity").value, 10)
  };
}

function resetState() {
  var accounts = {};
  CLIENTS.forEach(function (c) {
    accounts[c.id] = {
      client_id: c.id, balance: c.balance, credit_limit: c.limit,
      defaults: 0, frozen_until: -1
    };
  });
  accounts[BANK_ID] = {
    client_id: BANK_ID, balance: 0, credit_limit: 0, defaults: 0, frozen_until: -1
  };
  state = {
    tick: 0,
    rng: mulberry32(42),
    nextReq: 1,
    accounts: accounts,
    queue: [],        /* TimeBank requests */
    fifoQueue: [],    /* same arrivals, FIFO discipline */
    ledger: { patience_issued: 0, payments: 0, interest: 0, writeoffs: 0 },
    tbLatencies: [],
    fifoLatencies: [],
    history: [],      /* {tick, tbMean, fifoMean} */
    last: null,       /* last TickResult-shaped object */
    lastServed: {},   /* req_id -> true, for queue badges */
    log: []
  };
  pushLog("Market reset. Eight client accounts open; Eli the borrower starts " +
    "96 credits in debt against a 100-credit limit, so watch for a default. " +
    "Simulated credits only.");
}

function pushLog(text, isDefault) {
  state.log.unshift({ tick: state.tick, text: text, isDefault: !!isDefault });
  if (state.log.length > 60) state.log.length = 60;
}

function clientName(id) {
  for (var i = 0; i < CLIENTS.length; i++) {
    if (CLIENTS[i].id === id) return CLIENTS[i].name;
  }
  return id;
}

function fmt(n) {
  var v = Math.round(n * 100) / 100;
  return (v === 0 ? "0" : String(v));
}

function mean(xs) {
  if (!xs.length) return null;
  var s = 0;
  xs.forEach(function (x) { s += x; });
  return s / xs.length;
}

/* --- Arrivals: external to the tick, identical trace for both floors --- */
function generateArrivals(now) {
  var arrivals = [];
  CLIENTS.forEach(function (c) {
    var burst = c.kind === "bursty" && state.rng() < 0.10;
    var count = burst ? 3 : (state.rng() < c.arriveP ? 1 : 0);
    for (var i = 0; i < count; i++) {
      var size = state.rng() < 0.30 ? 2 : 1;
      var urgency = Math.max(0.2, c.urgency * (0.75 + state.rng() * 0.5));
      var req = {
        req_id: "r" + state.nextReq++,
        client_id: c.id,
        arrival: now,
        size: size,
        remaining: size,
        urgency: Math.round(urgency * 100) / 100,
        bid: null
      };
      arrivals.push(req);
      state.queue.push(req);
      state.fifoQueue.push({
        req_id: req.req_id, client_id: req.client_id, arrival: now,
        size: size, remaining: size, urgency: req.urgency, bid: null
      });
    }
  });
  return arrivals;
}

/* --- One TimeBank tick, contract order --- */
function marketTick(now, p) {
  var bank = state.accounts[BANK_ID];
  var result = {
    tick: now, allocations: [], payments: {}, clearing_price: MIN_PRICE,
    patience_paid: {}, interest_paid: {}, defaults: [], completed: [],
    defaultNotes: []
  };

  /* 1. Interest: debtors pay the bank. */
  CLIENTS.forEach(function (c) {
    var acct = state.accounts[c.id];
    if (acct.balance < 0) {
      var charge = Math.abs(acct.balance) * p.interestRate;
      if (charge > 0) {
        acct.balance -= charge;
        bank.balance += charge;
        state.ledger.interest += charge;
        result.interest_paid[c.id] = charge;
      }
    }
  });

  /* 2. Default check: restructure, halve limit, freeze borrowing. */
  CLIENTS.forEach(function (c) {
    var acct = state.accounts[c.id];
    if (acct.balance < -acct.credit_limit) {
      var oldLimit = acct.credit_limit;
      var target = -oldLimit / 4;
      var writeoff = target - acct.balance;
      acct.balance = target;
      bank.balance -= writeoff;
      state.ledger.writeoffs += writeoff;
      acct.credit_limit = oldLimit / 2;
      acct.frozen_until = now + FREEZE_TICKS;
      acct.defaults += 1;
      result.defaults.push(c.id);
      var note = "DEFAULT — " + c.name + " sank past the " + fmt(oldLimit) +
        "-credit limit. Debt restructured: " + fmt(writeoff) +
        " credits written off by the bank, balance set to " + fmt(target) +
        ", credit limit halved to " + fmt(acct.credit_limit) +
        ", borrowing frozen until tick " + acct.frozen_until +
        " (may spend only credits actually held; patience still accrues).";
      result.defaultNotes.push(note);
      pushLog(note, true);
    }
  });

  /* 3. Bids, capped by affordability and floored at 0. */
  var affordability = {};
  CLIENTS.forEach(function (c) {
    var acct = state.accounts[c.id];
    affordability[c.id] = now <= acct.frozen_until
      ? Math.max(acct.balance, 0)
      : acct.balance + acct.credit_limit;
  });
  var bids = state.queue.map(function (req) {
    var raw = req.bid !== null && req.bid !== undefined ? req.bid : req.urgency;
    var effective = Math.min(Math.max(raw, 0), Math.max(affordability[req.client_id], 0));
    return { req: req, bid: effective };
  });

  /* 4. Uniform-price clearing: bid desc, arrival asc, req_id asc. */
  bids.sort(function (a, b) {
    if (b.bid !== a.bid) return b.bid - a.bid;
    if (a.req.arrival !== b.req.arrival) return a.req.arrival - b.req.arrival;
    return a.req.req_id < b.req.req_id ? -1 : (a.req.req_id > b.req.req_id ? 1 : 0);
  });
  var winners = [];
  var committed = {}; /* client_id -> worst-case total (sum of effective bids) */
  bids.forEach(function (entry) {
    if (winners.length >= p.capacity) return;
    var cid = entry.req.client_id;
    var already = committed[cid] || 0;
    if (already + entry.bid > Math.max(affordability[cid], 0) + 1e-9) return;
    committed[cid] = already + entry.bid;
    winners.push(entry);
  });
  var winnerIds = {};
  winners.forEach(function (w) { winnerIds[w.req.req_id] = true; });
  var losers = bids.filter(function (e) { return !winnerIds[e.req.req_id]; });
  var price;
  if (losers.length) {
    price = Math.max.apply(null, losers.map(function (e) { return e.bid; }));
  } else if (winners.length) {
    price = Math.min.apply(null, winners.map(function (e) { return e.bid; }));
  } else {
    price = MIN_PRICE;
  }
  result.clearing_price = Math.max(price, MIN_PRICE);
  winners.forEach(function (w) {
    var payment = Math.min(result.clearing_price, w.bid);
    var acct = state.accounts[w.req.client_id];
    acct.balance -= payment;
    bank.balance += payment;
    state.ledger.payments += payment;
    result.allocations.push(w.req.req_id);
    result.payments[w.req.req_id] = payment;
  });

  /* 5. Service: one slot per winner; completion leaves the queue. */
  winners.forEach(function (w) {
    w.req.remaining -= 1;
    if (w.req.remaining <= 0) {
      result.completed.push(w.req.req_id);
      state.tbLatencies.push(now - w.req.arrival);
    }
  });
  state.queue = state.queue.filter(function (req) { return req.remaining > 0; });

  /* 6. Patience: queued requests that got no slot earn for their client. */
  state.queue.forEach(function (req) {
    if (winnerIds[req.req_id]) return;
    var acct = state.accounts[req.client_id];
    acct.balance += p.patienceRate;
    bank.balance -= p.patienceRate;
    state.ledger.patience_issued += p.patienceRate;
    result.patience_paid[req.client_id] =
      (result.patience_paid[req.client_id] || 0) + p.patienceRate;
  });

  return result;
}

/* --- FIFO on the identical arrivals: arrival asc, req_id asc --- */
function fifoTick(now, capacity) {
  var sorted = state.fifoQueue.slice().sort(function (a, b) {
    if (a.arrival !== b.arrival) return a.arrival - b.arrival;
    return a.req_id < b.req_id ? -1 : (a.req_id > b.req_id ? 1 : 0);
  });
  var served = sorted.slice(0, capacity);
  var servedIds = {};
  served.forEach(function (req) {
    servedIds[req.req_id] = true;
    req.remaining -= 1;
    if (req.remaining <= 0) state.fifoLatencies.push(now - req.arrival);
  });
  state.fifoQueue = state.fifoQueue.filter(function (req) { return req.remaining > 0; });
  return servedIds;
}

function step() {
  var p = params();
  var now = state.tick;
  generateArrivals(now);
  var result = marketTick(now, p);
  var fifoServed = fifoTick(now, p.capacity);
  state.last = result;
  state.lastServed = {};
  result.allocations.forEach(function (id) { state.lastServed[id] = true; });
  state.lastFifoServed = fifoServed;
  state.tick += 1;
  state.history.push({
    tick: now, tbMean: mean(state.tbLatencies), fifoMean: mean(state.fifoLatencies)
  });
  if (state.history.length > 240) state.history.shift();
  render();
}

/* --- Rendering: status in words, never colour alone --- */
function accountStatus(acct) {
  var now = state.tick;
  var words = [];
  if (acct.balance > 0) words.push("solvent, holding saved patience");
  else if (acct.balance < 0) words.push("in debt, paying interest");
  else words.push("at zero");
  if (now <= acct.frozen_until) {
    words.push("borrowing FROZEN until tick " + acct.frozen_until +
      " after default — spending held credits only");
  }
  if (acct.defaults > 0) {
    words.push(acct.defaults + (acct.defaults === 1 ? " default" : " defaults") +
      " on record, limit cut");
  }
  return words.join("; ");
}

function renderAccounts() {
  var ul = document.getElementById("accounts");
  ul.innerHTML = "";
  CLIENTS.forEach(function (c) {
    var acct = state.accounts[c.id];
    var li = document.createElement("li");
    var scale = 120; /* credits mapped to half the bar */
    var pct = Math.min(Math.abs(acct.balance) / scale, 1) * 50;
    var fillClass = acct.balance < 0 ? "fill fill-debt" : "fill fill-saved";
    var balanceWord = acct.balance < 0
      ? fmt(-acct.balance) + " credits of debt"
      : fmt(acct.balance) + " credits held";
    li.innerHTML =
      '<div class="account-head"><span><span class="account-name"></span> ' +
      '<span class="account-kind"></span></span>' +
      '<span class="account-nums"></span></div>' +
      '<div class="bar" role="img"><span class="zero"></span>' +
      '<span class="' + fillClass + '" style="width:' + pct + '%"></span></div>' +
      '<div class="bar-scale"><span>debt to limit</span><span>zero</span><span>saved</span></div>' +
      '<p class="status"></p>';
    li.querySelector(".account-name").textContent = c.name;
    li.querySelector(".account-kind").textContent = "(" + c.kind + ", urgency " + fmt(c.urgency) + ")";
    li.querySelector(".account-nums").textContent =
      balanceWord + " · credit limit " + fmt(acct.credit_limit);
    li.querySelector(".bar").setAttribute("aria-label",
      c.name + ": " + balanceWord + ", credit limit " + fmt(acct.credit_limit) + ".");
    var status = li.querySelector(".status");
    status.textContent = "Status: " + accountStatus(acct) + ".";
    if (state.tick <= acct.frozen_until) status.className = "status status-defaulted";
    ul.appendChild(li);
  });
  var bank = state.accounts[BANK_ID];
  var total = CLIENTS.reduce(function (s, c) { return s + state.accounts[c.id].balance; }, 0) + bank.balance;
  document.getElementById("bank-line").textContent =
    "Bank balance " + fmt(bank.balance) + " credits · total across all accounts incl. bank " +
    fmt(total) + " (conserved) · ledger: patience issued " + fmt(state.ledger.patience_issued) +
    ", payments " + fmt(state.ledger.payments) + ", interest " + fmt(state.ledger.interest) +
    ", writeoffs " + fmt(state.ledger.writeoffs) + ".";
}

function currentView() {
  var checked = document.querySelector('input[name="view"]:checked');
  return checked ? checked.value : "timebank";
}

function effectiveBidNow(req) {
  var acct = state.accounts[req.client_id];
  var afford = state.tick <= acct.frozen_until
    ? Math.max(acct.balance, 0)
    : acct.balance + acct.credit_limit;
  var raw = req.bid !== null && req.bid !== undefined ? req.bid : req.urgency;
  return Math.min(Math.max(raw, 0), Math.max(afford, 0));
}

function renderQueue() {
  var view = currentView();
  document.getElementById("queue-view-name").textContent =
    view === "fifo" ? "FIFO" : "TimeBank";
  document.getElementById("queue-note").textContent = view === "fifo"
    ? "Same arrivals, first-come-first-served: sorted by arrival, then request id. No bids, no credits."
    : "Sorted by effective bid, highest first. Tie-break: earlier arrival, then request id.";
  var source = view === "fifo" ? state.fifoQueue.slice() : state.queue.slice();
  if (view === "fifo") {
    source.sort(function (a, b) {
      if (a.arrival !== b.arrival) return a.arrival - b.arrival;
      return a.req_id < b.req_id ? -1 : 1;
    });
  } else {
    source.sort(function (a, b) {
      var d = effectiveBidNow(b) - effectiveBidNow(a);
      if (d !== 0) return d;
      if (a.arrival !== b.arrival) return a.arrival - b.arrival;
      return a.req_id < b.req_id ? -1 : 1;
    });
  }
  var served = view === "fifo" ? (state.lastFifoServed || {}) : state.lastServed;
  var ol = document.getElementById("queue");
  ol.innerHTML = "";
  document.getElementById("queue-empty").hidden = source.length > 0;
  source.slice(0, 24).forEach(function (req) {
    var li = document.createElement("li");
    var waited = Math.max(0, state.tick - req.arrival);
    var text = req.req_id + " · " + clientName(req.client_id) +
      " · urgency " + fmt(req.urgency) +
      (view === "fifo" ? "" : " · effective bid " + fmt(effectiveBidNow(req))) +
      " · waited " + waited + (waited === 1 ? " tick" : " ticks") +
      " · " + req.remaining + " of " + req.size + " slots remaining";
    li.textContent = text;
    if (served[req.req_id]) {
      li.className = "served";
      var badge = document.createElement("span");
      badge.className = "badge";
      badge.textContent = "served last tick";
      li.appendChild(badge);
    } else if (state.last) {
      var badge2 = document.createElement("span");
      badge2.className = "badge";
      badge2.textContent = view === "fifo" ? "waiting" : "waiting, earning patience";
      li.appendChild(badge2);
    }
    ol.appendChild(li);
  });
  if (source.length > 24) {
    var more = document.createElement("li");
    more.className = "muted";
    more.textContent = "…and " + (source.length - 24) + " more queued requests.";
    ol.appendChild(more);
  }
}

function renderCounters() {
  var tb = mean(state.tbLatencies);
  var fifo = mean(state.fifoLatencies);
  document.getElementById("tb-mean").textContent = tb === null ? "—" : fmt(tb);
  document.getElementById("fifo-mean").textContent = fifo === null ? "—" : fmt(fifo);
  document.getElementById("tb-detail").textContent =
    state.tbLatencies.length + " completed · " + state.queue.length + " queued";
  document.getElementById("fifo-detail").textContent =
    state.fifoLatencies.length + " completed · " + state.fifoQueue.length + " queued";
  if (state.last) {
    document.getElementById("clearing-price").textContent = fmt(state.last.clearing_price);
    document.getElementById("clearing-detail").textContent =
      "Tick " + state.last.tick + ": " + state.last.allocations.length +
      " slot(s) allocated, " + state.last.completed.length + " request(s) completed.";
  } else {
    document.getElementById("clearing-price").textContent = "—";
    document.getElementById("clearing-detail").textContent = "No tick yet. Press Play or Step.";
  }
  document.getElementById("tick-count").textContent = String(state.tick);
}

function renderLastTick() {
  var box = document.getElementById("last-tick");
  if (!state.last) {
    box.innerHTML = '<p class="muted">Nothing has cleared yet.</p>';
    return;
  }
  var r = state.last;
  var lines = [];
  if (r.allocations.length) {
    lines.push("Allocated at clearing price " + fmt(r.clearing_price) + " credits/slot: " +
      r.allocations.map(function (id) {
        return id + " paid " + fmt(r.payments[id] || 0);
      }).join(", ") + ".");
  } else {
    lines.push("No slots allocated (empty queue or no affordable bids); clearing price " +
      fmt(r.clearing_price) + ".");
  }
  var patienceTotal = Object.keys(r.patience_paid).reduce(function (s, k) {
    return s + r.patience_paid[k];
  }, 0);
  lines.push("Patience paid to waiters: " + fmt(patienceTotal) + " credits total" +
    (Object.keys(r.patience_paid).length
      ? " (" + Object.keys(r.patience_paid).map(function (k) {
          return clientName(k) + " +" + fmt(r.patience_paid[k]);
        }).join(", ") + ")"
      : "") + ".");
  var interestTotal = Object.keys(r.interest_paid).reduce(function (s, k) {
    return s + r.interest_paid[k];
  }, 0);
  lines.push("Interest charged on debt: " + fmt(interestTotal) + " credits total.");
  if (r.completed.length) lines.push("Completed: " + r.completed.join(", ") + ".");
  r.defaultNotes.forEach(function (note) { lines.push(note); });
  box.innerHTML = "";
  lines.forEach(function (line) {
    var p = document.createElement("p");
    p.textContent = line;
    box.appendChild(p);
  });
}

function renderLog() {
  var ol = document.getElementById("log");
  ol.innerHTML = "";
  state.log.slice(0, 20).forEach(function (entry) {
    var li = document.createElement("li");
    if (entry.isDefault) li.className = "default-event";
    li.textContent = "Tick " + entry.tick + ": " + entry.text;
    ol.appendChild(li);
  });
}

function drawChart() {
  var canvas = document.getElementById("latency-chart");
  var ctx = canvas.getContext("2d");
  var W = canvas.width, H = canvas.height, pad = 28;
  ctx.clearRect(0, 0, W, H);
  var styles = getComputedStyle(document.documentElement);
  var ink = styles.getPropertyValue("--muted").trim() || "#666";
  var tbColor = styles.getPropertyValue("--saved").trim() || "#166534";
  var fifoColor = styles.getPropertyValue("--debt").trim() || "#9a3412";
  ctx.strokeStyle = ink;
  ctx.fillStyle = ink;
  ctx.font = "11px Georgia, serif";
  ctx.beginPath();
  ctx.moveTo(pad, 8); ctx.lineTo(pad, H - pad); ctx.lineTo(W - 8, H - pad);
  ctx.stroke();
  var pts = state.history.filter(function (h) { return h.tbMean !== null || h.fifoMean !== null; });
  if (pts.length < 2) {
    ctx.fillText("Run a few ticks to draw mean latency.", pad + 8, H / 2);
    return;
  }
  var maxY = 1;
  pts.forEach(function (h) {
    maxY = Math.max(maxY, h.tbMean || 0, h.fifoMean || 0);
  });
  maxY *= 1.15;
  function series(key, color, dashed) {
    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.setLineDash(dashed ? [6, 4] : []);
    ctx.beginPath();
    var started = false;
    pts.forEach(function (h, i) {
      if (h[key] === null) return;
      var x = pad + (W - pad - 12) * (i / (pts.length - 1));
      var y = (H - pad) - (H - pad - 12) * (h[key] / maxY);
      if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
    });
    ctx.stroke();
    ctx.setLineDash([]);
  }
  series("tbMean", tbColor, false);
  series("fifoMean", fifoColor, true);
  ctx.fillStyle = ink;
  ctx.fillText(fmt(maxY) + " ticks", 2, 16);
  ctx.fillText("tick " + pts[0].tick, pad, H - 8);
  var lastLabel = "tick " + pts[pts.length - 1].tick;
  ctx.fillText(lastLabel, W - 8 - ctx.measureText(lastLabel).width, H - 8);
}

function render() {
  renderAccounts();
  renderQueue();
  renderCounters();
  renderLastTick();
  renderLog();
  drawChart();
}

/* --- Controls --- */
function setPlaying(play) {
  var btn = document.getElementById("btn-play");
  if (play && !timer) {
    timer = window.setInterval(step, 900);
    btn.textContent = "Pause";
    btn.setAttribute("aria-pressed", "true");
    document.getElementById("run-state").textContent = "Running";
  } else if (!play && timer) {
    window.clearInterval(timer);
    timer = null;
    btn.textContent = "Play";
    btn.setAttribute("aria-pressed", "false");
    document.getElementById("run-state").textContent = "Paused";
  }
}

function syncOutputs() {
  var p = params();
  document.getElementById("out-interest").textContent =
    fmt(p.interestRate * 100) + "% per tick";
  document.getElementById("out-patience").textContent =
    fmt(p.patienceRate) + " credits / waiting request / tick";
  document.getElementById("out-capacity").textContent =
    p.capacity + (p.capacity === 1 ? " slot / tick" : " slots / tick");
}

function init() {
  resetState();
  syncOutputs();
  render();

  document.getElementById("btn-play").addEventListener("click", function () {
    setPlaying(!timer);
  });
  document.getElementById("btn-step").addEventListener("click", function () {
    setPlaying(false);
    step();
  });
  document.getElementById("btn-reset").addEventListener("click", function () {
    setPlaying(false);
    resetState();
    render();
  });
  ["slider-interest", "slider-patience", "slider-capacity"].forEach(function (id) {
    document.getElementById(id).addEventListener("input", syncOutputs);
  });
  document.querySelectorAll('input[name="view"]').forEach(function (radio) {
    radio.addEventListener("change", renderQueue);
  });

  document.addEventListener("keydown", function (ev) {
    var tag = (ev.target && ev.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (ev.key === " " && tag !== "BUTTON") {
      ev.preventDefault();
      setPlaying(!timer);
    } else if (ev.key === "." || ev.key === "ArrowRight") {
      setPlaying(false);
      step();
    } else if (ev.key === "r" || ev.key === "R") {
      setPlaying(false);
      resetState();
      render();
    } else if (ev.key === "1" || ev.key === "2") {
      var value = ev.key === "1" ? "timebank" : "fifo";
      var radio = document.querySelector('input[name="view"][value="' + value + '"]');
      if (radio) { radio.checked = true; renderQueue(); }
    }
  });

  /* Loading state first, then reveal. Reduced motion: no delay, no autoplay. */
  window.setTimeout(function () {
    document.getElementById("loading").hidden = true;
    document.getElementById("app").hidden = false;
    drawChart();
    if (!reducedMotion) setPlaying(true);
  }, reducedMotion ? 0 : 350);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
