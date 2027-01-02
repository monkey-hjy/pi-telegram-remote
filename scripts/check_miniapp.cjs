// Full offline WebView -> SCGI -> TopicHub replay. The Telegram launch and CLI are synthetic.
const {chromium, webkit} = require('playwright')
const {spawn} = require('node:child_process')
const {createConnection} = require('node:net')
const {once} = require('node:events')
const {createInterface} = require('node:readline')
const assert = require('node:assert/strict')
const fixture = `
import asyncio, json, os, secrets, sys, tempfile
from pathlib import Path
from dataclasses import replace
from tests.test_miniapp import signed, State, TopicHub, TopicWire, Bridge, FakePi, config
from pi_remote.web_gateway import start

async def main():
    with tempfile.TemporaryDirectory() as folder:
        cfg, project = config(Path(folder).resolve())
        key = secrets.token_hex(12)
        path = str(cfg.state / 'app.sock')
        os.environ['PI_REMOTE_MINIAPP_SOCKET'] = path
        db = State(cfg.state)
        hub = TopicHub(Bridge(replace(cfg,bot_token=key),db,TopicWire(),FakePi))
        hub.web = await start(hub)
        print(json.dumps([path,signed(key)]))
        await asyncio.to_thread(sys.stdin.read)
        await hub.web.close()
        await hub.shutdown()
        db.db.close()
asyncio.run(main())
`
const origin='https://example.org'
async function relay(socket,req) {
  const body=req.postDataBuffer()||Buffer.alloc(0)
  const params={CONTENT_LENGTH:String(body.length),SCGI:'1',REQUEST_METHOD:req.method(),
    PATH_INFO:new URL(req.url()).pathname,HOST:'example.org',ORIGIN:origin,CONTENT_TYPE:'application/json'}
  const h=Buffer.from(Object.entries(params).flat().join('\0')+'\0')
  const conn=createConnection(socket)
  await once(conn,'connect')
  conn.write(Buffer.concat([Buffer.from(h.length+':'),h,Buffer.from(','),body]))
  const chunks=[]
  for await(const d of conn)chunks.push(d)
  const full=Buffer.concat(chunks)
  const end=full.indexOf('\r\n\r\n')
  const head=full.subarray(0,end).toString()
  return {status:Number(head.match(/Status: (\d+)/)[1]),contentType:head.match(/Content-Type: (.+)\r/)[1],body:full.subarray(end+4)}
}
async function run(){
  const py=spawn(process.env.PYTHON||'python3.12',['-B','-u','-c',fixture],{stdio:['pipe','pipe','inherit']})
  let browser
  try{
    const stdout=createInterface({input:py.stdout})
    const [line]=await Promise.race([once(stdout,'line'),once(py,'exit').then(()=>{throw Error('fixture stopped')})])
    const [socket,init]=JSON.parse(line)
    browser=process.env.WEBKIT?await webkit.launch():await chromium.launch({channel:process.env.CHROME_CHANNEL||'chrome'})
    const page=await browser.newPage({viewport:{width:390,height:844}})
    const errors=[]
    page.on('pageerror',e=>errors.push(e.message))
    page.setDefaultTimeout(4500)
    await page.route('**/*',async route=>{
      const req=route.request()
      if(req.url().startsWith('https://telegram.org/js/')){
        return route.fulfill({contentType:'text/javascript',body:`window.Telegram={WebApp:{
          initData:${JSON.stringify(init)},isVersionAtLeast:()=>false,onEvent(){},ready(){},expand(){}}}`})
      }
      if(!req.url().startsWith(origin+'/'))return route.abort()
      return route.fulfill(await relay(socket,req))
    })
    const action=name=>page.locator('[data-do="'+name+'"]:visible').first()
    const click=name=>action(name).click()
    await page.goto(origin)
    await page.locator('.mobile-project').waitFor()
    await click('new')
    await click('browse')
    await action('create-form').click()
    await click('existing')
    await click('choose-project')
    await page.fill('#title','检查 <列表>')
    await click('create')
    await page.locator('#message').waitFor()
    assert.equal(await page.locator('.detail-head h1').innerText(),'检查 <列表>')
    const send=async text=>{await page.fill('#message',text);await click('send')}
    await send('测试消息')
    await action('stop').waitFor()
    await send('第二条')
    await click('promote')
    await page.locator('.mine').nth(1).waitFor()
    assert.equal(await page.locator('.queued').count(),0)
    await click('stop')
    await click('confirm')
    await page.locator('.stopping').first().waitFor()
    await click('home')
    for(const width of [320,390,768,1024,1366]){
      await page.setViewportSize({width,height:800})
      await action('detail').waitFor()
      assert.equal(await page.evaluate(()=>document.body.scrollWidth<=innerWidth),true)
    }
    assert.deepEqual(errors,[])
    console.log('Mini App replay passed')
  }finally{
    if(browser)await browser.close()
    py.stdin.end()
  }
}
run().catch(e=>{console.error(e);process.exitCode=1})
