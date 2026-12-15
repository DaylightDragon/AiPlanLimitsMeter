// OpenCode Limits Meter — tiny sync backend for two (or a few) devices.
//
// Storage: Upstash Redis REST (no npm dependencies, plain fetch).
// One Redis hash holds one JSON document per device; each device overwrites
// only its own field and the server keeps at most the 10 latest day values.
//
// Environment variables:
//   SYNC_TOKEN                  shared bearer token (required)
//   UPSTASH_REDIS_REST_URL      or KV_REST_API_URL
//   UPSTASH_REDIS_REST_TOKEN    or KV_REST_API_TOKEN

import { timingSafeEqual } from "node:crypto";

const HASH_KEY = "oc-limits:devices";
const KEEP_DAYS = 10;
const MAX_BODY_BYTES = 8192;

function send(res, status, data) {
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json; charset=utf-8");
  res.setHeader("Cache-Control", "no-store");
  res.end(JSON.stringify(data));
}

function redisConfig() {
  const url = process.env.UPSTASH_REDIS_REST_URL || process.env.KV_REST_API_URL || "";
  const token = process.env.UPSTASH_REDIS_REST_TOKEN || process.env.KV_REST_API_TOKEN || "";
  return { url: url.replace(/\/+$/, ""), token };
}

async function redisPipeline(commands) {
  const { url, token } = redisConfig();
  if (!url || !token) {
    const error = new Error("storage_not_configured");
    error.code = "storage_not_configured";
    throw error;
  }
  const response = await fetch(`${url}/pipeline`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify(commands),
  });
  if (!response.ok) {
    const error = new Error(`Upstash HTTP ${response.status}`);
    error.code = "storage_unavailable";
    throw error;
  }
  const data = await response.json();
  if (!Array.isArray(data)) {
    const error = new Error("Unexpected Upstash response");
    error.code = "storage_unavailable";
    throw error;
  }
  return data.map((item) => {
    if (item && item.error) {
      const error = new Error(String(item.error));
      error.code = "storage_unavailable";
      throw error;
    }
    return item ? item.result : null;
  });
}

function tokenMatches(provided, expected) {
  if (!provided || !expected) return false;
  const a = Buffer.from(provided, "utf8");
  const b = Buffer.from(expected, "utf8");
  if (a.length !== b.length) return false;
  return timingSafeEqual(a, b);
}

function authorized(req) {
  const header = req.headers?.authorization || req.headers?.Authorization || "";
  const value = Array.isArray(header) ? header[0] : String(header);
  const provided = value.startsWith("Bearer ") ? value.slice(7).trim() : "";
  return tokenMatches(provided, process.env.SYNC_TOKEN || "");
}

async function readJsonBody(req) {
  let raw = "";
  if (typeof req.body === "string") {
    raw = req.body;
  } else if (Buffer.isBuffer(req.body)) {
    raw = req.body.toString("utf8");
  } else if (req.body && typeof req.body === "object") {
    return req.body;
  } else {
    const chunks = [];
    let size = 0;
    for await (const chunk of req) {
      const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
      size += buf.length;
      if (size > MAX_BODY_BYTES) throw new Error("body_too_large");
      chunks.push(buf);
    }
    raw = Buffer.concat(chunks).toString("utf8");
  }
  const parsed = JSON.parse(raw);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("bad_json");
  return parsed;
}

function sanitizeDevice(body) {
  const device = typeof body.device === "string" ? body.device.trim() : "";
  if (!/^[A-Za-z0-9._-]{1,64}$/.test(device)) throw new Error("bad_device_id");
  const name = typeof body.name === "string" ? body.name.trim().slice(0, 80) : "";
  const daysIn = body.days && typeof body.days === "object" && !Array.isArray(body.days) ? body.days : {};
  const entries = [];
  for (const [day, value] of Object.entries(daysIn)) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) continue;
    const num = Number(value);
    if (!Number.isFinite(num) || num < 0) continue;
    entries.push([day, Math.round(num * 1e6) / 1e6]);
  }
  // Keep only the 10 latest calendar days, newest first. Today's entry is
  // overwritten in place by the next sync round while the day is still running.
  entries.sort((a, b) => b[0].localeCompare(a[0]));
  const days = Object.fromEntries(entries.slice(0, KEEP_DAYS));
  return {
    device,
    name,
    updated: Date.now(),
    day_start_hour: Number.isInteger(body.day_start_hour) ? body.day_start_hour : null,
    days,
  };
}

function parseDevices(hashValue) {
  const devices = {};
  if (Array.isArray(hashValue)) {
    for (let i = 0; i + 1 < hashValue.length; i += 2) {
      try {
        const parsed = JSON.parse(hashValue[i + 1]);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) devices[String(hashValue[i])] = parsed;
      } catch {
        // ignore a corrupted field instead of failing the whole response
      }
    }
  } else if (hashValue && typeof hashValue === "object") {
    for (const [key, value] of Object.entries(hashValue)) {
      try {
        const parsed = typeof value === "string" ? JSON.parse(value) : value;
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) devices[String(key)] = parsed;
      } catch {
        // ignore
      }
    }
  }
  return devices;
}

function storageError(res, error) {
  if (error && error.code === "storage_not_configured") {
    return send(res, 503, { error: "storage_not_configured", message: "Upstash Redis env vars are not configured" });
  }
  return send(res, 503, { error: "storage_unavailable", message: String((error && error.message) || error) });
}

export default async function handler(req, res) {
  if (req.method !== "GET" && req.method !== "POST") {
    res.setHeader("Allow", "GET, POST");
    return send(res, 405, { error: "method_not_allowed" });
  }
  if (!process.env.SYNC_TOKEN) {
    return send(res, 503, { error: "token_not_configured", message: "SYNC_TOKEN env var is not configured" });
  }
  if (!authorized(req)) {
    return send(res, 401, { error: "unauthorized" });
  }

  if (req.method === "GET") {
    try {
      const [raw] = await redisPipeline([["HGETALL", HASH_KEY]]);
      return send(res, 200, { devices: parseDevices(raw), serverTime: Date.now() });
    } catch (error) {
      return storageError(res, error);
    }
  }

  let body;
  try {
    body = await readJsonBody(req);
  } catch (error) {
    return send(res, 400, {
      error: error && error.message === "body_too_large" ? "body_too_large" : "bad_json",
    });
  }
  let device;
  try {
    device = sanitizeDevice(body);
  } catch (error) {
    return send(res, 400, { error: "bad_request", message: String((error && error.message) || error) });
  }

  try {
    const [, raw] = await redisPipeline([
      ["HSET", HASH_KEY, device.device, JSON.stringify(device)],
      ["HGETALL", HASH_KEY],
    ]);
    return send(res, 200, { devices: parseDevices(raw), serverTime: Date.now() });
  } catch (error) {
    return storageError(res, error);
  }
}
