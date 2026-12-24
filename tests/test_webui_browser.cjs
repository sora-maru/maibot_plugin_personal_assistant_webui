// Uses the original Host CSP/SDK/iframe permissions with the actual Python plugin.
// Environment: PLAYWRIGHT_MODULE, BROWSER_EXECUTABLE, MAIBOT_HOST_ROOT, SDK_ROOT, TEST_PYTHON.
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(__dirname, '..');
const hostRoot = path.resolve(process.env.MAIBOT_HOST_ROOT);
const sdkRoot = path.resolve(process.env.SDK_ROOT);

async function main() {
  const backend = spawn(process.env.TEST_PYTHON || 'python', ['-B', '-u', path.join(__dirname, 'serve_webui.py'),
    '--host-root', hostRoot, '--sdk-root', sdkRoot], {stdio:['ignore', 'pipe', 'pipe']});
  let browser;
  try {
    const url = await new Promise((resolve, reject) => {
      let stdout = '', stderr = '';
      const timer = setTimeout(() => reject(new Error('Test backend startup timed out: ' + stderr)), 20000);
      backend.stderr.on('data', data => {stderr += data;});
      backend.stdout.on('data', data => {
        stdout += data;
        const match = stdout.match(/SERVER_URL=(http:\/\/127\.0\.0\.1:\d+)/);
        if(match){clearTimeout(timer);resolve(match[1]);}
      });
      backend.once('error', error => {clearTimeout(timer);reject(error);});
      backend.once('exit', code => {clearTimeout(timer);reject(new Error(`Test backend exited ${code}: ${stderr}`));});
    });
    browser = await chromium.launch({headless:true, ...(process.env.BROWSER_EXECUTABLE ? {executablePath:process.env.BROWSER_EXECUTABLE} : {})});
    const host = await browser.newPage({viewport:{width:1440,height:1000}});
    const errors = [];
    host.on('pageerror', error => errors.push(error.message));
    host.on('console', message => {if(message.text().includes('Ignored call to'))errors.push(message.text());});
    await host.goto(url);
    await host.setContent('<style>html,body{margin:0;height:100%;display:flex;flex-direction:column}iframe{border:0;width:100%;flex:1;min-height:0;display:block}</style><iframe id="plugin" sandbox="allow-scripts allow-forms"></iframe>');
    const source = fs.readFileSync(path.join(hostRoot,'dashboard/src/lib/plugin-custom-page.ts'),'utf8').replace(/\r\n/g,'\n');
    const policyText = source.match(/const POLICY =([\s\S]*?)\n\nconst SDK/)[1];
    const policy = [...policyText.matchAll(/"([^"]*)"/g)].map(match=>match[1]).join('');
    const sdk = source.match(/const SDK = `([\s\S]*?)`\n\nexport function customPageDocument/)[1].replace('__MAIBOT_NONCE__','"test-nonce"');
    const document = `<!doctype html><html><head><meta http-equiv="Content-Security-Policy" content="${policy}"><script>${sdk}</script></head><body>${fs.readFileSync(path.join(root,'webui/index.html'),'utf8')}</body></html>`;
    await host.evaluate(document => {
      const iframe = window.document.querySelector('iframe');
      let activePort = null;
      const sendViewport = () => {
        if(!activePort)return;
        const bounds = iframe.getBoundingClientRect();
        activePort.postMessage({type:'viewport',top:Math.max(0,-bounds.top),height:Math.max(1,Math.min(bounds.bottom,window.innerHeight)-Math.max(0,bounds.top))});
      };
      window.addEventListener('resize', sendViewport);
      window.addEventListener('message', event => {
        if(event.data?.type!=='maibot:ready')return;
        const channel=new MessageChannel();
        activePort=channel.port1;
        channel.port1.onmessage=async event=>{
          const message=event.data;if(!message.id)return;
          try{
            const response=await fetch('/rpc',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(message)});
            channel.port1.postMessage({id:message.id,...await response.json()});
          }catch(error){channel.port1.postMessage({id:message.id,error:error.message});}
        };
        event.source.postMessage({type:'maibot:connect',page:{layout:'viewport'},context:{language:'zh-CN',theme:'dark',dashboardStyle:'modern',styles:''},fonts:[]},'*',[channel.port2]);
        sendViewport();
      });
      iframe.srcdoc=document;
    }, document);
    const page = host.frameLocator('#plugin');
    await page.locator('#count').filter({hasText:'0 条'}).waitFor();
    await page.locator('#add').click();
    await page.locator('#task-text').fill('每日喝水 <script>danger</script>');
    await page.locator('#user-id').fill('10001');
    await page.locator('#repeat-rule').selectOption('daily');
    await page.locator('#save').click();
    await page.locator('#editor').waitFor({state:'hidden'});
    await page.locator('#rows tr').filter({hasText:'每日喝水'}).waitFor();
    assert.equal(await page.locator('#rows script').count(),0);
    await page.locator('[data-edit]').click();
    await page.locator('#task-text').fill('每天开会');
    await page.locator('#save').click();
    await page.locator('#editor').waitFor({state:'hidden'});
    await page.locator('#rows tr').filter({hasText:'每天开会'}).waitFor();
    await page.locator('#repeat').selectOption('once');
    await page.locator('#rows .empty').waitFor();
    await page.locator('#repeat').selectOption('daily');
    await page.locator('[data-delete]').waitFor();
    await page.locator('[data-delete]').click();
    await page.locator('#keep-task').click();
    assert.equal(await page.locator('#rows [data-delete]').count(),1);

    await host.setViewportSize({width:390,height:480});
    await page.locator('[data-edit]').click();
    const formBounds = await page.locator('#editor').boundingBox();
    const saveBounds = await page.locator('#save').boundingBox();
    assert(formBounds.y >= 0 && formBounds.y + formBounds.height <= 480);
    assert(saveBounds.y >= 0 && saveBounds.y + saveBounds.height <= 480);
    await page.locator('#remind-at').fill('2020-01-01T10:00');
    await page.locator('#save').click();
    await page.locator('#form-error').filter({hasText:'提醒时间必须晚于当前时间'}).waitFor();
    await page.locator('#cancel-form').click();
    const bodyWidth = await page.locator('body').evaluate(element=>element.scrollWidth);
    assert(bodyWidth <= 390, `Body overflows: ${bodyWidth}`);
    await page.locator('[data-delete]').click();
    await page.locator('#confirm-delete').click();
    await page.locator('#delete-dialog').waitFor({state:'hidden'});
    await page.locator('#rows .empty').waitFor();
    const emptyWidth = await page.locator('.table-wrap').evaluate(element=>({scroll:element.scrollWidth,client:element.clientWidth}));
    assert(emptyWidth.scroll <= emptyWidth.client + 1, 'Empty state must remain visible without horizontal scrolling');
    await host.evaluate(async()=>{await fetch('/fixtures',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});});
    for(const viewport of [{width:1440,height:1000},{width:390,height:480}]){
      await host.setViewportSize(viewport);
      await page.locator('#repeat').selectOption('all');
      await page.locator('#status').selectOption('pending');
      await page.locator('#refresh').click();
      await page.locator('[data-edit="invalid-time"]').click();
      const defaultTime=await page.locator('#remind-at').inputValue();
      const seconds=(new Date(defaultTime).getTime()-Date.now())/1000;
      assert(seconds>3500&&seconds<=3600,'Invalid time must default to one hour ahead');
      await page.locator('#cancel-form').click();
      await page.locator('[data-edit="invalid-time"]').click();
      await page.locator('#save').click();
      await page.locator('#editor').waitFor({state:'hidden'});
      assert(!(await page.locator('#rows tr').filter({hasText:'时间损坏待修复'}).textContent()).includes('1970'));
      for(const rule of ['weekly','daily']){
        await page.locator('#add').click();
        await page.locator('#task-text').fill(rule+' 新周期任务');
        await page.locator('#user-id').fill('10001');
        await page.locator('#repeat-rule').selectOption(rule);
        if(rule==='weekly'){
          await page.locator('#repeat-weekdays input[value="0"]').check();
          await page.locator('#repeat-weekdays input[value="4"]').check();
        }
        const footer=await page.locator('#save').boundingBox();
        assert(footer.y>=0&&footer.y+footer.height<=viewport.height,'Save button remains reachable');
        await page.locator('#save').click();
        await page.locator('#editor').waitFor({state:'hidden'});
        const row=page.locator('#rows tr').filter({hasText:rule+' 新周期任务'});
        await row.waitFor();
        assert((await row.textContent()).includes(rule==='weekly'?'每周一、五':'每日'));
        await row.locator('[data-pause]').click();
        await page.locator('#status').selectOption('paused');
        await row.locator('[data-pause]').filter({hasText:'恢复'}).waitFor();
        await row.locator('[data-edit]').click();
        await page.locator('#cancel-form').click();
        await row.locator('[data-pause]').click();
        await page.locator('#status').selectOption('pending');
        await row.locator('[data-pause]').filter({hasText:'暂停'}).waitFor();
        await row.locator('[data-delete]').click();
        await page.locator('#keep-task').click();
        await row.locator('[data-delete]').click();
        await page.locator('#confirm-delete').click();
        await page.locator('#delete-dialog').waitFor({state:'hidden'});
      }
      await page.locator('#cleanup').click();
      await page.locator('#cancel-cleanup').click();
      await page.locator('#status').selectOption('failed');
      const failedRow = page.locator('#rows tr').filter({hasText:'发送失败待重试'});
      await failedRow.waitFor();
      assert((await failedRow.textContent()).includes('连接超时'));
      assert((await failedRow.textContent()).includes('重试 2/2'));
      await failedRow.locator('[data-retry]').click();
      await page.locator('#status').selectOption('pending');
      await page.locator('#rows tr').filter({hasText:'发送失败待重试'}).waitFor();

      // 验证附件查看弹窗（图片 + 文件，严格 CSP 无报错）
      await page.locator('[data-media="media-task"]').click();
      await page.locator('#media-dialog img.media-img').waitFor();
      assert((await page.locator('#media-list').textContent()).includes('说明书.pdf'));
      await page.locator('#media-dialog [data-close="media-dialog"]').first().click();
      await page.locator('#media-dialog').waitFor({state:'hidden'});

      // 验证快捷时间 + monthly / interval 创建、回填与筛选
      await page.locator('#add').click();
      await page.locator('[data-quick="900"]').click();
      const quickVal = await page.locator('#remind-at').inputValue();
      const quickDiff = (new Date(quickVal).getTime() - Date.now()) / 1000;
      assert(quickDiff > 780 && quickDiff <= 960, `Quick 15m out of range: ${quickDiff}`);
      await page.locator('#task-text').fill('月度账单');
      await page.locator('#user-id').fill('10001');
      await page.locator('#repeat-rule').selectOption('monthly');
      await page.locator('#monthday').fill('15');
      await page.locator('#save').click();
      await page.locator('#editor').waitFor({state:'hidden'});
      await page.locator('#repeat').selectOption('monthly');
      const monthRow = page.locator('#rows tr').filter({hasText:'月度账单'});
      await monthRow.waitFor();
      assert((await monthRow.textContent()).includes('每月 15 日'));
      await monthRow.locator('[data-edit]').click();
      assert.equal(await page.locator('#monthday').inputValue(), '15');
      await page.locator('#cancel-form').click();
      await monthRow.locator('[data-delete]').click();
      await page.locator('#confirm-delete').click();
      await page.locator('#delete-dialog').waitFor({state:'hidden'});

      await page.locator('#add').click();
      await page.locator('#task-text').fill('间隔巡检');
      await page.locator('#user-id').fill('10001');
      await page.locator('#repeat-rule').selectOption('interval');
      await page.locator('#interval-hours').fill('4');
      await page.locator('#save').click();
      await page.locator('#editor').waitFor({state:'hidden'});
      await page.locator('#repeat').selectOption('interval');
      const intervalRow = page.locator('#rows tr').filter({hasText:'间隔巡检'});
      await intervalRow.waitFor();
      assert((await intervalRow.textContent()).includes('每隔 4 小时'));
      await intervalRow.locator('[data-edit]').click();
      assert.equal(await page.locator('#interval-hours').inputValue(), '4');
      await page.locator('#cancel-form').click();
      await intervalRow.locator('[data-delete]').click();
      await page.locator('#confirm-delete').click();
      await page.locator('#delete-dialog').waitFor({state:'hidden'});
      await page.locator('#repeat').selectOption('all');

      // 验证导出与导入弹窗
      await page.locator('#export').click();
      await page.locator('#export-dialog').waitFor({state:'visible'});
      const exported = JSON.parse(await page.locator('#export-json').inputValue());
      assert(Array.isArray(exported) && exported.length >= 2);
      await page.locator('#export-dialog [data-close="export-dialog"]').first().click();
      await page.locator('#export-dialog').waitFor({state:'hidden'});

      await page.locator('#import').click();
      await page.locator('#import-dialog').waitFor({state:'visible'});
      const importPayload = JSON.stringify([
        {task_text:'导入测试任务', user_id:'10001', source_platform:'qq', remind_at:Math.floor(Date.now()/1000)+5400, repeat_rule:'once'},
        {task_text:'', user_id:'10001', remind_at:1},
      ]);
      await page.locator('#import-json').fill(importPayload);
      await page.locator('#submit-import').click();
      await page.locator('#import-result').filter({hasText:'导入成功 1 条，跳过 1 条'}).waitFor();
      await page.locator('#import-dialog [data-close="import-dialog"]').first().click();
      await page.locator('#import-dialog').waitFor({state:'hidden'});
      const importedRow = page.locator('#rows tr').filter({hasText:'导入测试任务'});
      await importedRow.waitFor();
      await importedRow.locator('[data-delete]').click();
      await page.locator('#confirm-delete').click();
      await page.locator('#delete-dialog').waitFor({state:'hidden'});

      await page.locator('#status').selectOption('done');
      await page.locator('#rows tr').filter({hasText:'已完成待清理'}).waitFor();
      await page.locator('#cleanup').click();
      const confirmBounds=await page.locator('#confirm-cleanup').boundingBox();
      assert(confirmBounds.y>=0&&confirmBounds.y+confirmBounds.height<=viewport.height);
      await page.locator('#confirm-cleanup').click();
      await page.locator('#cleanup-dialog').waitFor({state:'hidden'});
      await page.locator('#rows .empty').waitFor();
      await page.locator('#status').selectOption('pending');
      await page.locator('[data-edit="invalid-time"]').waitFor();
      assert(await page.locator('body').evaluate(element=>element.scrollWidth)<=viewport.width);
      for(const tid of ['invalid-time','failed-task','media-task']){
        await host.evaluate(async id=>{await fetch('/rpc',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({kind:'actions',name:'delete',args:{task_id:id}})});}, tid);
      }
      if(viewport.width===1440)await host.evaluate(async()=>{await fetch('/fixtures',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});});
    }
    await host.emulateMedia({colorScheme:'light'});
    await page.locator('html').evaluate(element=>element.classList.remove('dark'));
    assert(await page.locator('body').evaluate(element=>element.scrollWidth)<=390);
    assert.deepEqual(errors,[]);
    if(process.env.UI_SCREENSHOT){await host.screenshot({path:process.env.UI_SCREENSHOT});}
    console.log('PASS actual Host CSP/SDK iframe: daily/weekly/monthly/interval, quick-time, pause/resume, failed retry, media preview, export/import, cleanup, desktop/mobile bounds');
  } finally {
    if(browser)await browser.close();
    backend.kill();
  }
}
main().catch(error=>{console.error(error);process.exitCode=1;});
