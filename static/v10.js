/* Yo Delivery 1.10: passkeys (WebAuthn) and the courier steps that wait for the network.
   Without this file (or in an old browser) everything still works: password sign-in and normal forms. */
(function () {
  "use strict";

  function b64urlToBuf(s) {
    s = s.replace(/-/g, "+").replace(/_/g, "/");
    while (s.length % 4) s += "=";
    var bin = atob(s), out = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out.buffer;
  }
  function bufToB64url(buf) {
    var bytes = new Uint8Array(buf), bin = "";
    for (var i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function post(url, fields) {
    var fd = new FormData();
    Object.keys(fields).forEach(function (k) { fd.append(k, fields[k]); });
    return fetch(url, { method: "POST", body: fd, credentials: "same-origin" }).then(function (r) {
      return r.json().then(function (d) { d.httpOk = r.ok; return d; });
    });
  }
  function say(el, text, bad) {
    if (!el) return;
    el.textContent = text; el.hidden = !text; el.className = "flash " + (bad ? "error" : "success");
  }
  var token = document.querySelector("meta[name=csrf-token]");
  token = token ? token.getAttribute("content") : "";

  // ---------------------------------------------------------------- passkeys
  var canPasskey = !!(window.PublicKeyCredential && navigator.credentials && window.fetch);
  document.querySelectorAll("[data-passkey]").forEach(function (el) { el.hidden = !canPasskey; });

  var add = document.querySelector("[data-passkey-add]");
  if (add && canPasskey) add.addEventListener("click", function () {
    var note = document.getElementById("passkeyNote"), name = document.getElementById("passkeyName");
    say(note, "");
    post(add.getAttribute("data-options"), { csrf_token: token }).then(function (o) {
      o.challenge = b64urlToBuf(o.challenge);
      o.user.id = b64urlToBuf(o.user.id);
      o.excludeCredentials = (o.excludeCredentials || []).map(function (c) { return { type: c.type, id: b64urlToBuf(c.id) }; });
      return navigator.credentials.create({ publicKey: o });
    }).then(function (cred) {
      var data = { id: cred.id, clientDataJSON: bufToB64url(cred.response.clientDataJSON),
                   attestationObject: bufToB64url(cred.response.attestationObject) };
      return post(add.getAttribute("data-url"), { csrf_token: token, data: JSON.stringify(data), name: name ? name.value : "" });
    }).then(function (d) {
      if (d.ok) location.reload(); else say(note, d.error || "The passkey was not saved.", true);
    }).catch(function () { say(note, add.getAttribute("data-cancel") || "Cancelled.", true); });
  });

  var login = document.querySelector("[data-passkey-login]");
  if (login && canPasskey) login.addEventListener("click", function () {
    var note = document.getElementById("passkeyNote");
    say(note, "");
    post(login.getAttribute("data-options"), { csrf_token: token }).then(function (o) {
      return navigator.credentials.get({ publicKey: { challenge: b64urlToBuf(o.challenge), rpId: o.rpId, timeout: o.timeout,
                                                      userVerification: o.userVerification } });
    }).then(function (a) {
      var data = { id: a.id, clientDataJSON: bufToB64url(a.response.clientDataJSON),
                   authenticatorData: bufToB64url(a.response.authenticatorData), signature: bufToB64url(a.response.signature) };
      return post(login.getAttribute("data-url"), { csrf_token: token, data: JSON.stringify(data),
                                                    next: login.getAttribute("data-next") || "" });
    }).then(function (d) {
      if (d.ok) location.href = d.go || "/"; else say(note, d.error || "Sign-in did not work.", true);
    }).catch(function () { say(note, login.getAttribute("data-cancel") || "Cancelled.", true); });
  });

  // ---------------------------------------------------------------- courier: steps done without network wait here
  var KEY = "yoCourierQueue";
  function queue() { try { return JSON.parse(localStorage.getItem(KEY) || "[]"); } catch (e) { return []; } }
  function keep(q) { try { localStorage.setItem(KEY, JSON.stringify(q)); } catch (e) {} show(); }
  var bar = document.getElementById("offlineQueue");
  function show() {
    if (!bar) return;
    var n = queue().length;
    bar.hidden = !n;
    var c = bar.querySelector("[data-count]");
    if (c) c.textContent = n;
  }
  function stamp() {
    var d = new Date(), p = function (x) { return (x < 10 ? "0" : "") + x; };
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " + p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }
  var sending = false;
  function flush() {
    var q = queue();
    if (!q.length || sending || !navigator.onLine) return;
    sending = true;
    var item = q[0], fd = new FormData();
    Object.keys(item.fields).forEach(function (k) { fd.append(k, item.fields[k]); });
    photosOf(item).then(function (files) {
      files.forEach(function (f) { fd.append(f.name, f.blob, f.file); });
      return fetch(item.url, { method: "POST", body: fd, credentials: "same-origin" });
    }).then(function (r) {
      sending = false;
      if (r.ok || r.status === 400 || r.redirected) { dropPhotos(item); keep(queue().slice(1)); setTimeout(flush, 300); }
    }).catch(function () { sending = false; });
  }
  // version 2.1: photos of a step without network wait in IndexedDB (localStorage is too small for pictures)
  function idb() {
    return new Promise(function (ok, bad) {
      if (!window.indexedDB) return bad(new Error("no IndexedDB"));
      var r = indexedDB.open("yoCourierPhotos", 1);
      r.onupgradeneeded = function () { r.result.createObjectStore("photos"); };
      r.onsuccess = function () { ok(r.result); };
      r.onerror = function () { bad(r.error); };
    });
  }
  function idbDo(mode, fn) {
    return idb().then(function (db) {
      return new Promise(function (ok, bad) {
        var tx = db.transaction("photos", mode), st = tx.objectStore("photos"), out = fn(st);
        tx.oncomplete = function () { ok(out && out.result !== undefined ? out.result : out); };
        tx.onerror = function () { bad(tx.error); };
      });
    });
  }
  function photosOf(item) {
    if (!item.photos || !item.photos.length) return Promise.resolve([]);
    return Promise.all(item.photos.map(function (p) {
      return idbDo("readonly", function (st) { return st.get(p.key); }).then(function (blob) {
        return blob ? { name: p.name, file: p.file, blob: blob } : null;
      });
    })).then(function (xs) { return xs.filter(Boolean); }).catch(function () { return []; });
  }
  function dropPhotos(item) {
    (item.photos || []).forEach(function (p) { idbDo("readwrite", function (st) { st.delete(p.key); }).catch(function () {}); });
  }
  function shrink(file) {          // at most 1280 px, JPEG: a phone photo of 4 MB becomes about 200 KB
    return new Promise(function (ok) {
      var img = new Image(), url = URL.createObjectURL(file);
      img.onload = function () {
        var k = Math.min(1, 1280 / Math.max(img.width, img.height)), c = document.createElement("canvas");
        c.width = Math.round(img.width * k); c.height = Math.round(img.height * k);
        c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
        URL.revokeObjectURL(url);
        c.toBlob(function (b) { ok(b || file); }, "image/jpeg", 0.8);
      };
      img.onerror = function () { URL.revokeObjectURL(url); ok(file); };
      img.src = url;
    });
  }
  document.querySelectorAll("form[data-offline]").forEach(function (form) {
    form.addEventListener("submit", function (e) {
      if (navigator.onLine) return;
      e.preventDefault();
      var fields = {};
      new FormData(form).forEach(function (v, k) { if (typeof v === "string") fields[k] = v; });
      fields.offline_id = "q" + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
      fields.offline_at = stamp();
      var files = [];
      if (form.hasAttribute("data-offline-photos")) {
        form.querySelectorAll("input[type=file]").forEach(function (inp) {
          if (inp.files && inp.files[0]) files.push({ name: inp.name, file: inp.files[0] });
        });
      }
      Promise.all(files.map(function (f, i) {
        var key = fields.offline_id + "-" + i;
        return shrink(f.file).then(function (b) {
          return idbDo("readwrite", function (st) { st.put(b, key); }).then(function () {
            return { key: key, name: f.name, file: "photo-" + i + ".jpg" };
          });
        }).catch(function () { return null; });
      })).then(function (photos) {
        var q = queue(); q.push({ url: form.action, fields: fields, photos: photos.filter(Boolean) }); keep(q);
        var done = form.getAttribute("data-offline");
        if (done) alertBox(done);
      });
    });
  });
  function alertBox(text) {
    if (!bar) return;
    var t = bar.querySelector("[data-last]");
    if (t) t.textContent = text;
  }
  window.addEventListener("online", flush);
  show(); flush();
})();
