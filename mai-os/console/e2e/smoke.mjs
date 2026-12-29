// Browser smoke test against a freshly started server (MAIOS_AUTOPLAY unset => starts paused).
// Usage: node e2e/smoke.mjs [url]   (needs playwright; see the CI job)
import {createRequire} from 'node:module';
const require = createRequire(import.meta.url);
const {chromium} = require('playwright');

const URL = process.argv[2] ?? 'http://localhost:8000';
const fail = (m) => {
  console.error('SMOKE FAIL:', m);
  process.exit(1);
};

const browser = await chromium.launch({
  args: ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--ignore-gpu-blocklist'],
});
const page = await browser.newPage({viewport: {width: 1600, height: 900}});
const errors = [];
page.on('console', (m) => m.type() === 'error' && errors.push(m.text()));
page.on('pageerror', (e) => errors.push(String(e)));

await page.goto(URL);
await page.getByText('연결됨').first().waitFor({timeout: 15000});
await page.locator('.unit', {hasText: 'AUV-1'}).waitFor();

// the 3D canvas actually painted something
await page.waitForTimeout(1500);
const painted = await page.evaluate(() => {
  const c = document.querySelector('canvas');
  if (!c) return false;
  const gl = c.getContext('webgl2') || c.getContext('webgl');
  if (!gl) return false;
  const px = new Uint8Array(4 * 64 * 64);
  gl.readPixels(Math.floor(c.width / 2) - 32, Math.floor(c.height / 2) - 32, 64, 64, gl.RGBA, gl.UNSIGNED_BYTE, px);
  return px.some((v, i) => i % 4 !== 3 && v > 0);
});
if (!painted) fail('3D canvas is empty');

// run: resume and watch the clock advance
const clock = page.locator('.clock .v');
const t0 = await clock.innerText();
await page.getByRole('button', {name: '재개', exact: true}).click();
await page.getByRole('button', {name: '일시정지'}).waitFor();
await page.waitForTimeout(2500);
const t1 = await clock.innerText();
if (t0 === t1) fail(`mission clock did not advance (${t0})`);
await page.getByRole('button', {name: '일시정지'}).click();
await page.getByRole('button', {name: '재개', exact: true}).waitFor();

// approve the initial plan and see it in the feed
await page.locator('.prop').getByRole('button', {name: '승인', exact: true}).first().click();
await page.getByText('승인 대기 중인 제안이 없습니다').waitFor({timeout: 10000});
await page.getByText('제안 승인').first().waitFor({timeout: 10000});

// selecting a unit shows its detail
await page.locator('.unit', {hasText: 'AUV-2'}).click();
await page.locator('.assetp h2', {hasText: 'AUV-2'}).waitFor();

// a submarine's way home: the operator sets the depth, and the approver sees it
await page.locator('.orders').getByRole('button', {name: '귀환', exact: true}).click();
await page.getByLabel('귀환 수심').fill('7');
await page.getByRole('button', {name: '귀환 요청', exact: true}).click();
await page.locator('.prop', {hasText: '수심 7 m'}).waitFor({timeout: 10000});

await browser.close();
if (errors.length) fail(`browser errors: ${errors.join(' | ')}`);
console.log('smoke ok');
