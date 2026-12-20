/* 光谱 · ThinkSmart View. All movement is driven by the music output meter. */
(() => {
  'use strict';
  const de = document.documentElement;
  const origin = location.hostname === 'localhost' ? 'http://localhost:8091' : 'http://127.0.0.1:8091';
  const prng = seed => () => (seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0) / 4294967296;
  const colors = [
    ['#4ae8ff', '#3d89ff', '#8666ff', '#e350ee', '#ff9580'],
    ['#56ffde', '#14acb7', '#2773ea', '#5756f5', '#a4cfff'],
    ['#9996ff', '#ae6af7', '#ea5ab8', '#fc577d', '#ff9b65'],
    ['#fafd95', '#ffb315', '#ff6f39', '#e44556', '#c25afd'],
    ['#68dcff', '#2dc8eb', '#04aebb', '#37d89b', '#d5dc66'],
    ['#bf8cf7', '#705dde', '#477af7', '#7fbbfd', '#ffd1cb']
  ];
  const pref = { auto: false, hue: 0, reduce: false };
  try {
    const saved = JSON.parse(localStorage.getItem('ts.spectrum') || '{}');
    pref.auto = saved.auto === true;
    pref.reduce = saved.reduce === true;
    if (Number.isInteger(saved.hue) && colors[saved.hue]) pref.hue = saved.hue;
  } catch (_) {}
  let songColor = 0;
  const scheme = () => colors[pref.auto ? songColor : pref.hue];
  const less = matchMedia('(prefers-reduced-motion: reduce)');
  const reduced = () => less.matches || pref.reduce;
  let port = false;
  const full = { lines: 64, pts: 92, glints: 19, haze: 12, stars: 350 };
  const lite = { lines: 28, pts: 78, glints: 8, haze: 5, stars: 110 };
  // A single triangle strip carries the halo, all the antialiased strands and the sparks.
  // Keep one context and one buffer per desktop. Only coordinates and energy change per frame.
  function createMesh(gl) {
    // Four border strokes, a four-vertex background, two joining vertices per strip.
    const curves = full.lines + full.haze + full.glints + 4;
    const capacity = 4 + curves * (2 * (full.pts + 1) + 2) + 6 * full.stars;
    const program = gl.createProgram();
    const compile = (type, source) => {
      const shader = gl.createShader(type);
      gl.shaderSource(shader, source);
      gl.compileShader(shader);
      gl.attachShader(program, shader);
      gl.deleteShader(shader);
    };
    compile(
      gl.VERTEX_SHADER,
      `
      attribute vec4 vertex;
      uniform vec4 camera;
      uniform vec3 palette[5];
      uniform vec3 rim;
      varying mediump vec4 color;
      varying mediump vec2 edge;
      vec3 gradient(float t) {
        float p = clamp(t, 0., 1.) * 4.;
        if (p < 1.) return mix(palette[0], palette[1], p);
        if (p < 2.) return mix(palette[1], palette[2], p - 1.);
        if (p < 3.) return mix(palette[2], palette[3], p - 2.);
        return mix(palette[3], palette[4], p - 3.);
      }
      void main() {
        vec2 position = vertex.xy / 32.;
        float kind = floor(vertex.w / 2048.);
        float alpha = (vertex.w - 2048. * kind) / 1024.;
        float distance = vertex.z / 256.;
        edge = vec2(distance, kind < 0. ? -1. : (distance == 0. ? 1. : abs(distance)));
        vec2 p = position;
        if (kind < 0.) {
          color = vec4(position / 768. + .5, 0., alpha);
        } else {
          vec2 dir = vec2(522., -351.);
          float t = dot(p - vec2(133., 556.), dir) / dot(dir, dir);
          if (kind == 1.) {
            dir = vec2(-260., 497.);
            t = 1. - dot(p - vec2(490., 112.), dir) / dot(dir, dir);
          }
          color = vec4(kind == 2. ? rim : gradient(t), alpha);
          p = mat2(camera.x, camera.y, -camera.y, camera.x) * p;
          p.y = (p.y + camera.w) * camera.z;
        }
        gl_Position = vec4(p / vec2(384., -384.), 0., 1.);
      }`
    );
    compile(
      gl.FRAGMENT_SHADER,
      `
      precision mediump float;
      varying vec4 color;
      varying vec2 edge;
      uniform sampler2D aura;
      void main() {
        if (edge.y < 0.) {
          gl_FragColor = texture2D(aura, color.xy) * color.w;
        } else {
          float coverage = clamp(edge.y - abs(edge.x), 0., min(1., 2. * edge.y - 1.));
          float a = color.a * coverage;
          gl_FragColor = vec4(color.rgb * a, a);
        }
      }`
    );
    gl.linkProgram(program);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw Error(gl.getProgramInfoLog(program));
    gl.useProgram(program);
    // Eight bytes per vertex. A signed half-width identifies the two edges (zero = spark).
    // The last short holds the pass number and opacity, preserving all 1025 alpha levels.
    const data = new Int16Array(capacity * 4);
    const scale = gl.drawingBufferWidth / 768;
    const buffer = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
    gl.bufferData(gl.ARRAY_BUFFER, data.byteLength, gl.DYNAMIC_DRAW);
    const vertex = gl.getAttribLocation(program, 'vertex');
    gl.enableVertexAttribArray(vertex);
    gl.vertexAttribPointer(vertex, 4, gl.SHORT, false, 0, 0);
    const camera = gl.getUniformLocation(program, 'camera');
    const palette = gl.getUniformLocation(program, 'palette[0]');
    const rim = gl.getUniformLocation(program, 'rim');
    gl.bindTexture(gl.TEXTURE_2D, gl.createTexture());
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, true);
    gl.enable(gl.BLEND);
    let index = 0,
      upload = data;
    function point(x, y, material) {
      data[index++] = x * 32;
      data[index++] = y * 32;
      data[index++] = 0;
      data[index++] = material;
    }
    // Degenerate triangles join independent strips without a draw call for every curve.
    function join(start) {
      for (let k = 0; k < 4; k++) {
        data[start + k] = data[start + k - 4];
        data[start + k + 4] = data[start + k + 8];
      }
    }
    return {
      setup(aura, colors, night) {
        gl.uniform3fv(
          palette,
          colors.flatMap(hex =>
            hex
              .slice(1)
              .match(/../g)
              .map(v => parseInt(v, 16) / 255)
          )
        );
        gl.uniform3f(rim, night ? 0.74 : 1, night ? 0.93 : 1, 1);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, aura);
        gl.blendFunc(gl.ONE, night ? gl.ONE : gl.ONE_MINUS_SRC_ALPHA);
      },
      start(alpha, angle, stretch, dy) {
        gl.uniform4f(camera, Math.cos(angle), Math.sin(angle), stretch, dy);
        index = 0;
        const material = Math.trunc(alpha * 1024) - 2048;
        point(-384, -384, material);
        point(-384, 384, material);
        point(384, -384, material);
        point(384, 384, material);
      },
      stroke(xy, width, alpha, kind) {
        const start = index,
          end = xy.length - 2;
        let out = start + 8;
        const half = 0.5 * (1 + width * scale);
        const radius = half / scale,
          edge = half * 256,
          material = kind * 2048 + alpha * 1024;
        for (let i = 0; i <= end; i += 2) {
          const prev = i ? i - 2 : end - 2,
            next = i === end ? 2 : i + 2;
          const tx = xy[next] - xy[prev],
            ty = xy[next + 1] - xy[prev + 1];
          const factor = radius / Math.sqrt(tx * tx + ty * ty + 0.0001);
          const dx = -ty * factor,
            dy = tx * factor,
            x = xy[i],
            y = xy[i + 1];
          data[out] = (x + dx) * 32;
          data[out + 1] = (y + dy) * 32;
          data[out + 2] = edge;
          data[out + 3] = material;
          data[out + 4] = (x - dx) * 32;
          data[out + 5] = (y - dy) * 32;
          data[out + 6] = -edge;
          data[out + 7] = material;
          out += 8;
        }
        index = out;
        join(start);
      },
      star(x, y, size, alpha) {
        const start = index;
        index += 8;
        const d = Math.max(1.25, size),
          material = alpha * (size / d) ** 2 * 1024;
        point(x, y, material);
        point(x, y + d, material);
        point(x + d, y, material);
        point(x + d, y + d, material);
        join(start);
      },
      release() {
        gl.getExtension('WEBGL_lose_context')?.loseContext();
      },
      finish() {
        gl.clear(gl.COLOR_BUFFER_BIT);
        if (upload.length !== index) upload = data.subarray(0, index);
        gl.bufferSubData(gl.ARRAY_BUFFER, 0, upload);
        gl.drawArrays(gl.TRIANGLE_STRIP, 0, index / 4);
      }
    };
  }
  function canvasBrush(canvas) {
    const g = canvas.getContext('2d'),
      scale = canvas.width / 768;
    let ink, shine, edge, dark, image;
    function gradient(colors, x, y, x2, y2) {
      const line = g.createLinearGradient(x, y, x2, y2);
      colors.forEach((s, i) => line.addColorStop(i * 0.25, s));
      return line;
    }
    return {
      setup(aura, colors, night) {
        image = aura;
        dark = night;
        ink = gradient(colors, 133, 556, 655, 205);
        shine = gradient([...colors].reverse(), 490, 112, 230, 609);
        edge = night ? '#bdedff' : '#ffffff';
      },
      start(alpha, angle, stretch, dy) {
        g.save();
        g.setTransform(scale, 0, 0, scale, canvas.width / 2, canvas.height / 2);
        g.clearRect(-384, -384, 768, 768);
        g.globalAlpha = alpha;
        g.drawImage(image, -384, -384, 768, 768);
        g.scale(1, stretch);
        g.translate(0, dy);
        g.rotate(angle);
        g.globalCompositeOperation = dark ? 'lighter' : 'source-over';
        g.lineJoin = 'round';
        g.fillStyle = ink;
      },
      stroke(xy, width, alpha, kind) {
        g.strokeStyle = kind === 0 ? ink : kind === 1 ? shine : edge;
        g.lineWidth = width;
        g.globalAlpha = alpha;
        g.beginPath();
        g.moveTo(xy[0], xy[1]);
        for (let i = 2; i < xy.length; i += 2) g.lineTo(xy[i], xy[i + 1]);
        g.closePath();
        g.stroke();
      },
      star(x, y, size, alpha) {
        g.globalAlpha = alpha;
        g.fillRect(x, y, size, size);
      },
      finish() {
        g.restore();
      }
    };
  }

  let renderer = null,
    software = false;
  function brush(canvas) {
    if (renderer) return renderer;
    if (!software) {
      try {
        const gl = canvas.getContext('webgl', {
          antialias: false,
          depth: false,
          stencil: false,
          alpha: true,
          preserveDrawingBuffer: true
        });
        if (gl) {
          const mesh = createMesh(gl);
          canvas.addEventListener(
            'webglcontextlost',
            () => {
              if (!canvas.isConnected) return;
              software = true;
              renderer = null;
              cache = '';
              canvas.replaceWith(canvas.cloneNode(false));
              if (active) field();
            },
            { once: true }
          );
          return (renderer = mesh);
        }
      } catch (err) {
        console.warn('Spectrum WebGL unavailable, using Canvas 2D', err.message);
        const fresh = canvas.cloneNode(false);
        canvas.replaceWith(fresh);
        canvas = fresh;
      }
    }
    software = true;
    canvas.width = canvas.height = 480;
    return (renderer = canvasBrush(canvas));
  }

  function releaseBrush() {
    if (!renderer) return;
    // Detach before deliberately losing the context so the loss handler ignores it.
    const canvas = one('.field');
    canvas.replaceWith(canvas.cloneNode(false));
    renderer.release?.();
    renderer = null;
  }
  function halo(canvas, mode) {
    const painter = brush(canvas),
      r = prng(746),
      c = scheme(),
      abs = Math.abs,
      cos = Math.cos,
      sin = Math.sin,
      T = 2 * Math.PI,
      night = !isLight();
    const quality = software ? lite : full;
    const { pts, glints, haze } = quality;
    const lines = mode === 'idle' && !software ? 48 : quality.lines;
    const xy = new Float32Array((pts + 1) * 2);
    const stars = Array.from({ length: quality.stars }, () => ({
      theta: T * r(),
      ro: 155 + r() * 175,
      sz: r() ** 4 * 1.3 + 0.22,
      w: r() * 6,
      z: r()
    }));
    if (painter.palette !== c || painter.night !== night) {
      const aura = document.createElement('canvas');
      aura.width = aura.height = 256;
      const ctx = aura.getContext('2d');
      ctx.scale(0.5, 0.5);
      for (let i = 0; i < 8; i++) {
        const a = (T * i) / 8,
          x = 256 + cos(a) * 134,
          y = 256 + sin(a) * 132;
        const col = c[Math.floor((1 + cos(a + 0.68)) * 2.38)];
        const light = ctx.createRadialGradient(x, y, 0, x, y, 153);
        light.addColorStop(0, col + '58');
        light.addColorStop(0.48, col + '20');
        light.addColorStop(1, col + '00');
        ctx.fillStyle = light;
        ctx.fillRect(0, 0, 512, 512);
      }
      const fade = ctx.createRadialGradient(256, 256, 171, 256, 256, 255);
      fade.addColorStop(0, 'black');
      fade.addColorStop(1, 'transparent');
      ctx.globalCompositeOperation = 'destination-in';
      ctx.fillStyle = fade;
      ctx.fillRect(0, 0, 512, 512);
      painter.setup(aura, c, night);
      painter.night = night;
      painter.palette = c;
    }
    const basis = new Float32Array((pts + 1) * 9);
    const draw = (t, bass, mid, high, beat) => {
      if (nativeLive) {
        painter.start(0.89, 0, 1, 0);
        painter.finish();
        return;
      }
      const m = t,
        breath = sin(m * 0.95);
      let stretch = 1,
        offset = 0;
      const tilt = -0.28 + 0.1 * sin(m * 0.55);
      for (let i = 0; i <= pts; i++) {
        let a = (T * i) / pts,
          b = 9 * i,
          con = cos(a),
          si = sin(a),
          amp = 1 + 0.065 * sin(3 * a + m) + 0.025 * sin(5 * a - m * 2);
        let u = 2 * a + 0.6 * sin(a + m * 0.53) + m * 0.88,
          dx = cos(u),
          dz = sin(u);
        basis[b] = con;
        basis[b + 1] = si;
        basis[b + 2] =
          amp * (199 + 10 * bass + 12 * beat) + 12 * sin(a * 2 + m * 1.6) + high * 7 * sin(9 * a + m);
        basis[b + 3] = dx * (87 + 12 * breath + 9 * mid);
        basis[b + 4] = dz * (84 + 15 * mid);
        basis[b + 5] = 42 * cos(a * 3 - m * 0.82);
        basis[b + 6] = 23 * sin(a * 3 + m);
        basis[b + 7] = cos(3 * a + m * 0.45);
        basis[b + 8] = sin(a * 2 - m * 0.71);
      }
      if (mode === 'home' || mode === 'glow' || mode === 'idle') {
        let lo = 1e4,
          hi = -1e4;
        const st = sin(tilt),
          ct = cos(tilt);
        for (let j = -5; j <= 5; j++) {
          const u = j / 5,
            s = 1 - u * u,
            roll = sin(u * 3.5 + m * 0.71) * s,
            twist = cos(u * 2.9 + m * 0.64) * s;
          for (let i = 0; i < pts; i += 3) {
            const b = i * 9,
              R = basis[b + 2] + u * basis[b + 3] + 27 * roll * basis[b + 7],
              z = u * basis[b + 4] + basis[b + 5] + twist * 34;
            const yy =
              ((basis[b] * R + basis[b + 6] + z * 0.28) * st +
                (basis[b + 1] * R * 0.9 - z * 0.66 + 20 * basis[b + 8]) * ct) *
              (1 + z * 0.00078);
            lo = Math.min(lo, yy);
            hi = Math.max(hi, yy);
          }
        }
        stretch = Math.min(1.03, (mode === 'home' ? (port ? 548 : 487) : 555) / (hi - lo));
        offset = -(lo + hi) / 2;
      }
      painter.start((0.81 + 0.19 * mid) * (mode === 'lines' ? 0.73 : 1), tilt, stretch, offset);
      function strand(u, width, opacity, pass = 0) {
        const s = 1 - u * u;
        const at = pass === 1 ? 0.41 : 0;
        const roll = sin(u * 3.5 + m * 0.71) * s,
          twist = cos(u * 2.9 + m * 0.64) * s;
        for (let i = 0; i <= pts; i++) {
          const b = i * 9;
          const radius =
            basis[b + 2] + u * basis[b + 3] + 27 * roll * basis[b + 7] + (pass === 1 ? 13 * basis[b + 8] : 0);
          const z = u * basis[b + 4] + basis[b + 5] + twist * 34;
          const f = 1 + z * 0.00078;
          const x = (basis[b] * radius + basis[b + 6] + z * 0.28 + at * basis[b + 4]) * f;
          const y = (basis[b + 1] * radius * 0.9 - z * 0.66 + 20 * basis[b + 8] + at * basis[b + 3]) * f;
          xy[i * 2] = x;
          xy[i * 2 + 1] = y;
        }
        painter.stroke(xy, width, Math.min(1, opacity), pass);
      }
      for (let j = 0; j < haze; j++)
        strand(-1 + (2 * j) / (haze - 1), 12, ((night ? 0.042 : 0.075) * 12) / haze);
      for (let j = 0; j < lines; j++) {
        const u = (j / (lines - 1) - 0.5) * 2;
        const alpha =
          (night ? 0.35 : 0.61) *
          (0.92 + 0.33 * mid + 0.28 * beat) *
          (0.33 + 0.56 * cos(u * 5.4 - m * 0.62) ** 2 + 1.25 * abs(u) ** 12) *
          (j % 7 === 0 ? 1.65 : 1);
        strand(u, (j % 9 ? 1.02 : 1.7) * (software ? 1.38 : 1), alpha * (software ? 1.45 : 1));
      }
      for (let i = 0; i < glints; i++)
        strand(
          -1 + (2 * i) / (glints - 1),
          0.85,
          (night ? 0.13 : 0.24) * (1 + high) * (software ? 1.7 : 1),
          1
        );
      strand(1, 1.4, night ? 0.33 : 0.61, 2);
      strand(-1, 1.6, night ? 0.33 : 0.61, 2);
      strand(0.88, 0.76, night ? 0.33 : 0.61, 2);
      strand(-0.92, 0.68, night ? 0.33 : 0.61, 2);
      for (const star of stars) {
        let a = star.theta + m * (0.011 + 0.05 * star.z),
          R = star.ro + 16 * cos(3 * a + m * 0.6) + 7 * sin(star.w + m),
          x = cos(a) * R * 1.04,
          y = sin(a) * R * 0.91;
        const alpha = (0.38 + high * 0.29 + 0.27 * sin(star.w + t * 0.84)) * Math.min(1, (358 - R) / 43);
        painter.star(x, y, star.sz, alpha);
      }
      painter.finish();
    };
    return draw;
  }

  const icons = {
    back: 'M15 4l-8 8 8 8',
    down: 'M5 9l7 7 7-7',
    next: 'M6 5l10 7-10 7z M19 5v14',
    prev: 'M18 5L8 12l10 7z M5 5v14',
    pause: 'M6 5h3v14H6z M15 5h3v14h-3z',
    play: 'M6 4l13 8-13 8z',
    mic: 'M9 6a3 3 0 1 1 6 0v6a3 3 0 0 1-6 0z M5 11v1a7 7 0 0 0 14 0v-1M12 19v3',
    apps: 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
    heart: 'M12 21C6 16 2 13 2 8.5a5.5 5.5 0 0 1 10-3.1 5.5 5.5 0 0 1 10 3.1C22 13 18 16 12 21z',
    music:
      'M8 18V6l12-3v13M8 10l12-3M8 18a3.5 3 0 1 1-7 0 3.5 3 0 0 1 7 0M20 16a3.5 3 0 1 1-7 0 3.5 3 0 0 1 7 0',
    list: 'M3 5h1m4 0h13M3 12h1m4 0h13M3 19h1m4 0h13',
    adjust:
      'M3 6h8m4 0h6M3 12h2m4 0h12M3 18h10m4 0h4M15 6a2 2 0 1 1-4 0 2 2 0 1 1 4 0M9 12a2 2 0 1 1-4 0 2 2 0 1 1 4 0M17 18a2 2 0 1 1-4 0 2 2 0 1 1 4 0',
    vol: 'M3 9h4l5-4v14l-5-4H3zM16 8q4 4 0 8m3-11q6 7 0 14',
    mute: 'M3 9h4l5-4v14l-5-4H3zM16 9l6 6m0-6l-6 6',
    radio: 'M3 8h18v13H3z M3 8l16-6 M7 12h4m-4 4h3m9-1.5a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0',
    moon: 'M21 14a9 9 0 1 1-11-11A9 9 0 0 0 21 14z',
    search: 'M16 16l5 5 M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0',
    clock: 'M12 6v6l4 2 M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0',
    spin: 'M4 10a8 8 0 0 1 14-4l2 3m-5-1 5 1-1-5M20 14a8 8 0 0 1-14 4l-2-3m5 1-5-1 1 5',
    message: 'M4 17a9 8 0 1 1 5 2l-6 2zM8 10h8M8 14h5',
    arrow: 'M9 5l7 7-7 7'
  };
  function icon(id, size = 32) {
    const fill = ['next', 'prev', 'play', 'pause'].includes(id);
    return `<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="${fill ? 'currentColor' : 'none'}" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="${icons[id]}"/></svg>`;
  }
  const button = (a, i, name, cls = '', size = 32) =>
    `<button class="ic ${cls}" data-act="${a}" aria-label="${name}">${icon(i, size)}</button>`;
  const entry = (a, i, name) =>
    `<button class="sp-item" data-act="${a}">${icon(i, 29)}<span>${name}</span>${icon('arrow', 23)}</button>`;
  const toggle = (a, i, name) =>
    `<button class="sp-item" data-act="${a}" role="switch">${icon(i, 29)}<span>${name}</span><i></i></button>`;
  const volumeMarkup = () =>
    `<div class="l-volume">${button('mute', 'vol', '静音')}<input data-own-scrub type="range" min="0" max="100" aria-label="音量"><span></span></div>`;
  const markup = () => `<div class="waveview">
 <div class="scene"><canvas class="field" aria-hidden="true" width="624" height="624"></canvas></div>
 <header class="l-top">
  <button data-act="sources" class="l-logo"><span class="sp-logo"></span><span class="sp-source"></span>${icon('down', 20)}</button>
  <button data-act="home" class="l-logo">${icon('back')}播放桌面</button>
  <div class="sp-space"></div>
  <button data-act="weather" class="tem"><span></span><b></b></button>
  <button data-act="idle" class="tm"></button>
  ${button('voice', 'mic', '小智', '', 30)}${button('apps', 'apps', '全部应用')}
 </header>
 <section class="l-detail">
   <button data-act="library" class="sp-meta"><img class="l-art" alt=""><span class="artist"><span></span><small></small></span></button>
   <button data-act="lines" class="l-title"></button>
   <button data-act="lines" class="l-word"><span></span><small></small></button>
 </section>
 <button class="tapring" data-act="glow" aria-label="沉浸光谱，左右切歌，上下调音量"></button>
 <section class="lyricstage">${Array.from({ length: 5 }, (_, i) => `<button data-act="line" class="${i === 2 ? 'read' : ''}"></button>`).join('')}</section>
 <section class="sp-idle">
  <button data-act="home" class="bigclock"></button>
  <button data-act="calendar" class="sp-date"></button>
  <button data-act="alarm" class="ghostbtn">${icon('clock', 23)}<span></span></button>
 </section>
 <div class="foot">
  <div class="trackline">
    <time></time><div class="band">
    <div class="bars"></div>
    <div class="playhead" style="position:absolute;inset:0;pointer-events:none"><div class="cursor" style="left:0"></div></div>
    <span class="seek-hint" hidden></span>
    <input data-own-scrub type="range" min="0" max="1" step="1" value="0" aria-label="歌曲进度"></div><time></time>
  </div>
  <div class="transport">
   <div class="desktools">${button('fav', 'heart', '收藏', '', 32)}${button('library', 'music', '音乐', '', 33)}${button('queue', 'list', '播放队列') + button('adjust', 'adjust', '声音与光效')}</div>
   <div class="playgroup">${button('prev', 'prev', '上一首', '', 41)}${button('play', 'play', '播放', 'l-main', 43)}${button('next', 'next', '下一首', '', 41)}</div>
   ${volumeMarkup()}
   <button class="sp-mini" data-act="home"><b></b><span></span></button>
   <button class="sp-messages" data-act="messages">${icon('message', 25)}<span></span></button>
   <button class="ghostbtn" data-act="adjust">${icon('adjust', 23)}光效</button>
  </div>
 </div>
 <section class="sp-adjust">
  <div><h2>光效</h2>
   ${toggle('auto', 'music', '跟随歌曲换色')}
   <div class="sp-palettes">${colors.map((c, i) => `<button data-act="color" data-idx="${i}" aria-label="${['光谱', '极海', '桃雾', '日落', '薄荷', '远山'][i]}" style="background:linear-gradient(135deg,${c.join(',')})"></button>`).join('')}</div>
   ${toggle('reduce', 'moon', '减少动态效果')}
   <button class="sp-link" data-act="glow">沉浸预览</button>
  </div>
  <div><h2>声音</h2>${volumeMarkup()}
   ${entry('sources', 'music', '播放来源') + entry('ambient', 'radio', '环境声') + entry('sleep', 'moon', '定时关闭')}
   <button class="sp-link" data-act="settings">设备设置</button>
  </div>
 </section>
 <section class="sp-sources"><h2>播放来源</h2>
   <div>${entry('mine', 'music', 'QQ 音乐') + entry('local', 'list', '本地与网络曲库') + entry('radio', 'radio', '电台与播客') + entry('favorites', 'heart', '我的收藏') + entry('search', 'search', '搜索音乐') + entry('ambient', 'moon', '环境声')}</div>
 </section>
 <section class="sp-apps"><h2>全部应用</h2>
  <div class="sp-groups"></div>
  <div class="sp-grid"></div>
 </section>
 <div class="sp-volume-pop" hidden></div>
</div>`;

  const pages = ['cpage', 'musePage', 'photoFramePage', 'wpage', 'tpage', 'toolPage', 'modal'];
  const shown = id => $(id)?.classList.contains('show');
  const present = () =>
    active &&
    visible &&
    !document.hidden &&
    !pages.some(shown) &&
    !document.body.classList.contains('ringing');
  const hasField = () => ['home', 'idle', 'glow', 'lines'].includes(mode);
  const needsLyrics = () =>
    present() &&
    (mode === 'home' || mode === 'lines') &&
    pluginOn('qqmusic') &&
    !!mBase &&
    !!st?.music?.track;
  let active = false,
    root,
    screen,
    mode = 'home',
    playing = false,
    seekable = false,
    songKey = '',
    pending = false;
  let draw = null,
    stream = null,
    phase = 0,
    raf = 0,
    watchdog = 0,
    retry = 0,
    retryDelay = 1200,
    last = 0,
    due = 0,
    target = null,
    impulse = 0,
    attackAt = 0,
    rise = 0,
    tail = 0,
    speed = 0,
    cache = '',
    nextProgress = 0,
    timer = 0;
  // Rendered levels: three frequency bands and the beat envelope.
  const power = [0, 0, 0, 0],
    velocity = [0, 0, 0];
  let gesture = null,
    volumeTimer = 0,
    lastVolume = 0;
  const one = sel => root.querySelector(sel),
    all = sel => root.querySelectorAll(sel);
  const by = a => one('[data-act="' + a + '"]');
  const hide = (el, hidden) => {
    if (el.hidden !== hidden) el.hidden = hidden;
  };
  const write = (sel, x) => setText(one(sel), String(x ?? ''));
  const volumeNow = () => Math.max(0, Math.min(100, Math.round(st?.music?.volume ?? 0)));
  // Desktop controls stay in WebKit. A supporting kiosk places just the moving
  // strands in a click-through Wayland layer. Keep drawing until it acknowledges.
  let epoch = 0,
    nativeLive = false,
    lease = 0,
    retryAfter = 0,
    packet = null;
  // WebKit still owns the hit targets and accessibility tree. Only the pixels
  // change hands after the kiosk confirms both native surfaces are ready.
  let readout = false,
    readoutBox = null,
    lastSecond = -1,
    lastDuration = 0,
    lastLine = '';
  function showReadout(on) {
    if (readout === on) return;
    readout = on;
    lastSecond = -1;
    lastDuration = 0;
    lastLine = '';
    for (const el of all('.trackline time:first-child, .bars, .playhead, .l-word'))
      el.style.opacity = on ? '0' : '';
    if (!on) {
      one('.l-word').removeAttribute('aria-label');
      if (needsLyrics()) progress();
    }
  }
  function readoutFrame() {
    if (mode !== 'home' || !seekable || !needsLyrics()) return null;
    if (mBase.d !== lastDuration) {
      lastDuration = mBase.d;
      lastSecond = -1;
      readoutBox = null;
      syncDuration();
    }
    if (!readoutBox) {
      const band = one('.band').getBoundingClientRect();
      const detail = one('.l-detail').getBoundingClientRect();
      const words = one('.l-word').getBoundingClientRect();
      if (!band.width || !detail.width || !words.height) return null;
      readoutBox = [
        one('.trackline').getBoundingClientRect().left,
        band.top + band.height / 2,
        band.left,
        band.width,
        detail.left,
        words.top,
        detail.width
      ].map(Math.round);
    }
    const sec = liveMusicSec(),
      idx = lyricIdxAtSec(sec),
      first = idx < 0 ? '正在播放' : String(homeLyrics[idx]?.[1] || ''),
      next = idx < 0 ? '暂无同步歌词' : String(homeLyrics[idx + 1]?.[1] || '');
    if (readout) {
      // The range reports whole elapsed seconds, the label rounds to nearest.
      const half = Math.floor(sec * 2);
      if (half !== lastSecond) {
        lastSecond = half;
        const bar = one('.band input');
        if (bar.valueAsNumber !== Math.floor(sec)) bar.value = Math.floor(sec);
        setAttr(bar, 'aria-valuetext', fmtMS(sec) + ' / ' + fmtMS(mBase.d));
      }
      if (first !== lastLine) {
        lastLine = first;
        setAttr(one('.l-word'), 'aria-label', first || '歌词');
      }
    }
    return [readoutBox, sec, mBase.d, first.slice(0, 512), next.slice(0, 512)];
  }
  function endLayer() {
    if (!packet) return;
    window.parent.postMessage({ ts: 'spectrumFrame', seq: packet.seq, stop: true }, PARENT);
    packet = null;
    showReadout(false);
    readoutBox = null;
    if (!nativeLive) return;
    nativeLive = false;
    if (draw && present() && hasField()) draw(phase, ...power);
    else cache = '';
  }
  function layerFrame(frame) {
    if (!framed || !window.thinksmartShell?.spectrum) return false;
    if ((mode !== 'home' && mode !== 'glow') || drag || !one('.sp-volume-pop').hidden || !present()) {
      endLayer();
      return false;
    }
    const now = performance.now();
    if (packet && now > lease) {
      endLayer();
      retryAfter = now + 3000;
    }
    if (now < retryAfter) return false;
    if (!packet) {
      packet = {
        ts: 'spectrumFrame',
        seq: ++epoch,
        mode,
        portrait: port,
        dark: !isLight(),
        palette: scheme().flatMap(hex =>
          hex
            .slice(1)
            .match(/../g)
            .map(s => parseInt(s, 16) / 255)
        )
      };
      lease = now + 1200;
    }
    window.parent.postMessage(
      { ...packet, levels: frame, seed: [phase, ...power, speed], info: readoutFrame() },
      PARENT
    );
    return nativeLive;
  }
  window.addEventListener('message', e => {
    const data = e.data;
    if (
      !packet ||
      e.origin !== PARENT ||
      e.source !== window.parent ||
      data?.ts !== 'spectrumReply' ||
      data.seq !== packet.seq
    )
      return;
    if (!data.ok || !target || !present()) {
      endLayer();
      retryAfter = data.disabled ? Infinity : performance.now() + 500;
      if (target && stream && !raf && present()) {
        syncProgressClock();
        raf = requestAnimationFrame(paint);
      }
      return;
    }
    lease = performance.now() + 1200;
    if (
      Array.isArray(data.state) &&
      data.state.length === 5 &&
      data.state.every(x => Number.isFinite(x) && x >= 0) &&
      data.state[0] < 1e7 &&
      data.state.slice(1).every(x => x <= 2)
    ) {
      phase = data.state[0];
      for (let i = 0; i < 4; i++) power[i] = data.state[i + 1];
    }
    if (readout !== !!data.readout) {
      showReadout(!!data.readout);
      syncProgressClock();
    }
    if (nativeLive) return;
    nativeLive = true;
    cancelAnimationFrame(raf);
    raf = last = due = 0;
    velocity.fill(0);
    draw(phase, ...power);
    syncProgressClock();
  });
  function rest() {
    endLayer();
    clearTimeout(watchdog);
    cancelAnimationFrame(raf);
    raf = last = due = 0;
    target = null;
    impulse = rise = tail = attackAt = 0;
    velocity.fill(0);
    if (stream) syncProgressClock();
    // Hold the last shape through silent gaps. Only a new track starts from zero.
  }
  function resetMotion() {
    phase = speed = 0;
    power.fill(0);
    cache = '';
  }
  function closeMeter() {
    clearTimeout(retry);
    retry = 0;
    retryDelay = 1200;
    if (stream) {
      stream.close();
      stream = null;
    }
    rest();
  }
  // Three 50 ms low-pass stages give a smooth attack and release. Sample the
  // closed form at display time, independent of how many paints fit between hits.
  function pulse(time) {
    const x = Math.max(0, time - attackAt) * 0.02;
    return (tail + x * (2 * rise + x * impulse)) * Math.exp(-x);
  }
  function strike(value) {
    const now = performance.now();
    const x = (now - attackAt) * 0.02;
    const decay = Math.exp(-x);
    tail = pulse(now);
    rise = (rise + x * impulse) * decay;
    impulse = Math.max(value, impulse * decay);
    attackAt = now;
  }
  // Meter packets arrive about every 40 ms. Present on the display clock, smoothing
  // the last measured bands in real time, including when several packets arrive together.
  function paint(now) {
    raf = 0;
    if (!stream || !draw || !target) return;
    raf = requestAnimationFrame(paint);
    const elapsed = last ? now - last : 33;
    const interval = mode === 'idle' ? 1000 / 15 : mode === 'lines' || software ? 1000 / 30 : 0;
    if (interval) {
      if (last && now < due - 2) return;
      due = last && due > now - interval ? due + interval : now + interval;
    } else if (elapsed < 12) return;
    last = now;
    // Integrate a critically damped response, including velocity. A delayed paint
    // must not consume an entire beat, even when several packets arrive at once.
    const dt = Math.min(0.036, Math.max(0, elapsed * 0.001));
    for (let i = 0; i < 3; i++) {
      const goal = target[i];
      const rate = i === 0 ? 23 : 18;
      const diff = power[i] - goal;
      const step = (velocity[i] + rate * diff) * dt;
      const decay = Math.exp(-rate * dt);
      power[i] = goal + (diff + step) * decay;
      velocity[i] = (velocity[i] - rate * step) * decay;
    }
    // Allow for presentation latency and bound displacement after a late frame.
    const beat = impulse ? pulse(Math.max(attackAt, now) + 20) : 0;
    power[3] += Math.max(-0.22, Math.min(0.25, beat - power[3]));
    // Spectral energy controls the travel speed independently of the pulse.
    const energy = Math.sqrt(Math.max(0, 0.3 * power[0] + 0.55 * power[1] + 0.15 * power[2]));
    speed += (energy - speed) * (1 - Math.exp(-dt * 7));
    phase += Math.min(0.05, elapsed * 0.001) * speed * (mode === 'idle' ? 0.31 : 0.83);
    draw(phase, power[0], power[1], power[2], power[3]);
    if (now >= nextProgress && (mode === 'home' || mode === 'lines')) progress();
  }
  function listen() {
    if (stream || retry || !window.EventSource) return;
    const src = (stream = new EventSource(origin + '/api/music/spectrum'));
    src.onerror = () => {
      if (src !== stream) return;
      rest();
      // Let EventSource handle transient reconnects. A terminal HTTP error needs a new source.
      if (src.readyState !== 2) return;
      src.close();
      stream = null;
      retry = setTimeout(() => {
        retry = 0;
        if (active) field();
      }, retryDelay);
      retryDelay = Math.min(15000, retryDelay * 2);
    };
    src.onmessage = e => {
      if (src !== stream) return;
      let frame;
      try {
        frame = JSON.parse(e.data);
      } catch (_) {
        return;
      }
      if (
        !Array.isArray(frame) ||
        frame.length !== 4 ||
        !frame.every(x => Number.isFinite(x) && x >= 0 && x <= 1)
      )
        return;
      retryDelay = 1200;
      if (!frame.some(Boolean)) {
        rest();
        return;
      }
      target = frame;
      if (frame[3]) strike(frame[3]);
      clearTimeout(watchdog);
      watchdog = setTimeout(rest, 240);
      if (layerFrame(frame)) return;
      if (!raf) {
        syncProgressClock();
        raf = requestAnimationFrame(paint);
      }
    };
  }
  function field() {
    const canvas = one('.field');
    hide(canvas, !hasField());
    if (!present() || canvas.hidden) {
      closeMeter();
      return;
    }
    const key = [port, mode, isLight(), scheme()[0]].join();
    if (cache !== key) {
      endLayer();
      cache = key;
      due = 0;
      const [x, y, d] =
        mode === 'glow'
          ? [port ? 400 : 640, port ? 554 : 349, port ? 865 : 735]
          : mode === 'lines'
            ? [port ? 400 : 640, port ? 523 : 315, port ? 1250 : 1570]
            : mode === 'idle'
              ? [port ? 400 : 640, port ? 538 : 373, port ? 935 : 946]
              : [port ? 400 : 885, port ? 384 : 325, port ? 702 : 648];
      Object.assign(canvas.style, {
        left: x - d / 2 + 'px',
        top: y - d / 2 + 'px',
        width: d + 'px',
        height: d + 'px',
        opacity: mode === 'lines' ? '.24' : mode === 'idle' ? '.6' : '1'
      });
      draw = halo(canvas, mode);
      draw(phase, ...power);
    }
    if (playing && !reduced() && st?.music?.volume !== 0 && !st?.music?.muted) listen();
    else closeMeter();
  }

  function artwork() {
    const c = scheme();
    const art =
      '<svg xmlns="http://www.w3.org/2000/svg" width="112" height="112" viewBox="0 0 112 112"><defs><linearGradient id="d" x2="0" y2="1"><stop stop-color="#121833"/><stop offset=".69" stop-color="' +
      c[2] +
      '"/><stop offset="1" stop-color="' +
      c[4] +
      '"/></linearGradient></defs><path fill="url(#d)" d="M0 0h112v112H0z"/><circle fill="#f3eaff" cx="69" cy="42" r="21"/><path d="M0 88Q31 70 53 88T112 79V112H0" fill="#494079"/><path d="M0 96Q19 78 44 99T112 89V112H0" fill="#212344"/><path d="M0 111Q25 93 43 106T112 91V112H0" fill="#141831"/></svg>';
    return 'data:image/svg+xml,' + encodeURIComponent(art);
  }
  function labelSource(t, m) {
    if (!pluginOn('qqmusic')) return '音乐已关闭';
    if (m?.ambient) return '自然声景';
    if (t?.radio_id) return t.is_live ? '电台直播' : '电台与播客';
    if (t?.is_local) return '本地曲库';
    if (t?.is_subsonic)
      return { fnmusic: '飞牛音乐', smb: '共享曲库', subsonic: '网络曲库' }[t.nas_source] || '网络曲库';
    return t?.source || (t ? 'QQ 音乐' : '选择音乐');
  }
  function layout() {
    if (!active) return;
    cancelDrag();
    const w = innerWidth,
      h = innerHeight;
    port = h > w;
    screen.classList.toggle('tall', port);
    const width = port ? 800 : 1280,
      height = port ? 1280 : 800,
      scale = Math.min(w / width, h / height);
    Object.assign(screen.style, {
      width: width + 'px',
      height: height + 'px',
      transform: `translate(${(w - width * scale) / 2}px,${(h - height * scale) / 2}px) scale(${scale})`
    });
    ribbon();
    update();
  }
  function ribbon() {
    readoutBox = null;
    const c = scheme();
    one('.sp-logo').innerHTML = c
      .map((s, i) => `<i style="height:${[9, 20, 39, 26, 12][i]}px;background:${s}"></i>`)
      .join('');
    all('[data-act=color]').forEach((b, i) => setAttr(b, 'aria-pressed', scheme() === colors[i]));
    // The seek scale stays fixed as the playhead moves. It is not an audio meter.
    const n = port ? 110 : 168,
      r = prng(674);
    one('.bars').innerHTML = Array.from({ length: n }, (_, i) => {
      const y = i / n,
        a = 0.25 + 0.75 * Math.sin(y * 14 + Math.sin(y * 29) * 2) ** 2;
      return `<i style="height:${Math.round(6 + 45 * a * (0.15 + r() * 0.85))}px;--barh:${c[Math.min(Math.floor(y * 10), 4)]}"></i>`;
    }).join('');
  }
  function fit(el, base, min) {
    el.style.fontSize = base + 'px';
    if (el.clientWidth && el.scrollWidth > el.clientWidth)
      el.style.fontSize = Math.max(min, Math.floor((base * el.clientWidth) / el.scrollWidth)) + 'px';
  }
  function lyric(el, text, base, min) {
    if (
      el.textContent !== text ||
      el.dataset.size !== String(base) ||
      el.dataset.tall !== String(port) ||
      (el.dataset.fit === 'pending' && el.clientWidth)
    ) {
      el.dataset.size = base;
      el.dataset.tall = port;
      setText(el, text);
      fit(el, base, min);
      el.dataset.fit = el.clientWidth ? 'ok' : 'pending';
    }
  }
  function syncDuration() {
    const bar = one('.band input');
    const max = String(Math.max(0, Math.ceil(mBase.d) - 1));
    if (bar.max !== max) bar.max = max;
    write('.trackline time:last-child', fmtMS(mBase.d));
  }
  // Share the halo's paint clock during playback. A timer only takes over
  // while the native layer owns animation, or the meter is stopped.
  function syncProgressClock() {
    const tick = !readout && (!target || nativeLive) && playing && needsLyrics();
    if (tick && !timer) timer = setInterval(progress, 280);
    if (!tick && timer) {
      clearInterval(timer);
      timer = 0;
    }
  }
  function progress() {
    nextProgress = performance.now() + 260;
    if (!needsLyrics() || (readout && !drag)) return;
    const sec = drag && !drag.cancel ? drag.seconds : liveMusicSec(),
      t = st?.music?.track;
    if (seekable) {
      const ratio = Math.max(0, Math.min(sec / mBase.d, 1)),
        bar = one('.band input');
      if (!drag) {
        syncDuration();
        if (bar.valueAsNumber !== Math.floor(sec)) bar.value = Math.floor(sec);
      }
      setAttr(bar, 'aria-valuetext', fmtMS(sec) + ' / ' + fmtMS(mBase.d));
      write('.trackline time', drag?.cancel ? '松手取消' : fmtMS(sec));
      // Updating an inherited custom property would invalidate all 168 ticks.
      const pos = 100 * ratio + '%';
      one('.playhead').style.transform = 'translate3d(' + pos + ',0,0)';
      if (drag) one('.seek-hint').style.left = pos;
      const bars = one('.bars'),
        count = Math.floor(ratio * bars.children.length);
      if (bars.dataset.done !== String(count) || !bars.firstChild.dataset.init) {
        const prev = bars.firstChild.dataset.init ? Number(bars.dataset.done) : 0;
        for (let i = Math.min(prev, count); i < Math.max(prev, count); i++)
          bars.children[i].classList.toggle('done', i < count);
        bars.dataset.done = count;
        bars.firstChild.dataset.init = '1';
      }
    }
    const hint = one('.seek-hint');
    hide(hint, !drag || !!drag.cancel);
    if (!hint.hidden) setText(hint, fmtMS(sec));
    const idx = lyricIdxAtSec(sec);
    const line = i => String(homeLyrics[i]?.[1] || '');
    if (mode === 'lines') {
      all('.lyricstage button').forEach((b, i) => {
        const j = idx + i - 2;
        const text = idx < 0 ? (i === 2 ? t?.title || '' : i === 3 ? '暂无同步歌词' : '') : line(j);
        setAttr(b, 'data-row', j);
        const disabled = !text || !seekable || idx < 0;
        if (b.disabled !== disabled) b.disabled = disabled;
        lyric(b, text, i === 2 ? (port ? 44 : 55) : 33, i === 2 ? 28 : 22);
      });
    } else {
      lyric(one('.l-word span'), idx < 0 ? (playing ? '正在播放' : '已暂停') : line(idx), port ? 33 : 32, 21);
      lyric(one('.l-word small'), idx < 0 ? '暂无同步歌词' : line(idx + 1), port ? 25 : 26, 18);
    }
  }
  function sync() {
    if (!active) return;
    const on = present();
    root.classList.toggle(
      'sp-covered',
      pages.some(id => id !== 'modal' && shown(id))
    );
    setAttr(root, 'aria-hidden', !on);
    if (!on) cancelDrag();
    if (!on && favMid && !favBusy) {
      favMid = '';
      favSeq++;
    }
    field();
    if (needsLyrics()) {
      ensureHomeLyrics(st.music);
      progress();
    }
    syncProgressClock();
    syncSaverHold();
  }
  function show(page) {
    cancelDrag();
    if (page === 'apps' && mode !== 'apps') group = '常用';
    const resizeCal = page === 'calendar' || mode === 'calendar';
    mode = page;
    screen.dataset.mode = page;
    de.dataset.spPane = page;
    if (resizeCal) calLayout();
    update();
  }
  function paintVolume(v = volumeNow()) {
    if (v > 0) lastVolume = v;
    all('.l-volume').forEach(el => {
      const bar = el.querySelector('input'),
        mute = el.querySelector('button');
      if (bar.valueAsNumber !== v) bar.value = v;
      syncRangeFill(bar, v);
      setText(el.querySelector('span'), v);
      if (mute.dataset.muted !== String(!v)) {
        mute.dataset.muted = String(!v);
        mute.innerHTML = icon(v ? 'vol' : 'mute', 30);
        setAttr(mute, 'aria-label', v ? '静音' : '取消静音');
      }
    });
  }
  function volume(v, feedback = false) {
    if (!pluginOn('qqmusic') || !st?.music) {
      toast('音乐服务暂时不可用');
      return;
    }
    v = Math.max(0, Math.min(100, Math.round(v)));
    sendHomeVol(v);
    paintVolume(v);
    field();
    if (feedback) {
      const pop = one('.sp-volume-pop');
      setText(pop, '音量  ' + v);
      pop.hidden = false;
      clearTimeout(volumeTimer);
      volumeTimer = setTimeout(() => {
        pop.hidden = true;
      }, 900);
    }
  }
  function goMusic(cmd) {
    if (!pluginOn('qqmusic')) {
      toast('音乐插件已关闭');
      return;
    }
    if (!framed) {
      toast('请在设备上打开音乐');
      return;
    }
    if (!cmd) return openMusic();
    post({ cmd: 'navigate', url: 'http://127.0.0.1:8091/', subCmd: cmd });
  }
  let favMid = '',
    favSeq = 0,
    favBusy = false;
  async function favorite(change) {
    const b = by('fav'),
      mid = favMid,
      seq = ++favSeq;
    if (!mid) return;
    const abort = new AbortController(),
      deadline = setTimeout(() => abort.abort(), 12000);
    favBusy = change;
    try {
      const url = origin + '/api/music/fav';
      const res = await fetch(change ? url : url + '?mid=' + encodeURIComponent(mid), {
        signal: abort.signal,
        cache: 'no-store',
        ...(change
          ? {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ mid, on: !b.classList.contains('l-favorite') })
            }
          : {})
      });
      const data = await res.json();
      if (seq !== favSeq) return;
      if (!res.ok || !data.ok) throw new Error(data.message || data.error || '暂时无法收藏');
      b.classList.toggle('l-favorite', !!data.liked);
      setAttr(b, 'aria-pressed', !!data.liked);
      setAttr(b, 'aria-label', data.liked ? '取消收藏' : '收藏');
      if (change) toast(data.message || (data.liked ? '已收藏' : '已取消收藏'));
    } catch (e) {
      if (change && seq === favSeq) toast(e.name === 'AbortError' ? '收藏超时' : e.message);
    } finally {
      clearTimeout(deadline);
      if (seq === favSeq) favBusy = false;
    }
  }

  let group = '常用',
    gridKey = '';
  function appGrid() {
    if (mode !== 'apps') return;
    const groups = ['常用', '影音与时钟', '家庭与学习', '设备管理'];
    const extras = [
      ['weather', '天气', 'sun', '影音与时钟', pluginOn('weather')],
      ['calendar', '日历', 'calendar', '影音与时钟', pluginOn('calendar')],
      ['idle', '桌钟', 'clock', '影音与时钟', true],
      ['timer', '计时器', 'timer', '影音与时钟', focusEnabled()],
      ['alarm', '闹钟', 'alarm', '影音与时钟', pluginOn('alarms')],
      ['countdown', '倒数日', 'clock', '家庭与学习', pluginOn('countdown')],
      ['adjust', '声音与光效', 'adjust', '设备管理', true],
      ['rotate', '旋转屏幕', 'spin', '设备管理', true]
    ];
    const names = {
      music: 1,
      photos: 1,
      focus: 1,
      messages: 2,
      xiaozhi: 2,
      muse: 2,
      tools: 2,
      tutor: 2,
      server: 3,
      settings: 3
    };
    const slots = Array.from($('dock').querySelectorAll('button[data-app]'));
    const tiles = slots
      .filter(el => group === '常用' || groups[names[el.dataset.app] || 2] === group)
      .map(el => {
        const badge = el.querySelector('.ab.show')?.textContent || '';
        const title = el.querySelector('.an,b')?.textContent || '';
        return `<button class="sp-tile" data-act="app" data-index="${Number(el.dataset.i)}"><span>${el.querySelector('svg')?.outerHTML || icon('apps')}${badge ? '<em>' + esc(badge) + '</em>' : ''}</span>${esc(title)}</button>`;
      });
    for (const [a, title, i, g, on] of extras) {
      if (!on || (group === '常用' ? !['calendar', 'weather'].includes(a) : group !== g)) continue;
      const symbol =
        i === 'calendar'
          ? '<svg class="i" viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="16" rx="3"/><path d="M8 3v5m8-5v5M3 11h18M8 16h3"/></svg>'
          : icons[i]
            ? icon(i, 36)
            : svg(i);
      tiles.push(`<button class="sp-tile" data-act="${a}"><span>${symbol}</span>${title}</button>`);
    }
    const html = tiles.join('') || '<p>此分组暂无可用应用</p>';
    if (gridKey !== group + html) {
      gridKey = group + html;
      one('.sp-groups').innerHTML = groups
        .map(g => `<button data-act="group" aria-pressed="${g === group}">${g}</button>`)
        .join('');
      one('.sp-grid').innerHTML = html;
      one('.sp-grid').scrollTop = 0;
    }
  }

  function update() {
    if (!active) return;
    screen.classList.toggle('nite', !isLight());
    const now = $('time').textContent;
    write('.tm', now);
    write('.bigclock', now);
    write('.sp-date', [$('date').textContent, $('lunar').textContent].filter(Boolean).join('　·　'));
    const alarm =
      pluginOn('alarms') &&
      (st?.alarms || [])
        .filter(a => a?.kind === 'alarm' && a.at > Date.now() / 1000)
        .sort((a, b) => a.at - b.at)[0];
    hide(by('alarm'), !alarm);
    if (alarm) write('[data-act=alarm] span', upWhen(alarm.at));
    const unread = Number(st?.messages?.unread) || 0;
    write('.sp-messages span', unread ? unread + ' 条留言' : '留言');
    by('apps').classList.toggle('sp-unread', unread > 0);
    const wx = pluginOn('weather') && lastWeatherBase?.now;
    hide(by('weather'), !wx);
    if (wx) {
      const slot = one('.tem span');
      if (slot.dataset.code !== String(wx.icon)) {
        slot.dataset.code = String(wx.icon);
        slot.innerHTML = wIcon(wx.icon);
      }
      write('.tem b', (wx.temp ?? '--') + '°');
      setAttr(by('weather'), 'aria-label', (wx.text || '天气') + ' ' + (wx.temp ?? '') + '°');
    }
    all('[data-act=calendar]').forEach(b => hide(b, !pluginOn('calendar')));
    appGrid();
    const enabled = pluginOn('qqmusic'),
      m = enabled && st?.music,
      t = m?.track,
      amb = m?.ambient;
    const key = homeTrackKey(m);
    if (key !== songKey) {
      closeMeter();
      cancelDrag();
      songKey = key;
      resetMotion();
      songColor = Array.from(key).reduce((h, ch) => (31 * h + ch.charCodeAt(0)) >>> 0, 0) % colors.length;
      if (pref.auto) ribbon();
    }
    if (
      (!enabled && mode === 'sources') ||
      (!pluginOn('calendar') && mode === 'calendar') ||
      ((!t || t.missing || t.is_live || amb) && mode === 'lines')
    ) {
      show('home');
      return;
    }
    const src = labelSource(t, m),
      title = enabled ? (key ? $('mTitle').textContent : '选一首歌') : '音乐已关闭';
    const artist = amb ? '自然声景' : t?.missing ? '存储设备已断开' : t?.artist || src;
    const album = [t?.album, t?.quality].filter(Boolean).join('　');
    write('.sp-source', src);
    write('.artist span', artist);
    write('.artist small', amb ? '' : album || (src === artist || !t ? '' : src));
    const cover = amb ? $('mCover').src : safeCover(t?.cover);
    const art = one('.l-art');
    if (art._key !== key + cover + scheme()[0]) {
      art._key = key + cover + scheme()[0];
      art.src = cover || artwork();
    }
    lyric(one('.l-title'), title, port ? 74 : 84, 38);
    write('.sp-mini b', title);
    write('.sp-mini span', artist);
    playing = !!(amb || (t && !t.missing && m.playing));
    seekable = !!(mBase && mBase.d > 0 && Number.isFinite(mBase.d) && t && !t.is_live && !t.missing && !amb);
    if (!seekable && drag) cancelDrag();
    hide(one('.trackline'), !seekable);
    if (!mBase || !t || amb || t.is_live || t.missing) {
      lyric(
        one('.l-word span'),
        !enabled
          ? '打开设备设置'
          : amb
            ? '正在播放环境声'
            : t?.missing
              ? '重新选择音乐'
              : t?.is_live
                ? '电台直播'
                : '打开音乐库',
        port ? 33 : 32,
        21
      );
      lyric(
        one('.l-word small'),
        !enabled ? '管理音乐插件' : amb ? '轻点调整混音' : t?.is_live ? t.desc || '切换电台' : '',
        port ? 25 : 26,
        18
      );
    }
    if (by('play').dataset.playing !== String(playing)) {
      by('play').dataset.playing = String(playing);
      by('play').innerHTML = icon(playing ? 'pause' : 'play', 43);
    }
    setAttr(by('play'), 'aria-label', amb ? '关闭声景' : playing ? '暂停' : '播放');
    const mid =
      t &&
      !amb &&
      !t.is_local &&
      !t.radio_id &&
      !t.missing &&
      t.nas_source !== 'smb' &&
      !String(t.mid).startsWith('smb:')
        ? t.mid || ''
        : '';
    hide(by('fav'), !mid);
    if (present() && mid !== favMid) {
      favMid = mid;
      favBusy = false;
      favSeq++;
      by('fav').classList.remove('l-favorite');
      setAttr(by('fav'), 'aria-pressed', false);
      setAttr(by('fav'), 'aria-label', '收藏');
      if (mid) favorite(false);
    }
    for (const a of ['prev', 'next']) by(a).disabled = !key;
    for (const a of ['auto', 'reduce']) setAttr(by(a), 'aria-checked', pref[a]);
    all('.l-volume').forEach(v => hide(v, !m));
    for (const a of ['library', 'queue', 'prev', 'next', 'play', 'sources', 'ambient', 'sleep'])
      all('[data-act="' + a + '"]').forEach(b => hide(b, !enabled));
    if (m && monoNow() >= volHoldUntil) paintVolume();
    sync();
  }

  let drag = null,
    suppressRingClick = false;
  function cancelDrag() {
    const old = drag || gesture;
    if (drag) one('.seek-hint').hidden = true;
    if (gesture) suppressRingClick = true;
    drag = gesture = null;
    if (old && old.el.hasPointerCapture(old.id)) old.el.releasePointerCapture(old.id);
  }
  function bindGestures() {
    const bar = one('.band input'),
      ring = one('.tapring');
    function preview(e) {
      if (!drag || drag.id !== e.pointerId) return;
      const { left, width, top, bottom } = drag.rect;
      drag.cancel = e.clientY < top - 50 || e.clientY > bottom + 50;
      drag.seconds = drag.cancel
        ? liveMusicSec()
        : Math.max(0, Math.min(mBase.d - 1, Math.round((mBase.d * (e.clientX - left)) / width)));
      bar.value = drag.seconds;
      progress();
    }
    bar.addEventListener('pointerdown', e => {
      if (drag || gesture || !e.isPrimary || e.button !== 0 || !present() || !seekable) return;
      e.preventDefault();
      if (nativeLive) endLayer();
      bar.setPointerCapture(e.pointerId);
      drag = { id: e.pointerId, el: bar, rect: bar.getBoundingClientRect() };
      preview(e);
    });
    bar.addEventListener('pointermove', preview);
    bar.addEventListener('pointerup', e => {
      if (!drag || drag.id !== e.pointerId) return;
      preview(e);
      const { cancel, seconds } = drag;
      cancelDrag();
      if (!cancel && present() && seekable) commitHomeSeek(seconds);
      progress();
    });
    bar.addEventListener('change', () => {
      if (!drag && present() && seekable) {
        commitHomeSeek(bar.valueAsNumber);
        progress();
      }
    });
    ring.addEventListener('pointerdown', e => {
      if (drag || gesture || !present() || !e.isPrimary || e.button !== 0) return;
      suppressRingClick = false;
      ring.setPointerCapture(e.pointerId);
      gesture = { el: ring, id: e.pointerId, x: e.clientX, y: e.clientY, v: volumeNow() };
    });
    function moveRing(e) {
      if (!gesture || gesture.id !== e.pointerId) return;
      const dx = e.clientX - gesture.x,
        dy = e.clientY - gesture.y;
      if (!gesture.axis && Math.max(Math.abs(dx), Math.abs(dy)) > 16)
        gesture.axis = Math.abs(dy) > Math.abs(dx) ? 'y' : 'x';
      if (gesture.axis === 'y' && gesture.dy !== dy) {
        gesture.dy = dy;
        volume(gesture.v - dy / 6, true);
      }
    }
    ring.addEventListener('pointermove', moveRing);
    ring.addEventListener('pointerup', e => {
      if (!gesture || gesture.id !== e.pointerId) return;
      moveRing(e);
      const { axis, x } = gesture;
      cancelDrag();
      suppressRingClick = !!axis;
      if (axis === 'x' && Math.abs(e.clientX - x) > 58) control(e.clientX < x ? 'next' : 'prev');
    });
    for (const el of [bar, ring])
      for (const type of ['pointercancel', 'lostpointercapture'])
        el.addEventListener(type, e => {
          if (e.pointerId === (drag || gesture)?.id) {
            cancelDrag();
            progress();
          }
        });
  }
  async function control(action) {
    if (pending || !present()) return;
    if (!pluginOn('qqmusic')) {
      post({ cmd: 'brightness' });
      return;
    }
    if (!songKey || (st?.music?.track?.missing && !st.music.ambient && action === 'play')) {
      show('sources');
      return;
    }
    pending = true;
    try {
      await musicAct(action === 'play' ? 'toggle' : action);
    } finally {
      pending = false;
      update();
    }
  }
  function handle(e) {
    const b = e.target.closest('button[data-act]');
    if (!b || !present()) return;
    const a = b.dataset.act;
    if (a === 'app') {
      const app = apps[Number(b.dataset.index)];
      if (app) runApp(app);
      return;
    }
    if (a === 'group') {
      group = b.textContent;
      appGrid();
      return;
    }
    if (a === 'auto' || a === 'reduce' || a === 'color') {
      if (a === 'color') {
        pref.hue = +b.dataset.idx;
        pref.auto = false;
      } else pref[a] = !pref[a];
      try {
        localStorage.setItem('ts.spectrum', JSON.stringify(pref));
      } catch (_) {}
      ribbon();
      update();
      return;
    }
    if (['home', 'apps', 'idle', 'calendar', 'adjust'].includes(a)) {
      show(a);
      return;
    }
    if (a === 'glow') {
      if (b.classList.contains('tapring') && suppressRingClick && e.detail) {
        suppressRingClick = false;
        return;
      }
      show(mode === 'glow' ? 'home' : 'glow');
      return;
    }
    if (
      a === 'settings' ||
      (!pluginOn('qqmusic') && ['lines', 'sources', 'library', 'ambient', 'sleep'].includes(a))
    ) {
      post({ cmd: 'brightness' });
      return;
    }
    if (a === 'sources') {
      show(a);
      return;
    }
    if (a === 'lines') {
      if (st?.music?.ambient) openAmbientModal();
      else if (st?.music?.track?.is_live) goMusic('openRadio');
      else show(mBase ? 'lines' : 'sources');
      return;
    }
    if (a === 'line') {
      const row = homeLyrics[+b.dataset.row];
      if (row && seekable) {
        commitHomeSeek(Number(row[0]));
        progress();
      }
      return;
    }
    if (a === 'weather') openWeatherPage();
    else if (a === 'rotate') {
      if (framed) post({ cmd: 'rotateHome' });
      else toast('请旋转设备或调整窗口方向');
    } else if (a === 'voice') post({ cmd: 'xiaozhi' });
    else if (a === 'messages' || a === 'alarm') openMessages(a === 'alarm' ? 'alarms' : 'messages');
    else if (a === 'countdown') openCountdownPage();
    else if (a === 'timer') openTimerPage('setup', 'timer');
    else if (a === 'ambient') openAmbientModal();
    else if (a === 'sleep') openSleepModal();
    else if (a === 'fav') {
      if (!favBusy) favorite(true);
    } else if (a === 'mute') {
      if (!volumeNow() && !lastVolume) {
        toast('拖动滑块设置音量');
        return;
      }
      volume(volumeNow() ? 0 : lastVolume);
    } else if (a === 'library') goMusic();
    else if (['prev', 'play', 'next'].includes(a)) control(a);
    else {
      const cmd = {
        mine: 'openMine',
        local: 'openLib',
        favorites: 'openFav',
        search: 'openSearch',
        queue: 'openQueue',
        radio: 'openRadio'
      }[a];
      if (cmd) goMusic(cmd);
    }
  }
  function build() {
    root = document.createElement('div');
    root.id = 'tsSpectrum';
    root.setAttribute('aria-label', '光谱');
    root.innerHTML = markup();
    screen = one('.waveview');
    document.body.prepend(root);
    root.addEventListener('click', handle);
    one('.l-art').onerror = e => {
      if (!e.target.src.startsWith('data:')) e.target.src = artwork();
    };
    all('.l-volume input').forEach(bar => bar.addEventListener('input', () => volume(bar.valueAsNumber)));
    bindGestures();
    const observer = new MutationObserver(() => {
      if (active && present()) update();
      else sync();
    });
    for (const el of [document.body, ...pages.map($)])
      if (el) observer.observe(el, { attributes: true, attributeFilter: ['class'] });
    document.addEventListener('visibilitychange', sync);
    document.addEventListener('keydown', e => {
      if (active && mode !== 'home' && present() && e.key === 'Escape') show('home');
    });
    window.addEventListener('resize', layout);
    window.addEventListener('pagehide', closeMeter);
    window.addEventListener('pageshow', sync);
    if (less.addEventListener) less.addEventListener('change', sync);
  }
  function activate() {
    const enabled = de.dataset.homeTheme === 'spectrum';
    if (active === enabled) return;
    if (enabled) {
      if (!root) build();
      active = true;
      mode = 'home';
      screen.dataset.mode = de.dataset.spPane = mode;
      layout();
    } else {
      active = false;
      delete de.dataset.spPane;
      if (mode === 'calendar') calLayout();
      clearInterval(timer);
      timer = 0;
      closeMeter();
      cancelDrag();
      draw = null;
      releaseBrush();
      favSeq++;
      favMid = '';
      songKey = '';
      resetMotion();
      clearTimeout(volumeTimer);
      one('.sp-volume-pop').hidden = true;
      syncSaverHold();
    }
  }
  window.tsSpectrumGoHome = () => {
    if (active && mode !== 'home') show('home');
  };
  window.tsSpectrumOnState = update;
  window.tsSpectrumProgress = progress;
  window.tsSpectrumNeedsLyrics = needsLyrics;
  window.tsSpectrumHoldsSaver = () => present() && hasField();
  new MutationObserver(() => {
    activate();
    update();
  }).observe(de, { attributes: true, attributeFilter: ['data-home-theme', 'data-theme'] });
  activate();
})();
