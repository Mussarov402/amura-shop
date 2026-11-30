// node cards/packaging/render.js → cards/packaging/out/<вариант>.png (печать ~300 dpi) и pack.pdf (все макеты, по странице на каждый)
let chromium; try { ({ chromium } = require('playwright')); } catch (e) { ({ chromium } = require('/opt/node22/lib/node_modules/playwright')); }
const path = require('path'), fs = require('fs'), http = require('http');
const V = { round: [1200, 1200], 'round-mono': [1200, 1200], rect: [1800, 600], 'rect-mono': [1800, 600], 'card-front': [1800, 1200], 'card-back': [1800, 1200] };
(async () => {
  // свой маленький сервер: из file:// браузер не даёт fetch('qr.svg')
  const root = path.dirname(__dirname);
  const srv = http.createServer((q, r) => { const f = path.join(root, decodeURIComponent(q.url.split('?')[0])); if (!f.startsWith(root) || !fs.existsSync(f)) { r.writeHead(404); return r.end(); }
    r.writeHead(200, { 'content-type': { '.svg': 'image/svg+xml', '.css': 'text/css', '.woff2': 'font/woff2', '.html': 'text/html' }[path.extname(f)] || 'application/octet-stream' }); fs.createReadStream(f).pipe(r); }).listen(0);
  const base = `http://127.0.0.1:${srv.address().port}/packaging/pack.html`;
  const out = path.join(__dirname, 'out'); fs.mkdirSync(out, { recursive: true });
  const b = await chromium.launch(), pdfs = [];
  for (const [v, [w, h]] of Object.entries(V)) {
    const p = await b.newPage({ viewport: { width: w, height: h } });
    await p.goto(`${base}?v=${v}`); await p.waitForSelector('body[data-ready]'); await p.evaluate(() => document.fonts.ready); await p.waitForTimeout(150);
    await p.screenshot({ path: path.join(out, v + '.png'), omitBackground: v.startsWith('round') });
    await p.pdf({ path: path.join(out, v + '.pdf'), width: w / 300 * 25.4 + 'mm', height: h / 300 * 25.4 + 'mm', printBackground: true, pageRanges: '1', scale: 96 / 300 });
    await p.close();
  }
  await b.close(); srv.close(); console.log('готово:', out);
})();
