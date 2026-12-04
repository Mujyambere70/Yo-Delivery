/* Yo Delivery 2.1: the live KPI page refreshes its numbers every 15 seconds (feature flag kpi_live). */
(function () {
  "use strict";
  var grid = document.getElementById("kpiGrid");
  if (!grid || !grid.getAttribute("data-live")) return;
  var url = grid.getAttribute("data-live"), at = document.getElementById("kpiAt");
  function tick() {
    if (document.hidden) return;
    fetch(url, { credentials: "same-origin", headers: { "Accept": "application/json" } }).then(function (r) {
      return r.ok ? r.json() : null;
    }).then(function (k) {
      if (!k) return;
      k.cards.forEach(function (c) {
        grid.querySelectorAll("[data-kpi]").forEach(function (el) {
          if (el.getAttribute("data-kpi") === c.name && el.textContent !== c.text) { el.textContent = c.text; el.classList.add("kpi-new"); setTimeout(function () { el.classList.remove("kpi-new"); }, 1500); }
        });
      });
      if (at) at.textContent = k.at;
    }).catch(function () {});
  }
  setInterval(tick, 15000);
})();
