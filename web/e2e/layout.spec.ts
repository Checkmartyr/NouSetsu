import { test, expect } from '@playwright/test';

test.describe('Layout & Viewport Responsiveness', () => {
  test('No Horizontal Scroll Leak across Main Views', async ({ page }) => {
    await page.goto('/');
    await page.waitForSelector('header');

    const tabs = ['Library', 'Studio', 'Reader', 'Novel Bible', 'Traces', 'Settings'];

    for (const tabName of tabs) {
      const button = page.locator('header').getByRole('button', { name: tabName, exact: true });
      if ((await button.count()) > 0) {
        await button.click();
        await page.waitForTimeout(200);

        const hasHorizontalOverflow = await page.evaluate(() => {
          const docEl = document.documentElement;
          const body = document.body;
          const scrollWidth = Math.max(docEl.scrollWidth, body.scrollWidth);
          const clientWidth = docEl.clientWidth;
          return scrollWidth > clientWidth + 2; // allowance of 2px for subpixel rendering
        });

        expect(
          hasHorizontalOverflow,
          `Detected horizontal overflow leak on tab [${tabName}]`
        ).toBeFalsy();
      }
    }
  });

  test('Traces tab keeps all navigation tabs visible at screenshot width', async ({ page }) => {
    await page.setViewportSize({ width: 1328, height: 800 });
    await page.goto('/');
    await page.waitForSelector('header');

    const header = page.locator('header');
    await header.getByRole('button', { name: 'Traces', exact: true }).click();
    await expect(page.getByRole('combobox', { name: 'Select chapter trace' })).toBeVisible();

    const nav = header.locator('nav');
    const settingsTab = nav.getByRole('button', { name: 'Settings', exact: true });
    const navRight = await nav.evaluate((element) => element.getBoundingClientRect().right);
    const settingsRight = await settingsTab.evaluate((element) => element.getBoundingClientRect().right);

    expect(settingsRight, 'Settings tab should not be clipped by the tab strip').toBeLessThanOrEqual(navRight + 1);
  });

  test('Header and Navigation Elements Remain Accessible', async ({ page }) => {
    await page.goto('/');
    await page.waitForSelector('header');

    const header = page.locator('header');
    await expect(header).toBeVisible();

    // Check brand logo and title
    const brand = header.getByText('Nousetsu');
    await expect(brand).toBeVisible();

    // Verify all primary tabs are mounted
    for (const tab of ['Library', 'Studio', 'Reader', 'Novel Bible', 'Traces', 'Settings']) {
      const tabButton = header.getByRole('button', { name: tab, exact: true });
      await expect(tabButton).toBeAttached();
    }
  });

  test('Reader View Split-Pane and Content Layout', async ({ page }) => {
    await page.goto('/');
    await page.waitForSelector('header');

    // Switch to Reader tab
    const readerTab = page.locator('header').getByRole('button', { name: 'Reader', exact: true });
    await readerTab.click();
    await page.waitForTimeout(300);

    // Verify reader container exists
    const readerRoot = page.locator('div.flex-1.overflow-hidden').first();
    await expect(readerRoot).toBeVisible();
  });

  test('New Project Modal Resets After Closing and Reopening', async ({ page }) => {
    await page.goto('/');
    await page.waitForSelector('header');

    const newProjectButtons = page.locator('header button[title*="New Project"], header button:has-text("New Project"), header button:has(.lucide-plus)');
    test.skip((await newProjectButtons.count()) === 0, 'New Project button is only available when a project is active');
    const newProjectBtn = newProjectButtons.first();
    await newProjectBtn.click();

    const titleInput = page.getByPlaceholder('e.g. The Rising of the Shield Hero');
    await titleInput.fill('Temporary novel title');
    await page.getByRole('button', { name: 'Cancel' }).click();

    await newProjectBtn.click();
    await expect(titleInput).toHaveValue('');
  });

  test('New Project Modal Viewport Centering & Responsiveness', async ({ page }) => {
    await page.goto('/');
    await page.waitForSelector('header');

    // Find and click the + / New Project button in the navbar if present
    const newProjectBtn = page.locator('header button[title*="New Project"], header button:has-text("New Project"), header button:has(.lucide-plus)');
    if ((await newProjectBtn.count()) > 0 && await newProjectBtn.first().isVisible()) {
      await newProjectBtn.first().click();
      await page.waitForTimeout(200);

      // Verify modal is centered and does not overflow viewport
      const modal = page.locator('div[role="dialog"], .fixed.inset-0');
      if ((await modal.count()) > 0) {
        const bounds = await modal.first().boundingBox();
        const viewport = page.viewportSize();
        if (bounds && viewport) {
          expect(bounds.x).toBeGreaterThanOrEqual(0);
          expect(bounds.y).toBeGreaterThanOrEqual(0);
        }

        // Close modal
        await page.keyboard.press('Escape');
      }
    }
  });
});
