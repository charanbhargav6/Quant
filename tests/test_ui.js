const puppeteer = require('puppeteer');
(async () => {
  const errors = [];
  const browser = await puppeteer.launch();
  const page = await browser.newPage();
  page.on('console', msg => {
    console.log('PAGE LOG:', msg.text());
    if (msg.type() === 'error') errors.push('CONSOLE ERROR: ' + msg.text());
  });
  page.on('pageerror', error => {
    console.log('PAGE ERROR:', error.message);
    errors.push('PAGE ERROR: ' + error.message);
  });
  page.on('response', response => {
    if (!response.ok()) {
      console.log('NETWORK ERROR:', response.url(), response.status());
      if (response.status() >= 500) errors.push('HTTP ' + response.status() + ': ' + response.url());
    }
  });
  await page.goto('http://127.0.0.1:8765');
  await new Promise(r => setTimeout(r, 1000));
  const clicked = await page.evaluate(() => {
    const el = document.querySelector('[data-page="accounts"]');
    if (!el) return false;
    el.click();
    return true;
  });
  if (!clicked) errors.push('Missing [data-page="accounts"] element');
  await new Promise(r => setTimeout(r, 2000));
  await browser.close();
  if (errors.length > 0) {
    console.error('UI TEST FAILED:\n' + errors.join('\n'));
    process.exit(1);
  }
})();
