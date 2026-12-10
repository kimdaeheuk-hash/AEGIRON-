// Smoke test against a running server (default http://localhost:8000):
// the page loads without errors, the fleet is listed, and the approve button works.
// usage: node e2e/smoke.mjs [baseUrl] [screenshotPath]
import {createRequire} from 'node:module';
const require = createRequire(import.meta.url);
const {chromium} = require('playwright');

const base = process.argv[2] ?? 'http://localhost:8000';
const shot = process.argv[3];
const errors = [];
const fail = (m) => {
  console.error('FAIL:', m);
  process.exitCode = 1;
};

const browser = await chromium.launch({args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--ignore-gpu-blocklist']});
const page = await browser.newPage({viewport: {width: 1600, height: 900}, deviceScaleFactor: 1});
page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
page.on('console', (m) => m.type() === 'error' && errors.push(`console: ${m.text()}`));
page.on('requestfailed', (r) => errors.push(`requestfailed: ${r.url()}`));

await page.goto(base);
await page.getByText('연결됨').first().waitFor({timeout: 15000});
for (const id of ['AUV-1', 'AUV-2', 'AUV-3', 'AUV-4']) {
  await page.getByRole('button', {name: id}).first().waitFor({timeout: 10000}).catch(() => fail(`fleet row ${id} missing`));
}

// the 3D canvas drew something (not a blank frame)
const painted = await page.evaluate(() => {
  const c = document.querySelector('canvas');
  if (!c) return false;
  const g = document.createElement('canvas');
  g.width = 64; g.height = 64;
  const ctx = g.getContext('2d');
  ctx.drawImage(c, 0, 0, 64, 64);
  const d = ctx.getImageData(0, 0, 64, 64).data;
  let lit = 0;
  for (let i = 0; i < d.length; i += 4) if (d[i] + d[i + 1] + d[i + 2] > 60 && d[i + 3] > 0) lit++;
  return lit > 40;
});
if (!painted) fail('3D canvas is blank');

// the simulation starts paused; resume it and watch the clock move
const clock = () => page.locator('text=/^T\\+\\d\\d:\\d\\d:\\d\\d$/').first().textContent();
const t0 = await clock();
await page.getByRole('button', {name: '재개'}).click();
await page.waitForFunction((t) => [...document.querySelectorAll('*')].some((e) => e.children.length === 0 && /^T\+\d\d:\d\d:\d\d$/.test(e.textContent ?? '') && e.textContent !== t), t0, {timeout: 10000}).catch(() => fail('sim clock did not advance'));

await page.getByRole('button', {name: '일시정지'}).click(); // keep the event log still while we check it

// approval inbox: approve the initial plan
await page.getByText(/^승인함/).first().click();
const approve = page.getByRole('button', {name: '승인', exact: true}).first();
await approve.waitFor({timeout: 10000}).catch(() => fail('no approve button'));
await approve.click();
await page.getByText('승인 대기 중인 제안이 없습니다').first().waitFor({timeout: 10000}).catch(() => fail('proposal still open after approving'));

// the decision shows up in the event log
await page.getByText('이벤트', {exact: true}).first().click();
await page.getByText('PROPOSAL_DECIDED').first().waitFor({timeout: 10000}).catch(() => fail('PROPOSAL_DECIDED not in event log'));

if (shot) await page.screenshot({path: shot});
if (errors.length) fail(errors.join('\n'));
await browser.close();
if (!process.exitCode) console.log('smoke test passed');
