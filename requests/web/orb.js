// The 3D view of the party screen: a wire sphere for each song that plays, moved by the mix's real levels.
// Plain WebGL without a library, so it loads fast and runs in old TV browsers. The idea and the look follow Filip Zrnzevic's
// "Audio Visualizer with THREEJS" (https://codepen.io/filipz/pen/yyyRgry, MIT). Noise: Ashima Arts, Stefan Gustavson (MIT).
(function () {
  "use strict";
  var NOISE = "vec3 md(vec3 x){return x-floor(x/289.)*289.;}vec4 md(vec4 x){return x-floor(x/289.)*289.;}vec4 pm(vec4 x){return md((x*34.+1.)*x);}" +
    "float sn(vec3 v){const vec2 C=vec2(1./6.,1./3.);vec3 i=floor(v+dot(v,C.yyy)),x0=v-i+dot(i,C.xxx),g=step(x0.yzx,x0.xyz),l=1.-g,i1=min(g,l.zxy),i2=max(g,l.zxy)," +
    "x1=x0-i1+C.xxx,x2=x0-i2+C.yyy,x3=x0-.5;i=md(i);vec4 q=pm(pm(pm(i.z+vec4(0.,i1.z,i2.z,1.))+i.y+vec4(0.,i1.y,i2.y,1.))+i.x+vec4(0.,i1.x,i2.x,1.));" +
    "vec3 ns=vec3(.285714285714,-.928571428571,.142857142857);vec4 j=q-49.*floor(q*ns.z*ns.z),x_=floor(j*ns.z),y_=floor(j-7.*x_),x=x_*ns.x+ns.y,y=y_*ns.x+ns.y,h=1.-abs(x)-abs(y);" +
    "vec4 b0=vec4(x.xy,y.xy),b1=vec4(x.zw,y.zw),s0=floor(b0)*2.+1.,s1=floor(b1)*2.+1.,sh=-step(h,vec4(0.)),a0=b0.xzyw+s0.xzyw*sh.xxyy,a1=b1.xzyw+s1.xzyw*sh.zzww;" +
    "vec3 p0=vec3(a0.xy,h.x),p1=vec3(a0.zw,h.y),p2=vec3(a1.xy,h.z),p3=vec3(a1.zw,h.w);vec4 n=1.79284291400159-.85373472095314*vec4(dot(p0,p0),dot(p1,p1),dot(p2,p2),dot(p3,p3));" +
    "p0*=n.x;p1*=n.y;p2*=n.z;p3*=n.w;vec4 w=max(.6-vec4(dot(x0,x0),dot(x1,x1),dot(x2,x2),dot(x3,x3)),0.);w*=w;return 42.*dot(w*w,vec4(dot(p0,x0),dot(p1,x1),dot(p2,x2),dot(p3,x3)));}";

  function sphere(steps) {  // an icosahedron, each face split in steps x steps: points, faces and edges
    var g = (1 + Math.sqrt(5)) / 2, c = [[-1, g, 0], [1, g, 0], [-1, -g, 0], [1, -g, 0], [0, -1, g], [0, 1, g], [0, -1, -g], [0, 1, -g], [g, 0, -1], [g, 0, 1], [-g, 0, -1], [-g, 0, 1]],
      f = [0, 11, 5, 0, 5, 1, 0, 1, 7, 0, 7, 10, 0, 10, 11, 1, 5, 9, 5, 11, 4, 11, 10, 2, 10, 7, 6, 7, 1, 8, 3, 9, 4, 3, 4, 2, 3, 2, 6, 3, 6, 8, 3, 8, 9, 4, 9, 5, 2, 4, 11, 6, 2, 10, 8, 6, 7, 9, 8, 1],
      at = {}, have = {}, pts = [], faces = [], edges = [], n, i, j;
    function point(a, b, d, u, v) {
      var x = [0, 1, 2].map(function (k) { return a[k] + (b[k] - a[k]) * u / steps + (d[k] - a[k]) * v / steps; }), l = Math.sqrt(x[0] * x[0] + x[1] * x[1] + x[2] * x[2]), k;
      x = x.map(function (y) { return y / l; }); k = x.map(function (y) { return Math.round(y * 1e4); }).join();
      if (at[k] === undefined) { at[k] = pts.length / 3; pts.push(x[0], x[1], x[2]); }
      return at[k];
    }
    function edge(a, b) { var k = Math.min(a, b) + "," + Math.max(a, b); if (!have[k]) { have[k] = 1; edges.push(a, b); } }
    function face(a, b, d) { faces.push(a, b, d); edge(a, b); edge(b, d); edge(d, a); }
    for (n = 0; n < f.length; n += 3) for (i = 0; i < steps; i++) for (j = 0; j < steps - i; j++) {
      var a = c[f[n]], b = c[f[n + 1]], d = c[f[n + 2]], q = point(a, b, d, i + 1, j), r = point(a, b, d, i, j + 1);
      face(point(a, b, d, i, j), q, r);
      if (j < steps - i - 1) face(q, point(a, b, d, i + 1, j + 1), r);
    }
    return { pts: pts, faces: faces, edges: edges };
  }

  window.Orb = function (canvas, ground, shine) {  // null where the browser has no WebGL. ground: the page's colour (they all go through tone() in colours.js); shine: the dust's brightness
    ground = ground || "#150709"; shine = shine || 1;
    var o = { alpha: false, antialias: true, depth: false, powerPreference: "high-performance" }, gl = canvas.getContext("webgl", o) || canvas.getContext("experimental-webgl", o);
    if (!gl) return null;
    function program(vs, fs) {
      var p = gl.createProgram(), u = {}, i, n;
      [[gl.VERTEX_SHADER, vs], [gl.FRAGMENT_SHADER, "precision mediump float;" + fs]].forEach(function (x) {
        var s = gl.createShader(x[0]); gl.shaderSource(s, x[1]); gl.compileShader(s);
        if (!gl.getShaderParameter(s, gl.COMPILE_STATUS) && !gl.isContextLost()) throw new Error(gl.getShaderInfoLog(s));
        gl.attachShader(p, s);
      });
      gl.bindAttribLocation(p, 0, "p"); gl.linkProgram(p);
      for (i = 0, n = gl.getProgramParameter(p, gl.ACTIVE_UNIFORMS); i < n; i++) { o = gl.getActiveUniform(p, i).name; u[o] = gl.getUniformLocation(p, o); }
      return { p: p, u: u };
    }
    function buffer(kind, data) { var b = gl.createBuffer(); gl.bindBuffer(kind, b); gl.bufferData(kind, data, gl.STATIC_DRAW); return b; }
    var ball = sphere(8), back = program("attribute vec2 p;void main(){gl_Position=vec4(p,0.,1.);}",  // the glow, the eclipse ring and a faint grid
        "uniform vec2 c;uniform vec3 b,c1,c2,c3,c4;uniform float r,e,k,h,g;" +
        "void main(){vec2 q=gl_FragCoord.xy-c;float d=length(q)/r;vec3 x=b;" +
        "x+=c1*(.30+.45*e)*exp(-d*d*.42);x+=c2*(.10+.55*k)*exp(-d*d*2.6);" +
        "float a=.55+.45*dot(q/max(length(q),1.),vec2(-.45,.89));x+=c3*a*(.40+.6*e)*exp(-abs(d-1.20)*(d<1.2?34.:9.));" +
        "vec2 l=abs(fract(gl_FragCoord.xy/g)-.5);x+=c4*.035*step(.5-1./g,max(l.x,l.y));" +
        "x+=(fract(sin(dot(gl_FragCoord.xy,vec2(12.9898,78.233))+h)*43758.5453)-.5)*.022;gl_FragColor=vec4(x,1.);}"),
      dust = program("attribute vec4 p;uniform float t,e,b;uniform vec2 c,s;varying float a;void main(){vec3 q=p.xyz+.06*sin(vec3(t*.21,t*.17,t*.13)+p.zxy*9.);float z=1.+fract(q.z+t*.012);" +
        "vec2 d=vec2(q.xy/z)*2.2;gl_Position=vec4(c+d*vec2(s.y/s.x,1.),0.,1.);gl_PointSize=(1.2+p.w*2.6)*(1.+e*.9)*s.y/760.;a=b*(.18+.6*p.w)*(.5+e)*sin(3.14159*(z-1.));}",
        "uniform vec3 col;varying float a;void main(){float d=1.-2.*distance(gl_PointCoord,vec2(.5));gl_FragColor=vec4(col*a*max(d,0.),1.);}"),
      wire = program("attribute vec3 p;uniform float t,r,seed;uniform vec3 e;uniform vec2 c,s;uniform mat3 m;varying float f,k;" + NOISE +
        "void main(){vec3 q=p+seed;float n=sn(q*.85+t*.28),n2=sn(q*1.9-t*.4),n3=sn(q*4.6+t*.9);" +
        "float b=1.+n*(.07+.34*e.x)+n2*.24*e.y+max(n3,0.)*.34*e.z+.08*e.x*e.x;vec3 v=m*p;f=v.z;k=clamp((b-1.)*2.4,0.,1.);v*=b*r;float z=1./(1.-v.z/r*.16);" +
        "gl_Position=vec4(c+v.xy*z/s*2.,0.,1.);gl_PointSize=(1.5+4.5*k)*s.y/760.;}",
        "uniform vec3 col,tip;uniform float a,kind;varying float f,k;void main(){float edge=1.-abs(f),w=f>0.?1.:.30;" +
        "float x=kind<.5?(.26+.74*edge*edge+.7*k)*w:kind<1.5?.05+.20*edge*edge*edge:max(0.,1.-2.*distance(gl_PointCoord,vec2(.5)))*(.25+k*1.4)*w;" +
        "gl_FragColor=vec4(mix(col,tip,k*.55)*x*a,1.);}"),
      quad = buffer(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3])), pts = buffer(gl.ARRAY_BUFFER, new Float32Array(ball.pts)),
      faces = buffer(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(ball.faces)), edges = buffer(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(ball.edges)),
      grains = new Float32Array(260 * 4), turn = 0, tilt = .35, spin = 0, lean = 0, i;
    for (i = 0; i < grains.length; i++) grains[i] = i % 4 === 3 ? Math.pow(Math.random(), 3) : Math.random() * 2 - 1;
    grains = buffer(gl.ARRAY_BUFFER, grains);
    gl.enableVertexAttribArray(0); gl.enable(gl.BLEND);

    function paint(at, h) { h = window.tone(h); gl.uniform3f(at, h[0], h[1], h[2]); }
    function use(p, buf, n, c, w, h) {
      gl.useProgram(p.p); gl.bindBuffer(gl.ARRAY_BUFFER, buf); gl.vertexAttribPointer(0, n, gl.FLOAT, false, 0, 0);
      if (p.u.c && p !== back) gl.uniform2f(p.u.c, c[0] / w * 2 - 1, c[1] / h * 2 - 1);
      if (p.u.s) gl.uniform2f(p.u.s, w, h);
    }
    return {
      push: function (dx, dy) { spin += dx * .02; lean += dy * .02; },  // the mouse throws it round; it slows down by itself
      lost: function () { return gl.isContextLost(); },
      // t: seconds, dt: since the last picture, bands: 24 levels 0-1, x, y, r: the sphere's place in canvas pixels (y from the top),
      // balls: [{ size, a, col, low, mid, high (how much of each this song sends, 0-1), seed }]
      draw: function (t, dt, bands, x, y, r, balls) {
        var w = canvas.width, h = canvas.height, low = 0, mid = 0, high = 0, c = [x, h - y], i, a, b, ca, sa, cb, sb;
        for (i = 0; i < 24; i++) { if (i < 6) low += bands[i] / 6; else if (i < 15) mid += bands[i] / 9; else high += bands[i] / 9; }
        spin *= Math.exp(-dt * 1.4); lean *= Math.exp(-dt * 1.4);
        turn += dt * (.10 + .35 * mid) + spin * dt * 8; tilt += lean * dt * 8;
        gl.viewport(0, 0, w, h);
        gl.blendFunc(gl.ONE, gl.ZERO);
        use(back, quad, 2, c, w, h);
        gl.uniform2f(back.u.c, c[0], c[1]); paint(back.u.b, ground); paint(back.u.c1, "#ff6133"); paint(back.u.c2, "#ff9e66"); paint(back.u.c3, "#ffcca8"); paint(back.u.c4, "#ff7a4d"); gl.uniform1f(back.u.r, r); gl.uniform1f(back.u.e, (low + mid + high) / 3); gl.uniform1f(back.u.k, low * low); gl.uniform1f(back.u.h, t % 7); gl.uniform1f(back.u.g, Math.round(h / 20));
        gl.drawArrays(gl.TRIANGLES, 0, 3);
        gl.blendFunc(gl.ONE, gl.ONE);
        use(dust, grains, 4, c, w, h);
        gl.uniform1f(dust.u.t, t % 5000); gl.uniform1f(dust.u.e, high); gl.uniform1f(dust.u.b, shine); paint(dust.u.col, "#ff9e73");
        gl.drawArrays(gl.POINTS, 0, 260);
        use(wire, pts, 3, c, w, h);
        gl.uniform1f(wire.u.t, t % 5000); paint(wire.u.tip, "#ffede0");
        for (i = 0; i < balls.length; i++) {
          b = balls[i];
          if (b.a < .01) continue;
          a = turn * (i ? -1 : 1) + b.seed; ca = Math.cos(a); sa = Math.sin(a); cb = Math.cos(tilt); sb = Math.sin(tilt);
          gl.uniformMatrix3fv(wire.u.m, false, [ca, sa * sb, -sa * cb, 0, cb, sb, sa, -ca * sb, ca * cb]);
          gl.uniform1f(wire.u.r, r * b.size); gl.uniform1f(wire.u.seed, b.seed); gl.uniform1f(wire.u.a, b.a);
          gl.uniform3f(wire.u.e, low * b.low, mid * b.mid, high * b.high); gl.uniform3f(wire.u.col, b.col[0], b.col[1], b.col[2]);
          gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, faces); gl.uniform1f(wire.u.kind, 1); gl.drawElements(gl.TRIANGLES, ball.faces.length, gl.UNSIGNED_SHORT, 0);
          gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, edges); gl.uniform1f(wire.u.kind, 0); gl.drawElements(gl.LINES, ball.edges.length, gl.UNSIGNED_SHORT, 0);
          gl.uniform1f(wire.u.kind, 2); gl.drawArrays(gl.POINTS, 0, ball.pts.length / 3);
        }
      }
    };
  };
})();
