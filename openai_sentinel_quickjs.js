const SDK_GLOBAL_RE = /\bvar\s+SentinelSDK\s*=/;
const INSTANCE_RE = /\bvar\s+([A-Za-z_$][\w$]*)\s*=\s*new\s+([A-Za-z_$][\w$]*)\s*;/g;
const TURNSTILE_RE = /\.dx\s*\?\s*await\s+([A-Za-z_$][\w$]*)\s*\(/;
const SO_SNAP_RE = /snapshot_dx\)return null;try\{return await\s+([A-Za-z_$][\w$]*)\(/;
const SO_COLLECT_RE = /sessionObserverCollectorActive=!0,void\s+([A-Za-z_$][\w$]*)\(/;
const BIND_PROOF_RE = /\b([A-Za-z_$][\w$]*)\((?:[^(){};]|\(\d+\)){0,120}cachedProof\b(?:[^(){};]|\(\d+\)){0,80}\)/g;
const BIND_CHATREQ_RE = /\b([A-Za-z_$][\w$]*)\((?:[^(){};]|\(\d+\)){0,120}cachedChatReq\b(?:[^(){};]|\(\d+\)){0,80}\)/g;
const EXPORT_TOKEN_RE = /(([A-Za-z_$][\w$]*)\.token\s*=\s*[A-Za-z_$][\w$]*)\s*,\s*\2\s*\}\s*\(\s*\{\s*\}\s*\)/;
const EXPORT_RETURN_RE = /(return\s+([A-Za-z_$][\w$]*)\s*;?\s*\}\s*\)?\s*\(\s*\{\s*\}\s*\))/;

const BUILTIN_CTORS = new Set([
  "Map", "Set", "WeakMap", "WeakSet", "Date", "Error", "TypeError", "RangeError",
  "SyntaxError", "ReferenceError", "RegExp", "Promise", "Array", "Object", "Function",
  "URL", "URLSearchParams", "Headers", "Request", "Response", "TextEncoder", "TextDecoder",
  "Uint8Array", "Int8Array", "Uint16Array", "Uint32Array", "Int32Array", "Float32Array",
  "Float64Array", "ArrayBuffer", "DataView", "Blob", "File", "FormData", "AbortController",
  "MessageChannel", "BroadcastChannel", "Event", "CustomEvent", "Proxy", "Number", "String", "Boolean",
]);

const JS_KEYWORDS = new Set([
  "if", "for", "while", "switch", "catch", "function", "return", "await", "typeof", "void", "new", "delete", "throw",
]);

function _firstIdentMatch(src, regex) {
  regex.lastIndex = 0;
  let m;
  while ((m = regex.exec(src)) !== null) {
    const name = m[1];
    if (name && !JS_KEYWORDS.has(name)) return name;
  }
  return null;
}

function discoverSdkSymbols(sdkSource) {
  const src = String(sdkSource || "");
  const turnstileMatch = src.match(TURNSTILE_RE);
  const soSnapMatch = src.match(SO_SNAP_RE);
  const soCollectMatch = src.match(SO_COLLECT_RE);
  const bindProof = _firstIdentMatch(src, BIND_PROOF_RE) || _firstIdentMatch(src, BIND_CHATREQ_RE);
  return {
    turnstile: turnstileMatch ? turnstileMatch[1] : null,
    soSnap: soSnapMatch ? soSnapMatch[1] : null,
    soCollect: soCollectMatch ? soCollectMatch[1] : null,
    bindProof: bindProof || null,
  };
}

function patchSdkSource(sdkSource) {
  let sdk = String(sdkSource || "");
  const symbols = discoverSdkSymbols(sdk);

  sdk = sdk.replace(SDK_GLOBAL_RE, "globalThis.SentinelSDK=");

  INSTANCE_RE.lastIndex = 0;
  sdk = sdk.replace(INSTANCE_RE, (full, varName, ctorName) => {
    if (BUILTIN_CTORS.has(ctorName)) return full;
    return `${full}if(!globalThis.__debugP||(${varName}&&typeof ${varName}.getRequirementsToken==="function"))globalThis.__debugP=${varName};`;
  });

  const debugEntries = [];
  if (symbols.turnstile) debugEntries.push(["__debug_n", symbols.turnstile]);
  if (symbols.soSnap) debugEntries.push(["__debug_soSnap", symbols.soSnap]);
  if (symbols.soCollect) debugEntries.push(["__debug_soCollect", symbols.soCollect]);
  if (symbols.bindProof) debugEntries.push(["__debug_bindProof", symbols.bindProof]);

  if (debugEntries.length > 0) {
    if (EXPORT_TOKEN_RE.test(sdk)) {
      sdk = sdk.replace(EXPORT_TOKEN_RE, (_full, tokenAssign, expVar) => {
        const extra = debugEntries.map(([prop, sym]) => `,${expVar}.${prop}=${sym}`).join("");
        return `${tokenAssign}${extra},${expVar}}({})`;
      });
    } else if (EXPORT_RETURN_RE.test(sdk)) {
      sdk = sdk.replace(EXPORT_RETURN_RE, (full, _retBlock, expVar) => {
        const extra = debugEntries.map(([prop, sym]) => `${expVar}.${prop}=${sym};`).join("");
        return `${extra}${full}`;
      });
    }
  }

  return { source: sdk, symbols };
}

function bytesToBase64(bytes) {
  const chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  let out = "";
  let i = 0;
  while (i < bytes.length) {
    const b0 = bytes[i++] || 0;
    const b1 = bytes[i++] || 0;
    const b2 = bytes[i++] || 0;
    const n = (b0 << 16) | (b1 << 8) | b2;
    out += chars[(n >> 18) & 63];
    out += chars[(n >> 12) & 63];
    out += i - 2 < bytes.length ? chars[(n >> 6) & 63] : "=";
    out += i - 1 < bytes.length ? chars[n & 63] : "=";
  }
  return out;
}

function base64ToBytes(base64) {
  const chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  const clean = String(base64 || "").replace(/[^A-Za-z0-9+/=]/g, "");
  const bytes = [];
  for (let i = 0; i < clean.length; i += 4) {
    const c0 = chars.indexOf(clean[i]);
    const c1 = chars.indexOf(clean[i + 1]);
    const c2 = chars.indexOf(clean[i + 2]);
    const c3 = chars.indexOf(clean[i + 3]);
    const n = ((c0 & 63) << 18) | ((c1 & 63) << 12) | (((c2 < 0 ? 0 : c2) & 63) << 6) | ((c3 < 0 ? 0 : c3) & 63);
    bytes.push((n >> 16) & 255);
    if (clean[i + 2] !== "=") bytes.push((n >> 8) & 255);
    if (clean[i + 3] !== "=") bytes.push(n & 255);
  }
  return bytes;
}

function createStorage() {
  const map = new Map();
  return {
    get length() {
      return map.size;
    },
    clear() {
      map.clear();
    },
    getItem(key) {
      return map.has(String(key)) ? map.get(String(key)) : null;
    },
    setItem(key, value) {
      map.set(String(key), String(value));
    },
    removeItem(key) {
      map.delete(String(key));
    },
  };
}

function createElement(tagName) {
  const tag = String(tagName || "div").toLowerCase();
  return {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    nodeName: tag.toUpperCase(),
    style: {},
    children: [],
    src: "",
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    removeChild(child) {
      this.children = this.children.filter((x) => x !== child);
      return child;
    },
    setAttribute() {},
    getAttribute() {
      return null;
    },
    addEventListener() {},
    removeEventListener() {},
    getBoundingClientRect() {
      return { x: 0, y: 0, width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0 };
    },
  };
}

function parsePageUrl(rawUrl) {
  const fallback = "https://chatgpt.com/";
  const raw = String(rawUrl || "").trim() || fallback;
  const href = /^https?:\/\//i.test(raw) ? raw : `${fallback.replace(/\/$/, "")}/${raw.replace(/^\//, "")}`;
  const m = href.match(/^(https?:)\/\/([^\/?#]+)(\/[^?#]*)?(\?[^#]*)?(#.*)?$/i);
  const protocol = m ? m[1] : "https:";
  const host = m ? m[2] : "chatgpt.com";
  const hostname = host.replace(/:\d+$/, "");
  const pathname = m && m[3] ? m[3] : "/";
  const search = m && m[4] ? m[4] : "";
  const hash = m && m[5] ? m[5] : "";
  const origin = `${protocol}//${host}`;
  return { href, origin, protocol, host, hostname, pathname, search, hash };
}

function defineGlobal(name, value) {
  const desc = Object.getOwnPropertyDescriptor(globalThis, name);
  if (desc && !desc.configurable) {
    if (desc.writable || desc.set) {
      globalThis[name] = value;
    }
    return;
  }
  Object.defineProperty(globalThis, name, {
    value,
    configurable: true,
    writable: true,
    enumerable: true,
  });
}

function installRuntime(payload) {
  globalThis.__debugP = undefined;
  globalThis.SentinelSDK = undefined;

  const pageUrl = parsePageUrl(payload.page_url || "https://chatgpt.com/");
  const sentinelVersion = String(payload.sentinel_version || "").trim() || "20260810913b";

  const screen = {
    width: Number(payload.screen_width || 1366),
    height: Number(payload.screen_height || 768),
    availWidth: Number(payload.screen_width || 1366),
    availHeight: Number(payload.screen_height || 768),
    colorDepth: 24,
    pixelDepth: 24,
  };
  const scripts = [];
  const documentElement = createElement("html");
  documentElement.clientWidth = screen.width;
  documentElement.clientHeight = screen.height;
  const document = {
    readyState: "complete",
    hidden: false,
    visibilityState: "visible",
    referrer: pageUrl.href,
    URL: pageUrl.href,
    cookie: `oai-did=${encodeURIComponent(payload.device_id || "")}`,
    scripts,
    currentScript: { src: `https://sentinel.openai.com/sentinel/${sentinelVersion}/sdk.js`, getAttribute() { return null; } },
    documentElement,
    body: createElement("body"),
    head: createElement("head"),
    createElement(tag) {
      const el = createElement(tag);
      if (String(tag).toLowerCase() === "script") scripts.push(el);
      return el;
    },
    createElementNS(_ns, tag) {
      return this.createElement(tag);
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    getElementById() {
      return null;
    },
    getElementsByTagName() {
      return [];
    },
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {
      return true;
    },
  };

  const performance = {
    now: () => Number(payload.performance_now || 12345.67),
    timeOrigin: Number(payload.time_origin || 1710000000000),
    memory: { jsHeapSizeLimit: Number(payload.js_heap_size_limit || 4294967296) },
  };

  class TextEncoderPoly {
    encode(text) {
      const str = String(text || "");
      const out = new Uint8Array(str.length);
      for (let i = 0; i < str.length; i += 1) out[i] = str.charCodeAt(i) & 255;
      return out;
    }
  }

  class TextDecoderPoly {
    decode(input) {
      if (!input) return "";
      let out = "";
      for (let i = 0; i < input.length; i += 1) {
        out += String.fromCharCode(input[i]);
      }
      return out;
    }
  }

  class URLSearchParamsPoly {
    constructor(search) {
      this._pairs = [];
      const s = String(search || "").replace(/^\?/, "");
      if (!s) return;
      const parts = s.split("&");
      for (const p of parts) {
        if (!p) continue;
        const i = p.indexOf("=");
        if (i < 0) {
          this._pairs.push([decodeURIComponent(p), ""]);
        } else {
          this._pairs.push([
            decodeURIComponent(p.slice(0, i)),
            decodeURIComponent(p.slice(i + 1)),
          ]);
        }
      }
    }
    keys() {
      return this._pairs.map((x) => x[0])[Symbol.iterator]();
    }
  }

  class URLPoly {
    constructor(input, base) {
      const raw = String(input || "");
      if (/^https?:\/\//i.test(raw)) {
        this.href = raw;
      } else {
        const b = String(base || pageUrl.href).replace(/\/$/, "");
        this.href = `${b}/${raw.replace(/^\//, "")}`;
      }
      const m = this.href.match(/^(https?:)\/\/([^\/?#]+)(\/[^?#]*)?(\?[^#]*)?(#.*)?$/i);
      this.protocol = m ? m[1] : pageUrl.protocol;
      this.host = m ? m[2] : pageUrl.host;
      this.hostname = this.host.replace(/:\d+$/, "");
      this.pathname = m && m[3] ? m[3] : "/";
      this.search = m && m[4] ? m[4] : "";
      this.hash = m && m[5] ? m[5] : "";
      this.origin = `${this.protocol}//${this.host}`;
    }
    toString() {
      return this.href;
    }
  }

  const navLanguage = String(payload.language || "en-US").trim() || "en-US";
  const defaultLanguages = (() => {
    const out = [navLanguage];
    const base = navLanguage.split("-")[0];
    if (base && base !== navLanguage) out.push(base);
    return out;
  })();
  const navLanguages = Array.isArray(payload.languages)
    ? payload.languages.map((x) => String(x || "").trim()).filter(Boolean)
    : [];

  defineGlobal("window", globalThis);
  defineGlobal("self", globalThis);
  defineGlobal("top", globalThis);
  defineGlobal("parent", globalThis);
  defineGlobal("document", document);
  const navigatorProto = {
    userAgent: String(payload.user_agent || "Mozilla/5.0"),
    language: navLanguage,
    languages: navLanguages.length > 0 ? navLanguages : defaultLanguages,
    hardwareConcurrency: Number(payload.hardware_concurrency || 12),
    platform: String(payload.platform || "Win32"),
    vendor: "Google Inc.",
    webdriver: false,
  };
  defineGlobal("navigator", Object.create(navigatorProto));
  defineGlobal("location", {
    href: pageUrl.href,
    origin: pageUrl.origin,
    protocol: pageUrl.protocol,
    host: pageUrl.host,
    hostname: pageUrl.hostname,
    pathname: pageUrl.pathname,
    search: pageUrl.search,
    hash: pageUrl.hash,
  });
  defineGlobal("screen", screen);
  defineGlobal("performance", performance);
  defineGlobal("localStorage", createStorage());
  defineGlobal("sessionStorage", createStorage());
  globalThis.__sentinel_init_pending = [];
  globalThis.__sentinel_token_pending = [];

  if (typeof globalThis.__real_fetch === "function" && typeof globalThis.__real_setTimeout === "function") {
    defineGlobal("setTimeout", globalThis.__real_setTimeout);
    defineGlobal("clearTimeout", typeof globalThis.__real_clearTimeout === "function" ? globalThis.__real_clearTimeout : () => {});
  } else {
    defineGlobal("setTimeout", (cb) => {
      if (typeof cb === "function") cb();
      return 1;
    });
    defineGlobal("clearTimeout", () => {});
  }
  defineGlobal("setInterval", () => 1);
  defineGlobal("clearInterval", () => {});
  defineGlobal("requestIdleCallback", (cb) => {
    if (typeof cb === "function") cb({ didTimeout: false, timeRemaining: () => 50 });
    return 1;
  });
  defineGlobal("cancelIdleCallback", () => {});
  defineGlobal("addEventListener", () => {});
  defineGlobal("removeEventListener", () => {});
  defineGlobal("dispatchEvent", () => true);
  defineGlobal("postMessage", () => {});

  defineGlobal("atob", (input) => String.fromCharCode(...base64ToBytes(input)));
  defineGlobal("btoa", (input) => {
    const str = String(input || "");
    const bytes = [];
    for (let i = 0; i < str.length; i += 1) bytes.push(str.charCodeAt(i) & 255);
    return bytesToBase64(bytes);
  });
  if (!globalThis.TextEncoder) defineGlobal("TextEncoder", TextEncoderPoly);
  if (!globalThis.TextDecoder) defineGlobal("TextDecoder", TextDecoderPoly);
  if (!globalThis.URL) defineGlobal("URL", URLPoly);
  if (!globalThis.URLSearchParams) defineGlobal("URLSearchParams", URLSearchParamsPoly);
  if (!globalThis.Event) {
    defineGlobal("Event", class Event {
      constructor(type) {
        this.type = type;
      }
    });
  }
  if (!globalThis.CustomEvent) {
    defineGlobal("CustomEvent", class CustomEvent extends globalThis.Event {
      constructor(type, init) {
        super(type);
        this.detail = init && Object.prototype.hasOwnProperty.call(init, "detail") ? init.detail : null;
      }
    });
  }
  if (!globalThis.MessageChannel) {
    defineGlobal("MessageChannel", class MessageChannel {
      constructor() {
        this.port1 = { postMessage() {}, addEventListener() {}, removeEventListener() {}, start() {}, close() {} };
        this.port2 = { postMessage() {}, addEventListener() {}, removeEventListener() {}, start() {}, close() {} };
      }
    });
  }
  if (!globalThis.matchMedia) {
    defineGlobal("matchMedia", (query) => ({
      media: String(query || ""),
      matches: false,
      onchange: null,
      addListener() {},
      removeListener() {},
      addEventListener() {},
      removeEventListener() {},
      dispatchEvent() {
        return false;
      },
    }));
  }
  if (!globalThis.getComputedStyle) {
    defineGlobal("getComputedStyle", () => ({
      getPropertyValue() {
        return "";
      },
    }));
  }
  if (!globalThis.history) {
    defineGlobal("history", { length: 1, state: null, back() {}, forward() {}, go() {}, pushState() {}, replaceState() {} });
  }
  if (!globalThis.chrome) {
    defineGlobal("chrome", { runtime: {}, app: {} });
  }
  if (!globalThis.CSS) {
    defineGlobal("CSS", { supports() { return true; } });
  }
  if (!globalThis.indexedDB) {
    defineGlobal("indexedDB", {
      open() {
        return { onerror: null, onsuccess: null, onupgradeneeded: null, result: {}, error: null };
      },
      deleteDatabase() {
        return {};
      },
    });
  }
  if (typeof globalThis.__real_fetch === "function") {
    // Network-capable actions (init/observer/token) get a real fetch; the rest keep the throw-mock.
    defineGlobal("fetch", globalThis.__real_fetch);
  } else {
    defineGlobal("fetch", async () => {
      throw new Error("fetch should not be called");
    });
  }

  const nativeCrypto = globalThis.crypto;
  const randomFill = (arr) => {
    for (let i = 0; i < arr.length; i += 1) {
      arr[i] = Math.floor(Math.random() * 256);
    }
    return arr;
  };
  defineGlobal("crypto", {
    randomUUID: nativeCrypto && typeof nativeCrypto.randomUUID === "function"
      ? nativeCrypto.randomUUID.bind(nativeCrypto)
      : undefined,
    getRandomValues: nativeCrypto && typeof nativeCrypto.getRandomValues === "function"
      ? nativeCrypto.getRandomValues.bind(nativeCrypto)
      : randomFill,
    subtle: nativeCrypto && nativeCrypto.subtle ? nativeCrypto.subtle : undefined,
  });
}

function loadPatchedSdk(sdkSource) {
  const { source } = patchSdkSource(sdkSource);
  eval(source);
}

async function run(payload, sdkSource) {
  installRuntime(payload);
  loadPatchedSdk(sdkSource);

  if (payload.action === "requirements") {
    const requestP = await globalThis.__debugP.getRequirementsToken();
    return { request_p: requestP };
  }

  if (payload.action === "solve") {
    const challenge = payload.challenge || {};
    const requestP = String(payload.request_p || "").trim();
    if (!requestP) throw new Error("missing request_p");
    const finalP = await globalThis.__debugP.getEnforcementToken(challenge);
    if (globalThis.SentinelSDK && typeof globalThis.SentinelSDK.__debug_bindProof === "function") {
      globalThis.SentinelSDK.__debug_bindProof(challenge, requestP);
    }
    const dx = challenge && challenge.turnstile ? challenge.turnstile.dx : null;
    const tValue =
      dx && globalThis.SentinelSDK && typeof globalThis.SentinelSDK.__debug_n === "function"
        ? await globalThis.SentinelSDK.__debug_n(challenge, dx)
        : null;
    const result = { final_p: finalP, t: tValue };
    if (payload.include_so_token) {
      let soVal = null;
      try {
        const soCfg =
          (challenge && typeof challenge.session_observer === "object" && challenge.session_observer) ||
          (challenge && typeof challenge.so === "object" && challenge.so) ||
          null;
        const snapDx = (soCfg && soCfg.snapshot_dx) || (challenge && challenge.snapshot_dx) || null;
        if (globalThis.SentinelSDK && typeof globalThis.SentinelSDK.__debug_soCollect === "function") {
          try {
            globalThis.SentinelSDK.__debug_soCollect(challenge, soCfg || challenge);
          } catch (_collectErr) {
            // collector hook is best-effort
          }
        }
        if (snapDx && globalThis.SentinelSDK && typeof globalThis.SentinelSDK.__debug_soSnap === "function") {
          try {
            soVal = await globalThis.SentinelSDK.__debug_soSnap(challenge, snapDx);
          } catch (_snapErr) {
            soVal = null;
          }
          if (!soVal) {
            try {
              soVal = await globalThis.SentinelSDK.__debug_soSnap(snapDx);
            } catch (_snapErr2) {
              soVal = null;
            }
          }
        } else if (globalThis.__debugP && typeof globalThis.__debugP.getSessionObserverToken === "function") {
          soVal = await globalThis.__debugP.getSessionObserverToken(challenge);
        }
      } catch (_soErr) {
        soVal = null;
      }
      if (soVal) {
        result.so_token = soVal;
      }
    }
    return result;
  }

  if (payload.action === "observer" || payload.action === "token") {
    const flow = String(payload.flow || "").trim();
    if (!flow) throw new Error("missing flow");
    if (globalThis.SentinelSDK && typeof globalThis.SentinelSDK.init === "function") {
      try {
        await globalThis.SentinelSDK.init(flow);
      } catch (e) {
        // init may fail if already initialized or unavailable; continue
      }
    }
    if (payload.action === "observer") {
      const soToken = await globalThis.SentinelSDK.sessionObserverToken(flow);
      if (!soToken) throw new Error("sessionObserverToken returned empty");
      return { so_token: soToken };
    }
    const token = await globalThis.SentinelSDK.token(flow);
    if (!token) throw new Error("token returned empty");
    return { token: token };
  }

  throw new Error(`unsupported action: ${payload.action}`);
}

globalThis.__discoverSdkSymbols = discoverSdkSymbols;
globalThis.__patchSdkSource = patchSdkSource;

if (!globalThis.__skip_autorun) {
  (async () => {
    try {
      const payload = JSON.parse(String(globalThis.__payload_json || "{}"));
      const sdkSource = String(globalThis.__sdk_source || "");
      const result = await run(payload, sdkSource);
      globalThis.__vm_output_json = JSON.stringify(result);
    } catch (error) {
      const detail = {
        name: error && error.name ? String(error.name) : "Error",
        message: error && error.message ? String(error.message) : String(error),
        stack: error && error.stack ? String(error.stack) : String(error),
      };
      const message = `${detail.name}: ${detail.message}\n${detail.stack}`;
      globalThis.__vm_error = message;
    } finally {
      globalThis.__vm_done = true;
    }
  })();
}
