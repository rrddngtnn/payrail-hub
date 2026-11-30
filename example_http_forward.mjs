import readline from "node:readline";

const SET_COOKIE_SPLIT_RE = /,\s*(?=[!#$%&'*+\-.^_`|~0-9A-Za-z]+=)/;
const MAX_AGE_ZERO_RE = /;\s*max-age\s*=\s*-?0+(?:\s*;|\s*$)/i;

const cookieJar = new Map();

function writeNdjson(payload) {
  process.stdout.write(`${JSON.stringify(payload)}\n`);
}

function jarToObject() {
  return Object.fromEntries(cookieJar.entries());
}

function normalizeHeaders(raw) {
  const out = {};
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return out;
  }
  for (const [key, value] of Object.entries(raw)) {
    if (key && value !== undefined && value !== null) {
      out[String(key)] = String(value);
    }
  }
  return out;
}

function extractSetCookieValues(headers) {
  if (!headers) return [];
  if (typeof headers.getSetCookie === "function") {
    return headers.getSetCookie().filter((v) => typeof v === "string" && v.trim());
  }
  const single = typeof headers.get === "function" ? headers.get("set-cookie") : null;
  if (!single) return [];
  return single
    .split(SET_COOKIE_SPLIT_RE)
    .map((part) => part.trim())
    .filter(Boolean);
}

function updateJarFromHeaders(headers) {
  const entries = extractSetCookieValues(headers);
  for (const rawCookie of entries) {
    const firstPair = rawCookie.split(";", 1)[0].trim();
    const eqIdx = firstPair.indexOf("=");
    if (eqIdx <= 0) continue;
    const name = firstPair.slice(0, eqIdx).trim();
    let value = firstPair.slice(eqIdx + 1).trim();
    if (!name) continue;
    if (value.length >= 2 && value.startsWith('"') && value.endsWith('"')) {
      value = value.slice(1, -1);
    }
    if (MAX_AGE_ZERO_RE.test(rawCookie) && value === "") {
      cookieJar.delete(name);
    } else {
      cookieJar.set(name, value);
    }
  }
}

function responseHeadersToObject(headers) {
  const out = {};
  if (!headers || typeof headers.forEach !== "function") {
    return out;
  }
  headers.forEach((value, key) => {
    out[String(key)] = String(value);
  });
  const setCookies = extractSetCookieValues(headers);
  if (setCookies.length > 0) {
    out["set-cookie"] = setCookies;
  }
  return out;
}

function hasHeaderCaseInsensitive(headersObj, targetLower) {
  return Object.keys(headersObj).some((key) => key.toLowerCase() === targetLower);
}

function buildCookieHeader() {
  const parts = [];
  for (const [name, value] of cookieJar.entries()) {
    parts.push(`${name}=${value}`);
  }
  return parts.join("; ");
}

async function handleMessage(msg) {
  const id = msg.id ?? null;

  if (msg._setjar === true) {
    const name = typeof msg.name === "string" ? msg.name.trim() : "";
    if (!name) {
      writeNdjson({ id, error: "Invalid cookie name" });
      return;
    }
    if (msg.value === null || msg.value === undefined) {
      cookieJar.delete(name);
    } else {
      cookieJar.set(name, String(msg.value));
    }
    writeNdjson({ id, ok: true });
    return;
  }

  const url = typeof msg.url === "string" ? msg.url.trim() : "";
  if (!url) {
    writeNdjson({ id, error: "Missing or invalid url" });
    return;
  }

  const method = String(msg.method || "GET").trim().toUpperCase() || "GET";
  const redirect =
    typeof msg.redirect === "string" && msg.redirect.trim()
      ? msg.redirect.trim()
      : "manual";
  const headers = normalizeHeaders(msg.headers);

  if (cookieJar.size > 0 && !hasHeaderCaseInsensitive(headers, "cookie")) {
    headers.Cookie = buildCookieHeader();
  }

  const fetchInit = {
    method,
    headers,
    redirect,
  };

  if (
    msg.body !== undefined &&
    msg.body !== null &&
    msg.body !== "" &&
    method !== "GET" &&
    method !== "HEAD"
  ) {
    fetchInit.body =
      typeof msg.body === "string" ? msg.body : JSON.stringify(msg.body);
  }

  try {
    const response = await fetch(url, fetchInit);
    updateJarFromHeaders(response.headers);
    const body = await response.text();
    writeNdjson({
      id,
      status: response.status,
      headers: responseHeadersToObject(response.headers),
      body,
      jar: jarToObject(),
    });
  } catch (err) {
    writeNdjson({
      id,
      error: err?.message || String(err),
    });
  }
}

async function main() {
  const rl = readline.createInterface({
    input: process.stdin,
    crlfDelay: Infinity,
  });

  for await (const rawLine of rl) {
    const trimmed = rawLine.trim();
    if (!trimmed) continue;

    let parsed;
    try {
      parsed = JSON.parse(trimmed);
    } catch (err) {
      writeNdjson({ id: null, error: `Invalid JSON: ${err.message}` });
      continue;
    }

    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      writeNdjson({ id: null, error: "Input line must be a JSON object" });
      continue;
    }

    await handleMessage(parsed);
  }
}

main().catch((err) => {
  writeNdjson({ id: null, error: err?.message || String(err) });
  process.exit(1);
});
