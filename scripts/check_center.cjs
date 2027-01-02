// Optional offline browser check. Run with Playwright and Chrome installed.
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { chromium } = require('playwright')
const html = readFileSync(join(__dirname, '../pi_remote/center.html'), 'utf8')

;(async () => {
  const browser = await chromium.launch({channel: process.env.CHROME_CHANNEL || 'chrome'})
  try {
    const page = await browser.newPage({offline: true})
    const errors = []
    page.on('pageerror', err => errors.push(err.message))
    page.on('request', req => errors.push(req.resourceType()))
    await page.evaluate(() => {
      window.calls = []
      window.TelegramWidget = {
        chatData: JSON.stringify({
          v: 'test', u: 'sample_bot', p: 0, n: 2, count: 6,
          t: ['Codex','Pi','Claude','Agy','Pi'].map((name, i) =>
            [i+10, Math.min(i,3), ['检查订单导出','很长的名字'.repeat(6),'<b>待复核</b>','合并变更','版面审阅'][i],
             name, ['等待回答','运行中 · 排队 3','已完成','空闲','空闲'][i]])
        }),
        request: async data => { calls.push(data); return {result: '已收到'} },
        onEvent: (key, fn) => { if(key === 'chatDataChanged') window.refresh = fn },
        openTelegramLink: url => calls.push(url)
      }
    })
    await page.setContent(html)
    for (const width of [200,240,280,320,375,430,600]) {
      await page.setViewportSize({width, height:600})
      assert.equal(await page.locator('.row').count(), 5)
      assert.equal(await page.locator('strong').nth(2).innerText(), '<b>待复核</b>')
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth &&
        document.body.getBoundingClientRect().bottom <= 600), 'viewport ' + width)
    }
    await page.locator('.row').first().click()
    await page.locator('#new').click()
    await page.getByText('下页 ›').click()
    await page.getByText('筛选').click()
    assert.deepEqual(await page.evaluate(() => window.calls),
      ['https://t.me/sample_bot/10','cc:test:new','cc:test:next','cc:test:filter'])
    await page.evaluate(() => {
      TelegramWidget.chatData = JSON.stringify({v:'next',p:0,n:1,t:[],count:0})
      refresh()
    })
    assert.equal(await page.locator('.row').count(), 0)
    assert.deepEqual(errors, [])
    console.log('Widget passed seven widths, four tap actions and an in-place refresh.')
  } finally {
    await browser.close()
  }
})().catch(e => { console.error(e); process.exitCode = 1 })
