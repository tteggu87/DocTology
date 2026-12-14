// This classic script runs independently of the app's ES module graph.
// A missing dependency can stop app.js before any listeners are registered.
(() => {
  const script = document.querySelector('script[src="/app.js"]');
  const pill = document.getElementById("health-pill");
  if (!script || !pill) return;
  const notice = document.getElementById("startup-notice");
  const timer = setTimeout(failed, 12000);
  let reported = false;

  function failed() {
    if (reported || pill.classList.contains("ok")) return;
    reported = true;
    clearTimeout(timer);
    pill.textContent = "화면 로드 실패";
    pill.classList.add("error");
    document.getElementById("workspace-root").textContent = "작업실 시작 실패";
    if (notice) {
      notice.hidden = false;
    } else {
      // A tab can still have the previous version of index.html.
      const retry = document.createElement("a");
      retry.href = "/";
      retry.textContent = "화면 다시 불러오기";
      pill.append(" · ", retry);
    }
  }

  script.addEventListener("error", failed, { once: true });
  // A module can finish downloading and then throw before calling bootstrap.
  script.addEventListener("load", failed, { once: true });
  document.addEventListener("studio:boot", () => {
    clearTimeout(timer);
    script.removeEventListener("error", failed);
    script.removeEventListener("load", failed);
    if (notice) notice.hidden = true;
    pill.classList.remove("error");
  }, { once: true });
})();

// DocTology's opening plate. All scene coordinates and timings are in CSS pixels and seconds.
(() => {
  "use strict";

  const glyphs = ["Σ", "λ", "∫", "∂", "[[", "]]", "§", "f(x)", "α", "π", "c²", "E",
    "m", "w", "k", "∞", "⊢", "≡", "⊕", "→", "raw/", ".md"];
  const clamp = (n, low = 0, high = 1) => Math.min(high, Math.max(low, n));
  const mix = (a, b, t) => a + (b - a) * t;
  const ease = (n) => { const t = clamp(n); return t * t * (3 - 2 * t); };
  const damping = (rate, dt) => 1 - Math.exp(-rate * dt);

  function createField() {
    let seed = 0x446f6354;
    function random() {
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      return seed / 4294967296;
    }
    return Array.from({ length: 126 }, (_, i) => {
      const band = Math.floor(i / 30);
      const tier = random();
      return {
        // Stratify each floor band to leave legible gaps between the fragments.
        u: ((i % 30 + random()) / 30 - 0.5) * 2, v: random(), band,
        grain: i >= 90, page: i < 90 && i % 11 === 0,
        glyph: glyphs[i % glyphs.length], tilt: (random() - 0.5) * 0.43,
        lift: i % 4 === 0, phase: random(), dx: 0, dy: 0,
        scatter: tier < 0.65 ? 12 : tier < 0.91 ? 32 : 65,
      };
    });
  }

  // Root, waist, fork, branches. Coordinates are fractions of crown width and trunk height.
  const vertices = [
    [-.29, 0, .38], [-.14, 0, -.54], [.015, 0, -.64], [.13, 0, -.2], [.16, 0, .38], [-.035, 0, .76],
    [-.13, .26, .24], [-.07, .27, -.55], [.075, .22, -.4], [.11, .28, .3], [.005, .24, .6],
    [-.025, .52, .31], [.005, .58, -.5], [.075, .53, -.28], [.105, .58, .3], [.035, .48, .64],
    [-.125, .81, .12], [-.035, .73, .44], [.035, .83, -.48], [.115, .78, .34],
    [.175, .85, -.18], [.255, .86, .16],
  ];
  const sockets = [0, 1, 2, 4, 5, 6, 7];
  const struts = [
    [0,1], [1,2], [2,3], [3,4], [4,5], [5,0],
    [0,6], [0,7], [1,7], [2,7], [2,8], [3,8], [3,9], [4,9], [4,10], [5,10], [5,6],
    [6,7], [8,9], [9,10], [10,6],
    [6,11], [6,12], [7,12], [7,13], [8,13], [8,14], [9,14], [9,15], [10,15], [10,11],
    [11,12], [13,14], [14,15], [15,11],
    [11,16], [11,17], [12,16], [12,18], [13,18], [13,20], [14,19], [14,21], [15,17], [15,19],
    [16,17], [18,19], [19,20], [20,21],
    [16,22], [16,23], [17,24], [17,25], [18,25], [19,26], [20,26], [20,27], [21,27], [21,28],
  ];
  const pulsePaths = [[0,6,11,16,22], [2,8,13,20,27], [5,10,15,19,26]];
  const labels = [
    [6, -1, .61, "raw/ · 흩어진 원문"],
    [14, 1, .45, "ppr · 그래프 연결"],
    [16, -1, .17, "wiki/ · 검증된 지식"],
  ];

  function createScene(intro, canvas, ctx) {
    const word = intro.querySelector(".intro-wordmark");
    const spacer = intro.querySelector(".intro-truss-spacer");
    const field = createField();
    const points = Array.from({ length: vertices.length + sockets.length }, () => ({}));
    const edges = struts.map(([a, b]) => ({ a, b, depth: 0 }));
    const pointer = { active: false, x: 0, y: 0, aimX: 0, aimY: 0 };
    let width, height, cx, crown, root, span, rise, floorWidth, shadow;
    let socketX = [], crownWires, turn = 0, pitch = 0;

    function resize() {
      width = intro.clientWidth;
      height = intro.clientHeight;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.max(1, Math.round(width * dpr));
      canvas.height = Math.max(1, Math.round(height * dpr));
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      const rect = word.getBoundingClientRect();
      span = rect.width;
      cx = rect.left + span / 2;
      crown = rect.bottom - rect.height * .035;
      root = rect.bottom + spacer.offsetHeight * .74;
      rise = root - crown;
      function letterX(index, fraction) {
        const letter = word.children[index];
        return rect.left + letter.offsetLeft + letter.offsetWidth * fraction;
      }
      socketX = sockets.map(i => letterX(i, .5));
      // Fine guy wires between the bowls and ascenders follow the actual letter spacing.
      const pins = [[0,.91,.07], [1,.50,.36], [2,.1,.27], [3,.39,.13],
        [4,.50,.35], [5,.5,.06], [6,.5,.35], [7,.06,.28], [7,.51,.67]];
      crownWires = new Path2D();
      for (const [from, to] of [[0,1],[0,2],[2,3],[2,1],[4,5],[5,6],[6,7],[7,8]]) {
        const a = pins[from], b = pins[to];
        crownWires.moveTo(letterX(a[0], a[1]), rect.top + a[2] * rect.height);
        crownWires.lineTo(letterX(b[0], b[1]), rect.top + b[2] * rect.height);
      }
      floorWidth = Math.min(width * .49, span * .79);
      shadow = ctx.createRadialGradient(0, 0, 0, 0, 0, 1);
      shadow.addColorStop(0, "rgba(59,67,71,.17)");
      shadow.addColorStop(.52, "rgba(81,89,92,.065)");
      shadow.addColorStop(1, "rgba(90,101,105,0)");
    }

    function project(t) {
      const angle = Math.sin(t * .53) * .065 + turn * .16;
      const cs = Math.cos(angle), sn = Math.sin(angle);
      vertices.forEach(([x, h, z], i) => {
        const point = points[i];
        const depth = z * cs - x * sn;
        point.z = depth;
        point.h = h;
        point.x = cx + (x * cs + z * .089 * sn) * span * (1 + depth * .035);
        point.y = root - h * rise + depth * rise * (.09 + pitch * .045);
      });
      socketX.forEach((x, i) => {
        const point = points[vertices.length + i];
        point.x = x;
        point.y = crown;
        point.z = 0;
        point.h = 1;
      });
    }

    function brush(p, x, y, dt) {
      const dx = x - pointer.x, dy = y - pointer.y;
      const dist = Math.hypot(dx, dy);
      const amount = pointer.active ? ease(1 - dist / Math.min(105, width * .18)) : 0;
      const reach = p.scatter * amount;
      const factor = damping(amount ? 8 : 5.5, dt);
      p.dx = mix(p.dx, reach * (dist ? dx / dist : Math.cos(p.phase * 6.28)), factor);
      p.dy = mix(p.dy, reach * (dist ? dy / dist - .22 : -1), factor);
      if (!amount && Math.abs(p.dx) + Math.abs(p.dy) < .06) p.dx = p.dy = 0;
    }

    function drawField(t, dt) {
      for (const p of field) {
        const depth = p.band / 2;
        let x, y, opacity;
        if (p.grain) {
          const a = points[Math.floor(p.phase * vertices.length)];
          x = a.x + p.u * .075 * span;
          y = a.y + (p.v - .5) * rise * .27;
          opacity = ease((t - .4) / 1.2) * .35;
        } else {
          const gather = ease((t - p.phase * .48) / 1.7);
          const travel = p.lift ? gather * .86 : gather * .12;
          x = cx + p.u * floorWidth * (.66 + depth * .34) * (1 - travel);
          y = root + (p.band - 1 + p.v - .35) * rise * .14 - travel * rise * (.48 + p.phase * .33);
          opacity = (.27 + .54 * depth) * (1 - (p.lift ? gather * .94 : 0));
        }
        brush(p, x, y, dt);
        x += p.dx;
        y += p.dy;
        ctx.globalAlpha = opacity;
        if (p.grain) {
          ctx.fillStyle = "#647780";
          ctx.fillRect(x, y, 1.5, 1.5);
          continue;
        }
        ctx.save();
        ctx.translate(x, y);
        ctx.rotate(p.tilt + p.dx * .004);
        const size = clamp(span * .015, 8, 13) * (.76 + depth * .52);
        if (p.page) {
          ctx.transform(1, -.06, -.64, .43, 0, 0);
          ctx.strokeStyle = "#7e898e";
          ctx.lineWidth = .85;
          ctx.strokeRect(-size, -size * .8, size * 2.3, size * 1.6);
          ctx.beginPath();
          for (let row = 0; row < 4; row++) {
            const v = (row * .26 - .45) * size;
            ctx.moveTo(-size * .65, v);
            ctx.lineTo(size * (row === 3 ? .24 : .89), v);
          }
          ctx.stroke();
        } else {
          ctx.fillStyle = "#39444a";
          ctx.font = size + 'px ui-monospace, monospace';
          ctx.fillText(p.glyph, 0, 0);
        }
        ctx.restore();
      }
      ctx.globalAlpha = 1;
    }

    function drawTruss(t) {
      const growth = clamp((t - .18) / 1.42, 0, 1.22);
      for (const e of edges) e.depth = (points[e.a].z + points[e.b].z) * .5;
      edges.sort((a, b) => a.depth - b.depth);
      for (const e of edges) {
        const a = points[e.a], b = points[e.b];
        const start = Math.min(a.h, b.h);
        const drawn = ease((growth - start) / Math.max(.15, Math.abs(b.h - a.h) + .10));
        if (!drawn) continue;
        const x = mix(a.x, b.x, drawn), y = mix(a.y, b.y, drawn);
        const rim = pointer.active ? clamp(1 - Math.hypot((a.x+x)/2 - pointer.x, (a.y+y)/2 - pointer.y) / 125) : 0;
        const dx = x - a.x, dy = y - a.y;
        const key = Math.abs((dx * .48 + dy * .88) / (Math.hypot(dx, dy) || 1));
        const front = clamp(.50 + e.depth * .72);
        const steel = Math.round(163 - front * 99 + key * 14 + rim * 28);
        ctx.strokeStyle = 'rgb(' + steel + ',' + (steel+8) + ',' + (steel+12) + ')';
        ctx.lineWidth = .68 + front * 1.42;
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.lineTo(x, y);
        ctx.stroke();
        if (front > .52) {
          ctx.strokeStyle = 'rgba(242,249,250,' + (.50 + key * .34) + ')';
          ctx.lineWidth = .60;
          ctx.beginPath();
          ctx.moveTo(a.x - .48, a.y);
          ctx.lineTo(x - .48, y);
          ctx.stroke();
        }
      }
      for (const pt of points) {
        const alpha = ease((growth - pt.h) / .13);
        if (!alpha) continue;
        ctx.globalAlpha = alpha;
        ctx.beginPath();
        ctx.arc(pt.x, pt.y, 1.2 + (pt.z + 1) * .55, 0, 2 * Math.PI);
        ctx.fillStyle = "#627077";
        ctx.fill();
        ctx.fillStyle = "#e9f1f2";
        ctx.fillRect(pt.x - .85, pt.y - .85, 1, 1);
      }
      ctx.globalAlpha = 1;
      pulsePaths.forEach((path, i) => {
        const travel = (t - .62 - i * .52) / 1.14;
        if (travel < 0) return;
        const u = (travel % 1.9) * (path.length - 1);
        const step = Math.floor(u);
        if (step >= path.length - 1) return;
        const a = points[path[step]], b = points[path[step + 1]];
        const f = u - step;
        if (mix(a.h, b.h, f) > growth - .08) return;
        const x = mix(a.x, b.x, f), y = mix(a.y, b.y, f);
        ctx.strokeStyle = "#748eaa";
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(mix(a.x,b.x,Math.max(0,f-.23)), mix(a.y,b.y,Math.max(0,f-.23)));
        ctx.lineTo(x, y);
        ctx.stroke();
        ctx.beginPath();
        ctx.arc(x, y, 1.9, 0, Math.PI * 2);
        ctx.fillStyle = "#688cac";
        ctx.fill();
      });
    }

    function drawLabels(t) {
      if (width < 860 || height < 420 || t < 1.55) return;
      ctx.font = '12px system-ui, sans-serif';
      for (const [i, side, level, title] of labels) {
        const a = points[i];
        const end = cx + side * Math.min(width * .45, span * .62);
        const y = crown + rise * level;
        const elbow = cx + side * span * .34;
        ctx.globalAlpha = ease((t - 1.55 - level * .30) / .46);
        ctx.lineWidth = .7;
        ctx.strokeStyle = "#a4abad";
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.lineTo(elbow, y);
        ctx.lineTo(end, y);
        ctx.stroke();
        ctx.fillStyle = "#5c656a";
        ctx.textAlign = side < 0 ? "left" : "right";
        ctx.fillText(title, end, y - 6);
      }
      ctx.globalAlpha = 1;
      ctx.textAlign = "left";
    }

    function draw(t, dt) {
      if (pointer.active) {
        pointer.x = mix(pointer.x, pointer.aimX, damping(16, dt));
        pointer.y = mix(pointer.y, pointer.aimY, damping(16, dt));
      }
      turn = mix(turn, pointer.active ? (pointer.x / width - .5) * 2 : 0, damping(6, dt));
      pitch = mix(pitch, pointer.active ? (pointer.y / height - .5) * 2 : 0, damping(6, dt));
      project(t);
      ctx.clearRect(0, 0, width, height);
      ctx.save();
      ctx.translate(cx - span * .02, root + rise * .04);
      ctx.scale(span * .29, rise * .13);
      ctx.fillStyle = shadow;
      ctx.fillRect(-1, -1, 2, 2);
      ctx.restore();
      drawField(t, dt);
      drawTruss(t);
      ctx.globalAlpha = ease((t - 1.68) / .53);
      ctx.strokeStyle = "#9ca6ab";
      ctx.lineWidth = .76;
      ctx.stroke(crownWires);
      ctx.globalAlpha = 1;
      drawLabels(t);
    }

    function move(event) {
      pointer.aimX = event.clientX;
      pointer.aimY = event.clientY;
      if (!pointer.active) {
        pointer.x = pointer.aimX;
        pointer.y = pointer.aimY;
      }
      pointer.active = true;
    }
    resize();
    return { draw, resize, move, leave() { pointer.active = false; } };
  }

  function mount() {
    const intro = document.getElementById("studio-intro");
    if (!intro) return;
    const canvas = document.getElementById("intro-canvas");
    const enter = document.getElementById("intro-enter");
    const motion = matchMedia("(prefers-reduced-motion: reduce)");
    let session, frame, deadline, exitTimer, restoreFocus;

    function stop() {
      session?.abort();
      session = null;
      cancelAnimationFrame(frame);
      clearTimeout(deadline);
      clearTimeout(exitTimer);
    }

    const INTRO_SEEN_KEY = "doctology.v2.intro.seen";
    function markSeen() {
      try { localStorage.setItem(INTRO_SEEN_KEY, "1"); } catch { /* Storage optional. */ }
    }

    function hide() {
      intro.hidden = true;
      intro.inert = true;
      intro.classList.remove("is-playing", "is-exiting");
      // Reallocate the backing store only on replay.
      canvas.width = canvas.height = 1;
    }

    function dismiss() {
      if (intro.hidden || (!session && intro.classList.contains("is-exiting"))) return;
      markSeen();
      stop();
      document.body.classList.add("studio-ready");
      if (intro.contains(document.activeElement)) {
        const target = restoreFocus?.isConnected && restoreFocus !== document.body
          ? restoreFocus : document.querySelector("#chat-input, button.brand");
        target?.focus({ preventScroll: true });
      }
      intro.inert = true;
      if (motion.matches) hide();
      else {
        intro.classList.add("is-exiting");
        exitTimer = setTimeout(hide, 285);
      }
    }

    function replay() {
      stop();
      if (motion.matches) {
        document.body.classList.add("studio-ready");
        hide();
        return;
      }
      if (!intro.contains(document.activeElement)) restoreFocus = document.activeElement;
      intro.hidden = false;
      intro.inert = false;
      intro.classList.remove("is-playing", "is-exiting");
      document.body.classList.remove("studio-ready");
      void intro.offsetWidth; // Commit animation removal before restarting in the same task.
      intro.classList.add("is-playing");
      const ctx = canvas.getContext("2d");
      if (!ctx) {
        document.body.classList.add("studio-ready");
        hide();
        return;
      }
      const scene = createScene(intro, canvas, ctx);
      session = new AbortController();
      const options = { signal: session.signal };
      const start = performance.now();
      let previous = start, explored = false;
      let lastX, lastY;
      function animate(now) {
        // Fixed 60 Hz simulation ticks; use wall time for choreography even after a dropped frame.
        const ticks = Math.max(0, Math.floor((now - previous) / (1000 / 60)));
        previous += ticks * (1000 / 60);
        scene.draw((now - start) / 1000, Math.min(ticks, 4) / 60);
        frame = requestAnimationFrame(animate);
      }
      function onMove(event) {
        scene.move(event);
        if (!explored && (Math.hypot(event.movementX || 0, event.movementY || 0) > 1 ||
            (lastX !== undefined && Math.hypot(event.clientX - lastX, event.clientY - lastY) > 1))) {
          explored = true;
          clearTimeout(deadline);
          deadline = setTimeout(dismiss, Math.max(0, start + 5600 - performance.now()));
        }
        lastX = event.clientX;
        lastY = event.clientY;
      }
      intro.addEventListener("pointermove", onMove, options);
      intro.addEventListener("pointerleave", scene.leave, options);
      intro.addEventListener("pointercancel", scene.leave, options);
      window.addEventListener("blur", scene.leave, options);
      window.addEventListener("resize", scene.resize, options);
      motion.addEventListener("change", () => { if (motion.matches) dismiss(); }, options);
      window.addEventListener("pagehide", () => {
        stop();
        document.body.classList.add("studio-ready");
        hide();
      }, options);
      intro.addEventListener("click", (event) => {
        if (event.target === intro || event.target === canvas || enter.contains(event.target)) dismiss();
      }, options);
      window.addEventListener("keydown", (event) => {
        if (["Enter", " ", "Escape"].includes(event.key)) {
          event.preventDefault();
          event.stopPropagation();
          dismiss();
        } else if (event.key === "Tab") {
          event.preventDefault();
          enter.focus({ preventScroll: true });
        }
      }, { ...options, capture: true });
      enter.focus({ preventScroll: true });
      scene.draw(0, 0);
      frame = requestAnimationFrame(animate);
      deadline = setTimeout(dismiss, 3800);
    }

    globalThis.DocTologyIntro = { replay, dismiss };
    let seen = false;
    try { seen = localStorage.getItem(INTRO_SEEN_KEY) === "1"; } catch { seen = false; }
    if (seen || motion.matches) {
      document.body.classList.add("studio-ready");
      hide();
    } else {
      replay();
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount, { once: true });
  else mount();
})();
