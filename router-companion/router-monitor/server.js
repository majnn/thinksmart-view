#!/mnt/sda3/node/bin/node
'use strict';

const http = require('http');
const https = require('https');
const fs = require('fs');
const os = require('os');
const { execFile } = require('child_process');

const PORT = Number(process.env.ROUTER_MONITOR_PORT || 3001);
const HOST = process.env.ROUTER_MONITOR_HOST || '0.0.0.0';
const WAN_IF = process.env.ROUTER_WAN_IF || 'pppoe-wan';
const LAN_IF = process.env.ROUTER_LAN_IF || 'br-lan';

// Clean proxy env so local/direct checks behave predictably
delete process.env.http_proxy;
delete process.env.https_proxy;
delete process.env.HTTP_PROXY;
delete process.env.HTTPS_PROXY;

function execAsync(cmd, args, timeoutMs = 3000) {
  return new Promise((resolve) => {
    execFile(cmd, args, { timeout: timeoutMs, maxBuffer: 512 * 1024 }, (err, stdout) => {
      resolve(err ? '' : String(stdout || ''));
    });
  });
}

function readText(p) {
  try {
    return fs.readFileSync(p, 'utf8');
  } catch {
    return '';
  }
}

// --- CPU sampling ---
let prevCpu = null;
let cpuUsagePct = 0;

function sampleCpu() {
  const line = readText('/proc/stat').split('\n')[0] || '';
  const parts = line.trim().split(/\s+/).slice(1).map(Number);
  if (parts.length < 4 || parts.some(Number.isNaN)) return;
  const idle = parts[3] + (parts[4] || 0);
  const total = parts.reduce((a, b) => a + b, 0);
  if (prevCpu) {
    const dt = total - prevCpu.total;
    const di = idle - prevCpu.idle;
    if (dt > 0) {
      cpuUsagePct = Math.max(0, Math.min(100, Number((((dt - di) / dt) * 100).toFixed(1))));
    }
  }
  prevCpu = { idle, total };
}

// --- Network sampling ---
let prevNet = null;
let netRates = {
  wan: { iface: WAN_IF, rx_bps: 0, tx_bps: 0, rx_total: 0, tx_total: 0 },
  lan: { iface: LAN_IF, rx_bps: 0, tx_bps: 0, rx_total: 0, tx_total: 0 },
  tailscale: { iface: 'tailscale0', rx_bps: 0, tx_bps: 0, rx_total: 0, tx_total: 0 },
};
const speedHistory = []; // last 60 points (2-second interval => 2 min)

function parseNetDev() {
  const out = {};
  const lines = readText('/proc/net/dev').split('\n').slice(2);
  for (const line of lines) {
    const m = line.match(/^\s*([^:]+):\s*(.+)$/);
    if (!m) continue;
    const name = m[1].trim();
    const cols = m[2].trim().split(/\s+/).map(Number);
    if (cols.length >= 10) {
      out[name] = { rx: cols[0] || 0, tx: cols[8] || 0 };
    }
  }
  return out;
}

function sampleNet() {
  const now = Date.now();
  const cur = parseNetDev();
  if (prevNet) {
    const dt = (now - prevNet.at) / 1000;
    if (dt > 0.2) {
      for (const [key, ifname] of [['wan', WAN_IF], ['lan', LAN_IF], ['tailscale', 'tailscale0']]) {
        const c = cur[ifname];
        const p = prevNet.data[ifname];
        if (c) {
          const rxBps = p && c.rx >= p.rx ? Math.round((c.rx - p.rx) / dt) : 0;
          const txBps = p && c.tx >= p.tx ? Math.round((c.tx - p.tx) / dt) : 0;
          netRates[key] = { iface: ifname, rx_bps: rxBps, tx_bps: txBps, rx_total: c.rx, tx_total: c.tx };
        }
      }
      speedHistory.push({
        t: Math.floor(now / 1000),
        rx: netRates.wan.rx_bps,
        tx: netRates.wan.tx_bps,
      });
      if (speedHistory.length > 60) speedHistory.shift();
    }
  } else {
    for (const [key, ifname] of [['wan', WAN_IF], ['lan', LAN_IF], ['tailscale', 'tailscale0']]) {
      const c = cur[ifname];
      if (c) {
        netRates[key] = { iface: ifname, rx_bps: 0, tx_bps: 0, rx_total: c.rx, tx_total: c.tx };
      }
    }
  }
  prevNet = { at: now, data: cur };
}

function getTempC() {
  const zones = ['/sys/class/thermal/thermal_zone2/temp', '/sys/class/thermal/thermal_zone0/temp'];
  for (const z of zones) {
    const raw = Number(readText(z).trim());
    if (Number.isFinite(raw) && raw > 0) {
      return Number((raw / 1000).toFixed(1));
    }
  }
  return null;
}

function getMemInfo() {
  const text = readText('/proc/meminfo');
  const map = {};
  for (const line of text.split('\n')) {
    const m = line.match(/^(\w+):\s+(\d+)/);
    if (m) map[m[1]] = Number(m[2]) * 1024;
  }
  const total = map.MemTotal || os.totalmem();
  const avail = map.MemAvailable || map.MemFree || os.freemem();
  const used = Math.max(0, total - avail);
  return {
    total_bytes: total,
    used_bytes: used,
    avail_bytes: avail,
    pct: total > 0 ? Number(((used / total) * 100).toFixed(1)) : 0,
  };
}

function getConntrack() {
  const count = Number(readText('/proc/sys/net/netfilter/nf_conntrack_count').trim()) || 0;
  const max = Number(readText('/proc/sys/net/netfilter/nf_conntrack_max').trim()) || 0;
  return { count, max };
}

// --- Slow-changing info (WAN, devices, Passwall config & procs) ---
let slowCache = {
  at: 0,
  wan: { up: false, uptime: 0, ipv4: '', ipv6: '', device: WAN_IF },
  clients: { total: 0, active: 0, list: [] },
  passwall: {
    enabled: false,
    mode: '',
    dns_shunt: '',
    node_id: '',
    node_name: '',
    tcp_mode: '',
    udp_mode: '',
    shunt_rules: [],
    procs: { xray: 0, hysteria: 0, singbox: 0, chinadns: 0, dnsmasq: 0 },
  },
};

function parseUciOutput(raw) {
  const kv = {};
  for (const line of raw.split('\n')) {
    const idx = line.indexOf('=');
    if (idx <= 0) continue;
    const k = line.slice(0, idx).trim();
    let v = line.slice(idx + 1).trim();
    if ((v.startsWith("'") && v.endsWith("'")) || (v.startsWith('"') && v.endsWith('"'))) {
      v = v.slice(1, -1);
    }
    kv[k] = v;
  }
  return kv;
}

async function refreshSlow() {
  // 1. WAN status via ubus
  const wanRaw = await execAsync('ubus', ['call', 'network.interface.wan', 'status'], 2500);
  try {
    const w = JSON.parse(wanRaw);
    const v4 = Array.isArray(w['ipv4-address']) && w['ipv4-address'][0] ? w['ipv4-address'][0].address : '';
    const v6 = Array.isArray(w['ipv6-address']) && w['ipv6-address'][0] ? w['ipv6-address'][0].address : '';
    slowCache.wan = {
      up: Boolean(w.up),
      uptime: Number(w.uptime || 0),
      ipv4: v4,
      ipv6: v6,
      device: w.l3_device || WAN_IF,
    };
  } catch {}

  // 2. LAN clients (dhcp.leases + ip neigh)
  const neighRaw = await execAsync('ip', ['neigh', 'show', 'dev', LAN_IF], 2000);
  const neighMap = {};
  for (const line of neighRaw.split('\n')) {
    const parts = line.trim().split(/\s+/);
    if (parts.length >= 4) {
      const ip = parts[0];
      const state = parts[parts.length - 1];
      const macIdx = parts.indexOf('lladdr');
      const mac = macIdx >= 0 && parts[macIdx + 1] ? parts[macIdx + 1].toLowerCase() : '';
      neighMap[ip] = { state, mac };
    }
  }
  const leasesRaw = readText('/tmp/dhcp.leases');
  const seenIps = new Set();
  const list = [];
  for (const line of leasesRaw.split('\n')) {
    const parts = line.trim().split(/\s+/);
    if (parts.length < 4) continue;
    const [, mac, ip, host] = parts;
    seenIps.add(ip);
    const n = neighMap[ip];
    const online = Boolean(n && (n.state === 'REACHABLE' || n.state === 'DELAY' || n.state === 'PROBE'));
    const recent = Boolean(n && n.state === 'STALE');
    list.push({
      name: host && host !== '*' ? host : ip,
      ip,
      mac: mac.toLowerCase(),
      state: online ? 'online' : (recent ? 'idle' : 'offline'),
    });
  }
  for (const [ip, n] of Object.entries(neighMap)) {
    if (seenIps.has(ip) || !ip.startsWith('192.168.') || n.state === 'FAILED' || n.state === 'INCOMPLETE') continue;
    const online = n.state === 'REACHABLE' || n.state === 'DELAY' || n.state === 'PROBE';
    list.push({ name: ip, ip, mac: n.mac, state: online ? 'online' : 'idle' });
  }
  const order = { online: 0, idle: 1, offline: 2 };
  list.sort((a, b) => (order[a.state] - order[b.state]) || a.ip.localeCompare(b.ip, undefined, { numeric: true }));
  const activeCount = list.filter((c) => c.state !== 'offline').length;
  slowCache.clients = { total: list.length, active: activeCount, list: list.slice(0, 32) };

  // 3. Passwall config + processes
  const pwRaw = await execAsync('uci', ['show', 'passwall'], 2500);
  const pwKv = parseUciOutput(pwRaw);
  const remarks = {};
  for (const [k, v] of Object.entries(pwKv)) {
    const m = k.match(/^passwall\.([^.]+)\.remarks$/);
    if (m) remarks[m[1]] = v;
  }
  let globalSec = '';
  for (const [k, v] of Object.entries(pwKv)) {
    if (v === 'global' && k.startsWith('passwall.')) {
      globalSec = k.split('.')[1];
      break;
    }
  }
  const g = (field) => (globalSec ? (pwKv[`passwall.${globalSec}.${field}`] || '') : '');
  const enabled = g('enabled') === '1';
  const nodeId = g('node');
  const labelNode = (nid) => {
    if (!nid || nid === 'nil') return '未选';
    if (nid === '_direct') return '直连';
    if (nid === '_blackhole') return '屏蔽';
    if (nid === '_default') return '默认';
    return remarks[nid] || nid;
  };
  const shuntRules = [];
  if (nodeId && pwKv[`passwall.${nodeId}.protocol`] === '_shunt') {
    const ruleNames = [];
    for (const [k, v] of Object.entries(pwKv)) {
      if (v === 'shunt_rules' && k.startsWith('passwall.')) {
        ruleNames.push(k.split('.')[1]);
      }
    }
    for (const r of ruleNames) {
      const target = pwKv[`passwall.${nodeId}.${r}`];
      if (!target) continue;
      shuntRules.push({
        rule: remarks[r] || r,
        target: labelNode(target),
        direct: target === '_direct',
        block: target === '_blackhole',
      });
    }
    const defTarget = pwKv[`passwall.${nodeId}.default_node`];
    if (defTarget) {
      shuntRules.push({
        rule: '默认兜底',
        target: labelNode(defTarget),
        direct: defTarget === '_direct',
        block: defTarget === '_blackhole',
      });
    }
  }

  const psRaw = await execAsync('ps', [], 2000);
  const procs = { xray: 0, hysteria: 0, singbox: 0, chinadns: 0, dnsmasq: 0 };
  for (const line of psRaw.split('\n')) {
    if (!line.includes('passwall')) continue;
    if (line.includes('/xray')) procs.xray++;
    else if (line.includes('/hysteria')) procs.hysteria++;
    else if (line.includes('/sing-box')) procs.singbox++;
    else if (line.includes('/chinadns-ng')) procs.chinadns++;
    else if (line.includes('/dnsmasq')) procs.dnsmasq++;
  }

  slowCache.passwall = {
    enabled,
    dns_shunt: g('dns_shunt') || g('dns_mode'),
    tcp_mode: g('tcp_proxy_mode'),
    udp_mode: g('udp_proxy_mode'),
    node_id: nodeId,
    node_name: labelNode(nodeId),
    shunt_rules: shuntRules.slice(0, 10),
    procs,
  };
  slowCache.at = Date.now();
}

// --- Connectivity probes (every 15s) ---
let probes = {
  updated_at: 0,
  direct: { name: '国内直连', ok: null, ms: null },
  proxy: { name: '海外代理', ok: null, ms: null },
};

function httpProbe(url, timeoutMs = 4500) {
  return new Promise((resolve) => {
    const t0 = Date.now();
    const mod = url.startsWith('https://') ? https : http;
    const req = mod.get(url, { timeout: timeoutMs, rejectUnauthorized: false }, (res) => {
      res.resume();
      const ms = Date.now() - t0;
      resolve({ ok: res.statusCode >= 200 && res.statusCode < 400, ms, status: res.statusCode });
    });
    req.on('timeout', () => {
      req.destroy();
      resolve({ ok: false, ms: null });
    });
    req.on('error', () => {
      resolve({ ok: false, ms: null });
    });
  });
}

async function refreshProbes() {
  const [dir, prx] = await Promise.all([
    httpProbe('http://connect.rom.miui.com/generate_204', 4000),
    httpProbe('https://www.google.com/generate_204', 4500),
  ]);
  probes = {
    updated_at: Math.floor(Date.now() / 1000),
    direct: { name: '国内直连', ok: dir.ok, ms: dir.ms },
    proxy: { name: '海外代理', ok: prx.ok, ms: prx.ms },
  };
}

// Kick off background samplers
sampleCpu();
sampleNet();
refreshSlow();
refreshProbes();

setInterval(() => {
  sampleCpu();
  sampleNet();
}, 2000);

setInterval(() => {
  refreshSlow();
}, 5000);

setInterval(() => {
  refreshProbes();
}, 15000);

function buildPayload() {
  const load = os.loadavg().map((n) => Number(n.toFixed(2)));
  return {
    ok: true,
    ts: Math.floor(Date.now() / 1000),
    system: {
      hostname: os.hostname(),
      uptime: Math.floor(os.uptime()),
      cpu_pct: cpuUsagePct,
      cpu_cores: os.cpus().length,
      temp_c: getTempC(),
      load,
      mem: getMemInfo(),
      conntrack: getConntrack(),
    },
    network: {
      wan: slowCache.wan,
      rates: netRates,
      history: speedHistory,
    },
    clients: slowCache.clients,
    passwall: {
      ...slowCache.passwall,
      probes,
    },
  };
}

const server = http.createServer((req, res) => {
  const urlPath = (req.url || '/').split('?')[0];
  res.setHeader('Content-Type', 'application/json; charset=utf-8');
  res.setHeader('Cache-Control', 'no-store');
  if (urlPath === '/api/status' || urlPath === '/status' || urlPath === '/') {
    res.end(JSON.stringify(buildPayload()));
  } else if (urlPath === '/api/probe') {
    refreshProbes().then(() => {
      res.end(JSON.stringify({ ok: true, probes }));
    });
  } else {
    res.statusCode = 404;
    res.end(JSON.stringify({ ok: false, error: 'not found' }));
  }
});

server.listen(PORT, HOST, () => {
  console.log(`[router-monitor] listening on http://${HOST}:${PORT}`);
});
