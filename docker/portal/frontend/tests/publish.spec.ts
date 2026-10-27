import { test, expect } from '@playwright/test';
const ctx = { user: 'alice', widget: 'dashboard', notebook: 'demo.py', notebooks: ['demo.py'], source_hash: 'a'.repeat(64), source_matches_run: true, source_mismatch: false, name: 'demo-app', title: 'Demo app', viewers: 'group:quant', version: 1, include: [] };
test.beforeEach(async ({ page }) => {
  await page.route('**/publish?widget=*', r => r.fulfill({ path: 'dist/index.html', contentType: 'text/html' }));
  await page.route('**/api/publish/context?*', r => r.fulfill({ json: ctx }));
});
test('prefills provenance, stages a preview, and requires success before promotion', async ({ page }) => {
  await page.route('**/api/publish/prepare', async r => {
    const body = r.request().postDataJSON();
    expect(body.notebook).toBe('demo.py'); expect(body.source_hash).toBe(ctx.source_hash);
    expect(r.request().headers()['x-qdb-publish']).toBe('1');
    await r.fulfill({ json: { id: 'preview-test' } });
  });
  let ready = false;
  await page.route('**/api/publish/status?*', r => r.fulfill({ json: { state: ready ? 'running' : 'starting', url: '/apps/preview-test' } }));
  await page.route('**/apps/preview-test', r => r.fulfill({ body: 'Rendered preview fixture', contentType: 'text/html' }));
  await page.route('**/api/publish/promote', r => r.fulfill({ json: { url: '/apps/demo-app', version: 2 } }));
  await page.goto('/publish?widget=dashboard');
  await expect(page.getByRole('textbox', { name: 'App name', exact: true })).toHaveValue('demo-app');
  await expect(page.getByText(/matches your last full run/)).toBeVisible();
  await page.getByRole('button', { name: 'Run preview', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Publish version', exact: true })).toBeDisabled();
  ready = true;
  await expect(page.getByText('Preview passed', { exact: true })).toBeVisible({ timeout: 10000 });
  await page.getByRole('button', { name: 'Publish version', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Version 2 published' })).toBeVisible();
});
test('a saved-source mismatch blocks preview', async ({ page }) => {
  await page.route('**/api/publish/context?*', r => r.fulfill({ json: { ...ctx, source_mismatch: true, source_matches_run: false } }));
  await page.goto('/publish?widget=dashboard');
  await expect(page.getByRole('button', { name: 'Run preview', exact: true })).toBeDisabled();
  await expect(page.getByText(/differs from the code you ran/)).toBeVisible();
});
