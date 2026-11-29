"""Server-backed browser localStorage sync across devices and origins.

Routes handled:
  GET  /ui-prefs.js   -> synchronous <head> shim that mirrors saved prefs into localStorage
                         (and seeds the server once from any pre-existing browser keys)
  GET  /api/ui-prefs  -> current saved prefs JSON {"values": {...}, "removed": [...]}
  POST /api/ui-prefs  -> applies per-key delta {"set": {...}, "remove": [...], "clear": bool}
"""
import json
import os
import threading
from pathlib import Path
from urllib.parse import urlparse

_LOCK = threading.Lock()
_MAX_BODY = 1024 * 1024  # 1 MB cap

_JS = r"""(function(){
  var SERVER = __SERVER__;
  var LS = window.localStorage;
  if (!LS) return;
  var proto = Storage.prototype;
  var origSet = proto.setItem, origRem = proto.removeItem, origClr = proto.clear;
  var pendingSet = Object.create(null);
  var pendingRem = Object.create(null);
  var pendingClear = false;
  var dirty = false, timer = null, syncing = false;

  function send(beacon) {
    clearTimeout(timer); timer = null;
    if (!dirty) return;
    var payload = {};
    if (pendingClear) payload.clear = true;
    var setKeys = Object.keys(pendingSet);
    if (setKeys.length) {
      payload.set = {};
      for (var i = 0; i < setKeys.length; i++) payload.set[setKeys[i]] = pendingSet[setKeys[i]];
    }
    var remKeys = Object.keys(pendingRem);
    if (remKeys.length) payload.remove = remKeys;
    pendingSet = Object.create(null);
    pendingRem = Object.create(null);
    pendingClear = false;
    dirty = false;
    var body = JSON.stringify(payload);
    try {
      if (beacon && navigator.sendBeacon) {
        navigator.sendBeacon("/api/ui-prefs", new Blob([body], { type: "application/json" }));
      } else {
        fetch("/api/ui-prefs", { method: "POST", headers: { "Content-Type": "application/json" }, body: body, keepalive: true }).catch(function(){});
      }
    } catch (e) {}
  }

  function schedule() {
    dirty = true;
    clearTimeout(timer);
    timer = setTimeout(function(){ send(false); }, 150);
  }

  try {
    var vals = (SERVER && SERVER.values) || {};
    var remList = (SERVER && SERVER.removed) || [];
    var known = Object.create(null);
    syncing = true;
    Object.keys(vals).forEach(function(k) {
      known[k] = true;
      origSet.call(LS, k, String(vals[k]));
    });
    for (var i = 0; i < remList.length; i++) {
      known[remList[i]] = true;
      origRem.call(LS, remList[i]);
    }
    var seedCount = 0;
    for (var j = 0; j < LS.length; j++) {
      var k = LS.key(j);
      if (k != null && !known[k]) {
        pendingSet[k] = LS.getItem(k);
        seedCount++;
      }
    }
    syncing = false;
    if (seedCount > 0) schedule();
  } catch (e) { syncing = false; }

  proto.setItem = function(k, v) {
    origSet.call(this, k, v);
    if (this === LS && !syncing) {
      var key = String(k);
      pendingSet[key] = String(v);
      delete pendingRem[key];
      schedule();
    }
  };
  proto.removeItem = function(k) {
    origRem.call(this, k);
    if (this === LS && !syncing) {
      var key = String(k);
      delete pendingSet[key];
      pendingRem[key] = true;
      schedule();
    }
  };
  proto.clear = function() {
    origClr.call(this);
    if (this === LS && !syncing) {
      pendingSet = Object.create(null);
      pendingRem = Object.create(null);
      pendingClear = true;
      schedule();
    }
  };
  window.addEventListener("pagehide", function(){ send(true); });
  document.addEventListener("visibilitychange", function(){ if (document.visibilityState === "hidden") send(true); });
})();
"""


def _default_path():
    return Path(__file__).resolve().parent / "data" / "ui_prefs.json"


def _load(path):
    p = Path(path) if path else _default_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            values = raw.get("values") if isinstance(raw.get("values"), dict) else {}
            removed = raw.get("removed") if isinstance(raw.get("removed"), list) else []
            return {
                "values": {str(k): str(v) for k, v in values.items() if v is not None},
                "removed": [str(k) for k in removed if isinstance(k, str)],
            }
    except (OSError, ValueError):
        pass
    return {"values": {}, "removed": []}


def _save(path, state):
    p = Path(path) if path else _default_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def _send(handler, body, content_type, status=200):
    if not isinstance(body, bytes):
        body = body.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def _origin_ok(handler):
    origin = handler.headers.get("Origin")
    if not origin:
        return True
    host = handler.headers.get("Host", "")
    return origin in (f"http://{host}", f"https://{host}")


def handle_get(handler, path=None):
    req_path = urlparse(handler.path).path
    if req_path == "/ui-prefs.js":
        with _LOCK:
            state = _load(path)
        encoded = json.dumps(state, separators=(",", ":")).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
        js = _JS.replace("__SERVER__", encoded)
        _send(handler, js, "application/javascript; charset=utf-8")
        return True
    if req_path == "/api/ui-prefs":
        with _LOCK:
            state = _load(path)
        _send(handler, json.dumps(state), "application/json; charset=utf-8")
        return True
    return False


def handle_post(handler, path=None):
    req_path = urlparse(handler.path).path
    if req_path != "/api/ui-prefs":
        return False
    if not _origin_ok(handler):
        _send(handler, json.dumps({"error": "Origin not allowed"}), "application/json; charset=utf-8", 403)
        return True
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        length = 0
    if length < 0 or length > _MAX_BODY:
        _send(handler, json.dumps({"error": "Payload too large"}), "application/json; charset=utf-8", 413)
        return True
    try:
        body = json.loads(handler.rfile.read(length) or b"{}") if length else {}
    except ValueError:
        _send(handler, json.dumps({"error": "Invalid JSON"}), "application/json; charset=utf-8", 400)
        return True
    if not isinstance(body, dict):
        _send(handler, json.dumps({"error": "Expected JSON object"}), "application/json; charset=utf-8", 400)
        return True

    with _LOCK:
        state = _load(path)
        values = state["values"]
        removed = set(state["removed"])

        if body.get("clear") is True:
            removed.update(values.keys())
            values.clear()

        to_remove = body.get("remove")
        if isinstance(to_remove, list):
            for k in to_remove:
                if isinstance(k, str):
                    values.pop(k, None)
                    removed.add(k)

        to_set = body.get("set")
        if isinstance(to_set, dict):
            for k, v in to_set.items():
                if isinstance(k, str) and v is not None:
                    values[k] = str(v)
                    removed.discard(k)

        state = {"values": values, "removed": sorted(removed)}
        _save(path, state)

    _send(handler, json.dumps({"ok": True}), "application/json; charset=utf-8")
    return True
