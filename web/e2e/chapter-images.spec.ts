import { test, expect } from '@playwright/test';
import { mockBackend, projectPaths } from './helpers/mockBackend';

// Valid 1x1 red PNG
const TINY_PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR42mP8z8AAAAMBAQAY/6gNAAAAAElFTkSuQmCC',
  'base64'
);

test.describe('Web Chapter Image Display (Reader & Studio)', () => {
  test.beforeEach(async ({ page }) => {
    await mockBackend(page);

    // Override chapter content to include local assets, missing asset, and external-style captions
    await page.route('**/api/chapters/*/content*', async (route) => {
      const url = new URL(route.request().url());
      const folder = url.searchParams.get('folder') || null;
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        headers: { 'Access-Control-Allow-Origin': '*' },
        json: {
          chapter_num: 1,
          folder,
          source_file: '0001.txt',
          output_file: '0001.md',
          source_text:
            '# 第1話\n\n![挿絵](assets/scene_01.png)\n\n朝霧が石畳を包んでいた。',
          translated_text:
            '# Chapter 1: Morning Mist\n\n![Courtyard at Dawn](assets/scene_01.png)\n\nMorning mist drifted across the stone courtyard.\n\n![Missing Sketch](assets/does_not_exist.png)\n\nAria raised her sword.',
          has_source: true,
          has_translated: true,
          title: 'Chapter 1: Morning Mist',
        },
      });
    });

    // Serve valid PNG for scene_01.png and 404 for missing asset
    await page.route('**/api/project/assets/**', async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname.endsWith('/scene_01.png')) {
        await route.fulfill({
          status: 200,
          contentType: 'image/png',
          headers: { 'Access-Control-Allow-Origin': '*' },
          body: TINY_PNG,
        });
      } else {
        await route.fulfill({
          status: 404,
          contentType: 'application/json',
          headers: { 'Access-Control-Allow-Origin': '*' },
          json: { detail: 'Asset not found' },
        });
      }
    });
  });

  test('ReaderView renders translated images, lightbox zoom, missing fallback, and Raw peek images', async ({
    page,
  }) => {
    await page.goto(`/reader?project=${encodeURIComponent(projectPaths[0])}`);

    // Loaded illustration in main translated reader column
    const translatedImg = page.locator('article img[alt="Courtyard at Dawn"]');
    await expect(translatedImg).toBeVisible({ timeout: 10000 });
    await expect(translatedImg).toHaveJSProperty('complete', true);
    const naturalWidth = await translatedImg.evaluate((el: HTMLImageElement) => el.naturalWidth);
    expect(naturalWidth).toBeGreaterThan(0);

    // Caption is shown for meaningful alt text
    await expect(page.locator('article figcaption', { hasText: 'Courtyard at Dawn' })).toBeVisible();

    // Missing image renders graceful fallback card instead of broken icon
    const fallback = page.locator('article [data-chapter-image-fallback="true"]');
    await expect(fallback).toBeVisible({ timeout: 10000 });
    await expect(fallback).toContainText('Missing Sketch');
    await expect(fallback).toContainText('assets/does_not_exist.png');

    // Clicking image opens lightbox modal and Escape closes it
    await translatedImg.click();
    const lightbox = page.getByRole('dialog', { name: 'Image preview' });
    await expect(lightbox).toBeVisible();
    await expect(lightbox.locator('img[alt="Courtyard at Dawn"]')).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(lightbox).toBeHidden();

    // Toggle Raw Source Peek drawer and verify raw image renders too
    const rawBtn = page.getByRole('button', { name: /^Raw$/i });
    await rawBtn.click();
    const rawImg = page.locator('img[alt="挿絵"]');
    await expect(rawImg).toBeVisible({ timeout: 10000 });
    const rawWidth = await rawImg.evaluate((el: HTMLImageElement) => el.naturalWidth);
    expect(rawWidth).toBeGreaterThan(0);
  });

  test('StudioView renders inline images in both Raw Source and Translated columns', async ({
    page,
  }) => {
    await page.goto(`/studio?project=${encodeURIComponent(projectPaths[0])}`);

    const rawImg = page.locator('img[alt="挿絵"]');
    const translatedImg = page.locator('img[alt="Courtyard at Dawn"]');

    await expect(rawImg).toBeVisible({ timeout: 10000 });
    await expect(translatedImg).toBeVisible({ timeout: 10000 });

    expect(await rawImg.evaluate((el: HTMLImageElement) => el.naturalWidth)).toBeGreaterThan(0);
    expect(await translatedImg.evaluate((el: HTMLImageElement) => el.naturalWidth)).toBeGreaterThan(0);
  });
});
