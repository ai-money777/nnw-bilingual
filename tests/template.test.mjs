#!/usr/bin/env node
// Template integration tests in a real headless Chromium DOM (no npm dependencies).
// The test server mocks only /health and /translate; the template itself runs unmodified
// except for pointing its API/HEALTH constants at the local mock server.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const TEMPLATE = fs.readFileSync(path.join(ROOT, 'theme/NNW Bilingual.nnwtheme/template.html'), 'utf8');
const FIXTURES = {
  quant: fs.readFileSync(path.join(ROOT, 'tests/fixtures/quantocracy_2026-12-17.html'), 'utf8'),
  normal: fs.readFileSync(path.join(ROOT, 'tests/fixtures/normal_article.html'), 'utf8'),
};
const CHROME = process.env.CHROME_BIN || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';

function decodeHtml(s) {
  return s.replace(/&#39;/g, "'").replace(/&amp;/g, '&').replace(/&quot;/g, '"').replace(/&lt;/g, '<').replace(/&gt;/g, '>');
}

function renderPage(template, body, base, title, caseName) {
  const trace = `<script>
    window.__caseId = ${JSON.stringify(caseName)};
    window.__trace = { t0: performance.now(), firstZhAt: null, finalAt: null, statusEvents: [] };
    document.addEventListener('DOMContentLoaded', function () {
      const trace = window.__trace;
      let last = '';
      function check() {
        if (!trace.firstZhAt && document.querySelector('.nnw-zh')) trace.firstZhAt = performance.now();
        const s = document.getElementById('nnw-zh-status');
        if (s && s.textContent && s.textContent !== last) {
          last = s.textContent;
          trace.statusEvents.push({ text: last, t: performance.now() });
          if (/已翻译|未译|翻译失败/.test(last)) trace.finalAt = performance.now();
        }
      }
      new MutationObserver(check).observe(document.documentElement, { childList: true, subtree: true, characterData: true, attributes: true });
      setInterval(check, 20);
    });
  </script>`;
  const replacements = {
    '[[preferred_link]]': base + '/article',
    '[[title]]': title,
    '[[feed_link]]': base + '/feed',
    '[[feed_link_title]]': 'Test Feed',
    '[[byline]]': 'Test Author',
    '[[text_size_class]]': '',
    '[[body]]': body,
    '[[dateline_style]]': 'articleDateline',
    '[[datetime_medium]]': 'Dec 17, 2026',
    '[[external_link]]': base + '/article',
  };
  let html = template;
  for (const [key, val] of Object.entries(replacements)) html = html.split(key).join(val);
  html = html
    .replace("var API = 'https://127.0.0.1:8765/translate';", `var API = ${JSON.stringify(base + '/translate')};`);
  return trace + html;
}

let activeCase = null;
let requests = [];
let active = 0;
let maxActive = 0;

function send(res, status, body) {
  const data = typeof body === 'string' ? body : JSON.stringify(body);
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Access-Control-Allow-Origin': '*',
    'Content-Length': Buffer.byteLength(data),
  });
  res.end(data);
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://127.0.0.1');
  if (url.pathname === '/page') {
    const caseName = url.searchParams.get('case');
    const spec = activeCase;
    const html = renderPage(TEMPLATE, spec.fixture, spec.base, spec.title, caseName);
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
    res.end(html);
    return;
  }
  if (url.pathname !== '/translate') return send(res, 404, { error: 'not found' });
  let raw = '';
  for await (const chunk of req) raw += chunk;
  let texts = [];
  try { texts = JSON.parse(raw || '{}').texts || []; } catch (_) {}
  const rec = { texts, start: performance.now(), end: null, status: null };
  requests.push(rec);
  active += 1;
  maxActive = Math.max(maxActive, active);
  try {
    const delay = activeCase.delay ? activeCase.delay(texts) : 0;
    if (delay) await new Promise(r => setTimeout(r, delay));
    const result = activeCase.respond ? activeCase.respond(texts) : null;
    if (result && result.status) {
      rec.status = result.status;
      send(res, result.status, result.body);
    } else {
      rec.status = 200;
      const translations = (result && result.translations) || texts.map(t => `中文译文：${t.slice(0, 24)}`);
      send(res, 200, { translations });
    }
  } finally {
    rec.end = performance.now();
    active -= 1;
  }
});

async function waitFor(fn, timeoutMs, label) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const v = await fn();
    if (v) return v;
    await new Promise(r => setTimeout(r, 25));
  }
  throw new Error('timeout waiting for ' + label);
}

class CDP {
  constructor(url) {
    this.nextId = 1;
    this.pending = new Map();
    this.ws = new WebSocket(url);
  }
  async open() {
    await new Promise((resolve, reject) => {
      this.ws.addEventListener('open', resolve, { once: true });
      this.ws.addEventListener('error', reject, { once: true });
    });
    this.ws.addEventListener('message', ev => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(JSON.stringify(msg.error)));
        else resolve(msg.result);
      }
    });
  }
  send(method, params = {}) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  close() { try { this.ws.close(); } catch (_) {} }
}

async function main() {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  const base = `http://127.0.0.1:${port}`;
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'nnw-template-test-'));
  const chrome = spawn(CHROME, [
    '--headless=new', '--disable-gpu', '--no-sandbox', '--remote-debugging-port=0',
    `--user-data-dir=${profile}`, 'about:blank',
  ], { stdio: 'ignore' });
  let cdp;
  try {
    const activePortFile = path.join(profile, 'DevToolsActivePort');
    await waitFor(() => fs.existsSync(activePortFile), 10000, 'Chrome DevToolsActivePort');
    const [debugPort] = fs.readFileSync(activePortFile, 'utf8').split('\n');
    const targets = await (await fetch(`http://127.0.0.1:${debugPort}/json/list`)).json();
    const page = targets.find(t => t.type === 'page');
    assert.ok(page, 'no page target');
    cdp = new CDP(page.webSocketDebuggerUrl);
    await cdp.open();
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');

    async function runCase(name, spec) {
      activeCase = { ...spec, base };
      requests = [];
      active = 0;
      maxActive = 0;
      await cdp.send('Page.navigate', { url: `${base}/page?case=${name}` });
      await waitFor(async () => {
        const r = await cdp.send('Runtime.evaluate', {
          expression: `(() => {
            if (window.__caseId !== ${JSON.stringify(name)}) return false;
            const s = document.getElementById('nnw-zh-status');
            return !!(s && /已翻译|未译|翻译失败/.test(s.textContent));
          })()`,
          returnByValue: true,
        });
        return r.result.value === true;
      }, 10000, 'case ' + name);
      await new Promise(r => setTimeout(r, 80));
      const r = await cdp.send('Runtime.evaluate', {
        expression: `(() => {
          const descs = [...document.querySelectorAll('#bodyContainer .qo-description')];
          const directP = [...document.querySelectorAll('#bodyContainer > p')];
          const zhAfter = el => {
            const n = el && el.nextElementSibling;
            return !!(n && n.classList.contains('nnw-zh') && n.textContent.trim());
          };
          const zhTextAfter = el => {
            const n = el && el.nextElementSibling;
            return n && n.classList.contains('nnw-zh') ? n.textContent.trim() : '';
          };
          return {
            status: document.getElementById('nnw-zh-status').textContent,
            statusClass: document.getElementById('nnw-zh-status').className,
            trace: window.__trace,
            zhCount: document.querySelectorAll('.nnw-zh').length,
            titleZhCount: document.querySelectorAll('.articleTitle .nnw-zh').length,
            titleZh: (document.querySelector('.articleTitle h1') || {}).nextElementSibling?.textContent?.trim() || '',
            descs: descs.map(d => ({ text: d.textContent, nextZh: zhAfter(d), zh: zhTextAfter(d) })),
            descZhOrder: descs.map(d => zhTextAfter(d)),
            introPCount: directP.length,
            introZhCount: directP.filter((p, i) => i === 0 && zhAfter(p)).length,
            footerZhCount: directP.filter((p, i, a) => i === a.length - 1 && zhAfter(p)).length,
            links: [...document.querySelectorAll('a.qo-title')].map(a => ({ href: a.getAttribute('href'), text: a.textContent })),
            ps: [...document.querySelectorAll('#bodyContainer p')].filter(p => !p.closest('li')).map(p => ({ text: p.textContent, nextZh: zhAfter(p), zh: zhTextAfter(p) })),
            h2: [...document.querySelectorAll('#bodyContainer h2')].map(h => ({ text: h.textContent, nextZh: zhAfter(h), zh: zhTextAfter(h) })),
            normalLinks: [...document.querySelectorAll('#bodyContainer a')].map(a => a.getAttribute('href')),
          };
        })()`,
        returnByValue: true,
      });
      return { ...r.result.value, requests, maxActive };
    }

    const cjk = /[\u3400-\u9fff]/;

    // 1. QuantMashup: 4 descriptions translated, title/intro/links/order unchanged.
    const q = await runCase('quant', {
      fixture: FIXTURES.quant,
      title: 'Recent Quant Links from Quantocracy as of 12/17/2026',
      delay: () => 80,
    });
    assert.equal(q.status, '已翻译 7 段');
    assert.match(q.statusClass, /nnw-zh-ok/);
    assert.equal(q.zhCount, 7);
    assert.equal(q.titleZhCount, 1);
    assert.equal(q.introZhCount, 1);
    assert.equal(q.footerZhCount, 1);
    assert.equal(q.descs.length, 4);
    for (const d of q.descs) {
      assert.equal(d.nextZh, true, 'description must be followed by Chinese translation');
      assert.match(d.zh, cjk);
      assert.ok(d.text.length > 200, 'English description must remain in place');
      assert.ok(!cjk.test(d.text), 'description English text must be unchanged');
    }
    assert.equal(new Set(q.descs.map(d => d.zh)).size, 4, 'each description has its own translation');
    assert.deepEqual(q.descZhOrder, q.descs.map(d => d.zh));
    const expectedDesc = [...FIXTURES.quant.matchAll(/<div class="qo-description">(.*?)<\/div>/gs)].map(m => decodeHtml(m[1]));
    assert.deepEqual(q.descs.map(d => d.text), expectedDesc);
    const expectedLinks = [...FIXTURES.quant.matchAll(/<a class="qo-title" href="([^"]+)"[^>]*>(.*?)<\/a>/gs)].map(m => ({ href: m[1], text: decodeHtml(m[2]) }));
    assert.deepEqual(q.links, expectedLinks, 'link URLs, titles and order must be unchanged');
    assert.ok(q.titleZh && cjk.test(q.titleZh), 'title has one Chinese block');
    assert.equal(q.introPCount, 2, 'intro and footer paragraphs');
    assert.equal(q.requests.length, 7, 'one request per item');
    assert.ok(q.requests.every(r => r.texts.length === 1), 'each request contains one item');
    assert.deepEqual(q.requests.map(r => r.texts[0]).sort(), [
      'In this episode, listeners will discover Why an accurate forecast can lead to a losing trade: Stock prices may rise overnight following an earnings announcement and decline once the market opens. Investors who buy at the opening price can lose money even when the model correctly predicts that the stock will finish above the previous days close. How financial knowledge shapes quantitative',
      'Over the last five years, the consumer staples ETF XLP tended to come back when it strayed from its 100-day average. The further away it was, the larger the move back. A straddle is usually sold at the current price, wherever that is. I tested 266 weekly entries to see whether the distance from the average can tell you when to move the strike. Guess first: XLP is 5% below its 100-day average. How',
      'Recent Quant Links from Quantocracy as of 12/17/2026',
      'The post Recent Quant Links from Quantocracy as of 12/17/2026 appeared first on Quantocracy.',
      'This is a summary of links recently featured on Quantocracy as of Thursday, 12/17/2026. To see our most recent links, visit the Quant Mashup. Read on readers!',
      "AlgoTradingHub gives every account 19 ready-made strategies. We screened 14 of them on our own data, took the six best through a full backtest with spread, swap and risk sizing, and ran the strongest on four years it had never seen. It made $153 on $10,000. Short answer Do AlgoTradingHub's free strategy templates make money? Not in a way that passed our tests. We screened 14 of the 19",
      'Fund investors chase past returns. Old news. But do they also steer money away from funds most exposed to market-wide crash days? Yong Chen and Wenting Dai test this idea on 30 years of US fund flows, plus household brokerage accounts and funds abroad. Their verdict: yes, flows are negatively sensitive to the left-tail behavior of fund returns, but flows driven by tail behavior do not',
    ].sort());
    assert.ok(q.maxActive <= 8 && q.maxActive >= 4, 'bounded concurrency');
    const allRequested = q.requests.flatMap(r => r.texts);
    assert.equal(new Set(allRequested).size, 7, 'each candidate is requested once');
    assert.ok(q.trace.firstZhAt && q.trace.finalAt);

    // 2. Normal p-based article: all paragraphs and the h2 are translated once.
    const n = await runCase('normal', {
      fixture: FIXTURES.normal,
      title: 'A normal article about index fund costs',
      delay: () => 25,
    });
    assert.equal(n.status, '已翻译 5 段');
    assert.equal(n.zhCount, 5);
    assert.equal(n.titleZhCount, 1);
    assert.equal(n.ps.length, 3);
    assert.ok(n.ps.every(p => p.nextZh && cjk.test(p.zh)));
    assert.equal(n.h2.length, 1);
    assert.ok(n.h2[0].nextZh && cjk.test(n.h2[0].zh));
    assert.deepEqual(n.normalLinks, ['https://example.com/methodology']);

    // 3. Slow response: first block appears early; a slow chunk does not hold it back.
    const slow = await runCase('slow', {
      fixture: FIXTURES.quant,
      title: 'Recent Quant Links from Quantocracy as of 12/17/2026',
      delay: texts => texts.some(t => t.includes('consumer staples')) ? 500 : 20,
    });
    assert.equal(slow.status, '已翻译 7 段');
    assert.ok(slow.trace.firstZhAt, 'first translation visible');
    assert.ok(slow.trace.finalAt - slow.trace.firstZhAt > 250, 'first visible must precede the slow batch completion');
    assert.equal(slow.zhCount, 7);

    // 4. Bad JSON from one chunk: other chunks still complete; failures reported honestly.
    const bad = await runCase('badjson', {
      fixture: FIXTURES.quant,
      title: 'Recent Quant Links from Quantocracy as of 12/17/2026',
      delay: () => 20,
      respond: texts => texts.some(t => t.includes('consumer staples')) ? { status: 200, body: '{"translations": [' } : null,
    });
    assert.equal(bad.status, '已翻译 6/7 段，1 段未译');
    assert.match(bad.statusClass, /nnw-zh-error/);
    assert.equal(bad.zhCount, 6);
    assert.equal(bad.descs.filter(d => d.nextZh).length, 3, 'the other three descriptions still translate');

    // 5. Empty translation in a valid array: not inserted, not counted as success.
    const empty = await runCase('empty', {
      fixture: FIXTURES.quant,
      title: 'Recent Quant Links from Quantocracy as of 12/17/2026',
      delay: () => 20,
      respond: texts => ({ translations: texts.map(t => t.includes('consumer staples') ? '' : `中文译文：${t.slice(0, 30)}`) }),
    });
    assert.equal(empty.status, '已翻译 6/7 段，1 段未译');
    assert.match(empty.statusClass, /nnw-zh-error/);
    assert.equal(empty.zhCount, 6);
    const emptyDesc = empty.descs.find(d => d.text.includes('consumer staples'));
    assert.equal(emptyDesc.nextZh, false, 'empty translation must not be inserted');

    // 6. One chunk HTTP 500: other chunk still finishes.
    const partial = await runCase('partial', {
      fixture: FIXTURES.quant,
      title: 'Recent Quant Links from Quantocracy as of 12/17/2026',
      delay: () => 20,
      respond: texts => texts.some(t => t.includes('consumer staples')) ? { status: 500, body: { error: 'upstream down' } } : null,
    });
    assert.equal(partial.status, '已翻译 6/7 段，1 段未译');
    assert.match(partial.statusClass, /nnw-zh-error/);
    assert.equal(partial.zhCount, 6);
    assert.equal(partial.trace.statusEvents.some(e => /未译/.test(e.text)), true);

    console.log('template cases passed: quant, normal, slow, badjson, empty, partial');
  } finally {
    if (cdp) cdp.close();
    if (chrome.exitCode === null) {
      await new Promise(resolve => {
        chrome.once('exit', resolve);
        chrome.kill('SIGTERM');
        setTimeout(resolve, 2000);
      });
    }
    await new Promise(resolve => server.close(resolve));
    try {
      fs.rmSync(profile, { recursive: true, force: true, maxRetries: 3, retryDelay: 100 });
    } catch (_) {}
  }
}

main().catch(err => {
  console.error(err);
  process.exit(1);
});
