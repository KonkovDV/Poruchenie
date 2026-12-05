// Робот-покупатель: платит ссылку ЮKassa тестовой картой в браузере без окна.
//
//     node scripts/pay_test.cjs "<ссылка на оплату>" [номер тестовой карты]
//
// Нужен Playwright для Node.js с установленным Chromium. Карта по умолчанию — тестовая
// 5555 5555 5555 4444: в тестовом магазине она платит без 3-D Secure. Только для тестового
// магазина: настоящие карты сюда не передавайте.
//
// Печатает одно слово и код выхода: paid (0), failed: <текст страницы> (1), unknown: <адрес> (2).

"use strict";

const { chromium } = require("playwright");

const TEST_CARD = "5555555555554444";
const DESKTOP =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";
const CHECKS = 12;
const STEP_MS = 5000;
const MAX_RETRIES = 2;

async function pay(url, card) {
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({
      viewport: { width: 1000, height: 1100 },
      locale: "ru-RU",
      userAgent: DESKTOP,
    });
    const page = await context.newPage();
    await page.goto(url, { waitUntil: "networkidle", timeout: 60000 });
    await page.getByText("Банковская карта").first().click();
    await page.waitForSelector('input[name="card-number"]', { timeout: 30000 });
    await page.fill('input[name="card-number"]', card);
    await page.fill('input[name="expiry-month"]', "12");
    await page.fill('input[name="expiry-year"]', "30");
    await page.fill('input[name="security-code"]', "123");
    const submit = '[data-qa="confirm-payment-button"], button[type="submit"]';
    await page.click(submit);
    let retries = 0;
    for (let i = 0; i < CHECKS; i += 1) {
      await page.waitForTimeout(STEP_MS);
      if (page.url().includes("/success")) return ["paid", 0];
      const text = (await page.innerText("body").catch(() => "")).replace(/\s+/g, " ");
      const failure = text.match(/Не сработало.{0,80}|Платёж не прош[её]л.{0,80}/);
      if (!failure) continue;
      // Страница сама просит «попробуйте ещё раз» при техническом сбое — повторяем до двух раз.
      if (failure[0].includes("технический сбой") && retries < MAX_RETRIES) {
        retries += 1;
        await page.click(submit).catch(() => undefined);
        continue;
      }
      return [`failed: ${failure[0]}`, 1];
    }
    if (process.env.PAY_TEST_SCREENSHOT) await page.screenshot({ path: process.env.PAY_TEST_SCREENSHOT });
    return [`unknown: ${page.url().split("?")[0]}`, 2];
  } finally {
    await browser.close();
  }
}

async function main() {
  const [url, card = TEST_CARD] = process.argv.slice(2);
  if (!url || !url.startsWith("https://yoomoney.ru/checkout/")) {
    console.error("нужна ссылка на оплату вида https://yoomoney.ru/checkout/…");
    process.exit(2);
  }
  const [word, code] = await pay(url, card);
  console.log(word);
  process.exit(code);
}

main();
