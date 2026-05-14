/**
 * Mock API for the Netlify-only / no-backend deployment.
 *
 * When VITE_USE_MOCK_API=true, axios in ./api.js installs this adapter
 * instead of making real network calls. The data shape mirrors the
 * FastAPI responses 1:1, so every page in the SPA sees the same JSON it
 * would get from a live backend.
 *
 * Data sources:
 *   - src/fixtures/invoices.json  → snapshot of the real DB at build time
 *                                    (run backend/scripts/export_fixtures.py)
 *   - src/fixtures/users.json
 *   - src/fixtures/stats.json     → precomputed dashboard counts
 *
 * Behaviour for backend-only features (uploads / approvals / file
 * downloads) is to return a 503 with a friendly message, which the UI
 * already renders as a toast.
 */

import invoicesFixture from '../fixtures/invoices.json';
import usersFixture from '../fixtures/users.json';
import statsFixture from '../fixtures/stats.json';

const DELAY_MS = 200;

// ---------- Seed data ----------
const SEED_USER =
  usersFixture && usersFixture.length
    ? usersFixture[0]
    : {
        id: '00000000-0000-0000-0000-000000000001',
        email: 'demo@docusense.app',
        full_name: 'Demo User',
        role: 'ADMIN',
        is_active: true,
        created_at: new Date().toISOString(),
      };

// Mutable copy — reorder freely (sorting / filtering doesn't touch the
// imported JSON, which Vite freezes).
const INVOICES = invoicesFixture.map((inv, i) => ({
  ...inv,
  sno: i + 1,
  // Mock backwards-compat: some pages expect file_url.
  file_url: '#mock-file',
}));

// Build a map for fast detail lookups.
const INVOICE_BY_ID = new Map(INVOICES.map((inv) => [String(inv.id), inv]));

// ---------- Stats / dashboard ----------
function stats() {
  // Stats fixture is already pre-aggregated; just add a recent_week
  // sparkline based on real created_at timestamps.
  const todayMs = Date.now();
  const recent_week = Array.from({ length: 7 }, (_, i) => {
    const day = new Date(todayMs - (6 - i) * 86_400_000)
      .toISOString()
      .slice(0, 10);
    const count = INVOICES.filter(
      (inv) => (inv.created_at || '').slice(0, 10) === day,
    ).length;
    return { day, count };
  });
  return {
    ...statsFixture,
    total_amount: Number(statsFixture.total_amount || 0),
    recent_week,
  };
}

// ---------- Detail builder ----------
function makeDetail(id) {
  const inv = INVOICE_BY_ID.get(String(id));
  if (!inv) return null;
  // The detail page expects a few extra fields. We synthesize them from
  // the columns that *are* in the snapshot.
  const items = inv.items || [];
  return {
    ...inv,
    file_url: '#mock-file',
    champ_extraction: {
      vendor_name: inv.vendor_name,
      invoice_number: inv.invoice_number,
      invoice_date: inv.invoice_date,
      currency: inv.currency,
      subtotal: inv.subtotal,
      tax_amount: inv.gst,
      total_amount: inv.total_amount,
      purchase_order: inv.purchase_order,
      items: items.map((it) => ({
        description: it.description,
        quantity: Number(it.quantity || 0),
        unit_price: Number(it.unit_price || 0),
        line_total: Number(it.amount || 0),
      })),
      confidence_scores: {
        vendor_name: 0.95,
        invoice_number: 0.96,
        total_amount: 0.97,
      },
      raw: { engine: 'demo_mock' },
    },
    challenger_extraction: null,
    validation: {
      decision:
        inv.status === 'AUTO_APPROVED'
          ? 'AUTO_APPROVE'
          : inv.status === 'REJECTED'
            ? 'REJECT'
            : 'REVIEW',
      mismatches: [],
      math_ok: true,
    },
    processing_logs: [
      {
        agent: 'preprocessing',
        status: 'success',
        duration_ms: 320,
        at: inv.created_at,
      },
      {
        agent: 'champ_ocr',
        status: 'success',
        duration_ms: 1840,
        at: inv.created_at,
      },
      {
        agent: 'validation',
        status: 'success',
        duration_ms: 28,
        at: inv.created_at,
      },
    ],
    logs: [],
  };
}

// ---------- Chat (demo) ----------
function chatColumns() {
  return [
    { key: 'invoice_number', label: 'Invoice', type: 'text' },
    { key: 'vendor_name', label: 'Vendor', type: 'text' },
    { key: 'gst_number', label: 'GST Number', type: 'text' },
    { key: 'invoice_date', label: 'Date', type: 'date' },
    {
      key: 'total_amount',
      label: 'Total',
      type: 'money',
      align: 'right',
    },
    { key: 'status', label: 'Status', type: 'status' },
  ];
}

function chatRow(inv) {
  return [
    inv.invoice_number,
    inv.vendor_name,
    inv.gst_number,
    inv.invoice_date,
    inv.total_amount,
    inv.status,
  ];
}

/* ---- Rule-based mock chat parser ---------------------------------------
 *
 * Mirrors the backend's app/services/query_parser.py at a high level so
 * users see the same understanding behaviour on the deployed Netlify
 * demo as they do running locally with the real backend.
 *
 * Recognises:
 *   • vendor: "from <X>", "vendor name is <X>"
 *   • asset name: "asset name is <X>"
 *   • brand:      "brand <X>",  "brand is <X>"
 *   • model:      "model <X>",  "model number is <X>"
 *   • serial:     "serial <X>", "serial number is <X>"
 *   • GSTIN:      "GST no is <X>", "GSTIN <X>"
 *   • status:     posted / pending / review / approved / rejected
 *   • amount:     "above 1 lakh", "between 50k and 5L"
 *   • aggregate:  "top N vendors"
 * -----------------------------------------------------------------------*/

const STATUS_KEYWORDS = [
  ['pending review', 'REVIEW_REQUIRED'],
  ['needs review', 'REVIEW_REQUIRED'],
  ['review required', 'REVIEW_REQUIRED'],
  ['auto approved', 'AUTO_APPROVED'],
  ['auto-approved', 'AUTO_APPROVED'],
  ['posted', 'POSTED'],
  ['rejected', 'REJECTED'],
  ['failed', 'FAILED'],
  ['approved', 'APPROVED'],
  ['pending', 'REVIEW_REQUIRED'],
  ['review', 'REVIEW_REQUIRED'],
];

const MONEY_UNITS = {
  k: 1_000, thousand: 1_000,
  l: 100_000, lakh: 100_000, lac: 100_000,
  cr: 10_000_000, crore: 10_000_000,
  m: 1_000_000, million: 1_000_000,
};

function parseAmount(num, unit) {
  const n = Number(String(num).replace(/,/g, ''));
  const mul = MONEY_UNITS[(unit || '').toLowerCase()] || 1;
  return Number.isFinite(n) ? n * mul : null;
}

function parsePrompt(raw) {
  const out = { intent: 'search_invoices' };
  let text = ` ${raw} `; // pad so word boundaries work at edges

  // Help
  if (/^\s*(help|examples?|what (can|do))\b/i.test(raw)) {
    out.intent = 'help';
    return out;
  }

  // Aggregate
  if (/\b(how\s+many|count\s+of|number\s+of)\b/i.test(text)) {
    out.intent = 'summarize';
    out.aggregate = 'count';
  }
  const topM = text.match(/\btop\s+(\d+)\s*vendors?\b/i);
  if (topM) {
    out.intent = 'summarize';
    out.aggregate = 'top_vendors';
    out.limit = Math.max(1, Math.min(50, Number(topM[1])));
    text = text.replace(topM[0], ' ');
  }

  // Attribute-value patterns (asset name / brand / model / serial)
  const eat = (re, key, intent) => {
    const m = text.match(re);
    if (m) {
      out[key] = m[1].trim().replace(/[?.,!;]+$/, '');
      if (intent) out.intent = intent;
      text = text.replace(m[0], ' ');
    }
  };
  eat(/\basset\s*(?:name)?\s*(?:is|=|:|named|called)?\s+([A-Za-z0-9][\w&'.\-/ ]{1,40}?)(?=\s+(?:in|with|where|and|on|from|to|posted|pending|approved|rejected|review|above|below|between)|\s*$|[?.,])/i, 'asset_name', 'search_assets');
  eat(/\bbrand\s*(?:name)?\s*(?:is|=|:|named|called)?\s+([A-Za-z0-9][\w&'.\-/ ]{1,40}?)(?=\s+(?:in|with|where|and|on|from|to|posted|pending|approved|rejected|review|above|below|between)|\s*$|[?.,])/i, 'brand', 'search_assets');
  eat(/\bmodel\s*(?:no\.?|number|name)?\s*(?:is|=|:)?\s+([A-Za-z0-9][\w&'.\-/ ]{1,30}?)(?=\s+(?:in|with|where|and|on|from|to|posted|pending|approved|rejected|review|above|below|between)|\s*$|[?.,])/i, 'model', 'search_assets');
  eat(/\bserial\s*(?:no\.?|number)?\s*(?:is|=|:)?\s+([A-Za-z0-9][\w.\-/]+)(?=\s+(?:in|with|where|and|on|from|to|posted|pending|approved|rejected|review)|\s*$|[?.,])/i, 'serial', 'search_assets');

  // GSTIN — strict 15-char first, then "GST no is <X>" loose form
  const gstStrict = text.match(/\b(\d{2}[A-Z]{5}\d{4}[A-Z]\d[Z][A-Z\d])\b/);
  if (gstStrict) {
    out.gstin = gstStrict[1];
    text = text.replace(gstStrict[0], ' ');
  } else {
    const gstLoose = text.match(/\b(?:gstin|gst\s*(?:no\.?|number|#))\s*(?:is|=|:)?\s*([A-Z0-9]{8,20})\b/i);
    if (gstLoose) {
      out.gstin = gstLoose[1].toUpperCase();
      text = text.replace(gstLoose[0], ' ');
    }
  }

  // Status
  for (const [phrase, code] of STATUS_KEYWORDS) {
    const re = new RegExp(`\\b${phrase}\\b`, 'i');
    if (re.test(text)) {
      out.status = code;
      text = text.replace(re, ' ');
      break;
    }
  }

  // Amounts
  const amtBetween = text.match(
    /\bbetween\s+₹?\s*(\d+(?:[.,]\d+)?)\s*(k|thousand|l|lakh|lac|cr|crore|m|million)?\s+(?:and|to|-)\s+₹?\s*(\d+(?:[.,]\d+)?)\s*(k|thousand|l|lakh|lac|cr|crore|m|million)?\b/i,
  );
  if (amtBetween) {
    out.amount_min = parseAmount(amtBetween[1], amtBetween[2]);
    out.amount_max = parseAmount(amtBetween[3], amtBetween[4]);
    text = text.replace(amtBetween[0], ' ');
  } else {
    const amtAbove = text.match(/(?:above|over|more\s+than|>=?)\s+₹?\s*(\d+(?:[.,]\d+)?)\s*(k|thousand|l|lakh|lac|cr|crore|m|million)?\b/i);
    if (amtAbove) {
      out.amount_min = parseAmount(amtAbove[1], amtAbove[2]);
      text = text.replace(amtAbove[0], ' ');
    }
    const amtBelow = text.match(/(?:below|under|less\s+than|<=?)\s+₹?\s*(\d+(?:[.,]\d+)?)\s*(k|thousand|l|lakh|lac|cr|crore|m|million)?\b/i);
    if (amtBelow) {
      out.amount_max = parseAmount(amtBelow[1], amtBelow[2]);
      text = text.replace(amtBelow[0], ' ');
    }
  }

  // Date — month + year ("March 2026" / "Jan 2026")
  const months = ['jan','feb','mar','apr','may','jun','jul','aug','sep','sept','oct','nov','dec'];
  const monthIx = (m) => months.indexOf(m.slice(0,3).toLowerCase());
  const dm = text.match(/\b(?:in\s+)?(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)[\s,-]+(\d{2,4})\b/i);
  if (dm) {
    let y = Number(dm[2]);
    if (y < 100) y += 2000;
    const mo = monthIx(dm[1]);
    if (mo >= 0) {
      const startD = new Date(y, mo, 1);
      const endD = new Date(y, mo + 1, 0);
      out.date_from = startD.toISOString().slice(0, 10);
      out.date_to = endD.toISOString().slice(0, 10);
      text = text.replace(dm[0], ' ');
    }
  }
  if (!out.date_from) {
    const lm = text.match(/\blast\s+month\b/i);
    if (lm) {
      const today = new Date();
      const first = new Date(today.getFullYear(), today.getMonth() - 1, 1);
      const last  = new Date(today.getFullYear(), today.getMonth(), 0);
      out.date_from = first.toISOString().slice(0, 10);
      out.date_to   = last.toISOString().slice(0, 10);
      text = text.replace(lm[0], ' ');
    }
  }

  // Vendor — "from <X>" / "vendor name is <X>" / "vendor: <X>"
  const vm = text.match(/\b(?:from\s+|by\s+vendor\s+|of\s+vendor\s+|vendor(?:\s+name)?\s*(?:is|=|:|named|called)\s+|vendor\s*[:=]\s*)([A-Za-z][\w&'.\-/]*(?:\s+[A-Za-z][\w&'.\-/]*){0,5}?)(?=\s+(?:in|with|where|and|above|below|between|posted|pending|approved|rejected|review|on|from|to|last|this|gstin|₹|\$|for)|\s*$|[?.,])/i);
  if (vm) {
    out.vendor = vm[1].trim();
    text = text.replace(vm[0], ' ');
  }

  // Free text — strip filler.
  const filler = /\b(show|list|find|get|give|tell|fetch|display|see|view|need|want|wanted|wish|would|could|please|kindly|let|me|us|i|we|my|our|your|their|is|are|was|were|be|been|am|do|does|did|has|have|had|can|you|all|the|a|an|of|with|having|where|which|that|this|these|those|any|some|whose|whom|who|what|when|how|there|here|in|on|at|for|to|by|from|invoices?|invoice|asset|assets|item|items|line|product|products|details?|detail|info|information|data|record|records|page|pages|gstin|gst|tax|number|num|nos|name|named|called|count|total|summary|stats?|stat|top|highest|biggest|lowest|smallest|sum|average|mean|vendors?|seller|sellers|buyer|buyers|customer|customers|just|only|some|each|every|no\.?)\b/gi;
  let residual = text.replace(filler, ' ').replace(/[?.,!:;]/g, ' ').replace(/\s+/g, ' ').trim();
  if (residual) out.free_text = residual;
  out.free_text_tokens = residual ? residual.split(/\s+/).filter((t) => t.length >= 2) : [];

  const hasFilter =
    out.vendor || out.gstin || out.status ||
    out.amount_min || out.amount_max ||
    out.date_from || out.date_to ||
    out.asset_name || out.brand || out.model || out.serial;
  if (!hasFilter && !out.free_text) {
    out.intent = 'help';
  }
  return out;
}

function applyFilters(rows, q) {
  let out = rows;
  if (q.vendor) {
    const v = q.vendor.toLowerCase();
    out = out.filter((r) => (r.vendor_name || '').toLowerCase().includes(v));
  }
  if (q.gstin) {
    const g = q.gstin.toLowerCase();
    out = out.filter((r) => (r.gst_number || '').toLowerCase().includes(g));
  }
  if (q.status) {
    out = out.filter((r) => r.status === q.status);
  }
  if (q.amount_min != null) {
    out = out.filter((r) => Number(r.total_amount || 0) >= q.amount_min);
  }
  if (q.amount_max != null) {
    out = out.filter((r) => Number(r.total_amount || 0) <= q.amount_max);
  }
  if (q.date_from) {
    out = out.filter((r) => (r.invoice_date || '') >= q.date_from);
  }
  if (q.date_to) {
    out = out.filter((r) => (r.invoice_date || '') <= q.date_to);
  }

  // Asset attribute filters — keep invoices owning at least one asset match
  const assetAttrs = ['asset_name', 'brand', 'model', 'serial'];
  const matchAsset = (a) => {
    if (q.asset_name) {
      const v = q.asset_name.toLowerCase();
      if (
        !(a.asset_name || '').toLowerCase().includes(v) &&
        !(a.description || '').toLowerCase().includes(v)
      )
        return false;
    }
    if (q.brand) {
      const v = q.brand.toLowerCase();
      if (
        !(a.brand || '').toLowerCase().includes(v) &&
        !(a.description || '').toLowerCase().includes(v)
      )
        return false;
    }
    if (q.model) {
      const v = q.model.toLowerCase();
      if (
        !(a.model_number || '').toLowerCase().includes(v) &&
        !(a.description || '').toLowerCase().includes(v)
      )
        return false;
    }
    if (q.serial) {
      const v = q.serial.toLowerCase();
      if (!(a.serial_number || '').toLowerCase().includes(v)) return false;
    }
    return true;
  };
  if (assetAttrs.some((k) => q[k])) {
    out = out.filter((r) => (r.assets || []).some(matchAsset));
  }

  // Free-text token AND-search across many fields.
  for (const tok of q.free_text_tokens || []) {
    const t = tok.toLowerCase();
    out = out.filter((r) => {
      const text = [
        r.vendor_name, r.invoice_number, r.gst_number, r.purchase_order,
        r.delivery_location, r.terms_and_conditions, r.vendor_email,
        r.vendor_phone, r.vendor_address, r.original_filename,
        ...(r.items || []).map((i) => i.description),
        ...(r.assets || []).flatMap((a) => [
          a.asset_name, a.brand, a.model_number, a.serial_number, a.description,
        ]),
      ]
        .filter(Boolean)
        .join(' ')
        .toLowerCase();
      return text.includes(t);
    });
  }
  return out;
}

function chatQuery(prompt) {
  const q = parsePrompt(prompt || '');
  const understood = {};
  for (const k of [
    'vendor', 'gstin', 'status', 'amount_min', 'amount_max',
    'date_from', 'date_to', 'asset_name', 'brand', 'model', 'serial',
    'free_text', 'aggregate',
  ]) {
    if (q[k] != null && q[k] !== '') understood[k] = String(q[k]);
  }

  if (q.intent === 'help') {
    return {
      result_id: '',
      intent: 'help',
      summary:
        "Hi 👋 I'm InvoiceIQ. Ask me anything about your invoices — in plain English. Try:",
      understood,
      columns: [],
      rows: [],
      total_count: 0,
      download_urls: {},
      suggestions: [
        'Show invoices from Pace Tel',
        'Asset name is Oppo',
        'Brand OPPO',
        'Pending review invoices',
        'Top 5 vendors',
        'GST no is 06AAGCV4048L1Z0',
      ],
    };
  }

  // Aggregate: top vendors
  if (q.aggregate === 'top_vendors') {
    const grouped = new Map();
    for (const r of INVOICES) {
      const key = r.vendor_name || '—';
      const cur = grouped.get(key) || { vendor: key, n: 0, total: 0 };
      cur.n += 1;
      cur.total += Number(r.total_amount || 0);
      grouped.set(key, cur);
    }
    const ranked = [...grouped.values()]
      .sort((a, b) => b.total - a.total)
      .slice(0, q.limit || 5);
    return {
      result_id: '',
      intent: 'summarize',
      summary: `Top ${ranked.length} vendors by total spend.`,
      understood,
      columns: [
        { key: 'vendor', label: 'Vendor', type: 'text' },
        { key: 'n', label: 'Invoices', type: 'number', align: 'right' },
        { key: 'total', label: 'Total Spend', type: 'money', align: 'right' },
      ],
      rows: ranked.map((r) => [r.vendor, r.n, r.total]),
      total_count: ranked.length,
      download_urls: {},
      suggestions: [],
    };
  }

  // Aggregate: count
  if (q.aggregate === 'count') {
    const matched = applyFilters(INVOICES, q);
    const total = matched.reduce(
      (sum, r) => sum + Number(r.total_amount || 0),
      0,
    );
    return {
      result_id: '',
      intent: 'summarize',
      summary: `${matched.length} invoice${matched.length === 1 ? '' : 's'} matched, totalling ₹${total.toLocaleString()}.`,
      understood,
      columns: [
        { key: 'metric', label: 'Metric', type: 'text' },
        { key: 'value', label: 'Value', type: 'text', align: 'right' },
      ],
      rows: [
        ['Invoices matched', String(matched.length)],
        ['Total amount (sum)', `₹${total.toLocaleString()}`],
      ],
      total_count: matched.length,
      download_urls: {},
      suggestions: [],
    };
  }

  // Asset search — returns rows of assets, not invoices.
  if (q.intent === 'search_assets') {
    const matchedInvoices = applyFilters(INVOICES, q);
    const needle = q.asset_name || q.brand || q.model || q.serial || q.free_text;
    const tok = (s) =>
      s != null && needle
        ? String(s).toLowerCase().includes(String(needle).toLowerCase())
        : true;
    const flat = [];
    for (const inv of matchedInvoices) {
      for (const a of inv.assets || []) {
        if (
          q.asset_name &&
          !tok(a.asset_name) &&
          !tok(a.description)
        )
          continue;
        if (q.brand && !tok(a.brand) && !tok(a.description)) continue;
        if (q.model && !tok(a.model_number) && !tok(a.description)) continue;
        if (q.serial && !tok(a.serial_number)) continue;
        flat.push({ asset: a, invoice: inv });
      }
    }
    const limited = flat.slice(0, 50);
    return {
      result_id: '',
      intent: 'search_assets',
      summary: `Found ${flat.length} asset${flat.length === 1 ? '' : 's'}${needle ? ` matching “${needle}”` : ''}.`,
      understood,
      columns: [
        { key: 'asset_index', label: '#', type: 'number', align: 'right' },
        { key: 'asset_name', label: 'Asset Name', type: 'text' },
        { key: 'brand', label: 'Brand', type: 'text' },
        { key: 'model_number', label: 'Model', type: 'text' },
        { key: 'description', label: 'Description', type: 'text' },
        { key: 'total_amount', label: 'Total', type: 'money', align: 'right' },
        { key: 'invoice_number', label: 'From Invoice', type: 'text' },
        { key: 'vendor_name', label: 'Vendor', type: 'text' },
      ],
      rows: limited.map(({ asset: a, invoice: inv }) => [
        a.asset_index,
        a.asset_name,
        a.brand,
        a.model_number,
        a.description,
        a.total_amount,
        inv.invoice_number,
        inv.vendor_name,
      ]),
      total_count: flat.length,
      download_urls: {},
      suggestions: [],
    };
  }

  // Default: search invoices.
  const matched = applyFilters(INVOICES, q);
  const total = matched.reduce(
    (sum, r) => sum + Number(r.total_amount || 0),
    0,
  );
  const limited = matched.slice(0, 50);
  return {
    result_id: '',
    intent: 'search_invoices',
    summary:
      matched.length > 0
        ? `Found ${matched.length} invoice${matched.length === 1 ? '' : 's'}, totalling ₹${total.toLocaleString()}.`
        : 'No invoices match those filters.',
    understood,
    columns: chatColumns(),
    rows: limited.map(chatRow),
    total_count: matched.length,
    download_urls: {},
    suggestions:
      matched.length === 0
        ? ['Show all invoices', 'Top 5 vendors']
        : [],
  };
}

// ---------- Router ----------
function delay(data, status = 200) {
  return new Promise((resolve) => {
    setTimeout(
      () =>
        resolve({
          data,
          status,
          statusText: status >= 400 ? 'Error' : 'OK',
          headers: {},
          config: {},
        }),
      DELAY_MS,
    );
  });
}

function matchPath(url, pattern) {
  const re = new RegExp('^' + pattern.replace(/:[^/]+/g, '([^/]+)') + '$');
  const m = url.match(re);
  return m ? m.slice(1) : null;
}

function disabledFeature(detail = 'Demo mode — feature disabled.') {
  return delay({ detail }, 503);
}

function handle(config) {
  const method = (config.method || 'get').toLowerCase();
  // Strip baseURL / origin so we match relative paths.
  const url = (config.url || '')
    .replace(/^https?:\/\/[^/]+/, '')
    .replace(config.baseURL || '', '');
  const body =
    typeof config.data === 'string' ? safeJson(config.data) : config.data || {};
  const params = config.params || {};

  // ----- Auth (any creds work in demo) -----
  if (method === 'post' && url === '/auth/login') {
    if (!body.email) return delay({ detail: 'Email required' }, 400);
    return delay({
      access_token: 'mock.access.' + Date.now(),
      refresh_token: 'mock.refresh.' + Date.now(),
      token_type: 'bearer',
    });
  }
  if (method === 'post' && url === '/auth/register') {
    return delay({ ...SEED_USER, email: body.email, full_name: body.full_name });
  }
  if (method === 'get' && url === '/auth/me') return delay(SEED_USER);
  if (method === 'post' && url === '/auth/refresh') {
    return delay({
      access_token: 'mock.access.' + Date.now(),
      refresh_token: 'mock.refresh.' + Date.now(),
      token_type: 'bearer',
    });
  }

  // ----- Invoices -----
  if (method === 'get' && url === '/invoices/stats') return delay(stats());

  if (method === 'get' && url === '/invoices') {
    let items = [...INVOICES];

    if (params.status) {
      items = items.filter((i) => i.status === params.status);
    }
    if (params.vendor_name) {
      const v = String(params.vendor_name).toLowerCase();
      items = items.filter((i) =>
        (i.vendor_name || '').toLowerCase().includes(v),
      );
    }
    if (params.search) {
      const s = String(params.search).toLowerCase();
      items = items.filter((i) =>
        [
          i.invoice_number,
          i.vendor_name,
          i.original_filename,
          i.gst_number,
          i.purchase_order,
          i.delivery_location,
          i.terms_and_conditions,
          i.vendor_email,
          i.vendor_phone,
          i.vendor_address,
        ]
          .filter(Boolean)
          .some((f) => String(f).toLowerCase().includes(s)),
      );
    }
    if (params.date_from) {
      items = items.filter(
        (i) => (i.invoice_date || '') >= params.date_from,
      );
    }
    if (params.date_to) {
      items = items.filter((i) => (i.invoice_date || '') <= params.date_to);
    }
    // Sort
    const sortBy = params.sort_by || 'created_at';
    const sortDir = params.sort_dir === 'asc' ? 1 : -1;
    items.sort((a, b) => {
      const av = a[sortBy] ?? '';
      const bv = b[sortBy] ?? '';
      if (av < bv) return -1 * sortDir;
      if (av > bv) return 1 * sortDir;
      return 0;
    });

    const page = Math.max(1, Number(params.page) || 1);
    const size = Math.max(1, Number(params.size) || 20);
    const start = (page - 1) * size;
    return delay({
      items: items.slice(start, start + size),
      total: items.length,
      page,
      size,
      pages: Math.max(1, Math.ceil(items.length / size)),
    });
  }

  // Product-details: GET /invoices/{id}/product-details
  const pdMatch = matchPath(url, '/invoices/:id/product-details');
  if (method === 'get' && pdMatch) {
    const inv = INVOICE_BY_ID.get(pdMatch[0]);
    if (!inv) return delay({ detail: 'Not found' }, 404);
    return delay({
      invoice_id: inv.id,
      invoice_number: inv.invoice_number,
      vendor_name: inv.vendor_name,
      currency: inv.currency || 'INR',
      invoice_total: inv.total_amount,
      items: inv.items || [],
      assets: inv.assets || [],
    });
  }

  // Detail: GET /invoices/{id}
  const detailMatch = matchPath(url, '/invoices/:id');
  if (method === 'get' && detailMatch) {
    const d = makeDetail(detailMatch[0]);
    return d ? delay(d) : delay({ detail: 'Not found' }, 404);
  }

  // ----- Backend-only operations: stub gracefully -----
  if (method === 'post' && url === '/invoices/upload') {
    return disabledFeature(
      'Demo mode — uploading new invoices needs the backend. Showing the existing dataset only.',
    );
  }
  if (method === 'post' && matchPath(url, '/invoices/:id/assets')) {
    return disabledFeature('Demo mode — saving asset edits is disabled.');
  }
  // Any /download.{pdf,xlsx} URL — invoice or asset.
  if (method === 'get' && /\/download\.(pdf|xlsx)$/.test(url)) {
    return disabledFeature(
      'Demo mode — file downloads are disabled (no backend to render).',
    );
  }

  // ----- Review actions -----
  const reviewMatch = matchPath(url, '/review/:id/action');
  if (method === 'post' && reviewMatch) {
    return disabledFeature('Demo mode — review actions are disabled.');
  }

  // ----- Chat -----
  if (method === 'post' && url === '/chat/query') {
    return delay(chatQuery(body.prompt || ''));
  }
  if (method === 'get' && /^\/chat\/download\/.+\.(pdf|xlsx)$/.test(url)) {
    return disabledFeature(
      'Demo mode — chat result downloads need the backend.',
    );
  }

  // ----- Health -----
  if (url.startsWith('/health') || url === '/') {
    return delay({ status: 'ok', mock: true });
  }

  // Fallthrough — log so the dev sees what's missing.
  // eslint-disable-next-line no-console
  console.warn('[mockServer] unhandled', method.toUpperCase(), url);
  return delay({ detail: 'Mock: endpoint not implemented' }, 404);
}

function safeJson(s) {
  try {
    return JSON.parse(s);
  } catch {
    return {};
  }
}

/** Axios adapter that replaces network calls with the mock router. */
export const mockAdapter = async (config) => {
  try {
    return await handle(config);
  } catch (e) {
    return Promise.reject({
      response: { status: 500, data: { detail: e?.message || 'mock error' } },
    });
  }
};
