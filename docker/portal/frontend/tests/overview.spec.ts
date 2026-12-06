import { test, expect } from '@playwright/test';
const payload = {
  user: { name: 'alice', is_admin: false }, workspace: { state: 'ready' },
  apps: [
    { name: 'market-overview', title: 'Market overview', description: 'A live view of prices, spreads, and liquidity across markets.', owner: 'alice', state: 'running', version: 3, can_manage: true },
    { name: 'ingestion-health', title: 'Ingestion health', description: 'Monitor feed availability and the flow of market data.', owner: 'ops', state: 'running', version: 2, can_manage: false },
    { name: 'orderbook-explorer', title: 'Order book explorer', description: 'Explore depth and activity across exchanges.', owner: 'bob', state: 'stopped', version: 1, can_manage: false },
  ], features: { apps: true, assistant: true, connections: true }, logout_url: '/signout',
};
test.beforeEach(async ({ page }) => {
  await page.route('**/api/preview/overview', route => route.fulfill({ json: payload }));
});
test('favorites, search, view preference, recents, and theme persist', async ({ page }) => {
  await page.goto('/preview/');
  await expect(page.getByRole('link', { name: 'Open workspace' })).toHaveAttribute('href', '/open');
  await expect(page.getByRole('link', { name: 'Administration' })).toHaveCount(0);
  await page.getByRole('button', { name: 'Favorite Market overview', exact: true }).click();
  await page.getByRole('button', { name: 'Favorites', exact: true }).click();
  await expect(page.locator('.app-card')).toHaveCount(1);
  await page.getByRole('button', { name: 'List view', exact: true }).click();
  await page.getByRole('button', { name: 'Switch to dark theme' }).click();
  await page.reload();
  await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  await expect(page.getByRole('button', { name: 'List view' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByRole('button', { name: 'Unfavorite Market overview', exact: true })).toHaveAttribute('aria-pressed', 'true');
  await page.getByRole('textbox', { name: 'Search apps' }).fill('ingestion');
  await expect(page.locator('.app-card')).toHaveCount(1);
  await page.route('**/apps/ingestion-health', route => route.fulfill({ body: '<h1>App viewer fixture</h1>', contentType: 'text/html' }));
  await page.locator('.app-card .app-title').click();
  await page.goto('/preview/');
  await expect(page.locator('.recent-item')).toContainText('Ingestion health');
});
test('mobile navigation, empty search, and no horizontal overflow', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/preview/');
  await page.getByRole('button', { name: 'Toggle navigation' }).click();
  await expect(page.locator('.sidebar')).toHaveClass(/mobile-open/);
  await page.keyboard.press('Escape');
  await expect(page.locator('.sidebar')).not.toHaveClass(/mobile-open/);
  await page.getByRole('textbox', { name: 'Search apps' }).fill('no such app');
  await expect(page.getByRole('heading', { name: 'No matching apps' })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});
test('disabled services, stopped workspace, and safe start request', async ({ page }) => {
  await page.route('**/api/preview/overview', route => route.fulfill({ json: { ...payload, apps: [], workspace: { state: 'stopped' }, features: { apps: true, assistant: false, connections: false } } }));
  let starts = 0;
  await page.route('**/api/preview/server/start', async route => {
    expect(route.request().method()).toBe('POST');
    expect(route.request().headers()['x-qdb-preview']).toBe('1');
    starts++;
    await page.route('**/api/preview/overview', r => r.fulfill({ json: { ...payload, workspace: { state: 'starting' } } }));
    await route.fulfill({ json: { state: 'starting' } });
  });
  await page.goto('/preview/');
  await expect(page.getByText('Not configured', { exact: true })).toBeVisible();
  await expect(page.getByRole('link', { name: 'Ask the assistant' })).toHaveCount(0);
  await page.getByRole('button', { name: 'Start workspace', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Starting workspace' })).toBeDisabled();
  expect(starts).toBe(1);
});
test('failure is visible and does not show a fake ready state', async ({ page }) => {
  await page.route('**/api/preview/overview', route => route.fulfill({ status: 503, json: { error: 'Workspace status is temporarily unavailable. Please retry.' } }));
  await page.goto('/preview/');
  await expect(page.getByRole('alert')).toContainText('temporarily unavailable');
  await expect(page.getByRole('button', { name: 'Start workspace' })).toBeDisabled();
  await expect(page.getByText('Ready', { exact: true })).toHaveCount(0);
});
test('preferences are isolated between users and invisible apps stay hidden', async ({ page }) => {
  await page.goto('/preview/');
  await page.getByRole('button', { name: 'Favorite Market overview', exact: true }).click();
  await page.route('**/api/preview/overview', route => route.fulfill({ json: { ...payload, user: { name: 'bob', is_admin: false }, apps: [payload.apps[1]] } }));
  await page.reload();
  await expect(page.locator('.nav-favorites')).not.toContainText('Market overview');
  await expect(page.locator('.app-card')).toHaveCount(1);
});
test('desktop and mobile visual captures', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 1100 });
  await page.goto('/preview/');
  await expect(page.locator('.app-card')).toHaveCount(3);
  await page.screenshot({ path: testInfo.outputPath('overview-light.png'), fullPage: true });
  await page.getByRole('button', { name: 'Switch to dark theme' }).click();
  await page.screenshot({ path: testInfo.outputPath('overview-dark.png'), fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: testInfo.outputPath('overview-mobile.png'), fullPage: true });
});
