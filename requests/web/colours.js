// The page is written in orange, and the server puts the host's colour in: MAP and PICK here, and every colour in the pages' files.
// The colour is part of the files' names, so nothing on the way can hand out an old one. Written for old TV browsers too.
(function (w, d) {
  var map = MAP, busy = 0;
  function name(url, pick) { return url.replace(/(-[0-9a-f]{6})?\.(js|css)(\?.*)?$/, "-" + pick.slice(1) + ".$2"); }
  function drop(e) { if (e.parentNode) e.parentNode.removeChild(e); }
  w.hues = "PICK";
  w.hue = function (h) { return map[h] || h; };  // for what a script draws
  w.tone = function (h) { h = w.hue(h); return [1, 3, 5].map(function (i) { return parseInt(h.substr(i, 2), 16) / 255; }); };
  w.repaint = function (pick) {  // an open page changes; the sound and everything else on it carry on
    if (!pick || pick === w.hues || Date.now() - busy < 8000) return;
    var me = d.querySelector("script[src*='colours']"), s = d.createElement("script"), old = d.querySelector("link[rel=stylesheet]"), css = old.cloneNode(),
      bar = d.querySelector("meta[name=theme-color]"), left = 2;
    function done() { if (!--left) busy = 0; }
    busy = Date.now();
    s.onload = function () { if (bar) bar.content = w.hue("#22090d"); drop(me); };
    s.onerror = function () { drop(s); done(); };
    s.addEventListener("load", done);
    css.onload = function () { drop(old); done(); };
    css.onerror = function () { drop(css); done(); };
    s.src = name(me.src, pick); css.href = name(old.href, pick);
    d.body.appendChild(s); old.parentNode.insertBefore(css, old.nextSibling);
  };
})(window, document);
