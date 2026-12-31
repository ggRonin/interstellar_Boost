// Заглушки браузера для instrumentation-скрипта Cap.js: скрипт исполняется в vm-контексте,
// который снаружи выглядит как sandbox-iframe Chrome/Windows (srcdoc).
//
// Что скрипт проверяет и как мы это закрываем:
//  - стек ошибок без node:internal / file:/// / [eval]: код идёт под именем about:srcdoc, onload
//    вызывается из микрозадачи контекста — в стеке нет ни одного кадра Node;
//  - глобальные имена без process/require/Buffer: в контекст кладём только имена, которые есть в Chrome;
//  - instanceof Window/Document/Navigator/HTMLElement/EventTarget и [object Window] и т.п.;
//  - «родной» код у getParameter/toDataURL/getImageData/permissions.query: это bound-функции,
//    их toString в V8 — «function () { [native code] }»;
//  - вычисляемые значения (state) строятся на DOM: appendChild/removeChild/children/innerText
//    повторяют семантику браузера.
'use strict';
const vm = require('vm');
const zlib = require('zlib');
const crypto = require('crypto');

// Ширина строки-образца при 72px (Chromium, Windows): неизвестный шрифт = шрифт по умолчанию (Times New Roman)
const FONT_WIDTHS = {
  'sans-serif': 1200.88, 'serif': 1156.97, 'monospace': 989.66, 'Arial': 1200.88,
  "'Times New Roman'": 1156.97, "'Courier New'": 1080.19, "'Segoe UI'": 1213.5,
  'Tahoma': 1203.86, 'Calibri': 1122.47,
};
const DEFAULT_FONT_WIDTH = 1156.97;

// Значения по умолчанию; у каждого аккаунта свои (fingerprint.py -> cap.py -> env). Замерены в Chromium 158
// на Windows в той же обстановке, что у виджета: sandbox-iframe 1x1 px за краем экрана.
const DEFAULT_ENV = {
  userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36',
  brands: [['Chromium', '146'], ['Not-A.Brand', '24'], ['Google Chrome', '146']],
  fullVersion: null, chromiumFullVersion: null,   // null -> "<major>.0.0.0"
  platformVersion: '19.0.0',
  dpr: 1,
  iframe: [1, 1],            // innerWidth/innerHeight самого iframe капчи (1x1 px)
  fontWidths: null,          // null -> FONT_WIDTHS
  emoji: [175.75, 85],       // «😀👍🏽» при 64px (Segoe UI Emoji)
  gpuVendor: 'intel', gpuArch: 'gen-12lp',
  voices: [22, 19],          // [всего, из них Google] — Chrome: голоса Windows + 19 сетевых Google
  activeText: 'rgb(0, 102, 204)',
  timeZone: null,
  platform: 'Win32',
  uaPlatform: 'Windows',
  language: 'en-US',
  languages: ['en-US', 'en'],
  hardwareConcurrency: 8,
  deviceMemory: 8,
  screen: [1920, 1080],
  avail: [1920, 1032],
  outer: [1920, 1032],
  inner: [1920, 945],
  webglVendor: 'Google Inc. (Intel)',
  webglRenderer: 'ANGLE (Intel, Intel(R) UHD Graphics (0x00009A68) Direct3D11 vs_5_0 ps_5_0, D3D11)',
};

// Исполняется внутри контекста. Ничего лишнего в глобальную область не оставляет:
// всё внутреннее живёт в замыкании, наружу — только имена, которые есть в Chrome.
const PRELUDE = String.raw`(function (E, sink, timers, fontWidths, defaultFontWidth, host) {
  const G = globalThis;
  const S = new WeakMap();            // внутреннее состояние объектов
  const st = o => S.get(o);
  const illegal = () => { throw new TypeError('Illegal constructor'); };
  const def = (o, k, v) => Object.defineProperty(o, k, { value: v, writable: true, configurable: true, enumerable: false });
  const getter = (proto, k, fn) => Object.defineProperty(proto, k, { get: fn, configurable: true, enumerable: true });
  const tag = (C, name) => Object.defineProperty(C.prototype, Symbol.toStringTag, { value: name, configurable: true });
  const native = fn => fn.bind(null);   // toString bound-функции — «[native code]»
  // как native, но с this (геттеры, методы прототипов): toString у Proxy функции в V8 — тоже «[native code]»
  const nativeThis = fn => new Proxy(fn, {});

  class EventTarget {
    constructor() { S.set(this, { listeners: {} }); }
    addEventListener(type, fn) {
      const s = st(this); if (!s || typeof fn !== 'function') return;
      (s.listeners[type] ||= []).includes(fn) || s.listeners[type].push(fn);
    }
    removeEventListener(type, fn) {
      const s = st(this); if (!s || !s.listeners[type]) return;
      s.listeners[type] = s.listeners[type].filter(f => f !== fn);
    }
    dispatchEvent(ev) {
      const s = st(this); if (!s) return true;
      for (const fn of (s.listeners[ev.type] || []).slice()) fn.call(this, ev);
      const h = this['on' + ev.type];
      if (typeof h === 'function') h.call(this, ev);
      return true;
    }
  }
  const TRUSTED = new WeakSet();   // события от «браузера» (load), а не созданные скриптом
  const isTrustedGet = nativeThis(function () { return TRUSTED.has(this); });
  class Event {
    constructor(type, init) {
      def(this, '_t', String(type)); def(this, '_ts', timers.now()); this.bubbles = !!(init && init.bubbles);
      // в Chrome isTrusted — собственное неизменяемое свойство события ([LegacyUnforgeable])
      Object.defineProperty(this, 'isTrusted', { get: isTrustedGet, enumerable: true, configurable: false });
    }
    get type() { return this._t; }
  }
  // Event.prototype.timeStamp — встроенный геттер (скрипт капчи проверяет, что он «родной»)
  Object.defineProperty(Event.prototype, 'timeStamp',
    { get: nativeThis(function () { return this && this._ts !== undefined ? this._ts : 0; }),
      configurable: true, enumerable: true });
  // performance — экземпляр Performance, now() в прототипе (Reflect.apply(Performance.prototype.now, performance, []))
  class EventCounts {}
  def(EventCounts.prototype, 'get', nativeThis(function get(name) { return (st(this) || {})[name] || 0; }));
  class Performance {}
  def(Performance.prototype, 'now', native(() => timers.now()));
  // навигация как у Chrome по сети: протокол задан, байты переданы — не выглядит ботом
  def(Performance.prototype, 'getEntriesByType', native(function getEntriesByType(type) {
    if (String(type) !== 'navigation') return [];
    return [{ entryType: 'navigation', nextHopProtocol: 'h2', transferSize: 4096,
              encodedBodySize: 2048, decodedBodySize: 8192, deliveryType: '', workerStart: 0 }];
  }));
  def(Performance.prototype, 'getEntriesByName', native(function getEntriesByName() { return []; }));
  def(Performance.prototype, 'getEntries', native(function getEntries() { return []; }));
  const performance = Object.create(Performance.prototype);
  const performanceEventCounts = Object.create(EventCounts.prototype);
  S.set(performanceEventCounts, { pointerdown: 3, pointerup: 3, click: 1, keydown: 0, mousemove: 12 });
  const timeOrigin = Date.now();
  Object.defineProperty(Performance.prototype, 'timeOrigin', { get: nativeThis(() => timeOrigin), configurable: true, enumerable: true });
  Object.defineProperty(Performance.prototype, 'eventCounts', { get: nativeThis(() => performanceEventCounts), configurable: true, enumerable: true });
  class CustomEvent extends Event {
    constructor(type, init) { super(type, init); def(this, '_d', init && 'detail' in init ? init.detail : null); }
    get detail() { return this._d; }
  }

  class Node extends EventTarget {
    constructor() { super(); Object.assign(st(this), { kids: [], parent: null }); }
    get parentNode() { return st(this).parent; }
    get parentElement() { const p = st(this).parent; return p instanceof Element ? p : null; }
    get childNodes() { return st(this).kids.slice(); }
    get firstChild() { return st(this).kids[0] || null; }
    get lastChild() { const k = st(this).kids; return k[k.length - 1] || null; }
    appendChild(child) {
      const old = st(child).parent;
      if (old) old.removeChild(child);
      st(this).kids.push(child);
      st(child).parent = this;
      return child;
    }
    removeChild(child) {
      const k = st(this).kids, i = k.indexOf(child);
      if (i < 0) throw new Error("Failed to execute 'removeChild' on 'Node': The node to be removed is not a child of this node.");
      k.splice(i, 1);
      st(child).parent = null;
      return child;
    }
    get textContent() { return st(this).kids.map(n => n.textContent).join(''); }
    set textContent(v) {
      for (const n of st(this).kids) st(n).parent = null;
      st(this).kids = [];
      const s = v == null ? '' : String(v);
      if (s) this.appendChild(new Text(s));
    }
  }
  class Text extends Node {
    constructor(data) { super(); st(this).data = String(data); }
    get textContent() { return st(this).data; }
    set textContent(v) { st(this).data = String(v); }
    get data() { return st(this).data; }
  }
  class Element extends Node {
    get tagName() { return st(this).tag; }
    get nodeName() { return st(this).tag; }
    get children() { return st(this).kids.filter(n => n instanceof Element); }
    get childElementCount() { return this.children.length; }
    get firstElementChild() { return this.children[0] || null; }
    get lastElementChild() { const c = this.children; return c[c.length - 1] || null; }
    // элементы скрытые (display:none) или вне отрисовки — innerText = textContent
    get innerText() { return this.textContent; }
    set innerText(v) { this.textContent = v; }
    setAttribute(k, v) { st(this).attrs[k] = String(v); }
    getAttribute(k) { return k in st(this).attrs ? st(this).attrs[k] : null; }
    removeAttribute(k) { delete st(this).attrs[k]; }
    hasAttribute(k) { return k in st(this).attrs; }
    getAttributeNames() { return Object.keys(st(this).attrs); }
    hasAttributes() { return Object.keys(st(this).attrs).length > 0; }
    get attributes() { return Object.entries(st(this).attrs).map(([name, value]) => ({ name, value })); }
    get id() { return this.getAttribute('id') || ''; }
    set id(v) { this.setAttribute('id', v); }
    get className() { return this.getAttribute('class') || ''; }
    set className(v) { this.setAttribute('class', v); }
    contains(n) { for (let x = n; x; x = st(x).parent) if (x === this) return true; return false; }
    getElementsByTagName(t) {
      t = String(t).toUpperCase();
      const out = [];
      const walk = (e) => { for (const c of e.children) { if (t === '*' || st(c).tag === t) out.push(c); walk(c); } };
      walk(this);
      return out;
    }
    querySelector() { return null; }
    querySelectorAll() { return []; }
    remove() { const p = st(this).parent; if (p) p.removeChild(this); }
    getBoundingClientRect() {
      let w = 0, h = 0;
      const text = this.textContent;
      if (st(this).tag === 'SPAN' && text) {
        if (/[\uD800-\uDFFF]/.test(text)) {   // эмодзи: Segoe UI Emoji
          w = E.emoji[0]; h = E.emoji[1];
        } else {
          const fam = String(this.style.fontFamily || '').trim();
          w = Object.prototype.hasOwnProperty.call(fontWidths, fam) ? fontWidths[fam] : defaultFontWidth;
          h = 83;
        }
      }
      return { x: 0, y: 0, left: 0, top: 0, width: w, height: h, right: w, bottom: h };
    }
  }
  class HTMLElement extends Element {}
  class HTMLDivElement extends HTMLElement {}
  class HTMLSpanElement extends HTMLElement {}
  class HTMLBodyElement extends HTMLElement {}
  class HTMLHeadElement extends HTMLElement {}
  class HTMLHtmlElement extends HTMLElement {}
  class HTMLScriptElement extends HTMLElement {}
  class HTMLIFrameElement extends HTMLElement {}
  class HTMLUnknownElement extends HTMLElement {}
  class HTMLMediaElement extends HTMLElement {}
  class HTMLAudioElement extends HTMLMediaElement {}
  class HTMLVideoElement extends HTMLMediaElement {}
  def(HTMLMediaElement.prototype, 'canPlayType', native(function canPlayType(t) {
    return /^(audio\/(mpeg|mp4|ogg|wav|webm)|video\/(mp4|webm|ogg))/.test(String(t)) ? 'maybe' : '';
  }));
  // невидимый iframe без загруженного документа: contentWindow недоступен
  Object.defineProperty(HTMLIFrameElement.prototype, 'contentWindow',
    { get: native(function () { return null; }), configurable: true, enumerable: true });

  // ── style / getComputedStyle / matchMedia ───────────────────────────────
  class CSSStyleDeclaration {}
  const camel = k => String(k).trim().replace(/^-+/, '').replace(/-([a-z])/g, (_, c) => c.toUpperCase());
  const kebab = k => k.replace(/[A-Z]/g, c => '-' + c.toLowerCase());
  def(CSSStyleDeclaration.prototype, 'setProperty', nativeThis(function setProperty(k, v) {
    if (v === null || v === '') delete this[camel(k)]; else this[camel(k)] = String(v);
  }));
  def(CSSStyleDeclaration.prototype, 'getPropertyValue', nativeThis(function getPropertyValue(k) {
    const v = this[camel(k)]; return typeof v === 'string' ? v : '';
  }));
  def(CSSStyleDeclaration.prototype, 'removeProperty', nativeThis(function removeProperty(k) {
    const v = this[camel(k)]; delete this[camel(k)]; return typeof v === 'string' ? v : '';
  }));
  Object.defineProperty(CSSStyleDeclaration.prototype, 'cssText', {
    get: nativeThis(function () { return Object.keys(this).map(k => kebab(k) + ': ' + this[k] + ';').join(' '); }),
    set: nativeThis(function (v) {
      for (const k of Object.keys(this)) delete this[k];
      for (const part of String(v).split(';')) {
        const i = part.indexOf(':');
        if (i > 0) this[camel(part.slice(0, i))] = part.slice(i + 1).trim();
      }
    }),
    configurable: true, enumerable: true });
  const newStyle = () => Object.create(CSSStyleDeclaration.prototype);
  const getComputedStyle = native(function getComputedStyle(el) {
    const cs = newStyle(), own = (el && el.style) || {};
    const c = String(own.color || '').trim().toLowerCase();
    cs.color = c === 'activetext' ? E.activeText : c === 'red' ? 'rgb(255, 0, 0)' : 'rgb(0, 0, 0)';
    cs.display = String(own.display || 'block');
    cs.fontFamily = String(own.fontFamily || '"Times New Roman"');
    return cs;
  });
  const MEDIA_TRUE = /\((prefers-color-scheme:\s*light|hover:\s*hover|pointer:\s*fine|any-pointer:\s*fine|any-hover:\s*hover|color|min-width:\s*0(px)?)\)/;
  const matchMedia = native(function matchMedia(q) {
    q = String(q);
    return { media: q, matches: MEDIA_TRUE.test(q), onchange: null,
             addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} };
  });

  // ── WebGL: Chrome на Windows рисует через ANGLE/Direct3D11 ──────────────
  class WebGLRenderingContext {
    get canvas() { return st(this).canvas; }
  }
  class WebGLShader {}
  class WebGLDebugRendererInfo {}
  class WebGLDebugShaders {}
  class WebGLLoseContext {}
  const GL = { VENDOR: 0x1F00, RENDERER: 0x1F01, VERSION: 0x1F02, SHADING_LANGUAGE_VERSION: 0x8B8C,
               VERTEX_SHADER: 0x8B31, FRAGMENT_SHADER: 0x8B30, COMPILE_STATUS: 0x8B81, MAX_TEXTURE_SIZE: 0x0D33,
               MAX_RENDERBUFFER_SIZE: 0x84E8, MAX_VIEWPORT_DIMS: 0x0D3A };
  for (const [k, v] of Object.entries(GL)) {
    Object.defineProperty(WebGLRenderingContext, k, { value: v, enumerable: true });
    Object.defineProperty(WebGLRenderingContext.prototype, k, { value: v, enumerable: true });
  }
  for (const [k, v] of [['UNMASKED_VENDOR_WEBGL', 0x9245], ['UNMASKED_RENDERER_WEBGL', 0x9246]]) {
    Object.defineProperty(WebGLDebugRendererInfo, k, { value: v, enumerable: true });
    Object.defineProperty(WebGLDebugRendererInfo.prototype, k, { value: v, enumerable: true });
  }
  def(WebGLRenderingContext.prototype, 'getParameter', native(function getParameter(p) {
    switch (p) {
      case GL.VENDOR: return 'WebKit';
      case GL.RENDERER: return 'WebKit WebGL';
      case GL.VERSION: return 'WebGL 1.0 (OpenGL ES 2.0 Chromium)';
      case GL.SHADING_LANGUAGE_VERSION: return 'WebGL GLSL ES 1.0 (OpenGL ES GLSL ES 1.0 Chromium)';
      case 0x9245: return E.webglVendor;
      case 0x9246: return E.webglRenderer;
      case GL.MAX_TEXTURE_SIZE: case GL.MAX_RENDERBUFFER_SIZE: return 16384;
      case GL.MAX_VIEWPORT_DIMS: return new Int32Array([32767, 32767]);
      default: return null;
    }
  }));
  // перевод шейдера ANGLE для D3D11 (HLSL) — по нему скрипт отличает Windows / Mac / Linux
  const HLSL = 'struct VS_OUTPUT\n{\n    float4 dx_Position : SV_Position;\n    float4 gl_Position : TEXCOORD0;\n};\n\n' +
    'static float4 _p = {0, 0, 0, 0};\nstatic float4 gl_Position = float4(0, 0, 0, 0);\n\n' +
    'cbuffer DriverConstants : register(b1)\n{\n    float4 dx_ViewAdjust : packoffset(c1);\n    float2 dx_ViewCoords : packoffset(c2);\n' +
    '    float2 dx_ViewScale  : packoffset(c3);\n    float clipControlOrigin : packoffset(c3.z);\n    float clipControlZeroToOne : packoffset(c3.w);\n};\n\n' +
    '@@ VERTEX ATTRIBUTES @@\n\nVS_OUTPUT generateOutput(VS_INPUT input)\n{\n    VS_OUTPUT output;\n    output.gl_Position = gl_Position;\n' +
    '    output.dx_Position.x = gl_Position.x;\n    output.dx_Position.y = clipControlOrigin * gl_Position.y;\n' +
    '    if (clipControlZeroToOne)\n    {\n        output.dx_Position.z = gl_Position.z;\n    } else {\n' +
    '        output.dx_Position.z = (gl_Position.z + gl_Position.w) * 0.5;\n    }\n    output.dx_Position.w = gl_Position.w;\n\n    return output;\n}\n\n' +
    'VS_OUTPUT main(VS_INPUT input){\n    initAttributes(input);\n\n(gl_Position = _p);\n\n    return generateOutput(input);\n}\n';
  def(WebGLDebugShaders.prototype, 'getTranslatedShaderSource', native(function getTranslatedShaderSource(sh) {
    return sh && st(sh) && st(sh).compiled ? HLSL : '';
  }));
  def(WebGLLoseContext.prototype, 'loseContext', native(function loseContext() {}));
  def(WebGLLoseContext.prototype, 'restoreContext', native(function restoreContext() {}));
  const GL_EXT = ['ANGLE_instanced_arrays', 'EXT_blend_minmax', 'EXT_clip_control', 'EXT_color_buffer_half_float',
    'EXT_depth_clamp', 'EXT_disjoint_timer_query', 'EXT_float_blend', 'EXT_frag_depth', 'EXT_polygon_offset_clamp',
    'EXT_shader_texture_lod', 'EXT_texture_compression_bptc', 'EXT_texture_compression_rgtc',
    'EXT_texture_filter_anisotropic', 'EXT_texture_mirror_clamp_to_edge', 'EXT_sRGB', 'KHR_parallel_shader_compile',
    'OES_element_index_uint', 'OES_fbo_render_mipmap', 'OES_standard_derivatives', 'OES_texture_float',
    'OES_texture_float_linear', 'OES_texture_half_float', 'OES_texture_half_float_linear', 'OES_vertex_array_object',
    'WEBGL_blend_func_extended', 'WEBGL_color_buffer_float', 'WEBGL_compressed_texture_s3tc',
    'WEBGL_compressed_texture_s3tc_srgb', 'WEBGL_debug_renderer_info', 'WEBGL_debug_shaders', 'WEBGL_depth_texture',
    'WEBGL_draw_buffers', 'WEBGL_lose_context', 'WEBGL_multi_draw', 'WEBGL_polygon_mode'];
  const extCache = {};
  def(WebGLRenderingContext.prototype, 'getExtension', native(function getExtension(name) {
    name = String(name);
    if (!GL_EXT.includes(name)) return null;
    if (!extCache[name]) {
      extCache[name] = name === 'WEBGL_debug_renderer_info' ? Object.create(WebGLDebugRendererInfo.prototype)
        : name === 'WEBGL_debug_shaders' ? Object.create(WebGLDebugShaders.prototype)
        : name === 'WEBGL_lose_context' ? Object.create(WebGLLoseContext.prototype) : {};
    }
    return extCache[name];
  }));
  def(WebGLRenderingContext.prototype, 'getSupportedExtensions', native(function getSupportedExtensions() { return GL_EXT.slice(); }));
  def(WebGLRenderingContext.prototype, 'createShader', native(function createShader(type) {
    const sh = Object.create(WebGLShader.prototype); S.set(sh, { type, src: '', compiled: false }); return sh;
  }));
  def(WebGLRenderingContext.prototype, 'shaderSource', native(function shaderSource(sh, src) { if (sh && st(sh)) st(sh).src = String(src); }));
  def(WebGLRenderingContext.prototype, 'compileShader', native(function compileShader(sh) { if (sh && st(sh)) st(sh).compiled = true; }));
  def(WebGLRenderingContext.prototype, 'getShaderParameter', native(function getShaderParameter(sh, p) { return p === GL.COMPILE_STATUS ? true : null; }));
  def(WebGLRenderingContext.prototype, 'deleteShader', native(function deleteShader() {}));
  def(WebGLRenderingContext.prototype, 'isContextLost', native(function isContextLost() { return false; }));
  const newGL = (canvas) => { const c = Object.create(WebGLRenderingContext.prototype); S.set(c, { canvas }); return c; };

  // ── Canvas 2D: настоящий буфер пикселей и PNG (как toDataURL в Chrome) ──
  class CanvasRenderingContext2D {}
  class ImageData {}
  class TextMetrics {}
  const NAMED = { black: [0, 0, 0], white: [255, 255, 255], red: [255, 0, 0], green: [0, 128, 0], blue: [0, 0, 255] };
  function parseColor(v) {
    v = String(v).trim().toLowerCase();
    let m = /^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*(?:,\s*([\d.]+)\s*)?\)$/.exec(v);
    const cl = x => Math.max(0, Math.min(255, Math.round(+x)));
    if (m) return [cl(m[1]), cl(m[2]), cl(m[3]), m[4] === undefined ? 255 : cl(+m[4] * 255)];
    m = /^#([0-9a-f]{3}|[0-9a-f]{6})$/.exec(v);
    if (m) {
      const h = m[1].length === 3 ? m[1].split('').map(c => c + c).join('') : m[1];
      return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16), 255];
    }
    return NAMED[v] ? [...NAMED[v], 255] : null;
  }
  const hex2 = n => n.toString(16).padStart(2, '0');
  function surface(ctx) {
    const s = st(ctx), el = s.canvas, w = Math.max(0, el.width | 0), h = Math.max(0, el.height | 0);
    if (!s.buf || s.w !== w || s.h !== h) { s.buf = new Uint8ClampedArray(w * h * 4); s.w = w; s.h = h; }
    return s;
  }
  function blend(s, x, y, c, a) {   // source-over; a — покрытие пикселя 0..1
    if (x < 0 || y < 0 || x >= s.w || y >= s.h || a <= 0) return;
    const i = (y * s.w + x) * 4, sa = (c[3] / 255) * a, da = s.buf[i + 3] / 255, oa = sa + da * (1 - sa);
    if (oa <= 0) return;
    for (let k = 0; k < 3; k++) s.buf[i + k] = Math.round((c[k] * sa + s.buf[i + k] * da * (1 - sa)) / oa);
    s.buf[i + 3] = Math.round(oa * 255);
  }
  const fontPx = f => { const m = /([\d.]+)px/.exec(String(f)); return m ? +m[1] : 10; };
  // ширина символа и «растр» глифа — детерминированно от символа, шрифта и видеокарты: у разных машин
  // сглаживание разное, у одного аккаунта — всегда одинаковое
  const glyphW = (ch, px) => px * (/[il.,:;'|!]/.test(ch) ? 0.28 : /[mwMW@]/.test(ch) ? 0.83 : /[A-Z0-9]/.test(ch) ? 0.61 : 0.52);
  def(CanvasRenderingContext2D.prototype, 'fillRect', nativeThis(function fillRect(x, y, w, h) {
    const s = surface(this), c = parseColor(s.fill) || [0, 0, 0, 255];
    const x0 = Math.round(+x), y0 = Math.round(+y), x1 = Math.round(+x + +w), y1 = Math.round(+y + +h);
    for (let yy = Math.min(y0, y1); yy < Math.max(y0, y1); yy++)
      for (let xx = Math.min(x0, x1); xx < Math.max(x0, x1); xx++) blend(s, xx, yy, c, 1);
  }));
  def(CanvasRenderingContext2D.prototype, 'clearRect', nativeThis(function clearRect(x, y, w, h) {
    const s = surface(this);
    for (let yy = Math.max(0, y | 0); yy < Math.min(s.h, (y + h) | 0); yy++)
      for (let xx = Math.max(0, x | 0); xx < Math.min(s.w, (x + w) | 0); xx++) s.buf.fill(0, (yy * s.w + xx) * 4, (yy * s.w + xx) * 4 + 4);
  }));
  def(CanvasRenderingContext2D.prototype, 'fillText', nativeThis(function fillText(text, x, y) {
    const s = surface(this), c = parseColor(s.fill) || [0, 0, 0, 255], px = fontPx(s.font);
    let pen = +x;
    for (const ch of String(text)) {
      const gw = glyphW(ch, px), asc = Math.round(px * (/[a-z]/.test(ch) && !/[bdfhklt]/.test(ch) ? 0.53 : 0.72));
      const seed = host.hash(ch + '|' + s.font + '|' + E.webglRenderer);
      if (ch.trim()) {
        const desc = Math.round(px * (/[gjpqy]/.test(ch) ? 0.21 : 0));
        for (let gy = -asc; gy < desc; gy++)
          for (let gx = 0; gx < Math.ceil(gw) - 1; gx++) {
            const h = host.hash(seed + ':' + gx + ':' + gy) % 256;
            // штрихи глифа + полупрозрачная кайма сглаживания
            const a = h < 60 ? 1 : h < 205 ? (h - 60) / 145 : 0;
            if (a > 0) blend(s, Math.floor(pen) + gx, Math.round(+y) + gy, c, a);
          }
      }
      pen += gw;
    }
  }));
  def(CanvasRenderingContext2D.prototype, 'measureText', nativeThis(function measureText(text) {
    const s = surface(this), px = fontPx(s.font), m = Object.create(TextMetrics.prototype);
    let w = 0; for (const ch of String(text)) w += glyphW(ch, px);
    def(m, 'width', w); def(m, 'actualBoundingBoxAscent', px * 0.72); def(m, 'actualBoundingBoxDescent', px * 0.21);
    return m;
  }));
  def(CanvasRenderingContext2D.prototype, 'getImageData', nativeThis(function getImageData(sx, sy, sw, sh) {
    const s = surface(this), w = Math.max(1, sw | 0), h = Math.max(1, sh | 0), out = new Uint8ClampedArray(w * h * 4);
    for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
      const X = (sx | 0) + x, Y = (sy | 0) + y;
      if (X >= 0 && Y >= 0 && X < s.w && Y < s.h) out.set(s.buf.subarray((Y * s.w + X) * 4, (Y * s.w + X) * 4 + 4), (y * w + x) * 4);
    }
    const d = Object.create(ImageData.prototype);
    def(d, 'data', out); def(d, 'width', w); def(d, 'height', h); def(d, 'colorSpace', 'srgb');
    return d;
  }));
  const normFill = v => {
    const c = parseColor(v);
    if (!c) return null;
    return c[3] === 255 ? '#' + hex2(c[0]) + hex2(c[1]) + hex2(c[2])
      : 'rgba(' + c[0] + ', ' + c[1] + ', ' + c[2] + ', ' + +(c[3] / 255).toFixed(3) + ')';
  };
  for (const [k, key, init, norm] of [['fillStyle', 'fill', '#000000', normFill], ['strokeStyle', 'stroke', '#000000', normFill],
    ['font', 'font', '10px sans-serif', v => String(v)], ['textBaseline', 'baseline', 'alphabetic', v => String(v)],
    ['globalAlpha', 'alpha', 1, v => +v]]) {
    Object.defineProperty(CanvasRenderingContext2D.prototype, k, {
      get: nativeThis(function () { const s = st(this); return s && (key + '$') in s ? s[key + '$'] : init; }),
      set: nativeThis(function (v) { const s = st(this), n = norm(v); if (s && n !== null) { s[key] = String(v); s[key + '$'] = n; } }),
      configurable: true, enumerable: true });
  }
  for (const k of ['beginPath', 'closePath', 'moveTo', 'lineTo', 'arc', 'rect', 'fill', 'stroke', 'save', 'restore',
                   'translate', 'rotate', 'scale', 'setTransform', 'strokeText', 'drawImage', 'clip'])
    def(CanvasRenderingContext2D.prototype, k, native(function () {}));
  class HTMLCanvasElement extends HTMLElement {}
  def(HTMLCanvasElement.prototype, 'getContext', native(function getContext() { return null; }));
  def(HTMLCanvasElement.prototype, 'toDataURL', nativeThis(function toDataURL() {
    const ctx = st(this) && st(this).c2d, w = this.width | 0, h = this.height | 0;
    if (!w || !h) return 'data:,';
    const s = ctx ? surface(ctx) : { w, h, buf: new Uint8ClampedArray(w * h * 4) };
    return 'data:image/png;base64,' + host.png(s.w, s.h, s.buf);
  }));
  class OffscreenCanvas {
    constructor(w, h) { S.set(this, { w: w | 0, h: h | 0 }); }
    get width() { return st(this).w; }
    get height() { return st(this).h; }
  }
  def(OffscreenCanvas.prototype, 'getContext', nativeThis(function getContext(kind) {
    return /^(experimental-)?webgl$/.test(String(kind)) ? (st(this).gl ||= newGL(this)) : null;
  }));

  const TAGS = { DIV: HTMLDivElement, SPAN: HTMLSpanElement, CANVAS: HTMLCanvasElement, BODY: HTMLBodyElement,
                 HEAD: HTMLHeadElement, HTML: HTMLHtmlElement, SCRIPT: HTMLScriptElement, IFRAME: HTMLIFrameElement };
  function make(tagName) {
    const T = String(tagName).toUpperCase();
    const el = new (TAGS[T] || HTMLUnknownElement)();
    Object.assign(st(el), { tag: T, attrs: {} });
    def(el, 'style', newStyle());
    if (T === 'CANVAS') {
      // getContext на прототипе — «родной»; для конкретного холста отдаём контекст по типу
      const ctxs = {};
      Object.defineProperty(el, 'getContext', { value: native(function getContext(kind) {
        kind = String(kind);
        if (/^(experimental-)?webgl$/.test(kind)) return ctxs.gl ||= newGL(el);
        if (kind === '2d') {
          if (!ctxs.c2d) { ctxs.c2d = Object.create(CanvasRenderingContext2D.prototype); S.set(ctxs.c2d, { canvas: el }); st(el).c2d = ctxs.c2d; }
          return ctxs.c2d;
        }
        return null;
      }), configurable: true, writable: true, enumerable: false });
      el.width = 300; el.height = 150;
    }
    return el;
  }

  class Document extends Node {
    get defaultView() { return G; }
    get body() { return st(this).body; }
    get head() { return st(this).head; }
    get documentElement() { return st(this).html; }
    get readyState() { return 'complete'; }
    get hidden() { return false; }
    get visibilityState() { return 'visible'; }
    get URL() { return 'about:srcdoc'; }
    get referrer() { return ''; }
    get characterSet() { return 'UTF-8'; }
    get compatMode() { return 'CSS1Compat'; }
    get contentType() { return 'text/html'; }
    hasFocus() { return false; }   // невидимый iframe фокуса не имеет
    get cookie() { return ''; }
    set cookie(v) {}
    createElement(t) { return make(t); }
    createTextNode(t) { return new Text(t); }
    getElementsByTagName(t) { t = String(t).toUpperCase(); return t === 'BODY' ? [this.body] : t === 'HEAD' ? [this.head] : []; }
    querySelector() { return null; }
    querySelectorAll() { return []; }
  }

  class MimeType {}
  class MimeTypeArray {}
  class Plugin {}
  class PluginArray {}
  class Navigator {}
  class Screen {}
  class Permissions {}
  class NavigatorUAData {}
  class Window extends EventTarget {}
  for (const [C, n] of [[EventTarget, 'EventTarget'], [Event, 'Event'], [CustomEvent, 'CustomEvent'], [Node, 'Node'],
      [Text, 'Text'], [Element, 'Element'], [HTMLElement, 'HTMLElement'], [HTMLDivElement, 'HTMLDivElement'],
      [HTMLSpanElement, 'HTMLSpanElement'], [HTMLBodyElement, 'HTMLBodyElement'], [HTMLHeadElement, 'HTMLHeadElement'],
      [HTMLHtmlElement, 'HTMLHtmlElement'], [HTMLScriptElement, 'HTMLScriptElement'], [HTMLIFrameElement, 'HTMLIFrameElement'],
      [HTMLUnknownElement, 'HTMLUnknownElement'], [HTMLCanvasElement, 'HTMLCanvasElement'],
      [WebGLRenderingContext, 'WebGLRenderingContext'], [CanvasRenderingContext2D, 'CanvasRenderingContext2D'],
      [Document, 'HTMLDocument'], [MimeType, 'MimeType'], [MimeTypeArray, 'MimeTypeArray'], [Plugin, 'Plugin'],
      [PluginArray, 'PluginArray'], [Navigator, 'Navigator'], [Screen, 'Screen'], [Permissions, 'Permissions'],
      [NavigatorUAData, 'NavigatorUAData'], [Window, 'Window'], [Performance, 'Performance']]) tag(C, n);

  // ── plugins / mimeTypes (как у Chrome со встроенным PDF) ────────────────
  function list(Proto, items, namedKey) {
    const o = Object.create(Proto.prototype);
    items.forEach((it, i) => def(o, i, it));
    Object.defineProperty(o, 'length', { get: () => items.length, enumerable: false });
    def(o, 'item', i => items[i] || null);
    def(o, 'namedItem', n => items.find(x => x[namedKey] === n) || null);
    o[Symbol.iterator] = function* () { yield* items; };
    return o;
  }
  const mt = (type, suffixes) => { const m = Object.create(MimeType.prototype);
    Object.assign(m, { type, suffixes, description: 'Portable Document Format' }); return m; };
  const mimes = [mt('application/pdf', 'pdf'), mt('text/pdf', 'pdf')];
  const pluginNames = ['PDF Viewer', 'Chrome PDF Viewer', 'Chromium PDF Viewer', 'Microsoft Edge PDF Viewer', 'WebKit built-in PDF'];
  const plugins = pluginNames.map(name => { const p = Object.create(Plugin.prototype);
    Object.assign(p, { name, filename: 'internal-pdf-viewer', description: 'Portable Document Format' }); return p; });
  const pluginArray = list(PluginArray, plugins, 'name');
  const mimeArray = list(MimeTypeArray, mimes, 'type');

  // ── navigator ───────────────────────────────────────────────────────────
  const uaData = Object.create(NavigatorUAData.prototype);
  getter(NavigatorUAData.prototype, 'brands', () => E.brands.map(([brand, version]) => ({ brand, version })));
  getter(NavigatorUAData.prototype, 'mobile', () => false);
  getter(NavigatorUAData.prototype, 'platform', () => E.uaPlatform);
  const major = (E.userAgent.match(/Chrome\/(\d+)/) || [])[1] || '0';
  const fullOf = (brand, v) => /Not.A.Brand/.test(brand) ? v + '.0.0.0'
    : brand === 'Chromium' ? (E.chromiumFullVersion || major + '.0.0.0') : (E.fullVersion || major + '.0.0.0');
  def(NavigatorUAData.prototype, 'getHighEntropyValues', native(function getHighEntropyValues(hints) {
    const all = {
      architecture: 'x86', bitness: '64', model: '', platformVersion: E.platformVersion, wow64: false,
      uaFullVersion: E.fullVersion || major + '.0.0.0', formFactors: ['Desktop'],
      fullVersionList: E.brands.map(([brand, v]) => ({ brand, version: fullOf(brand, v) })),
    };
    const out = { brands: E.brands.map(([brand, version]) => ({ brand, version })), mobile: false, platform: E.uaPlatform };
    for (const h of Array.from(hints || [])) if (h in all) out[h] = all[h];
    return Promise.resolve(out);
  }));
  // ── WebGPU: адаптер той же видеокарты, что в WebGL ─────────────────────
  class GPU {}
  class GPUAdapter {}
  class GPUAdapterInfo {}
  const gpu = Object.create(GPU.prototype);
  def(GPU.prototype, 'requestAdapter', native(function requestAdapter() {
    return new Promise(r => timers.setTimeout(() => {
      const a = Object.create(GPUAdapter.prototype), i = Object.create(GPUAdapterInfo.prototype);
      Object.assign(i, { vendor: E.gpuVendor, architecture: E.gpuArch, device: '', description: '' });
      def(a, 'info', i); def(a, 'isFallbackAdapter', false);
      r(a);
    }, 15 + Math.random() * 40));
  }));
  def(GPU.prototype, 'getPreferredCanvasFormat', native(function getPreferredCanvasFormat() { return 'bgra8unorm'; }));
  // ── speechSynthesis: список голосов приходит асинхронно (voiceschanged) ─
  class SpeechSynthesis extends EventTarget {}
  class SpeechSynthesisVoice {}
  const speechSynthesis = Object.create(SpeechSynthesis.prototype);
  S.set(speechSynthesis, { listeners: {} });
  def(speechSynthesis, 'onvoiceschanged', null);
  const GOOGLE = ['Deutsch', 'US English', 'UK English Female', 'UK English Male', 'español', 'español de Estados Unidos',
    'français', 'हिन्दी', 'Bahasa Indonesia', 'italiano', '日本語', '한국의', 'Nederlands', 'polski',
    'português do Brasil', 'русский', '普通话（中国大陆）', '粤語（香港）', '國語（臺灣）'];
  const LOCAL = ['David', 'Zira', 'Mark', 'Hazel', 'George', 'Irina', 'Pavel', 'Hedda', 'Katja', 'Stefan'];
  let voices = null;
  const makeVoices = () => {
    const [total, google] = E.voices, out = [];
    const mk = (name, lang, local) => { const v = Object.create(SpeechSynthesisVoice.prototype);
      Object.assign(v, { voiceURI: name, name, lang, localService: local, default: out.length === 0 }); out.push(v); };
    const online = total - google - Math.min(total - google, 4);
    for (let i = 0; i < total - google - online; i++) mk('Microsoft ' + LOCAL[i % LOCAL.length] + ' - ' + E.language, E.language, true);
    for (let i = 0; i < online; i++) mk('Microsoft Voice' + i + ' Online (Natural)', 'en-US', false);
    for (let i = 0; i < google; i++) mk('Google ' + GOOGLE[i % GOOGLE.length], 'en-US', false);
    return out;
  };
  def(SpeechSynthesis.prototype, 'getVoices', native(function getVoices() {
    if (voices === null) {
      voices = [];
      timers.setTimeout(() => { voices = makeVoices(); speechSynthesis.dispatchEvent(new Event('voiceschanged')); },
                        40 + Math.random() * 120);
    }
    return voices.slice();
  }));
  for (const k of ['speak', 'cancel', 'pause', 'resume']) def(SpeechSynthesis.prototype, k, native(function () {}));
  // ── Worker из blob: код исполняется в отдельном контексте «WorkerGlobalScope» ─
  class Blob {
    constructor(parts, opts) { S.set(this, { text: Array.from(parts || []).map(String).join(''), type: String((opts && opts.type) || '') }); }
    get size() { return st(this).text.length; }
    get type() { return st(this).type; }
  }
  const blobs = new Map();
  class URL {
    constructor(u) { def(this, 'href', String(u)); }
    toString() { return this.href; }
  }
  def(URL, 'createObjectURL', native(function createObjectURL(b) {
    const u = 'blob:null/' + host.uuid(); blobs.set(u, b); return u;
  }));
  def(URL, 'revokeObjectURL', native(function revokeObjectURL(u) { blobs.delete(String(u)); }));
  class Worker extends EventTarget {
    constructor(url) {
      super();
      const b = blobs.get(String(url));
      def(this, 'onmessage', null); def(this, 'onerror', null);
      const self = this;
      timers.setTimeout(() => {
        if (st(self).dead) return;
        let data;
        try { data = host.runWorker(b ? st(b).text : ''); } catch (e) { data = undefined; }
        const ev = new Event(data === undefined ? 'error' : 'message');
        if (data !== undefined) def(ev, 'data', JSON.parse(data));
        self.dispatchEvent(ev);
      }, 30 + Math.random() * 60);
    }
  }
  def(Worker.prototype, 'terminate', native(function terminate() {}));
  def(Worker.prototype, 'postMessage', native(function postMessage() {}));

  // Наблюдатели и PointerEvent — виджет их заводит при старте observe-режима (behavior)
  class IntersectionObserver {
    constructor(cb) { S.set(this, { cb }); }
    observe(el) {   // виджет сразу виден: сообщаем о пересечении
      const s = st(this); if (!s) return;
      const entry = { isIntersecting: true, intersectionRatio: 1, target: el, time: timers.now(),
                      boundingClientRect: {}, intersectionRect: {}, rootBounds: null };
      try { s.cb([entry], this); } catch (e) {}
    }
    unobserve() {} disconnect() {} takeRecords() { return []; }
  }
  class MutationObserver {
    constructor(cb) { S.set(this, { cb }); }
    observe() {} disconnect() {} takeRecords() { return []; }
  }
  class ResizeObserver {
    constructor(cb) { S.set(this, { cb }); }
    observe() {} unobserve() {} disconnect() {}
  }
  class PointerEvent extends Event {
    constructor(type, init) { super(type, init); if (init) for (const k of Object.keys(init)) { try { def(this, k, init[k]); } catch (e) {} } }
  }
  class MouseEvent extends Event {
    constructor(type, init) { super(type, init); if (init) for (const k of Object.keys(init)) { try { def(this, k, init[k]); } catch (e) {} } }
  }
  const TextEncoder = host.TextEncoder, TextDecoder = host.TextDecoder;

  const permissions = Object.create(Permissions.prototype);
  def(Permissions.prototype, 'query', native(function query() { return Promise.resolve({ state: 'prompt' }); }));
  const navigator = Object.create(Navigator.prototype);
  const NAV = {
    userAgent: () => E.userAgent, appVersion: () => E.userAgent.replace(/^Mozilla\//, ''),
    appName: () => 'Netscape', appCodeName: () => 'Mozilla', product: () => 'Gecko', productSub: () => '20030107',
    vendor: () => 'Google Inc.', vendorSub: () => '', platform: () => E.platform,
    language: () => E.language, languages: () => E.languages.slice(), onLine: () => true, cookieEnabled: () => true,
    hardwareConcurrency: () => E.hardwareConcurrency, deviceMemory: () => E.deviceMemory, maxTouchPoints: () => 0,
    webdriver: () => false, pdfViewerEnabled: () => true, doNotTrack: () => null,
    plugins: () => pluginArray, mimeTypes: () => mimeArray, userAgentData: () => uaData, permissions: () => permissions, gpu: () => gpu,
  };
  for (const [k, fn] of Object.entries(NAV)) getter(Navigator.prototype, k, fn);

  const screen = Object.create(Screen.prototype);
  const SCR = { width: () => E.screen[0], height: () => E.screen[1], availWidth: () => E.avail[0],
                availHeight: () => E.avail[1], availLeft: () => 0, availTop: () => 0, colorDepth: () => 24,
                pixelDepth: () => 24, isExtended: () => false, orientation: () => ({ type: 'landscape-primary', angle: 0 }) };
  for (const [k, fn] of Object.entries(SCR)) getter(Screen.prototype, k, fn);

  // ── document ────────────────────────────────────────────────────────────
  const document = Object.create(Document.prototype);
  S.set(document, { listeners: {}, kids: [], parent: null });
  const html = make('html'), head = make('head'), body = make('body');
  html.appendChild(head); html.appendChild(body); document.appendChild(html);
  Object.assign(st(document), { html, head, body });

  // ── window ──────────────────────────────────────────────────────────────
  S.set(G, { listeners: {} });
  Object.setPrototypeOf(G, Window.prototype);
  // Для behavior окно НЕ изолированное: parent === window (как у виджета в своём же документе),
  // иначе скрипт считает кадр изолированным (iso=1) и не отдаёт трассу поведения (instr_isolated).
  const parent = E.capTarget ? G : {};
  def(parent, 'postMessage', native(function postMessage(msg) { sink(JSON.stringify(msg)); }));
  const location = { href: 'about:srcdoc', origin: 'null', protocol: 'about:', host: '', hostname: '', pathname: 'srcdoc', search: '', hash: '' };
  const enc = s => String(s);
  // window.crypto: скрипт капчи берёт getRandomValues (nonce для своего ChaCha20). Даём настоящий CSPRNG
  // Node и браузероподобные subtle/randomUUID; метки — как у Crypto/SubtleCrypto в Chrome.
  const subtle = {};
  def(subtle, Symbol.toStringTag, 'SubtleCrypto');
  def(subtle, 'digest', native(function digest(algo, data) {
    const name = (typeof algo === 'string' ? algo : algo && algo.name) || 'SHA-256';
    const map = { 'SHA-1': 'sha1', 'SHA-256': 'sha256', 'SHA-384': 'sha384', 'SHA-512': 'sha512' };
    const view = data && data.buffer ? new Uint8Array(data.buffer, data.byteOffset || 0, data.byteLength)
                                     : new Uint8Array(data);
    const out = host.digest(map[String(name).toUpperCase()] || 'sha256', view);
    const ab = new ArrayBuffer(out.length);
    new Uint8Array(ab).set(out);
    return Promise.resolve(ab);
  }));
  const crypto = {};
  def(crypto, Symbol.toStringTag, 'Crypto');
  def(crypto, 'subtle', subtle);
  def(crypto, 'getRandomValues', native(function getRandomValues(arr) {
    if (!arr || arr.byteLength === undefined) throw new TypeError("Failed to execute 'getRandomValues'");
    const b = host.randomBytes(arr.byteLength);
    const bytes = new Uint8Array(arr.buffer, arr.byteOffset || 0, arr.byteLength);
    bytes.set(b);
    return arr;
  }));
  def(crypto, 'randomUUID', native(function randomUUID() { return host.uuid(); }));
  const own = {
    crypto,
    window: G, self: G, top: parent, parent, frames: G, document, navigator, screen, location, origin: 'null',
    chrome: { app: { isInstalled: false }, runtime: {} },
    devicePixelRatio: E.dpr, outerWidth: E.outer[0], outerHeight: E.outer[1], innerWidth: E.iframe[0], innerHeight: E.iframe[1],
    screenX: 0, screenY: 0, scrollX: 0, scrollY: 0, isSecureContext: true, onload: null, name: '', length: 0, closed: false,
    EventTarget, Event, CustomEvent, Node, Text, Element, HTMLElement, HTMLDivElement, HTMLSpanElement, HTMLBodyElement,
    HTMLHeadElement, HTMLHtmlElement, HTMLScriptElement, HTMLIFrameElement, HTMLUnknownElement, HTMLCanvasElement,
    WebGLRenderingContext, CanvasRenderingContext2D, Document, HTMLDocument: Document, MimeType, MimeTypeArray, Plugin,
    PluginArray, Navigator, Screen, Permissions, NavigatorUAData, Window, Performance, EventCounts,
    HTMLMediaElement, HTMLAudioElement, HTMLVideoElement, CSSStyleDeclaration, WebGLShader, ImageData, TextMetrics,
    OffscreenCanvas, GPU, GPUAdapter, GPUAdapterInfo, SpeechSynthesis, SpeechSynthesisVoice, Blob, URL, Worker,
    IntersectionObserver, MutationObserver, ResizeObserver, PointerEvent, MouseEvent, TextEncoder, TextDecoder,
    getComputedStyle, matchMedia, speechSynthesis,
    getSelection: native(function getSelection() { return null; }),
    structuredClone: native(host.structuredClone),
    setTimeout: native(timers.setTimeout), clearTimeout: native(timers.clearTimeout),
    setInterval: native(timers.setInterval), clearInterval: native(timers.clearInterval),
    console: { log() {}, info() {}, warn() {}, error() {}, debug() {} },
    atob: native(s => timers.atob(enc(s))), btoa: native(s => timers.btoa(enc(s))),
    performance,
  };
  for (const [k, v] of Object.entries(own)) def(G, k, v);
  // constructor — последним свойством прототипа, как у интерфейсов Chrome (иначе Object.getOwnPropertyNames
  // выдаёт, что геттеры navigator дописаны позже)
  for (const C of [EventTarget, Event, CustomEvent, Node, Text, Element, HTMLElement, HTMLDivElement, HTMLSpanElement,
                   HTMLBodyElement, HTMLHeadElement, HTMLHtmlElement, HTMLScriptElement, HTMLIFrameElement, HTMLUnknownElement,
                   HTMLMediaElement, HTMLAudioElement, HTMLVideoElement, HTMLCanvasElement, WebGLRenderingContext,
                   CanvasRenderingContext2D, CSSStyleDeclaration, Document, MimeType, MimeTypeArray, Plugin, PluginArray,
                   Navigator, Screen, Permissions, NavigatorUAData, Window, Performance, GPU, GPUAdapter, SpeechSynthesis,
                   SpeechSynthesisVoice, OffscreenCanvas, Blob, URL, Worker]) {
    delete C.prototype.constructor;
    Object.defineProperty(C.prototype, 'constructor', { value: C, writable: true, configurable: true, enumerable: false });
  }
  for (const [C, n] of [[HTMLMediaElement, 'HTMLMediaElement'], [HTMLAudioElement, 'HTMLAudioElement'],
      [HTMLVideoElement, 'HTMLVideoElement'], [CSSStyleDeclaration, 'CSSStyleDeclaration'], [WebGLShader, 'WebGLShader'],
      [ImageData, 'ImageData'], [TextMetrics, 'TextMetrics'], [OffscreenCanvas, 'OffscreenCanvas'], [GPU, 'GPU'],
      [GPUAdapter, 'GPUAdapter'], [GPUAdapterInfo, 'GPUAdapterInfo'], [SpeechSynthesis, 'SpeechSynthesis'],
      [SpeechSynthesisVoice, 'SpeechSynthesisVoice'], [Blob, 'Blob'], [URL, 'URL'], [Worker, 'Worker']]) tag(C, n);
  // ── цель виджета для проверки поведения (behavior) ───────────────────────
  // Коллектор ищет активацию так: frameElement.getRootNode().querySelector(".captcha-trigger").
  // Отдаём настоящий элемент с заданным прямоугольником; снаружи шлём на него синтетические
  // «живые» события указателя (их isTrusted/координаты/время — поля, которые мы задаём сами).
  if (E.capTarget) {
    const box = E.capTarget;
    const trg = make('div');
    trg.setAttribute('class', 'captcha-trigger');
    def(trg, 'getBoundingClientRect', native(function getBoundingClientRect() {
      return { x: box.left, y: box.top, left: box.left, top: box.top, width: box.width, height: box.height,
               right: box.left + box.width, bottom: box.top + box.height };
    }));
    body.appendChild(trg);
    const root = { nodeType: 11, host: trg,
      querySelector: native(function querySelector(sel) { return sel === '.captcha-trigger' ? trg : null; }),
      querySelectorAll: native(function querySelectorAll() { return []; }) };
    const frameEl = make('iframe');
    def(frameEl, 'getRootNode', native(function getRootNode() { return root; }));
    def(G, 'frameElement', frameEl);
    def(G, '__capTarget', trg);   // чтобы инъекция снаружи достала ту же цель, что видит коллектор
  }

  // событие load от «браузера» — доверенное (isTrusted: true)
  return function fireLoad() {
    const ev = new Event('load');
    TRUSTED.add(ev);
    if (typeof G.onload === 'function') G.onload(ev);
  };
  void illegal;
})`;

// ── помощники снаружи контекста: PNG, хэш, uuid, Worker ─────────────────────
const CRC_TABLE = (() => { const t = new Int32Array(256);
  for (let n = 0; n < 256; n++) { let c = n; for (let k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1; t[n] = c; }
  return t; })();
function crc32(buf) { let c = -1; for (let i = 0; i < buf.length; i++) c = CRC_TABLE[(c ^ buf[i]) & 255] ^ (c >>> 8); return (c ^ -1) >>> 0; }
function pngChunk(type, data) {
  const len = Buffer.alloc(4); len.writeUInt32BE(data.length);
  const td = Buffer.concat([Buffer.from(type, 'latin1'), data]);
  const crc = Buffer.alloc(4); crc.writeUInt32BE(crc32(td));
  return Buffer.concat([len, td, crc]);
}
/** RGBA -> PNG base64 (фильтр Sub по строкам + zlib, как у Skia). */
function png(w, h, rgba) {
  const stride = w * 4, raw = Buffer.alloc((stride + 1) * h);
  for (let y = 0; y < h; y++) {
    raw[y * (stride + 1)] = 1;
    for (let x = 0; x < stride; x++) {
      const cur = rgba[y * stride + x], left = x >= 4 ? rgba[y * stride + x - 4] : 0;
      raw[y * (stride + 1) + 1 + x] = (cur - left) & 255;
    }
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(w, 0); ihdr.writeUInt32BE(h, 4); ihdr[8] = 8; ihdr[9] = 6;
  return Buffer.concat([Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), pngChunk('IHDR', ihdr),
    pngChunk('IDAT', zlib.deflateSync(raw, { level: 6 })), pngChunk('IEND', Buffer.alloc(0))]).toString('base64');
}

function makeHost(E, timeoutMs) {
  return {
    png,
    TextEncoder, TextDecoder,   // из Node: в vm-контексте их нет
    structuredClone: (v) => structuredClone(v),
    hash: (str) => crypto.createHash('sha256').update(String(str)).digest().readUInt32BE(0),
    uuid: () => crypto.randomUUID(),
    randomBytes: (n) => crypto.randomBytes(n),   // window.crypto.getRandomValues: тот же CSPRNG, что в браузере
    digest: (algo, buf) => crypto.createHash(algo).update(Buffer.from(buf)).digest(),
    // blob-воркер: свой глобальный объект как у WorkerGlobalScope (navigator без userAgentData — так в
    // sandbox-iframe с opaque origin), тот же Intl (часовой пояс) и та же видеокарта через OffscreenCanvas
    runWorker: (src) => {
      let out;
      const wctx = vm.createContext({}, { name: 'worker', codeGeneration: { strings: false, wasm: false } });
      wctx.navigator = { userAgent: E.userAgent, platform: E.platform, language: E.language, languages: E.languages.slice(),
                         hardwareConcurrency: E.hardwareConcurrency, deviceMemory: E.deviceMemory, onLine: true,
                         appVersion: E.userAgent.replace(/^Mozilla\//, ''), vendor: 'Google Inc.' };
      const gl = {
        getExtension: (n) => n === 'WEBGL_debug_renderer_info' ? { UNMASKED_VENDOR_WEBGL: 0x9245, UNMASKED_RENDERER_WEBGL: 0x9246 }
          : n === 'WEBGL_lose_context' ? { loseContext() {}, restoreContext() {} } : null,
        getParameter: (p) => p === 0x9246 ? E.webglRenderer : p === 0x9245 ? E.webglVendor : null,
      };
      wctx.OffscreenCanvas = class OffscreenCanvas { getContext(k) { return /webgl/.test(String(k)) ? gl : null; } };
      wctx.postMessage = (m) => { out = JSON.stringify(m); };
      wctx.self = wctx;
      vm.runInContext(String(src), wctx, { filename: 'blob:null', timeout: Math.min(timeoutMs, 3000) });
      return out;
    },
  };
}

// JS, который снаружи «проигрывает» человека на цели виджета: ведёт курсор изогнутой кривой с
// переменной скоростью и дрожанием, делает живое нажатие, затем шлёт окну cap:finalize. Коллектор
// записывает эти события (их isTrusted/координаты/время — поля, которые мы задаём) в трассу поведения.
function behaviorInjection(nonce) {
  return `(function(){
  var W=window, P=parent, trg=W.__capTarget;
  if(!trg){ W.dispatchEvent({type:"message",source:P,data:{type:"cap:finalize",nonce:${JSON.stringify(nonce)}}}); return; }
  function rnd(a,b){return a+Math.random()*(b-a);}
  function bz(p0,p1,p2,p3,t){var u=1-t;return [u*u*u*p0[0]+3*u*u*t*p1[0]+3*u*t*t*p2[0]+t*t*t*p3[0],u*u*u*p0[1]+3*u*u*t*p1[1]+3*u*t*t*p2[1]+t*t*t*p3[1]];}
  function ev(type,ts,extra){var e={type:type,isTrusted:true,timeStamp:ts,_ts:ts,composedPath:function(){return [];},getCoalescedEvents:function(){return [this];}};if(extra)for(var k in extra)e[k]=extra[k];return e;}
  var b=trg.getBoundingClientRect();
  var tx=b.left+b.width*rnd(0.2,0.45), ty=b.top+b.height*rnd(0.35,0.6);   // не в центр
  var x0=rnd(60,Math.max(80,b.left-40)), y0=rnd(40,Math.max(60,b.top-40));
  var c1=[x0+(tx-x0)*0.3+rnd(-70,70), y0+(ty-y0)*0.3+rnd(-70,70)];
  var c2=[x0+(tx-x0)*0.7+rnd(-70,70), y0+(ty-y0)*0.7+rnd(-70,70)];
  var steps=24+(Math.random()*10|0);
  var t=performance.now()+rnd(120,260), lastXY=[x0,y0];
  for(var i=1;i<=steps;i++){
    var tt=i/steps; tt=tt*tt*(3-2*tt);
    var pt=bz([x0,y0],c1,c2,[tx,ty],tt);
    var x=pt[0]+rnd(-1.5,1.5), y=pt[1]+rnd(-1.5,1.5);
    t+=rnd(7,18); lastXY=[x,y];
    W.dispatchEvent(ev("pointermove",t,{clientX:x,clientY:y,screenX:x+rnd(4,12),screenY:y+rnd(64,90),pointerType:"mouse",pointerId:1,button:-1,buttons:0,pressure:0,width:1,height:1}));
  }
  var ax=tx+rnd(-1,1), ay=ty+rnd(-1,1);
  t+=rnd(70,150);
  var down=ev("pointerdown",t,{clientX:ax,clientY:ay,screenX:ax+8,screenY:ay+74,pointerType:"mouse",pointerId:1,button:0,buttons:1,pressure:0.5,width:1,height:1});
  W.dispatchEvent(down); trg.dispatchEvent(down);
  var up=t+rnd(55,115);
  var pu=ev("pointerup",up,{clientX:ax,clientY:ay,screenX:ax+8,screenY:ay+74,pointerType:"mouse",pointerId:1,button:0,buttons:0,pressure:0,width:1,height:1});
  trg.dispatchEvent(pu);
  var ck=ev("click",up+rnd(0.2,2),{clientX:ax,clientY:ay,screenX:ax+8,screenY:ay+74,button:0,detail:1});
  trg.dispatchEvent(ck);
  W.dispatchEvent({type:"message",source:P,data:{type:"cap:finalize",nonce:${JSON.stringify(nonce)}}});
})()`;
}

/** Исполнить instrumentation-скрипт и вернуть {result} | {blocked} | {timeout}.
 *  При behavior=true скрипт отдаёт ранний результат и ждёт cap:finalize: мы доигрываем человека
 *  на цели виджета и шлём finalize, чтобы коллектор отдал трассу поведения. */
function runInstrumentation(code, envOverrides = {}, timeoutMs = 20000, { behavior = false } = {}) {
  const DBG = !!process.env.CAP_DEBUG;
  const E = { ...DEFAULT_ENV, ...envOverrides };
  if (behavior && !E.capTarget) {   // куда «нажимать»: виджет примерно по центру окна
    const iw = E.inner[0], ih = E.inner[1];
    E.capTarget = { left: Math.round(iw * 0.4), top: Math.round(ih * 0.42), width: 260, height: 64 };
  }
  return new Promise((resolve) => {
    let done = false, nonce = null, finalized = false;
    const pending = new Set();
    const finish = (r) => {
      if (done) return;
      done = true;
      clearTimeout(guard);
      for (const t of pending) clearTimeout(t);
      resolve(r);
    };
    const guard = setTimeout(() => finish({ timeout: true }), timeoutMs);

    // Доиграть человека и отправить finalize — в макрозадаче, когда коллектор уже ждёт cap:finalize
    const drive = () => {
      if (finalized) return;
      finalized = true;
      const t = setTimeout(() => {
        pending.delete(t);
        if (done) return;
        try {
          vm.runInContext(behavior ? behaviorInjection(nonce)
            : 'window.dispatchEvent({type:"message",source:parent,data:{type:"cap:finalize",nonce:' + JSON.stringify(nonce) + '}})',
            ctx, { filename: 'about:srcdoc' });
        } catch (e) { finish({ timeout: true, error: String(e) }); }
      }, 0);
      pending.add(t);
    };

    const sink = (json) => {
      let msg;
      try { msg = JSON.parse(json); } catch { return; }
      if (DBG) process.stderr.write('[cap:sink] ' + String(json).slice(0, 400) + '\n');
      if (msg && msg.type === 'cap:ready') { nonce = msg.nonce; return; }
      if (!msg || msg.type !== 'cap:instr') {
        if (msg && msg.type === 'cap:error') finish({ timeout: true, reason: String(msg.reason || 'cap:error').slice(0, 80) });
        return;
      }
      if (msg.early) { if (msg.nonce) nonce = msg.nonce; return drive(); }   // ждём финальный результат
      if (msg.blocked) return finish({ blocked: true });
      if (!msg.result) return finish({ timeout: true });
      finish({ result: { ...msg.result, vp: [E.inner[0], E.inner[1]] } });
    };
    const timers = {
      setTimeout: (fn, ms, ...a) => { const t = setTimeout(() => { pending.delete(t); if (!done) fn(...a); }, ms); pending.add(t); return pending.size; },
      clearTimeout: () => {},
      setInterval: () => 0,
      clearInterval: () => {},
      atob: (s) => Buffer.from(s, 'base64').toString('latin1'),
      btoa: (s) => Buffer.from(s, 'latin1').toString('base64'),
      now: () => performance.now(),
    };

    const ctx = vm.createContext({}, { name: 'about:srcdoc', codeGeneration: { strings: true, wasm: false } });
    const opts = { filename: 'about:srcdoc', timeout: timeoutMs };
    const fonts = E.fontWidths || FONT_WIDTHS;
    const defaultFont = fonts._default !== undefined ? fonts._default : DEFAULT_FONT_WIDTH;
    const fireLoad = vm.runInContext(PRELUDE, ctx, { filename: 'about:blank' })(
      E, sink, timers, fonts, defaultFont, makeHost(E, timeoutMs));
    try {
      vm.runInContext(code, ctx, opts);
      // onload — из микрозадачи контекста: в стеке не будет кадров Node (vm, timers)
      vm.runInContext('Promise.resolve()', ctx, opts).then(fireLoad);
    } catch (e) {
      finish({ timeout: true, error: String(e) });
    }
  });
}

module.exports = { runInstrumentation, DEFAULT_ENV };
