const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const [port, scene, directory] = process.argv.slice(2);
(async () => {
 const browser = await chromium.launch({channel:'chrome', headless:true});
 try {
  for(const [width,height] of [[1366,768],[1920,1080]]) {
   const page=await browser.newPage({viewport:{width,height},reducedMotion:'reduce'});
   const errors=[];
   page.on('pageerror',error=>errors.push(error.message));
   const capture=name=>page.screenshot({path:directory+'/'+name+'-'+width+'.png',animations:'disabled'});
   await page.goto('http://127.0.0.1:'+port);
   await page.locator('.ops').waitFor({timeout:4000}).catch(async e=>{
     console.error(errors,(await page.locator('body').innerText()).slice(0,350));throw e;
   });
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
   await capture(scene);
   if(scene==='empty') {
    await page.click('#getting-started summary');
    assert(await page.locator('#tour-example').isDisabled());
    await page.click('#getting-started summary');
    await page.click('[data-action="create"]');
    await page.click('.form-advanced summary');
    await page.selectOption('[name=policy]','adaptive');
    assert.equal(await page.inputValue('[name=policy]'),'adaptive');
    await page.keyboard.press('Escape');
    await page.route('**/api/status',route=>route.abort());
    await page.locator('#connection-notice').waitFor({timeout:4000});
    await capture('offline');
   } else {
    const waiting=page.locator('.ops-list:first-child button').first();
    assert((await waiting.boundingBox()).y<height-30);
    await waiting.click();
    await page.locator('.route-table').waitFor({timeout:3000});
    await page.keyboard.press('Escape');
    const failure=page.locator('.ops-list button').filter({hasText:'失败'}).first();
    await failure.click();
    await page.locator('.route-detail li:nth-child(3)').waitFor({timeout:3000});
    await capture('failure');
    await page.keyboard.press('Escape');
    const retry=page.locator('.ops-list button').filter({hasText:'2 次执行'}).first();
    const id=await retry.getAttribute('data-detail');
    const trace=await page.evaluate(id=>fetch('/api/tasks/'+id+'/trace').then(r=>r.json()),id);
    assert.deepEqual(trace.trace.map(t=>t.state),['expired','completed']);
    assert.equal(await page.locator('.run-bar[data-detail="'+id+'"]').count(),2);
    const events=await page.evaluate(()=>fetch('/api/status').then(r=>r.json()));
    assert(events.events.some(e=>e.kind==='recovery' && e.message.includes(id)));
    const chart=events.activity.timeline.filter(e=>e.id===id);
    for(const row of trace.trace){
     const entry=chart.find(e=>e.attempt===row.attempt);
     for(const k of ['start','end','state','slot','worker']) assert.equal(entry[k],row[k]);
    }
    await retry.click();
    await page.locator('.route-detail li:nth-child(2)').waitFor({timeout:3000});
    const ui=await page.locator('.route-detail').innerText();
    for(const label of ['规则回退','租约到期','暂停接单','edge-b']) assert(ui.includes(label),label);
    await page.locator('.route-detail').scrollIntoViewIfNeeded();
    await capture('retry');
    await page.keyboard.press('Escape');
    await page.click('[data-range="300"]');
    assert.equal(await page.locator('[data-range="300"]').getAttribute('aria-pressed'),'true');
    await page.click('#getting-started summary');
    await page.click('#npc-start');
    await page.locator('#npc-tour').waitFor({timeout:3000});
    await page.keyboard.press('Escape');
   }
   assert.deepEqual(errors,[]);
   console.log(scene,width,'passed');
   await page.close();
  }
 } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1});
