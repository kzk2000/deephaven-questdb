import { chromium } from '../node_modules/playwright/index.mjs';
// Opt-in live test: runs the demo notebook and publishes a new app version.
// Requires the local tenants stack, saved demo notebook, and existing synthetic-market-demo app.
if (!process.env.PUBLISH_TEST_USER || !process.env.PUBLISH_TEST_PASSWORD) throw Error('Set PUBLISH_TEST_USER and PUBLISH_TEST_PASSWORD for the demo owner');
async function waitForChartData(frame) {
  for (let i = 0; i < 120; i++) {
    const ready = await frame.locator('.js-plotly-plot').evaluateAll(es => es.length === 2 && es.every(e => e.data?.length === 3 && e.data.every(t => t.x?.length === 120 && t.y?.length === 120)));
    if (ready) return;
    await new Promise(resolve => setTimeout(resolve, 500));
  }
  throw Error('Expected two charts, each with three 120-point series');
}
const browser = await chromium.launch({executablePath:'/usr/bin/google-chrome'});
const context = await browser.newContext({viewport:{width:1600,height:1050}});
const page = await context.newPage();
page.on('pageerror',e=>console.log('PAGE ERROR',e.message));
await page.goto('http://dh.localhost:8000/apps');
for(let i=0;i<30 && !(await page.locator('#username').count());i++){await page.waitForTimeout(1000);await page.reload();}
await page.locator('#username').fill(process.env.PUBLISH_TEST_USER);
await page.locator('#password').fill(process.env.PUBLISH_TEST_PASSWORD);
await page.locator('#kc-login').click();
await page.waitForURL('http://dh.localhost:8000/apps');
await page.goto('http://dh.localhost:8000/open');
await page.locator('.monaco-editor').first().waitFor({timeout:60000});
await page.getByText('File Explorer',{exact:true}).click();
await page.getByText('portal_publish_demo.py',{exact:true}).dblclick();
await page.getByRole('button',{name:'Run',exact:true}).waitFor({timeout:60000});
await page.getByRole('button',{name:'Run',exact:true}).click();
await page.getByRole('button',{name:'Publish',exact:true}).waitFor({timeout:60000});
await page.screenshot({path:'/tmp/ide-publish-button.png',fullPage:true});
await page.getByRole('button',{name:'Publish',exact:true}).click();
const dialog=page.frameLocator('iframe[title="Publish app settings"]');
await dialog.getByRole('button',{name:'Run preview',exact:true}).waitFor({timeout:30000});
console.log('Dialog details:',await dialog.locator('body').innerText());
if(await dialog.getByRole('combobox',{name:'Source notebook'}).inputValue() !== 'portal_publish_demo.py') throw Error('Notebook association failed');
if(await dialog.getByRole('textbox',{name:'App name',exact:true}).inputValue() !== 'synthetic-market-demo') throw Error('Existing app name not attached');
await dialog.getByRole('button',{name:'Run preview',exact:true}).click();
await dialog.getByText('Preview passed',{exact:true}).waitFor({timeout:120000});
const view=dialog.frameLocator('iframe[title="Fresh app preview"]');
const dh=view.frameLocator('iframe.on');
await dh.locator('.js-plotly-plot').first().waitFor({timeout:60000});
await waitForChartData(dh);
console.log('Fresh preview plots:',await dh.locator('.js-plotly-plot').count());
await page.screenshot({path:'/tmp/ide-publish-preview.png',fullPage:true});
await dialog.getByRole('button',{name:'Publish version',exact:true}).click();
await dialog.getByRole('heading',{name:/Version .* published/}).waitFor({timeout:60000});
console.log('Published:', await dialog.locator('body').innerText());
await page.screenshot({path:'/tmp/ide-publish-done.png',fullPage:true});
await page.goto('http://dh.localhost:8000/apps/synthetic-market-demo');
await page.frameLocator('iframe.on').locator('.js-plotly-plot').first().waitFor({timeout:120000});
await waitForChartData(page.frameLocator('iframe.on'));
console.log('Published app chart data rendered');
await browser.close();
