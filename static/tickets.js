/* Yo Tickets - small helpers for the ticket pages (everything also works without JavaScript):
   swap "from" and "to", choose seats (up to the number of passengers, live total), the hold countdown,
   card fields, the QR code of the e-ticket and the camera scanner of the conductor app. */
(function () {
  "use strict";

  // ---- swap from / to
  document.querySelectorAll("[data-swap]").forEach(function (b) {
    b.addEventListener("click", function () {
      var f = b.form.elements["from"], t = b.form.elements["to"], x = f.value;
      f.value = t.value; t.value = x;
      var fp = b.form.elements["from_place"], tp = b.form.elements["to_place"];
      if (fp && tp) { x = fp.value; fp.value = tp.value; tp.value = x; }
    });
  });

  // ---- seat map
  var form = document.getElementById("seatForm");
  if (form) {
    var max = parseInt(form.getAttribute("data-max"), 10) || 1;
    var cur = form.getAttribute("data-currency") || "INR";
    var boxes = form.querySelectorAll('input[name="seat"]');
    var list = document.getElementById("seatChosen"), count = document.getElementById("seatCount");
    var total = document.getElementById("seatTotal"), go = document.getElementById("seatGo");
    var fmt;
    try {
      fmt = new Intl.NumberFormat(document.documentElement.lang || "en", { style: "currency", currency: cur, maximumFractionDigits: cur === "INR" ? 0 : 2 });
    } catch (e) { fmt = { format: function (v) { return v.toFixed(2) + " " + cur; } }; }
    function update() {
      var chosen = [];
      boxes.forEach(function (b) { if (b.checked) chosen.push(b); });
      boxes.forEach(function (b) {
        if (!b.hasAttribute("data-taken")) b.disabled = !b.checked && chosen.length >= max;
      });
      list.innerHTML = "";
      var sum = 0;
      chosen.forEach(function (b) {
        var s = document.createElement("span");
        s.textContent = b.getAttribute("data-label");
        list.appendChild(s);
        sum += parseInt(b.getAttribute("data-local"), 10) || 0;
      });
      count.textContent = chosen.length + " / " + max;
      total.textContent = chosen.length ? fmt.format(sum / 100) : "—";
      if (go) go.disabled = chosen.length === 0;
    }
    boxes.forEach(function (b) { b.addEventListener("change", update); });
    update();
  }

  // ---- hold countdown on the payment page
  var timer = document.querySelector("[data-left]");
  if (timer) {
    var left = parseInt(timer.getAttribute("data-left"), 10), out = timer.querySelector("b");
    var tick = function () {
      if (left <= 0) { out.textContent = "0:00"; setTimeout(function () { location.reload(); }, 1500); return; }
      out.textContent = Math.floor(left / 60) + ":" + ("0" + (left % 60)).slice(-2);
      left -= 1;
      setTimeout(tick, 1000);
    };
    tick();
  }

  // ---- card fields only when "card" is chosen
  var pay = document.querySelectorAll('input[name="payment"]'), cardBox = document.getElementById("cardBox");
  if (pay.length && cardBox) {
    var show = function () {
      var card = document.querySelector('input[name="payment"]:checked');
      cardBox.hidden = !(card && card.value === "card");
      cardBox.querySelectorAll("input,select").forEach(function (i) { i.disabled = cardBox.hidden; });
    };
    pay.forEach(function (p) { p.addEventListener("change", show); });
    show();
  }

  // ---- QR code of the e-ticket (qrcode-generator from cdnjs; without it the link is shown as text)
  var qr = document.getElementById("ticketQr");
  if (qr) {
    if (window.qrcode) {
      var q = window.qrcode(0, "M");
      q.addData(qr.getAttribute("data-qr"));
      q.make();
      qr.innerHTML = q.createSvgTag({ cellSize: 4, margin: 0 });
    } else {
      qr.textContent = qr.getAttribute("data-qr");
    }
  }

  // Manual entry and the shared scanner use the same check-in request.
  var scan = document.getElementById("scanForm");
  if (scan) {
    var input = scan.elements["token"], result = document.getElementById("scanResult");
    var busy = false;
    var send = function (token) {
      if (busy) return;
      busy = true;
      var data = new FormData(scan);
      data.set("token", token);
      data.set("json", "1");
      fetch(scan.action, { method: "POST", body: data, credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          result.hidden = false;
          result.className = "tk-result " + (d.ok ? (d.already ? "info" : "ok") : "bad");
          result.textContent = d.message;
          if (d.ok && !d.already && scan.getAttribute("data-reload")) setTimeout(function () { location.reload(); }, 1600);
        })
        .catch(function () { result.hidden = false; result.className = "tk-result bad"; result.textContent = scan.dataset.tr; })
        .then(function () { setTimeout(function () { busy = false; }, 2500); });
    };
    scan.addEventListener("submit", function (e) {
      if (!window.fetch) return;
      e.preventDefault();
      if (input.value.trim()) send(input.value.trim());
    });
  }
})();
