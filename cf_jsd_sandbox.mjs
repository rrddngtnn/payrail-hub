import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const EXECUTION_TIMEOUT_MS = 5000;
const DRAIN_TIMEOUT_MS = 250;

function normalizeHeaders(raw) {
  const out = {};
  if (!raw) return out;
  if (typeof raw.forEach === "function" && typeof raw.get === "function") {
    raw.forEach((value, key) => {
      out[String(key)] = String(value);
    });
    return out;
  }
  if (Array.isArray(raw)) {
    for (const pair of raw) {
      if (Array.isArray(pair) && pair.length >= 2) {
        out[String(pair[0])] = String(pair[1]);
      }
    }
    return out;
  }
  if (typeof raw === "object") {
    for (const [key, value] of Object.entries(raw)) {
      if (value !== undefined && value !== null) {
        out[String(key)] = String(value);
      }
    }
  }
  return out;
}

function normalizeBody(body) {
  if (body === undefined || body === null) return null;
  if (typeof body === "string") return body;
  if (body instanceof Uint8Array) {
    return new TextDecoder().decode(body);
  }
  if (ArrayBuffer.isView(body)) {
    return new TextDecoder().decode(
      new Uint8Array(body.buffer, body.byteOffset, body.byteLength),
    );
  }
  if (body instanceof ArrayBuffer) {
    return new TextDecoder().decode(new Uint8Array(body));
  }
  if (typeof body === "object") {
    try {
      return JSON.stringify(body);
    } catch {
      return String(body);
    }
  }
  return String(body);
}

function buildContext(arg1, arg2, captured, activeTimers) {
  const recordRequest = (method, url, headers, body) => {
    captured.push({
      m: String(method || "GET").toUpperCase(),
      u: String(url || ""),
      h: normalizeHeaders(headers),
      b: normalizeBody(body),
      at: Date.now(),
    });
  };

  const trackTimeout = (fn, delay = 0, ...args) => {
    const ms = Math.max(0, Math.min(Number(delay) || 0, EXECUTION_TIMEOUT_MS));
    const handle = setTimeout(() => {
      activeTimers.delete(handle);
      if (typeof fn === "function") {
        fn(...args);
      }
    }, ms);
    activeTimers.add(handle);
    return handle;
  };

  const clearTrackedTimeout = (handle) => {
    activeTimers.delete(handle);
    clearTimeout(handle);
  };

  const trackInterval = (fn, delay = 0, ...args) => {
    const ms = Math.max(10, Math.min(Number(delay) || 10, EXECUTION_TIMEOUT_MS));
    let runs = 0;
    const handle = setInterval(() => {
      runs += 1;
      if (typeof fn === "function") {
        fn(...args);
      }
      if (runs >= 5) {
        activeTimers.delete(handle);
        clearInterval(handle);
      }
    }, ms);
    activeTimers.add(handle);
    return handle;
  };

  const clearTrackedInterval = (handle) => {
    activeTimers.delete(handle);
    clearInterval(handle);
  };

  class MockXMLHttpRequest {
    constructor() {
      this.readyState = 0;
      this.status = 0;
      this.statusText = "";
      this.responseText = "";
      this.response = "";
      this.onreadystatechange = null;
      this.onload = null;
      this.onloadend = null;
      this.onerror = null;
      this._method = "GET";
      this._url = "";
      this._headers = {};
      this._listeners = new Map();
    }

    open(method, url) {
      this._method = String(method || "GET").toUpperCase();
      this._url = String(url || "");
      this.readyState = 1;
    }

    setRequestHeader(name, value) {
      if (name !== undefined && value !== undefined) {
        this._headers[String(name)] = String(value);
      }
    }

    addEventListener(type, listener) {
      if (typeof listener !== "function") return;
      const list = this._listeners.get(type) || [];
      list.push(listener);
      this._listeners.set(type, list);
    }

    removeEventListener(type, listener) {
      const list = this._listeners.get(type);
      if (!list) return;
      this._listeners.set(
        type,
        list.filter((item) => item !== listener),
      );
    }

    getResponseHeader() {
      return null;
    }

    getAllResponseHeaders() {
      return "";
    }

    abort() {
      this.readyState = 0;
    }

    _emit(type) {
      const event = { type, target: this };
      const list = this._listeners.get(type) || [];
      for (const listener of list) {
        listener.call(this, event);
      }
    }

    send(body = null) {
      recordRequest(this._method, this._url, this._headers, body);
      this.readyState = 4;
      this.status = 200;
      this.statusText = "OK";
      this.responseText = "";
      this.response = "";
      if (typeof this.onreadystatechange === "function") {
        this.onreadystatechange({ type: "readystatechange", target: this });
      }
      this._emit("readystatechange");
      if (typeof this.onload === "function") {
        this.onload({ type: "load", target: this });
      }
      this._emit("load");
      if (typeof this.onloadend === "function") {
        this.onloadend({ type: "loadend", target: this });
      }
      this._emit("loadend");
    }
  }

  const fetchStub = async (input, init = {}) => {
    const isReqObj = input && typeof input === "object" && "url" in input;
    const url = isReqObj ? input.url : input;
    const method = init.method || (isReqObj ? input.method : "GET") || "GET";
    const headers = init.headers || (isReqObj ? input.headers : undefined);
    const body = "body" in init ? init.body : isReqObj ? input.body : null;
    recordRequest(method, url, headers, body);
    return {
      ok: true,
      status: 200,
      statusText: "OK",
      url: String(url || ""),
      headers: new Headers(),
      async text() {
        return "";
      },
      async json() {
        return {};
      },
      async arrayBuffer() {
        return new ArrayBuffer(0);
      },
      clone() {
        return this;
      },
    };
  };

  const sandboxConsole = {
    log: () => {},
    info: () => {},
    warn: () => {},
    error: () => {},
    debug: () => {},
  };

  const contextObj = {
    console: sandboxConsole,
    setTimeout: trackTimeout,
    clearTimeout: clearTrackedTimeout,
    setInterval: trackInterval,
    clearInterval: clearTrackedInterval,
    queueMicrotask,
    URL,
    URLSearchParams,
    TextEncoder,
    TextDecoder,
    Headers,
    crypto: crypto.webcrypto || crypto,
    fetch: fetchStub,
    XMLHttpRequest: MockXMLHttpRequest,
    __CAPTURE_ARGS__: { arg1, arg2 },
  };

  const context = vm.createContext(contextObj);
  context.window = context;
  context.self = context;
  context.globalThis = context;
  return context;
}

function clearAllTimers(activeTimers) {
  for (const handle of activeTimers) {
    clearTimeout(handle);
    clearInterval(handle);
  }
  activeTimers.clear();
}

async function main() {
  const scriptPath = process.argv[2];
  const arg1 = process.argv[3];
  const arg2 = process.argv[4];
  const outputPath = process.env.OUTPUT_JSON;

  if (!scriptPath || arg1 === undefined || arg2 === undefined) {
    process.stderr.write(
      "Usage: node example_vm_capture.mjs <js_file_path> <arg1> <arg2>\n",
    );
    process.exit(2);
  }

  if (!outputPath || !String(outputPath).trim()) {
    process.stderr.write("Error: OUTPUT_JSON environment variable is required.\n");
    process.exit(2);
  }

  let source;
  try {
    source = fs.readFileSync(path.resolve(scriptPath), "utf8");
  } catch (err) {
    process.stderr.write(`Error reading JS file "${scriptPath}": ${err.message}\n`);
    process.exit(1);
  }

  const captured = [];
  const activeTimers = new Set();
  const context = buildContext(String(arg1), String(arg2), captured, activeTimers);

  try {
    const script = new vm.Script(source, { filename: path.basename(scriptPath) });
    script.runInContext(context, { timeout: EXECUTION_TIMEOUT_MS });
  } catch (err) {
    clearAllTimers(activeTimers);
    process.stderr.write(`Error executing script in VM: ${err.message}\n`);
    process.exit(1);
  }

  if (activeTimers.size > 0) {
    await new Promise((resolve) => {
      let settled = false;
      const done = () => {
        if (settled) return;
        settled = true;
        clearTimeout(deadline);
        clearInterval(poll);
        resolve();
      };
      const deadline = setTimeout(done, DRAIN_TIMEOUT_MS);
      const poll = setInterval(() => {
        if (activeTimers.size === 0) {
          done();
        }
      }, 10);
    });
  }
  clearAllTimers(activeTimers);

  try {
    const resolvedOut = path.resolve(outputPath);
    fs.mkdirSync(path.dirname(resolvedOut), { recursive: true });
    fs.writeFileSync(resolvedOut, JSON.stringify(captured), "utf8");
  } catch (err) {
    process.stderr.write(`Error writing OUTPUT_JSON "${outputPath}": ${err.message}\n`);
    process.exit(1);
  }
}

main().catch((err) => {
  process.stderr.write(`Unexpected error: ${err?.message || String(err)}\n`);
  process.exit(1);
});
