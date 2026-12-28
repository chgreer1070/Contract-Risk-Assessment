#!/usr/bin/env node
/**
 * a11y.mjs - Automated accessibility scan of the contract dashboard.
 *
 * Serves pages locally (Chart.js from node_modules, as smoke.mjs does),
 * renders them in headless Chromium, and runs axe-core against WCAG 2.0/2.1/2.2
 * A and AA rules. Fails (exit 1) on any serious or critical violation.
 *
 * Scans:
 *   1. Default template (contract_visualization.html)
 *   2. Generated cra03_demand_exposure manufacturing dashboard
 *   3. Generated cra04_pricing_exposure manufacturing dashboard
 *
 *   node .claude/skills/run-contract-risk-assessment/a11y.mjs
 */
import { chromium } from 'playwright';
import axePkg from '@axe-core/playwright';
import { resolve, dirname } from 'path';
import { fileURLToPath } from 'url';
import { createServer } from 'http';
import { readFile, mkdtemp, writeFile } from 'fs/promises';
import { extname } from 'path';
import { tmpdir } from 'os';
import { spawnSync } from 'child_process';

const AxeBuilder = axePkg.default || axePkg;
const __dirname = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(__dirname, '..', '..', '..');
const PORT = 8789;
const MIME = { '.html': 'text/html', '.js': 'application/javascript', '.css': 'text/css', '.json': 'application/json' };

function startServer(routes) {
  return new Promise((res) => {
    const srv = createServer(async (req, resp) => {
      let filePath;
      if (routes[req.url]) filePath = routes[req.url];
      else if (req.url.includes('chart')) filePath = resolve(ROOT, 'node_modules/chart.js/dist/chart.umd.js');
      else filePath = resolve(ROOT, req.url.slice(1));
      try {
        let data = await readFile(filePath, 'utf8');
        if (filePath.endsWith('.html')) {
          data = data.replace(
            /<script src="https:\/\/cdn\.jsdelivr\.net\/npm\/chart\.js@[^"]*"[^>]*><\/script>/,
            '<script src="/chart.umd.js"></script>'
          );
        }
        resp.writeHead(200, { 'Content-Type': MIME[extname(filePath)] || 'text/plain' });
        resp.end(data);
      } catch { resp.writeHead(404); resp.end('Not found'); }
    });
    srv.listen(PORT, () => res(srv));
  });
}

async function scanPage(page, name) {
  console.log(`Scanning page: ${name}`);
  const results = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'])
    .analyze();
  const order = { critical: 0, serious: 1, moderate: 2, minor: 3 };
  const violations = results.violations.slice().sort((a, b) => (order[a.impact] ?? 9) - (order[b.impact] ?? 9));
  if (violations.length === 0) {
    console.log(`axe-core (${name}): no WCAG 2.0/2.1/2.2 A/AA violations found.`);
  } else {
    for (const v of violations) {
      console.log(`[${(v.impact || 'n/a').toUpperCase()}] ${v.id}: ${v.help} (${v.nodes.length} node(s))`);
      console.log(`   ${v.helpUrl}`);
      v.nodes.slice(0, 3).forEach(n => console.log(`   - ${n.target.join(' ')}`));
    }
  }
  const blocking = violations.filter(v => v.impact === 'serious' || v.impact === 'critical');
  console.log(`Summary (${name}): ${violations.length} total violation type(s), ${blocking.length} serious/critical.`);
  return blocking.length;
}

function generateGoldenDashboard(caseStem, outPath) {
  const casePath = resolve(ROOT, `golden/cases/${caseStem}.json`);
  const py = `
import json, sys
from pathlib import Path
sys.path.insert(0, ${JSON.stringify(ROOT)})
from generate_dashboard import generate_dashboard_html
case = json.loads(Path(${JSON.stringify(casePath)}).read_text())
html = generate_dashboard_html(case['state'])
Path(${JSON.stringify(outPath)}).write_text(html, encoding='utf-8')
print('wrote', ${JSON.stringify(outPath)})
`;
  const result = spawnSync('python3', ['-c', py], { encoding: 'utf-8' });
  if (result.status !== 0) {
    throw new Error(`Failed to generate ${caseStem} dashboard: ${result.stderr || result.stdout}`);
  }
}

async function main() {
  const tmp = await mkdtemp(resolve(tmpdir(), 'cra04-a11y-'));
  const cra03Path = resolve(tmp, 'cra03_demand_exposure.html');
  const cra04Path = resolve(tmp, 'cra04_pricing_exposure.html');
  generateGoldenDashboard('cra03_demand_exposure', cra03Path);
  generateGoldenDashboard('cra04_pricing_exposure', cra04Path);

  const routes = {
    '/': resolve(ROOT, 'contract_visualization.html'),
    '/cra03_demand_exposure.html': cra03Path,
    '/cra04_pricing_exposure.html': cra04Path,
  };
  const server = await startServer(routes);
  const browser = await chromium.launch({ args: ['--no-sandbox', '--disable-gpu'] });
  const context = await browser.newContext({ viewport: { width: 1600, height: 1200 } });

  let blockingTotal = 0;

  const defaultPage = await context.newPage();
  await defaultPage.goto(`http://localhost:${PORT}/`, { waitUntil: 'networkidle', timeout: 30000 });
  await defaultPage.waitForSelector('.clause-card', { timeout: 15000 });
  await defaultPage.waitForTimeout(1000);
  blockingTotal += await scanPage(defaultPage, 'default template (contract_visualization.html)');
  await defaultPage.close();

  const cra03Page = await context.newPage();
  await cra03Page.goto(`http://localhost:${PORT}/cra03_demand_exposure.html`, {
    waitUntil: 'networkidle', timeout: 30000,
  });
  await cra03Page.waitForSelector('#demandCommitmentsPanel', { timeout: 15000 });
  await cra03Page.waitForTimeout(1000);
  blockingTotal += await scanPage(cra03Page, 'cra03_demand_exposure dashboard');
  await cra03Page.close();

  const cra04Page = await context.newPage();
  await cra04Page.goto(`http://localhost:${PORT}/cra04_pricing_exposure.html`, {
    waitUntil: 'networkidle', timeout: 30000,
  });
  await cra04Page.waitForSelector('#pricingPaymentPanel', { timeout: 15000 });
  await cra04Page.waitForTimeout(1000);
  blockingTotal += await scanPage(cra04Page, 'cra04_pricing_exposure dashboard');
  await cra04Page.close();

  await browser.close();
  server.close();

  console.log(
    `\nPages scanned: default template (contract_visualization.html), `
    + `cra03_demand_exposure dashboard, cra04_pricing_exposure dashboard`
  );
  console.log(blockingTotal === 0 ? 'ACCESSIBILITY CHECK PASSED' : 'ACCESSIBILITY CHECK FAILED');
  process.exit(blockingTotal === 0 ? 0 : 1);
}

main().catch(err => { console.error('a11y scan failed:', err.message); process.exit(1); });
