import { expect, Page, test } from '@playwright/test';

const TRANSPARENT_PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=',
  'base64'
);

async function stubExternalMapTiles(page: Page): Promise<void> {
  await page.route('**://*.tile.openstreetmap.org/**', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'image/png',
      body: TRANSPARENT_PNG,
    });
  });
}

test.describe('ScenariGo Full-Stack E2E (Nginx + FastAPI + PostgreSQL)', () => {
  test.beforeAll(async ({ request }) => {
    const res = await request.post('/api/v1/scenarios/bob-stationery/activate');
    expect(res.status()).toBe(200);
  });

  test.afterAll(async ({ request }) => {
    await request.post('/api/v1/scenarios/bob-stationery/activate');
  });

  test('reverse proxy exposes healthy PostgreSQL /health and OpenAPI /docs', async ({
    request,
  }) => {
    const healthRes = await request.get('/health');
    expect(healthRes.status()).toBe(200);

    const healthJson = await healthRes.json();
    expect(healthJson.status).toBe('ok');
    expect(healthJson.database?.healthy).toBe(true);
    expect(healthJson.database?.backend).toBe('postgresql');

    const docsRes = await request.get('/docs');
    expect(docsRes.status()).toBe(200);
    const docsHtml = await docsRes.text();
    expect(docsHtml).toContain('swagger-ui');
  });

  test('loads baseline dashboard without runtime or 5xx errors', async ({ page }) => {
    await stubExternalMapTiles(page);

    const pageErrors: string[] = [];
    const serverErrors: string[] = [];

    page.on('pageerror', (err) => pageErrors.push(err.message));
    page.on('response', (res) => {
      if (res.status() >= 500) {
        serverErrors.push(`${res.status()} ${res.url()}`);
      }
    });

    await page.goto('/');

    await expect(page.getByRole('heading', { name: 'ScenariGo' })).toBeVisible();
    await expect(page.locator('header')).toContainText("Bob's Stationery Enterprise Baseline");

    expect(pageErrors).toEqual([]);
    expect(serverErrors).toEqual([]);
  });

  test('navigates simulator map, executes 4-stage engine, and opens graph view', async ({
    page,
  }) => {
    await stubExternalMapTiles(page);

    await page.goto('/');
    await page.getByRole('button', { name: 'SIMULATOR', exact: true }).click();

    await expect(page.locator('.leaflet-container').first()).toBeVisible();

    const runButton = page.getByRole('button', { name: /Run Engine|Evaluating/ });
    await expect(runButton).toBeEnabled();
    await runButton.click();
    await expect(page.getByRole('button', { name: 'Run Engine', exact: true })).toBeEnabled();

    await page.getByRole('button', { name: 'Stage 4: Fleet & Budget' }).click();
    await expect(page.getByText(/MYR/i).first()).toBeVisible();

    await page.getByRole('button', { name: 'Stage 3: Flow' }).click();
    await expect(page.getByText(/Allocation|Flow/i).first()).toBeVisible();

    await page.getByRole('button', { name: 'Stage 2: Reach' }).click();
    await expect(page.getByText(/Peninsular|Component|Intermodal/i).first()).toBeVisible();

    await page.getByRole('button', { name: 'Stage 1: Feasible' }).click();
    await expect(page.getByText(/FEASIBLE|OK/i).first()).toBeVisible();

    await page.getByRole('button', { name: 'GRAPH VIEW', exact: true }).click();
    await expect(page.locator('main')).toBeVisible();
  });

  test('persists scenario switch in PostgreSQL across reload and shows causal deficit tokens', async ({
    page,
  }) => {
    await stubExternalMapTiles(page);

    await page.goto('/');
    await page.getByRole('button', { name: 'ORGANIZATION', exact: true }).click();
    await expect(
      page.getByText('Organization & Master Supply Chain Data Console')
    ).toBeVisible();

    // Activate East Malaysia Stockout Deficit preset
    const deficitCard = page
      .locator('div.border')
      .filter({ hasText: 'East Malaysia Stockout Deficit' })
      .filter({ has: page.getByRole('button', { name: /Activate|Current/ }) })
      .first();
    const activateDeficitBtn = deficitCard.getByRole('button', { name: 'Activate' });
    if (await activateDeficitBtn.isVisible()) {
      await activateDeficitBtn.click();
    }

    await expect(page.locator('header')).toContainText('East Malaysia Stockout Deficit');

    // Verify causal deficit attribution renders in Simulator -> Stage 1
    await page.getByRole('button', { name: 'SIMULATOR', exact: true }).click();
    await page.getByRole('button', { name: 'Stage 1: Feasible' }).click();
    await expect(page.getByText('[FAIL: INVENTORY DEFICIT]', { exact: true })).toBeVisible();
    await expect(
      page.getByText(/\[FAIL: INVENTORY DEFICIT\] Product P1 short by 15 units/)
    ).toBeVisible();

    // Reload browser to prove active scenario persisted in PostgreSQL
    await page.reload();
    await expect(page.locator('header')).toContainText('East Malaysia Stockout Deficit');

    // Restore Bob's Stationery baseline so database remains in clean default state
    await page.getByRole('button', { name: 'ORGANIZATION', exact: true }).click();
    const baselineCard = page
      .locator('div.border')
      .filter({ hasText: "Bob's Stationery Enterprise Baseline" })
      .filter({ has: page.getByRole('button', { name: /Activate|Current/ }) })
      .first();
    const activateBaselineBtn = baselineCard.getByRole('button', { name: 'Activate' });
    if (await activateBaselineBtn.isVisible()) {
      await activateBaselineBtn.click();
    }

    await expect(page.locator('header')).toContainText("Bob's Stationery Enterprise Baseline");
  });
});
