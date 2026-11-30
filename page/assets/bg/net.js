/*
  The ground constellation.
  Ported from React Bits <Particles /> (reactbits.dev, MIT + Commons Clause) to dependency-free
  canvas 2D: the same unit-ball cloud, rotation, per-axis bob, perspective projection and
  proximity links (spatial buckets, depth layer, squared fade), plus the 1.8 s reveal and
  pointer parallax. It paints a single frame for reduced motion, stops when the tab is hidden,
  and yields to the footer's pause control.
*/
(() => {
  const canvas = document.getElementById('ground-net');
  const ctx = canvas && canvas.getContext('2d');
  if (!canvas || !ctx) return;

  const root = document.documentElement;
  const mq = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;
  const FOCAL = 1 / Math.tan((7.5 * Math.PI) / 180);
  const DEPTH = 10;
  const NEAR = 0.1;
  const FAR = 100;
  const INTRO = 1.8;
  const CAMERA = 20;
  const SPREAD = 9;
  const SPEED = 0.055;
  const REACH = 146;
  const HOVER = 1.1;
  const MAX_LINES = 720;

  let width = 1;
  let height = 1;
  let dpr = 1;
  let raf = 0;
  let last = 0;
  let inView = true;
  let tabOn = !document.hidden;
  let paused = false;
  let reduced = !!(mq && mq.matches);
  const gate = () => inView && tabOn && !paused && !reduced;

  const state = { clock: 0, spin: 0, reveal: 0, ox: 0, oy: 0 };
  const pointer = { nx: 0, ny: 0, inside: false };
  const cloud = { count: 0, positions: null, randoms: null, tints: null };
  const screen = { x: null, y: null, ahead: null, alpha: null };
  const lineCache = new Map();

  let palette = null;

  const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
  const smooth = t => { t = clamp(t, 0, 1); return t * t * (3 - 2 * t); };

  const seeded = seed => {
    let s = seed >>> 0;
    return () => {
      s = (s + 0x6d2b79f5) >>> 0;
      let t = s;
      t = Math.imul(t ^ (t >>> 15), t | 1);
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  };

  const hexToRgb = hex => {
    let v = String(hex).replace('#', '');
    if (v.length === 3) v = v.split('').map(c => c + c).join('');
    return /^[0-9a-f]{6}$/i.test(v) ? [0, 2, 4].map(i => parseInt(v.slice(i, i + 2), 16)) : [255, 255, 255];
  };

  const sprite = rgb => {
    const size = 32;
    const c = document.createElement('canvas');
    c.width = c.height = size;
    const g = c.getContext('2d');
    if (!g) return c;
    const grad = g.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
    grad.addColorStop(0, 'rgba(255,255,255,0.92)');
    grad.addColorStop(0.22, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.6)`);
    grad.addColorStop(0.55, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.14)`);
    grad.addColorStop(1, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0)`);
    g.fillStyle = grad;
    g.fillRect(0, 0, size, size);
    return c;
  };

  const readPalette = () => {
    const cs = getComputedStyle(root);
    const grab = (name, fallback) => cs.getPropertyValue(name).trim() || fallback;
    const light = root.getAttribute('data-theme') !== 'dark';
    const colors = [grab('--net-c1', '#8fe3ee'), grab('--net-c2', '#e9a8c8'), grab('--net-c3', '#f3edf3')];
    const rgb = colors.map(hexToRgb);
    const mixes = [];
    for (let i = 0; i < 3; i++) {
      for (let j = i; j < 3; j++) {
        mixes.push([
          (rgb[i][0] + rgb[j][0]) / 2,
          (rgb[i][1] + rgb[j][1]) / 2,
          (rgb[i][2] + rgb[j][2]) / 2
        ]);
      }
    }
    palette = { light, rgb, mixes, sprites: rgb.map(sprite), dot: light ? 0.5 : 0.62, line: light ? 0.36 : 0.5 };
    lineCache.clear();
  };

  const mixIndex = (a, b) => (a <= b ? (a * (5 - a)) / 2 + b : (b * (5 - b)) / 2 + a);

  const lineStyle = (a, b, alpha) => {
    const step = Math.round(clamp(alpha, 0, 1) * 18);
    const key = a + ',' + b + ',' + step;
    let style = lineCache.get(key);
    if (!style) {
      const c = palette.mixes[mixIndex(a, b)];
      style = `rgba(${c[0] | 0},${c[1] | 0},${c[2] | 0},${(step / 18).toFixed(3)})`;
      lineCache.set(key, style);
    }
    return style;
  };

  const dotStyle = (a, alpha) => {
    const step = Math.round(clamp(alpha, 0, 1) * 18);
    const key = 'd' + a + ',' + step;
    let style = lineCache.get(key);
    if (!style) {
      const c = palette.rgb[a];
      style = `rgba(${c[0]},${c[1]},${c[2]},${(step / 18).toFixed(3)})`;
      lineCache.set(key, style);
    }
    return style;
  };

  const targetCount = () => (width < 640 ? 48 : width < 1100 ? 88 : 136);

  const build = () => {
    const total = targetCount();
    if (total === cloud.count) return;
    const next = seeded(7919);
    const positions = new Float32Array(total * 3);
    const randoms = new Float32Array(total * 4);
    const tints = new Uint8Array(total);
    /* five knot points echo the render's clusters; the rest of the cloud stays open */
    const knots = [];
    for (let k = 0; k < 5; k++) {
      let x;
      let y;
      let z;
      do {
        x = next() * 2 - 1;
        y = next() * 2 - 1;
        z = (next() * 2 - 1) * 0.6;
      } while (x * x + y * y + z * z > 1);
      knots.push([x * 0.66, y * 0.66, z * 0.66]);
    }
    for (let i = 0; i < total; i++) {
      let x;
      let y;
      let z;
      if (next() < 0.68) {
        const k = knots[Math.floor(next() * knots.length)];
        x = k[0] + (next() * 2 - 1) * 0.3;
        y = k[1] + (next() * 2 - 1) * 0.3;
        z = k[2] + (next() * 2 - 1) * 0.34;
      } else {
        let len;
        do {
          x = next() * 2 - 1;
          y = next() * 2 - 1;
          z = next() * 2 - 1;
          len = x * x + y * y + z * z;
        } while (len > 1 || len === 0);
      }
      const len = Math.hypot(x, y, z);
      const scale = len > 1 ? 1 / len : Math.cbrt(next());
      positions.set([x * scale, y * scale, z * scale], i * 3);
      randoms.set([next(), next(), next(), next()], i * 4);
      tints[i] = Math.floor(next() * 3);
    }
    cloud.count = total;
    cloud.positions = positions;
    cloud.randoms = randoms;
    cloud.tints = tints;
    screen.x = new Float32Array(total);
    screen.y = new Float32Array(total);
    screen.ahead = new Float32Array(total);
    screen.alpha = new Float32Array(total);
  };

  const rotation = () => {
    const elapsed = state.clock * 1000;
    const x = Math.sin(elapsed * 0.0002) * 0.1;
    const y = Math.cos(elapsed * 0.0005) * 0.15;
    const z = state.spin;
    const sx = Math.sin(x);
    const cx = Math.cos(x);
    const sy = Math.sin(y);
    const cy = Math.cos(y);
    const sz = Math.sin(z);
    const cz = Math.cos(z);
    return [
      cy * cz + sy * sx * sz, cx * sz, -sy * cz + cy * sx * sz,
      -cy * sz + sy * sx * cz, cx * cz, sy * sz + cy * sx * cz,
      sy * cx, -sx, cy * cx
    ];
  };

  const project = m => {
    const total = cloud.count;
    const aspect = width / height;
    const oy = state.oy;
    const ox = state.ox;
    const oz = -(1 - smooth(state.reveal)) * 40;
    const p = cloud.positions;
    const rnd = cloud.randoms;
    for (let i = 0; i < total; i++) {
      const px = p[i * 3] * SPREAD;
      const py = p[i * 3 + 1] * SPREAD;
      const pz = p[i * 3 + 2] * SPREAD * DEPTH;
      const r0 = rnd[i * 4];
      const r1 = rnd[i * 4 + 1];
      const r2 = rnd[i * 4 + 2];
      const r3 = rnd[i * 4 + 3];
      const t = state.clock;
      const wx = m[0] * px + m[3] * py + m[6] * pz + ox + Math.sin(t * r2 + 6.28 * r3) * (0.1 + 1.4 * r0);
      const wy = m[1] * px + m[4] * py + m[7] * pz + oy + Math.sin(t * r1 + 6.28 * r0) * (0.1 + 1.4 * r3);
      const wz = m[2] * px + m[5] * py + m[8] * pz + oz + Math.sin(t * r3 + 6.28 * r1) * (0.1 + 1.4 * r2);
      const ahead = CAMERA - wz;
      if (ahead < NEAR || ahead > FAR) {
        screen.alpha[i] = 0;
        continue;
      }
      const edge = smooth((ahead - 1) / 3);
      const far = smooth((FAR - ahead) / (FAR * 0.1));
      const reveal = clamp(state.reveal * 1.6 - r2 * 0.6, 0, 1);
      screen.alpha[i] = far * edge * reveal * reveal;
      screen.x[i] = ((wx * FOCAL) / aspect / ahead) * 0.5 * width + width / 2;
      screen.y[i] = ((wy * FOCAL) / ahead) * 0.5 * height + height / 2;
      screen.ahead[i] = ahead;
    }
    return total;
  };

  const links = () => {
    const total = cloud.count;
    const cols = Math.max(1, Math.ceil(width / REACH) + 2);
    const buckets = new Map();
    for (let i = 0; i < total; i++) {
      if (screen.alpha[i] < 0.02) continue;
      const key = (Math.floor(screen.y[i] / REACH) + 1) * cols + Math.floor(screen.x[i] / REACH) + 1;
      const bucket = buckets.get(key);
      if (bucket) bucket.push(i);
      else buckets.set(key, [i]);
    }
    const limit = REACH * REACH;
    let count = 0;
    for (const [key, members] of buckets) {
      for (const offset of [0, 1, cols - 1, cols, cols + 1]) {
        const others = offset === 0 ? members : buckets.get(key + offset);
        if (!others) continue;
        for (let a = 0; a < members.length; a++) {
          const i = members[a];
          for (let b = offset === 0 ? a + 1 : 0; b < others.length; b++) {
            const j = others[b];
            const dx = screen.x[i] - screen.x[j];
            const dy = screen.y[i] - screen.y[j];
            const gap = dx * dx + dy * dy;
            if (gap > limit) continue;
            const layer = clamp(1 - Math.abs(screen.ahead[i] - screen.ahead[j]) / 18, 0, 1);
            if (layer <= 0) continue;
            if (count >= MAX_LINES) return count;
            const fade = 1 - Math.sqrt(gap) / REACH;
            const alpha = fade * fade * layer * 0.7 * Math.min(screen.alpha[i], screen.alpha[j]) * palette.line;
            if (alpha < 0.012) continue;
            ctx.beginPath();
            ctx.moveTo(screen.x[i], screen.y[i]);
            ctx.lineTo(screen.x[j], screen.y[j]);
            ctx.strokeStyle = lineStyle(cloud.tints[i], cloud.tints[j], alpha);
            ctx.stroke();
            count++;
          }
        }
      }
    }
    return count;
  };

  const dots = () => {
    const total = cloud.count;
    const rnd = cloud.randoms;
    for (let i = 0; i < total; i++) {
      const a = screen.alpha[i];
      if (a < 0.02) continue;
      const ahead = screen.ahead[i];
      const size = clamp((2.2 * CAMERA) / ahead, 0.7, 3.2) * (0.7 + rnd[i * 4] * 0.9);
      const x = screen.x[i];
      const y = screen.y[i];
      if (x < -20 || y < -20 || x > width + 20 || y > height + 20) continue;
      if (palette.light) {
        ctx.beginPath();
        ctx.arc(x, y, size * 0.55, 0, 6.2832);
        ctx.fillStyle = dotStyle(cloud.tints[i], a * palette.dot);
        ctx.fill();
      } else {
        const r = size * 3.4;
        ctx.globalAlpha = a * palette.dot;
        ctx.drawImage(palette.sprites[cloud.tints[i]], x - r, y - r, r * 2, r * 2);
      }
    }
    ctx.globalAlpha = 1;
  };

  const render = () => {
    if (!palette) return;
    build();
    ctx.clearRect(0, 0, width, height);
    ctx.globalCompositeOperation = palette.light ? 'source-over' : 'lighter';
    ctx.lineWidth = palette.light ? 0.7 : 0.9;
    project(rotation());
    links();
    dots();
    ctx.globalCompositeOperation = 'source-over';
  };

  const frame = now => {
    raf = 0;
    if (!gate()) return;
    const dt = last ? clamp((now - last) / 1000, 0.0005, 0.05) : 1 / 60;
    last = now;
    state.clock += dt * SPEED;
    state.spin += dt * SPEED * 0.6;
    if (state.reveal < 1) state.reveal = Math.min(1, state.reveal + dt / INTRO);
    const follow = 1 - Math.exp(-dt / 0.35);
    const tx = pointer.inside ? -pointer.nx * HOVER : 0;
    const ty = pointer.inside ? -pointer.ny * HOVER : 0;
    state.ox += (tx - state.ox) * follow;
    state.oy += (ty - state.oy) * follow;
    render();
    raf = requestAnimationFrame(frame);
  };

  const wake = () => {
    if (!raf && gate()) raf = requestAnimationFrame(frame);
  };

  const resize = () => {
    width = Math.max(1, Math.round(canvas.clientWidth));
    height = Math.max(1, Math.round(canvas.clientHeight));
    dpr = Math.min(window.devicePixelRatio || 1, 1.75);
    canvas.width = Math.max(1, Math.round(width * dpr));
    canvas.height = Math.max(1, Math.round(height * dpr));
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    build();
    render();
    wake();
  };

  const setPaused = value => {
    paused = value;
    if (value) root.setAttribute('data-ground-paused', '');
    else root.removeAttribute('data-ground-paused');
    const toggle = document.querySelector('.nav__motion');
    if (toggle) {
      toggle.setAttribute('aria-pressed', String(value));
      toggle.setAttribute('aria-label', value ? 'Play background motion' : 'Pause background motion');
    }
    if (paused) {
      cancelAnimationFrame(raf);
      raf = 0;
      last = 0;
    } else {
      last = 0;
      wake();
    }
  };

  const toggle = document.querySelector('.nav__motion');
  if (toggle) toggle.addEventListener('click', () => setPaused(!paused));

  window.addEventListener('pointermove', event => {
    if (event.pointerType !== 'mouse' || reduced) return;
    const r = canvas.getBoundingClientRect();
    if (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom) {
      pointer.inside = false;
      return;
    }
    pointer.inside = true;
    pointer.nx = ((event.clientX - r.left) / Math.max(1, r.width)) * 2 - 1;
    pointer.ny = ((event.clientY - r.top) / Math.max(1, r.height)) * 2 - 1;
  }, { passive: true });
  window.addEventListener('pointerleave', () => { pointer.inside = false; }, { passive: true });
  window.addEventListener('blur', () => { pointer.inside = false; });

  window.addEventListener('resize', resize, { passive: true });
  if (window.ResizeObserver) new ResizeObserver(resize).observe(canvas);

  if (window.IntersectionObserver) {
    new IntersectionObserver(entries => {
      inView = entries.some(entry => entry.isIntersecting);
      last = 0;
      if (inView) wake();
      else {
        cancelAnimationFrame(raf);
        raf = 0;
      }
    }).observe(canvas);
  }

  document.addEventListener('visibilitychange', () => {
    tabOn = !document.hidden;
    last = 0;
    if (tabOn) wake();
    else {
      cancelAnimationFrame(raf);
      raf = 0;
    }
  });

  if (window.MutationObserver) {
    new MutationObserver(() => {
      readPalette();
      if (reduced || paused) render();
    }).observe(root, { attributes: true, attributeFilter: ['data-theme'] });
  }

  if (mq) {
    const onChange = event => {
      reduced = event.matches;
      if (reduced) {
        cancelAnimationFrame(raf);
        raf = 0;
        state.reveal = 1;
        render();
      } else {
        state.reveal = 1;
        wake();
      }
    };
    if (mq.addEventListener) mq.addEventListener('change', onChange);
    else if (mq.addListener) mq.addListener(onChange);
  }

  readPalette();
  state.reveal = reduced ? 1 : 0;
  if (reduced) state.clock = 8;
  resize();
  if (reduced) render();
})();
