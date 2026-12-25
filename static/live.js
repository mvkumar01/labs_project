/* live.js — /live status polling + mode/kill controls.
   Filenames are live.* so they never overwrite labs.*.
   This script only POSTs to config-mutating routes; it never places orders. */
(function () {
  "use strict";

  var CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";

  function post(url) {
    return fetch(url, {
      method: "POST",
      headers: { "X-CSRF-Token": CSRF, "Accept": "application/json" },
    }).then(function (r) {
      return r.json().then(function (j) { return { ok: r.ok, status: r.status, body: j }; });
    });
  }

  function postJson(url, body) {
    return fetch(url, {
      method: "POST",
      headers: { "X-CSRF-Token": CSRF, "Accept": "application/json", "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    }).then(function (r) {
      return r.json().then(function (j) { return { ok: r.ok, status: r.status, body: j }; });
    });
  }

  // ── Strategies on this account ──────────────────────────────────────────
  var slotsEditing = false;   // keep typed priorities / % while the 4 s poll runs
  var slotsTicked = {};       // ticked strategies survive the 4 s re-render
  var slotsLast = [];         // the last status rows (names for confirms)

  function slotButton(label, cls, onClick) {
    var b = document.createElement("button");
    b.className = "btn btn-mini " + cls;
    b.textContent = label;
    b.addEventListener("click", onClick);
    return b;
  }

  function slotAction(url, slot, confirmMsg) {
    if (confirmMsg && !window.confirm(confirmMsg)) return;
    postJson(url, { slot: slot }).then(function (res) {
      if (!res.ok) window.alert("Failed: " + ((res.body && res.body.error) || res.status));
      if (url === "/live/slots/select" && res.ok) { window.location.reload(); return; }
      refreshStatus();
    });
  }

  // A position closed by hand in the broker's app (live/hand_close.py): what is unclear, the day's pause, and the
  // exit price the bot could not read. Redrawn only when it changes, so a half-typed price is not wiped.
  var handCloseShown = "";
  function istInput(iso) {
    var d = iso ? new Date(iso) : null;
    return d && !isNaN(d) ? new Date(d.getTime() + 330 * 60000).toISOString().slice(0, 16) : "";
  }
  function renderHandClose(list) {
    var box = document.getElementById("hand-close");
    if (!box) return;
    var key = JSON.stringify(list.map(function (x) { return [x.id, x.display, x.hand_close]; }));
    if (key === handCloseShown) return;
    handCloseShown = key;
    box.innerHTML = "";
    list.forEach(function (x) {
      var h = x.hand_close || {}, name = x.display || x.strategy;
      function line(text) {
        var row = document.createElement("div");
        row.className = "btn-row reconcile-warning"; row.style.marginTop = "8px";
        var span = document.createElement("span"); span.textContent = text; row.appendChild(span);
        box.appendChild(row);
        return row;
      }
      if (h.note) line(name + ": " + h.note);
      if (h.paused) {
        line(name + ": you closed its position by hand today, so it takes no new entry today.")
          .appendChild(slotButton("Trade again today", "btn-warn", function () {
            slotAction("/live/slots/trade_again", x.id, "Let " + name + " take new entries again today?");
          }));
      }
      (h.unpriced || []).forEach(function (u) {
        var row = line(name + ": " + u.symbol + " × " + u.qty + ", entry " + u.entry_price + " on " + istInput(u.entry_time).replace("T", " ") +
                       ", was closed outside the bot. Enter the exit price from your broker's records:");
        var price = document.createElement("input"), when = document.createElement("input"), msg = document.createElement("span");
        price.type = "number"; price.min = "0"; price.step = "0.05"; price.placeholder = "exit price"; price.style.width = "110px";
        price.setAttribute("aria-label", "Exit price of " + u.symbol);
        when.type = "datetime-local"; when.value = istInput(u.seen_at);
        when.setAttribute("aria-label", "Exit time of " + u.symbol);
        row.appendChild(price); row.appendChild(when);
        row.appendChild(slotButton("Save", "btn-primary", function () {
          postJson("/live/slots/exit_price", { slot: x.id, id: u.id, price: price.value, when: when.value }).then(function (res) {
            if (!res.ok) { msg.textContent = (res.body && res.body.error) || "Not saved"; return; }
            refreshStatus();
          });
        }));
        row.appendChild(msg);
      });
    });
  }

  function renderSlots(s) {
    if (s.slots) renderHandClose(s.slots);
    var body = document.getElementById("slots-body");
    if (!body || !s.slots || slotsEditing) return;
    var acct = s.account || {};
    var state = document.getElementById("account-state");
    if (state) {
      state.textContent = acct.kill_switch ? "HALTED" : (acct.loss_cap_hit ? "LOSS CAP HIT" : "OK");
      state.className = "v " + (acct.kill_switch || acct.loss_cap_hit ? "neg" : "pos");
    }
    setText("account-note", acct.loss_cap ? ("loss cap ₹" + Number(acct.loss_cap).toLocaleString("en-IN")) : "no account loss cap");
    var banner = document.getElementById("account-kill-banner");
    if (banner) banner.style.display = acct.kill_switch ? "block" : "none";
    var cap = document.getElementById("account-loss-cap");
    if (cap && document.activeElement !== cap) cap.value = acct.loss_cap || "";
    body.innerHTML = "";
    slotsLast = s.slots;
    s.slots.forEach(function (x) {
      var row = document.createElement("tr");
      if (x.selected) row.style.fontWeight = "600";
      var tickTd = document.createElement("td");
      var tick = document.createElement("input");
      tick.type = "checkbox"; tick.className = "slot-tick"; tick.dataset.slot = x.id;
      tick.checked = !!slotsTicked[x.id];
      tick.addEventListener("change", function () { slotsTicked[x.id] = tick.checked; });
      tickTd.appendChild(tick); row.appendChild(tickTd);
      var pick = document.createElement("td");
      if (x.selected) { pick.textContent = "▶"; }
      else { pick.appendChild(slotButton("Select", "btn-ghost", function () { slotAction("/live/slots/select", x.id); })); }
      row.appendChild(pick);
      addCell(row, x.display || x.strategy);
      addCell(row, x.mode + (x.kill_switch ? " · KILLED" : ""));
      var pr = document.createElement("td");
      var prIn = document.createElement("input");
      prIn.type = "number"; prIn.min = "1"; prIn.step = "1"; prIn.style.width = "56px";
      prIn.value = x.priority; prIn.dataset.slot = x.id; prIn.className = "slot-priority";
      pr.appendChild(prIn); row.appendChild(pr);
      var pc = document.createElement("td");
      var pcIn = document.createElement("input");
      pcIn.type = "number"; pcIn.min = "0"; pcIn.max = "100"; pcIn.step = "1"; pcIn.style.width = "64px";
      pcIn.placeholder = "all"; pcIn.value = x.capital_pct === null ? "" : x.capital_pct;
      pcIn.dataset.slot = x.id; pcIn.className = "slot-pct";
      pc.appendChild(pcIn); row.appendChild(pc);
      [prIn, pcIn].forEach(function (el) {
        el.addEventListener("focus", function () { slotsEditing = true; });
      });
      addCell(row, String(x.lots));
      addCell(row, x.open ? (x.side + " " + x.symbol + " × " + x.qty + (x.dry ? " (DRY)" : "") + (x.exit_pending ? " · exit sent" : "")) : "flat");
      addCell(row, fmtRs(x.today_pnl_live), Number(x.today_pnl_live) >= 0 ? "pos" : "neg");
      addCell(row, fmtRs(x.today_pnl_dry), Number(x.today_pnl_dry) >= 0 ? "pos" : "neg");
      var act = document.createElement("td");
      if (x.can_exit && !x.exit_pending) {
        act.appendChild(slotButton("Exit", "btn-warn", function () {
          slotAction("/live/slots/exit", x.id, "Exit " + (x.display || x.name) + "'s position " + x.symbol + " × " + x.qty + " now? Only this strategy's quantity is sold; it keeps trading on its next signal.");
        }));
      }
      if (x.name !== "main" && !x.open && x.mode === "DISARMED") {
        act.appendChild(slotButton("Remove", "btn-ghost", function () {
          slotAction("/live/slots/remove", x.id, "Remove " + (x.display || x.name) + " from this account? Its past trades stay in the history.");
        }));
      }
      row.appendChild(act);
      body.appendChild(row);
    });
    var sel = s.slots.filter(function (x) { return x.selected; })[0];
    if (sel && acct.several) {
      var nm = sel.display || sel.strategy;
      var labels = { "btn-arm-dry": "Arm DRY-RUN: ", "btn-arm-live": "Arm LIVE: ", "btn-disarm": "Disarm: ",
                     "btn-kill": "KILL: ", "btn-resume": "Clear Kill: " };
      Object.keys(labels).forEach(function (id) { var b = document.getElementById(id); if (b) b.textContent = labels[id] + nm; });
    }
  }

  function selectedName() {
    var sel = slotsLast.filter(function (x) { return x.selected; })[0];
    return sel ? (sel.display || sel.strategy) : "this strategy";
  }

  function bulk(action) {
    var ids = Object.keys(slotsTicked).filter(function (k) { return slotsTicked[k]; });
    var names = slotsLast.filter(function (x) { return ids.indexOf(x.id) >= 0; }).map(function (x) { return x.display || x.strategy; });
    if (!names.length) { window.alert("Tick the strategies first."); return; }
    var verb = { dry: "Arm DRY-RUN", live: "Arm LIVE (real orders permitted)", disarm: "Disarm" }[action];
    if (!window.confirm(verb + ":\n\n" + names.join("\n") + "\n\nContinue?")) return;
    setText("slots-bulk-result", "Working…");
    postJson("/live/slots/bulk", { action: action, slots: ids }).then(function (res) {
      var b = res.body || {};
      if (!b.results) { setText("slots-bulk-result", "Failed: " + (b.error || res.status)); return; }
      setText("slots-bulk-result", b.results.map(function (r) {
        return (r.ok ? "✓ " : "✖ ") + r.strategy + ": " + (r.ok ? r.mode : (r.error || "failed"));
      }).join("  ·  "));
      refreshStatus();
    });
  }

  function saveSlots() {
    var rows = {};
    document.querySelectorAll(".slot-priority").forEach(function (el) {
      rows[el.dataset.slot] = rows[el.dataset.slot] || {};
      rows[el.dataset.slot].priority = el.value;
    });
    document.querySelectorAll(".slot-pct").forEach(function (el) {
      rows[el.dataset.slot] = rows[el.dataset.slot] || {};
      rows[el.dataset.slot].capital_pct = el.value === "" ? null : el.value;
    });
    var cap = document.getElementById("account-loss-cap");
    postJson("/live/slots/settings", { slots: rows, account_loss_cap: cap && cap.value !== "" ? cap.value : null })
      .then(function (res) {
        if (!res.ok) { window.alert("Not saved: " + ((res.body && res.body.error) || res.status)); return; }
        slotsEditing = false;
        refreshStatus();
      });
  }

  function wireSlots() {
    if (!document.getElementById("slots-card")) return;
    var save = document.getElementById("btn-slots-save");
    if (save) save.addEventListener("click", saveSlots);
    ["dry", "live", "disarm"].forEach(function (a) {
      var b = document.getElementById("btn-bulk-" + a);
      if (b) b.addEventListener("click", function () { bulk(a); });
    });
    var tickAll = document.getElementById("slots-tick-all");
    if (tickAll) tickAll.addEventListener("change", function () {
      slotsLast.forEach(function (x) { slotsTicked[x.id] = tickAll.checked; });
      document.querySelectorAll(".slot-tick").forEach(function (el) { el.checked = tickAll.checked; });
    });
    var add = document.getElementById("btn-slot-add");
    if (add) add.addEventListener("click", function () {
      var preset = (document.getElementById("slot-new-preset") || {}).value || "";
      if (!preset) { window.alert("Choose the strategy to add."); return; }
      postJson("/live/slots/add", { preset: preset }).then(function (res) {
        if (!res.ok) { window.alert("Not added: " + ((res.body && res.body.error) || res.status)); return; }
        window.location.href = res.body.configure;
      });
    });
    var exitAll = document.getElementById("btn-exit-all");
    if (exitAll) exitAll.addEventListener("click", function () {
      if (!window.confirm("Exit every strategy's open position on this account now? Each sells only its own quantity.")) return;
      postJson("/live/slots/exit_all", {}).then(function (res) {
        var b = res.body || {};
        if (!res.ok) window.alert("Failed: " + (b.error || res.status));
        else if ((b.skipped || []).length) window.alert("Not sent:\n" + b.skipped.join("\n"));
        refreshStatus();
      });
    });
    var kill = document.getElementById("btn-account-kill");
    if (kill) kill.addEventListener("click", function () {
      if (!window.confirm("ACCOUNT KILL: halt every strategy on this account (no entries or exits)?")) return;
      postJson("/live/slots/account_kill", {}).then(refreshStatus);
    });
    var resume = document.getElementById("btn-account-resume");
    if (resume) resume.addEventListener("click", function () {
      if (!window.confirm("Clear the account kill switch?")) return;
      postJson("/live/slots/account_resume", {}).then(refreshStatus);
    });
    var check = document.getElementById("btn-slots-check");
    if (check) check.addEventListener("click", function () {
      check.disabled = true;
      setText("slots-check", "Reading the broker positions…");
      postJson("/live/slots/check", {}).then(function (res) {
        var b = res.body || {};
        if (!res.ok) { setText("slots-check", "Check failed: " + (b.error || res.status)); return; }
        setText("slots-check", b.mismatches.length ? ("Differs: " + b.mismatches.map(function (m) {
          return m.symbol + " broker " + m.broker_qty + " vs strategies " + m.slots_qty;
        }).join("; ")) : "Broker positions match the strategies' recorded lots.");
      }).finally(function () { check.disabled = false; });
    });
  }

  function fmtRs(v) {
    var n = Number(v || 0);
    return (n >= 0 ? "+" : "-") + "₹" + Math.abs(n).toLocaleString("en-IN");
  }

  function fmtMoney(v) {
    if (v === null || v === undefined || v === "") return "--";
    return "\u20b9" + Number(v || 0).toLocaleString("en-IN", { maximumFractionDigits: 0 });
  }

  function fmtPrice(v) {
    if (v === null || v === undefined || v === "") return "--";
    return Number(v || 0).toLocaleString("en-IN", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }

  function fmtTime(v) {
    if (!v) return "";
    var text = String(v).trim();
    var iso = text.indexOf("T") >= 0 ? text : text.replace(" ", "T");
    if (!/[zZ]$/.test(iso) && !/[+-]\d\d:\d\d$/.test(iso)) iso += "Z";
    var d = new Date(iso);
    if (Number.isNaN(d.getTime())) return text.replace("T", " ").slice(0, 19);
    var parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: "Asia/Kolkata",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    }).formatToParts(d).reduce(function (acc, part) {
      acc[part.type] = part.value;
      return acc;
    }, {});
    return parts.year + "-" + parts.month + "-" + parts.day + " " +
      parts.hour + ":" + parts.minute + ":" + parts.second + " IST";
  }

  function addCell(row, text, className) {
    var td = document.createElement("td");
    td.textContent = text;
    if (className) td.className = className;
    row.appendChild(td);
  }

  function setText(id, value, className) {
    var el = document.getElementById(id);
    if (!el) return;
    el.textContent = value;
    if (className !== undefined) el.className = className;
  }

  function selectedDateRange() {
    var from = document.getElementById("trade-date-from");
    var to = document.getElementById("trade-date-to");
    return {
      from: from && from.value ? from.value : "",
      to: to && to.value ? to.value : ""
    };
  }

  function statusUrl() {
    var r = selectedDateRange();
    var params = [];
    if (r.from) params.push("date_from=" + encodeURIComponent(r.from));
    if (r.to) params.push("date_to=" + encodeURIComponent(r.to));
    return params.length ? "/live/status?" + params.join("&") : "/live/status";
  }

  function applyFunds(s) {
    var funds = document.getElementById("stat-funds");
    if (funds) funds.textContent = fmtMoney(s.funds_available);
    var fundsNote = document.getElementById("stat-funds-note");
    if (fundsNote) {
      fundsNote.textContent = s.funds_error
        ? s.funds_error
        : (s.funds_updated_at
          ? (s.funds_available === null || s.funds_available === undefined ? "funds unavailable" : "refreshed")
          : "");
    }
  }

  function applyConnectionStatus(s) {
    var status = document.getElementById("conn-status");
    if (status && s.connection_status) status.textContent = s.connection_status;
    var relogin = document.getElementById("zerodha-relogin-banner");
    if (relogin) {
      var broker = (s.broker || relogin.getAttribute("data-broker") || "").toLowerCase();
      relogin.style.display = (broker === "zerodha" && s.connection_status !== "connected")
        ? "flex"
        : "none";
    }
  }

  function applyModeBanner(mode) {
    var b = document.getElementById("mode-banner");
    if (!b) return;
    b.className = "mode-banner mode-" + mode;
    var v = b.querySelector(".mode-value");
    if (v) v.textContent = mode;
  }

  function renderOrders(orders) {
    var tb = document.querySelector("#orders-body");
    if (!tb) return;
    tb.innerHTML = "";
    if (!orders || !orders.length) {
      tb.innerHTML = '<tr><td colspan="8" style="color:var(--c-64748b)">No orders yet.</td></tr>';
      return;
    }
    orders.forEach(function (o) {
      var tr = document.createElement("tr");
      var tag = o.dry_run
        ? '<span class="tag-dry">DRY</span>'
        : '<span class="tag-live">LIVE</span>';
      // PnL only exists for round-trip EXIT rows; ENTER (and unmatched) show --.
      var pnlCell = (o.net_pnl === null || o.net_pnl === undefined)
        ? '<td class="pnl-cell">--</td>'
        : '<td class="pnl-cell ' + (Number(o.net_pnl) >= 0 ? "pos" : "neg") + '">' +
            fmtRs(o.net_pnl) + "</td>";
      tr.innerHTML =
        "<td>" + fmtTime(o.created_at) + "</td>" +
        "<td>" + (o.action || "") + " " + (o.side || "") + "</td>" +
        "<td>" + (o.symbol || "") + "</td>" +
        "<td>" + (o.qty || 0) + "</td>" +
        "<td>" + (o.status || "") + "</td>" +
        pnlCell +
        '<td class="strategy-cell"></td>' +
        "<td>" + tag + "</td>";
      tr.querySelector(".strategy-cell").textContent = o.strategy_name || o.strategy_version || "";
      tb.appendChild(tr);
    });
  }

  function renderTrades(trades) {
    var tb = document.querySelector("#trades-body");
    if (!tb) return;
    tb.innerHTML = "";
    if (!trades || !trades.length) {
      tb.innerHTML = '<tr><td colspan="12" style="color:var(--c-64748b)">No completed trades for this date.</td></tr>';
      return;
    }
    trades.forEach(function (t) {
      var tr = document.createElement("tr");
      addCell(tr, fmtTime(t.exit_time || t.entry_time));
      addCell(tr, t.side || "");
      addCell(tr, t.symbol || "");
      addCell(tr, String(t.qty || 0));
      addCell(tr, fmtPrice(t.entry_price));
      addCell(tr, fmtPrice(t.exit_price));
      addCell(tr, t.gross_pnl === null || t.gross_pnl === undefined ? "--" : fmtRs(t.gross_pnl),
        Number(t.gross_pnl || 0) >= 0 ? "pos" : "neg");
      addCell(tr, t.charges_total === null || t.charges_total === undefined ? "--" : fmtMoney(t.charges_total));
      addCell(tr, fmtRs(t.pnl), Number(t.pnl || 0) >= 0 ? "pos" : "neg");
      addCell(tr, t.reason || "");
      addCell(tr, t.strategy_name || t.strategy || "");

      var td = document.createElement("td");
      td.innerHTML = t.dry_run
        ? '<span class="tag-dry">DRY</span>'
        : '<span class="tag-live">LIVE</span>';
      tr.appendChild(td);
      tb.appendChild(tr);
    });
  }

  function applyTradeHistory(s) {
    var fromInput = document.getElementById("trade-date-from");
    if (fromInput && s.date_from && !fromInput.value) fromInput.value = s.date_from;
    var toInput = document.getElementById("trade-date-to");
    if (toInput && s.date_to && !toInput.value) toInput.value = s.date_to;

    var pnl = document.getElementById("trade-pnl");
    if (pnl) {
      pnl.textContent = fmtRs(s.live_pnl);
      pnl.className = "v " + (Number(s.live_pnl || 0) >= 0 ? "pos" : "neg");
    }
    var count = document.getElementById("trade-count");
    if (count) {
      var n = Number(s.live_count || 0);
      count.textContent = n.toLocaleString("en-IN") + (n === 1 ? " trade" : " trades");
    }
    var pnlDry = document.getElementById("trade-pnl-dry");
    if (pnlDry) {
      pnlDry.textContent = fmtRs(s.dry_pnl);
      pnlDry.className = "v " + (Number(s.dry_pnl || 0) >= 0 ? "pos" : "neg");
    }
    var countDry = document.getElementById("trade-count-dry");
    if (countDry) {
      var nd = Number(s.dry_count || 0);
      countDry.textContent = nd.toLocaleString("en-IN") + (nd === 1 ? " trade" : " trades");
    }
    renderTrades(s.trades);
  }

  function applyOpenMtm(s) {
    var mtm = s.open_mtm || {};
    if (!document.getElementById("open-mtm-card")) return;
    if (!mtm.open) {
      setText("open-mtm-sub", "No open position.");
      setText("open-mtm-net", "--", "v");
      setText("open-mtm-updated", "");
      setText("open-mtm-symbol", "--");
      setText("open-mtm-qty", "--");
      setText("open-mtm-entry", "--");
      setText("open-mtm-ltp", "--");
      setText("open-mtm-gross", "--");
      setText("open-mtm-charges", "--");
      return;
    }

    var mode = mtm.dry_run ? "DRY" : "LIVE";
    setText("open-mtm-sub", mode + " " + (mtm.side || "") + " opened " + fmtTime(mtm.entry_time));
    setText("open-mtm-symbol", mtm.symbol || "--");
    setText("open-mtm-qty", String(mtm.qty || 0));
    setText("open-mtm-entry", fmtPrice(mtm.entry_price));

    if (!mtm.ltp_available) {
      setText("open-mtm-net", "--", "v");
      setText("open-mtm-updated", mtm.error ? "LTP unavailable: " + mtm.error : "LTP unavailable");
      setText("open-mtm-ltp", "--");
      setText("open-mtm-gross", "--");
      setText("open-mtm-charges", "--");
      return;
    }

    setText("open-mtm-ltp", fmtPrice(mtm.latest_price));
    setText("open-mtm-gross", fmtRs(mtm.gross_pnl));
    setText("open-mtm-charges", fmtMoney(mtm.charges_total));
    setText("open-mtm-net", fmtRs(mtm.net_pnl),
      "v " + (Number(mtm.net_pnl || 0) >= 0 ? "pos" : "neg"));
    setText("open-mtm-updated", mtm.latest_time ? "updated " + fmtTime(mtm.latest_time) : "");
  }

  function applyDayTarget(s) {
    var card = document.getElementById("day-target-card");
    var t = s.day_target;
    if (!card) return;
    card.hidden = !t;
    if (!t) return;
    setText("day-target-sub", t.strategy + " (" + t.mode + ")" +
      (t.bank_regardless_of_book ? " - banks at the target whatever the running book" : ""));
    setText("day-target-pct", t.pct + "%");
    setText("day-target-rs", t.target_rs === null ? "set at the first entry" : fmtRs(t.target_rs));
    setText("day-target-capital", t.capital_rs === null ? "--" : fmtMoney(t.capital_rs));
    setText("day-target-realized", fmtRs(t.realized_rs), Number(t.realized_rs || 0) >= 0 ? "pos" : "neg");
    setText("day-target-trades", String(t.trades || 0));
    setText("day-target-state", t.banked ? "Banked" : "Not banked", "v " + (t.banked ? "pos" : ""));
    setText("day-target-note", t.banked ? "no new entries today" : "trading");
  }

  function refreshStatus() {
    fetch(statusUrl(), { headers: { "Accept": "application/json" } })
      .then(function (r) { return r.json(); })
      .then(function (s) {
        applyModeBanner(s.mode);
        applyConnectionStatus(s);

        var kill = document.getElementById("kill-banner");
        if (kill) kill.style.display = s.kill_switch ? "block" : "none";

        var rec = document.getElementById("reconcile-banner");
        if (rec) {
          if (false && !s.reconcile_ok) {  // reconcile banner retired 2026-10-28
            rec.style.display = "block";
            rec.textContent = "Reconciliation mismatch: " + (s.reconcile_warning || "new entries blocked");
          } else {
            rec.style.display = "none";
          }
        }

        var pnl = document.getElementById("stat-pnl");
        if (pnl) {
          pnl.textContent = fmtRs(s.today_pnl_live !== undefined ? s.today_pnl_live : s.today_pnl);
          pnl.className = "v " + (Number(s.today_pnl_live !== undefined ? s.today_pnl_live : s.today_pnl) >= 0 ? "pos" : "neg");
          var pnlDryNote = document.getElementById("stat-pnl-dry");
          if (pnlDryNote) pnlDryNote.textContent = "DRY " + fmtRs(s.today_pnl_dry || 0);
        }
        var cap = document.getElementById("stat-cap");
        if (cap) cap.textContent = "₹" + Number(s.daily_loss_cap || 0).toLocaleString("en-IN");
        var lots = document.getElementById("stat-lots");
        if (lots) lots.textContent = s.lots;

        applyFunds(s);

        renderOrders(s.last_orders);
        applyTradeHistory(s);
        applyOpenMtm(s);
        applyDayTarget(s);
        renderSlots(s);
      })
      .catch(function () { /* transient; next poll retries */ });
  }

  function wireButton(id, url, confirmMsg, afterReloadOnFail) {
    var el = document.getElementById(id);
    if (!el) return;
    el.addEventListener("click", function () {
      var msg = typeof confirmMsg === "function" ? confirmMsg() : confirmMsg;
      if (msg && !window.confirm(msg)) return;
      el.disabled = true;
      post(url).then(function (res) {
        if (!res.ok && res.body && res.body.failed_gates) {
          var brokerGateFailedEarly = res.body.failed_gates.some(function (g) {
            return g.name === "broker_connected";
          });
          if (res.body.broker === "zerodha" && brokerGateFailedEarly && res.body.relogin_url) {
            if (window.confirm("Zerodha session is not connected. Re-login to Kite now?")) {
              window.location.href = res.body.relogin_url;
              return;
            }
          }
          var lines = res.body.failed_gates.map(function (g) {
            return "✖ " + g.name + ": " + g.detail;
          }).join("\n");
          window.alert("Cannot arm LIVE — gates failed:\n\n" + lines);
        } else if (!res.ok && res.body && res.body.error) {
          window.alert("Failed: " + res.body.error);
        }
        refreshStatus();
      }).finally(function () { el.disabled = false; });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    wireButton("btn-arm-dry", "/live/arm_dry_run");
    wireButton("btn-arm-live", "/live/arm", function () {
      return "Arm LIVE for " + selectedName() + "? Real orders become permitted (still gated). Continue?"; });
    wireButton("btn-disarm", "/live/disarm", function () { return "Disarm " + selectedName() + "?"; });
    wireButton("btn-kill", "/live/kill", function () {
      return "Trigger KILL SWITCH for " + selectedName() + "? Halts its new activity immediately."; });
    wireButton("btn-resume", "/live/resume", "Clear the kill switch?");
    wireSlots();

    var refreshFunds = document.getElementById("btn-refresh-funds");
    if (refreshFunds) {
      refreshFunds.addEventListener("click", function () {
        refreshFunds.disabled = true;
        post("/live/refresh_funds").then(function (res) {
          if (res.body) {
            applyFunds(res.body);
            applyConnectionStatus(res.body);
          }
          if (!res.ok && res.body && res.body.error) {
            window.alert("Funds refresh failed: " + res.body.error);
          }
        }).finally(function () { refreshFunds.disabled = false; });
      });
    }

    var tradeFrom = document.getElementById("trade-date-from");
    if (tradeFrom) tradeFrom.addEventListener("change", refreshStatus);
    var tradeTo = document.getElementById("trade-date-to");
    if (tradeTo) tradeTo.addEventListener("change", refreshStatus);

    // Broker selector highlight (connect page).
    var radios = document.querySelectorAll('input[name="broker"]');
    radios.forEach(function (r) {
      r.addEventListener("change", function () {
        document.querySelectorAll(".broker-option").forEach(function (o) {
          o.classList.remove("selected");
        });
        var card = r.closest(".broker-option");
        if (card) card.classList.add("selected");
      });
    });

    if (document.getElementById("mode-banner")) {
      refreshStatus();
      setInterval(refreshStatus, 4000);
    }
  });
})();
