/* Each large node corresponds to a model input or hidden unit. Smaller dots trace the flow. */
(() => {
  const canvas = document.querySelector('#brain'),
    ctx = canvas.getContext('2d');
  const toggle = document.querySelector('#motion');
  let state = {},
    width,
    height,
    pause = matchMedia('(prefers-reduced-motion: reduce)').matches;
  let previous = 0,
    elapsed = 0,
    frame;
  const tau = Math.PI * 2,
    sin = Math.sin,
    cos = Math.cos;
  const nodes = Array.from({ length: 30 }, (_, i) => {
    const y = 1 - (i + 0.5) / 15,
      r = Math.sqrt(1 - y * y);
    return [r * cos(i * 2.4), y, r * sin(i * 2.4)];
  });
  function dot(x, y, r, color, opacity) {
    ctx.globalAlpha = Math.max(0, Math.min(1, opacity));
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.arc(x, y, r, 0, tau);
    ctx.fill();
  }
  function glow(x, y, r, color, intensity) {
    const shade = ctx.createRadialGradient(x, y, 0, x, y, r);
    shade.addColorStop(0, color);
    shade.addColorStop(1, 'rgba(25,35,115,0)');
    ctx.globalAlpha = intensity;
    ctx.fillStyle = shade;
    ctx.fillRect(x - r, y - r, r * 2, r * 2);
  }
  function paint() {
    if (!width || !height) return;
    const active = Boolean(state.progress),
      t = elapsed,
      turn = t * 0.24,
      cx = width / 2,
      cy = height / 2;
    const radius = Math.min(height * 0.372, width * 0.22);
    const inputs = state.signals?.[0],
      hidden = state.signals?.[1];
    const energy = Math.min(1, Math.abs(state.decision?.prediction ?? 0) * 100);
    ctx.clearRect(0, 0, width, height);
    ctx.save();
    ctx.translate(cx, cy);
    ctx.globalCompositeOperation = 'lighter';
    glow(-radius * 0.46, -radius * 0.25, radius * 1.28, '#1161ec', 0.33);
    glow(radius * 0.5, radius * 0.4, radius * 1.2, '#651bee', 0.32);
    // A field of flowing particles converges on the network from both sides.
    for (const direction of [-1, 1]) {
      for (let path = 0; path < 11; path++) {
        for (let n = 0; n < 43; n++) {
          const u = 1 - ((n / 43 + t * 0.09 + path * 0.033) % 1);
          const x = direction * (radius * 0.55 + u * (cx - radius * 0.48));
          const y =
            radius *
              (0.26 * sin(u * 5 + t * 0.55 + path * 0.14 + direction) +
                (path / 10 - 0.5) * (0.36 + u) * (0.65 + 0.35 * cos(t * 0.61 + u * 6))) +
            direction * 5;
          dot(
            x,
            y,
            0.6 + (n % 5 === 0) * 0.35,
            direction === 1 ? '#b7a3ff' : '#70eeff',
            (0.15 + 0.32 * sin(n * 0.36 + t) ** 2) * sin(u * Math.PI) ** 0.6,
          );
        }
      }
    }
    // Rotate the sphere in 3D. Preserve the topology while the neuron amplitudes change.
    function project(x, y, z) {
      const a = x * cos(turn) - z * sin(turn),
        b = x * sin(turn) + z * cos(turn);
      const depth = b * 0.91 + y * 0.41,
        s = radius * (1 + depth * 0.11);
      return [a * s, (y * 0.91 - b * 0.41) * s, (depth + 1) / 2];
    }
    for (let i = 0; i < 1100; i++) {
      const v = 1 - (i + 0.5) / 550,
        r = Math.sqrt(1 - v * v),
        a = i * 2.39996;
      const ripple = 1 + 0.026 * sin(5 * v + t * 1.5 + a * 4) + 0.025 * energy;
      const [x, y, z] = project(cos(a) * r * ripple, v * ripple, sin(a) * r * ripple);
      const intensity = 0.45 + 0.5 * sin(t * 1.6 + i * 13.92) ** 2;
      dot(x, y, 0.45 + 0.65 * z, x + y * 0.4 < 0 ? '#52ceff' : '#a48cff', intensity * (0.12 + 0.48 * z));
    }
    const pts = nodes.map((v, i) => {
      const value = Math.abs(i < 14 ? (inputs?.[i] ?? 0) / 4 : (hidden?.[i - 14] ?? 0));
      const a = project(...v.map((n) => n * (0.81 + value * 0.16)));
      return [...a, value, i < 14 ? '#52deff' : '#ac8cff'];
    });
    for (let i = 0; i < 14; i++) {
      for (let j = 14; j < 30; j++) {
        const [x, y, z, amp, color] = pts[i],
          [x2, y2, z2, amp2] = pts[j];
        if ((i + j) % 3 && Math.hypot(x - x2, y - y2) > radius * 1.3) continue;
        const power = (0.38 + 0.42 * (amp + amp2)) * (z + z2 + 0.22);
        ctx.lineWidth = 0.48 + amp * 0.44;
        ctx.strokeStyle = (i + j) % 2 ? color : pts[j][4];
        ctx.globalAlpha = Math.min(0.5, power * 0.26);
        ctx.beginPath();
        ctx.moveTo(x, y);
        ctx.lineTo(x2, y2);
        ctx.stroke();
        const q = (t * (0.24 + 0.15 * amp) + i * 0.131 + j * 0.27) % 1;
        if ((i + j) % 3 === 0 || active)
          dot(x + (x2 - x) * q, y + (y2 - y) * q, 1.16, '#d3efff', power * sin(q * Math.PI));
      }
    }
    for (const [x, y, z, strength, color] of pts) {
      const power = 0.42 + strength * 0.4 + 0.18 * sin(t * 2.5 + z * 8);
      glow(x, y, 8 + strength * 9, color, power * 0.78);
      dot(x, y, 1 + strength * 1.5 + z, '#e2faff', 0.5 + power * 0.6);
    }
    // Equatorial orbit with a nearer, illuminated arc.
    ctx.rotate(-0.29);
    for (let i = 0; i < 390; i++) {
      const angle = (tau * i) / 390,
        depth = (sin(angle) + 1) / 2;
      dot(
        radius * 1.48 * cos(angle),
        radius * 0.4 * sin(angle),
        0.74,
        depth > 0.6 ? '#ab9cff' : '#6eb9ff',
        0.07 + depth ** 3 * 0.6,
      );
    }
    const angle = t * 1.27;
    glow(radius * 1.48 * cos(angle), radius * 0.4 * sin(angle), 11, '#7ad6ff', 0.75);
    dot(radius * 1.48 * cos(angle), radius * 0.4 * sin(angle), 2.2, '#fff', 0.95);
    ctx.restore();
  }
  function animate(time) {
    frame = 0;
    if (document.hidden || pause) return;
    if (time - previous > 32) {
      elapsed += Math.min(time - previous, 75) * 0.001 * (state.progress ? 2.25 : state.online ? 1 : 0.2);
      previous = time;
      paint();
    }
    frame = requestAnimationFrame(animate);
  }
  function resume() {
    if (!frame && !pause && !document.hidden) frame = requestAnimationFrame(animate);
    const label = pause ? '애니메이션 재생' : '애니메이션 일시 정지';
    toggle.title = label;
    toggle.setAttribute('aria-label', label);
    toggle.querySelector('path').setAttribute('d', pause ? 'M7 5l11 7-11 7z' : 'M9 6v12m6-12v12');
  }
  toggle.onclick = () => {
    pause = !pause;
    resume();
  };
  document.addEventListener('visibilitychange', resume);
  new ResizeObserver(() => {
    const d = Math.min(2, devicePixelRatio || 1);
    width = canvas.clientWidth;
    height = canvas.clientHeight;
    canvas.width = Math.round(width * d);
    canvas.height = Math.round(height * d);
    ctx.setTransform(d, 0, 0, d, 0, 0);
    paint();
  }).observe(canvas);
  window.updateNetwork = (data) => {
    state = data;
    if (pause) paint();
  };
  resume();
})();
