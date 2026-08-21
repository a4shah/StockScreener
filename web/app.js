/* New Highs Momentum Screener - static client.
   Reads data/latest.json, filters and sorts entirely in the browser. */
(function () {
  "use strict";

  // Works whether the page is served from the repo root or from a built _site.
  var DATA_PATHS = ["./data/latest.json", "../data/latest.json", "latest.json"];

  var state = {
    payload: null,
    rows: [],
    view: [],
    // Default view leads with analyst upside; names without a price target
    // have a null here and sink to the bottom.
    sortKey: "gain_to_target",
    sortDir: -1
  };

  // ------------------------------------------------------------ formatting
  function num(v, dp) {
    if (v === null || v === undefined || isNaN(v)) return "–";
    return Number(v).toLocaleString(undefined, {
      minimumFractionDigits: dp, maximumFractionDigits: dp
    });
  }
  function pct(v) {
    if (v === null || v === undefined || isNaN(v)) return "–";
    return (v > 0 ? "+" : "") + Number(v).toFixed(1) + "%";
  }
  function compact(v) {
    if (v === null || v === undefined || isNaN(v)) return "–";
    var a = Math.abs(v);
    if (a >= 1e12) return (v / 1e12).toFixed(2) + "T";
    if (a >= 1e9) return (v / 1e9).toFixed(1) + "B";
    if (a >= 1e6) return (v / 1e6).toFixed(1) + "M";
    if (a >= 1e3) return (v / 1e3).toFixed(0) + "K";
    return String(Math.round(v));
  }
  function signClass(v) {
    if (v === null || v === undefined || isNaN(v)) return "";
    return v > 0 ? "up" : (v < 0 ? "down" : "");
  }
  function esc(s) {
    return String(s === null || s === undefined ? "" : s).replace(
      /[&<>"']/g,
      function (c) {
        return { "&": "&amp;", "<": "&lt;", ">": "&gt;",
                 '"': "&quot;", "'": "&#39;" }[c];
      }
    );
  }

  function sparkSVG(values) {
    if (!values || values.length < 2) return "";
    var w = 90, h = 26, pad = 2;
    var min = Math.min.apply(null, values), max = Math.max.apply(null, values);
    var span = (max - min) || 1;
    var step = (w - pad * 2) / (values.length - 1);
    var pts = values.map(function (v, i) {
      var x = pad + i * step;
      var y = pad + (h - pad * 2) * (1 - (v - min) / span);
      return x.toFixed(1) + "," + y.toFixed(1);
    }).join(" ");
    var rising = values[values.length - 1] >= values[0];
    var stroke = rising ? "var(--up)" : "var(--down)";
    return '<svg class="spark" viewBox="0 0 ' + w + " " + h + '" ' +
           'preserveAspectRatio="none" aria-hidden="true">' +
           '<polyline points="' + pts + '" fill="none" stroke="' + stroke +
           '" stroke-width="1.5" stroke-linejoin="round" stroke-linecap="round"/>' +
           "</svg>";
  }

  // --------------------------------------------------------------- columns
  var COLUMNS = [
    { key: "symbol", label: "Symbol", left: true, cell: function (r) {
        var yh = "https://finance.yahoo.com/quote/" + encodeURIComponent(r.symbol);
        return '<span class="sym"><a href="' + yh + '" target="_blank" ' +
               'rel="noopener noreferrer">' + esc(r.symbol) + "</a></span>";
      } },
    { key: "name", label: "Name", left: true, cls: "name col-opt",
      cell: function (r) { return esc(r.name); } },
    { key: "country", label: "Mkt", left: true, cls: "col-opt",
      cell: function (r) { return esc(r.country); } },
    { key: "price", label: "Price", cell: function (r) {
        return num(r.price, 2) + (r.currency === "CAD" ? " C$" : "");
      } },
    { key: "new_high_count", label: "New Highs", title:
        "Days in the last 252 sessions that closed at a new 52-week high",
      cell: function (r) {
        var max = state.maxCount || 1;
        var w = Math.max(2, Math.round((r.new_high_count / max) * 100));
        return '<div class="count"><div class="bar" style="width:' + w +
               '%"></div><span>' + r.new_high_count +
               (r.complete ? "" : "*") + "</span></div>";
      } },
    { key: "days_since_new_high", label: "Last High",
      title: "Trading days since the most recent new 52-week high",
      cell: function (r) {
        return r.days_since_new_high === null ? "–"
             : r.days_since_new_high + "d";
      } },
    { key: "above_sma", label: "100d SMA", cell: function (r) {
        return r.above_sma
          ? '<span class="pill above">ABOVE</span>'
          : '<span class="pill below">BELOW</span>';
      } },
    { key: "pct_vs_sma", label: "vs SMA", cell: function (r) {
        return '<span class="' + signClass(r.pct_vs_sma) + '">' +
               pct(r.pct_vs_sma) + "</span>";
      } },
    { key: "days_above_sma", label: "Held", cls: "col-opt",
      title: "Consecutive sessions on the current side of the 100-day SMA",
      cell: function (r) {
        return r.days_above_sma === null ? "–" : r.days_above_sma + "d";
      } },
    { key: "ret_1m", label: "1M", cell: function (r) {
        return '<span class="' + signClass(r.ret_1m) + '">' + pct(r.ret_1m) + "</span>";
      } },
    { key: "ret_3m", label: "3M", cls: "col-opt", cell: function (r) {
        return '<span class="' + signClass(r.ret_3m) + '">' + pct(r.ret_3m) + "</span>";
      } },
    { key: "ret_6m", label: "6M", cls: "col-opt", cell: function (r) {
        return '<span class="' + signClass(r.ret_6m) + '">' + pct(r.ret_6m) + "</span>";
      } },
    { key: "pct_off_52w_high", label: "Off 52w", cls: "col-opt",
      cell: function (r) {
        return '<span class="' + signClass(r.pct_off_52w_high) + '">' +
               pct(r.pct_off_52w_high) + "</span>";
      } },
    { key: "avg_volume", label: "ADV 20d", cell: function (r) {
        return compact(r.avg_volume);
      } },
    { key: "market_cap_usd", label: "Mkt Cap",
      title: "Market capitalisation, converted to USD so US and Canadian " +
             "listings sort against each other",
      cell: function (r) { return compact(r.market_cap_usd); } },
    { key: "forward_pe", label: "Fwd P/E",
      title: "Forward price/earnings (Yahoo Finance)",
      cell: function (r) { return num(r.forward_pe, 1); } },
    { key: "peg", label: "PEG", cls: "col-opt",
      title: "Price/earnings-to-growth (Yahoo Finance)",
      cell: function (r) { return num(r.peg, 2); } },
    { key: "target_mean", label: "Target",
      title: "Mean 1-year analyst price target, in the listing's own currency",
      cell: function (r) {
        if (r.target_mean === null || r.target_mean === undefined) return "–";
        return num(r.target_mean, 2) + (r.currency === "CAD" ? " C$" : "");
      } },
    { key: "gain_to_target", label: "To Target",
      title: "Price target divided by current price, minus one",
      cell: function (r) {
        return '<span class="' + signClass(r.gain_to_target) + '">' +
               pct(r.gain_to_target) + "</span>";
      } },
    { key: "spark", label: "1y Trend", sortable: false, cell: function (r) {
        return sparkSVG(r.spark);
      } }
  ];

  // --------------------------------------------------------------- filters
  function readFilters() {
    return {
      q: document.getElementById("q").value.trim().toLowerCase(),
      market: document.getElementById("market").value,
      sma: document.getElementById("sma").value,
      minhighs: Number(document.getElementById("minhighs").value),
      minprice: parseFloat(document.getElementById("minprice").value),
      minadv: parseFloat(document.getElementById("minadv").value),
      maxdays: parseFloat(document.getElementById("maxdays").value)
    };
  }

  function applyFilters() {
    var f = readFilters();
    state.view = state.rows.filter(function (r) {
      if (f.market && r.country !== f.market) return false;
      if (f.sma === "above" && r.above_sma !== true) return false;
      if (f.sma === "below" && r.above_sma !== false) return false;
      if (r.new_high_count < f.minhighs) return false;
      if (!isNaN(f.minprice) && r.price < f.minprice) return false;
      if (!isNaN(f.minadv) && r.avg_volume < f.minadv) return false;
      if (!isNaN(f.maxdays)) {
        if (r.days_since_new_high === null) return false;
        if (r.days_since_new_high > f.maxdays) return false;
      }
      if (f.q) {
        var hay = (r.symbol + " " + r.name).toLowerCase();
        if (hay.indexOf(f.q) === -1) return false;
      }
      return true;
    });
    sortView();
    renderBody();
    renderStats();
  }

  function sortView() {
    var k = state.sortKey, dir = state.sortDir;
    state.view.sort(function (a, b) {
      var av = a[k], bv = b[k];
      // Nulls always sink, whichever way we are sorting.
      if (av === null || av === undefined) return 1;
      if (bv === null || bv === undefined) return -1;
      if (typeof av === "boolean") { av = av ? 1 : 0; bv = bv ? 1 : 0; }
      if (typeof av === "string") return av.localeCompare(bv) * dir;
      if (av === bv) return a.symbol.localeCompare(b.symbol);
      return (av < bv ? -1 : 1) * dir;
    });
  }

  // -------------------------------------------------------------- rendering
  function renderHead() {
    var tr = document.getElementById("head");
    tr.innerHTML = COLUMNS.map(function (c) {
      var arrow = "";
      if (state.sortKey === c.key) {
        arrow = ' <span class="arrow">' + (state.sortDir < 0 ? "▼" : "▲") +
                "</span>";
      }
      return "<th" + (c.left ? ' class="left ' + (c.cls || "") + '"'
                             : (c.cls ? ' class="' + c.cls + '"' : "")) +
             ' data-key="' + c.key + '"' +
             (c.title ? ' title="' + esc(c.title) + '"' : "") + ">" +
             esc(c.label) + arrow + "</th>";
    }).join("");

    Array.prototype.forEach.call(tr.querySelectorAll("th"), function (th) {
      var col = COLUMNS.filter(function (c) { return c.key === th.dataset.key; })[0];
      if (col && col.sortable === false) { th.style.cursor = "default"; return; }
      th.addEventListener("click", function () {
        if (state.sortKey === th.dataset.key) {
          state.sortDir *= -1;
        } else {
          state.sortKey = th.dataset.key;
          // Text sorts read better ascending; numbers descending.
          state.sortDir = (th.dataset.key === "symbol" ||
                           th.dataset.key === "name") ? 1 : -1;
        }
        renderHead(); sortView(); renderBody();
      });
    });
  }

  function renderBody() {
    var tb = document.getElementById("body");
    if (!state.view.length) {
      tb.innerHTML = '<tr><td class="empty" colspan="' + COLUMNS.length +
                     '">No stocks match these filters.</td></tr>';
      return;
    }
    var LIMIT = 500;
    var shown = state.view.slice(0, LIMIT);
    var html = shown.map(function (r) {
      return "<tr>" + COLUMNS.map(function (c) {
        var cls = (c.left ? "left " : "") + (c.cls || "");
        return "<td" + (cls ? ' class="' + cls.trim() + '"' : "") + ">" +
               c.cell(r) + "</td>";
      }).join("") + "</tr>";
    }).join("");
    if (state.view.length > LIMIT) {
      html += '<tr><td class="empty" colspan="' + COLUMNS.length +
              '">Showing the top ' + LIMIT + " of " +
              state.view.length.toLocaleString() +
              " matches. Narrow the filters or export to CSV for the full list.</td></tr>";
    }
    tb.innerHTML = html;
  }

  function renderStats() {
    var s = state.payload.stats || {};
    var v = state.view;
    var above = v.filter(function (r) { return r.above_sma; }).length;
    var items = [
      ["Matches", v.length.toLocaleString()],
      ["Above 100d SMA", above.toLocaleString()],
      ["Below 100d SMA", (v.length - above).toLocaleString()],
      ["Passed liquidity", (s.rows || 0).toLocaleString()],
      ["Universe screened", (s.universe || 0).toLocaleString()]
    ];
    document.getElementById("stats").innerHTML = items.map(function (it) {
      return '<div class="stat"><div class="k">' + esc(it[0]) +
             '</div><div class="v">' + esc(it[1]) + "</div></div>";
    }).join("");
  }

  function renderMeta() {
    var p = state.payload, c = p.config || {};

    if (p.demo) {
      document.getElementById("message").innerHTML =
        '<div class="error" style="border-color:var(--warn);' +
        'background:color-mix(in srgb, var(--warn) 12%, transparent)">' +
        "<strong>Demo data.</strong> These are synthetic random walks, not real " +
        "quotes. Run <code style=\"display:inline\">python -m screener.run</code> " +
        "to replace them with live market data.</div>";
    }

    document.getElementById("asof").textContent =
      "as of " + (p.as_of || "unknown") + " · updated " +
      (p.generated_at || "").replace("T", " ").replace("+00:00", " UTC");

    document.getElementById("rule").innerHTML =
      "<strong>Screen:</strong> price &gt; $" + num(c.min_price, 2) +
      " and " + num(c.adv_window, 0) + "-day average volume &gt; " +
      compact(c.min_avg_volume) + " shares. <strong>New Highs</strong> counts " +
      "sessions in the last " + c.count_window + " trading days that closed above " +
      "every close of the preceding " + c.high_lookback +
      " sessions (~52 weeks). <strong>100d SMA</strong> is the exit metric. " +
      "An asterisk marks names with less than " +
      (c.high_lookback + c.count_window) + " sessions of history, " +
      "so their count is measured over a shorter window. " +
      "<strong>Mkt Cap, Fwd P/E, PEG and Target</strong> come from Yahoo " +
      "Finance; To Target is the mean 1-year analyst target against the " +
      "price shown here. The default view is US names over $100 sorted by " +
      "To Target &mdash; the dataset itself goes down to $" +
      num(c.min_price, 2) + " and includes Canada, so clearing those two " +
      "filters widens the screen.";

    document.getElementById("minhighs").max =
      String(Math.max(10, state.maxCount));
  }

  // ------------------------------------------------------------------ CSV
  function exportCSV() {
    var cols = ["symbol", "name", "exchange", "country", "currency", "price",
                "avg_volume", "new_high_count", "days_since_new_high",
                "last_new_high_date", "sma", "above_sma", "pct_vs_sma",
                "days_above_sma", "ret_1m", "ret_3m", "ret_6m",
                "pct_off_52w_high", "market_cap", "market_cap_usd",
                "forward_pe", "trailing_pe", "peg", "target_mean",
                "gain_to_target", "analysts", "last_date"];
    var lines = [cols.join(",")];
    state.view.forEach(function (r) {
      lines.push(cols.map(function (c) {
        var v = r[c];
        if (v === null || v === undefined) return "";
        v = String(v);
        return /[",\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v;
      }).join(","));
    });
    var blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8" });
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "screen-" + (state.payload.as_of || "export") + ".csv";
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
  }

  // ----------------------------------------------------------------- theme
  function initTheme() {
    var saved = null;
    try { saved = localStorage.getItem("screener-theme"); } catch (e) {}
    if (saved) document.documentElement.setAttribute("data-theme", saved);
    document.getElementById("theme").addEventListener("click", function () {
      var cur = document.documentElement.getAttribute("data-theme");
      var next = cur === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("screener-theme", next); } catch (e) {}
    });
  }

  // ------------------------------------------------------------------ boot
  function fetchData(paths) {
    if (!paths.length) return Promise.reject(new Error("latest.json not found"));
    return fetch(paths[0], { cache: "no-cache" })
      .then(function (res) {
        if (!res.ok) throw new Error(res.status + " " + res.statusText);
        return res.json();
      })
      .catch(function () { return fetchData(paths.slice(1)); });
  }

  function showError(err) {
    document.getElementById("body").innerHTML = "";
    document.getElementById("message").innerHTML =
      '<div class="error"><strong>Could not load screen data.</strong>' +
      "<code>" + esc(err && err.message ? err.message : err) + "\n\n" +
      "Generate it locally with:\n  python -m screener.run\n\n" +
      "or wait for the daily GitHub Actions run to publish data/latest.json." +
      "</code></div>";
  }

  function wireFilters() {
    ["q", "market", "sma", "minprice", "minadv", "maxdays"].forEach(function (id) {
      var el = document.getElementById(id);
      el.addEventListener("input", applyFilters);
      el.addEventListener("change", applyFilters);
    });
    var mh = document.getElementById("minhighs");
    mh.addEventListener("input", function () {
      document.getElementById("minhighsVal").textContent = mh.value;
      applyFilters();
    });
    document.getElementById("reset").addEventListener("click", function () {
      document.getElementById("q").value = "";
      document.getElementById("market").value = "US";
      document.getElementById("sma").value = "above";
      document.getElementById("minprice").value = "100";
      document.getElementById("minadv").value = "";
      document.getElementById("maxdays").value = "";
      mh.value = "1";
      document.getElementById("minhighsVal").textContent = "1";
      applyFilters();
    });
    document.getElementById("export").addEventListener("click", exportCSV);
  }

  initTheme();
  wireFilters();

  fetchData(DATA_PATHS).then(function (payload) {
    state.payload = payload;
    state.rows = payload.rows || [];
    state.maxCount = state.rows.reduce(function (m, r) {
      return Math.max(m, r.new_high_count);
    }, 1);
    renderMeta();
    renderHead();
    applyFilters();
  }).catch(showError);
})();
