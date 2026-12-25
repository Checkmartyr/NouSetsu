import { expect, test } from '@playwright/test';
import { mockBackend, path, projectPaths, projects } from './helpers/mockBackend';

test.describe('Project Library Bookshelf', () => {
  test('renders bookshelf cards with progress, cover image, and active badge', async ({ page }) => {
    const backend = await mockBackend(page);
    await page.goto(path('studio'));
    await page.locator('header').getByRole('button', { name: 'Library', exact: true }).click();

    await expect(page).toHaveURL(/\/library/);
    await expect(page.getByRole('heading', { name: 'Novel Library' })).toBeVisible();

    const cards = page.getByTestId('library-book-card');
    await expect(cards).toHaveCount(3);

    const activeCard = page.locator(`[data-testid="library-book-card"][data-project-path="${projectPaths[0]}"]`);
    await expect(activeCard).toHaveAttribute('data-active', 'true');
    await expect(activeCard).toContainText('ACTIVE');
    await expect(activeCard).toContainText('4/10');
    await expect(activeCard.locator('img[alt="Novel 1 cover"]')).toBeVisible();

    const completedCard = page.locator(`[data-testid="library-book-card"][data-project-path="${projectPaths[1]}"]`);
    await expect(completedCard).toContainText('100%');
    await expect(completedCard).toContainText('20/20');

    expect(backend.unexpected).toEqual([]);
  });

  test('supports searching, status filtering, sorting, and switching between bookshelf and list views', async ({ page }) => {
    await mockBackend(page);
    await page.goto(path('library'));

    // Filter by Completed
    await page.getByRole('button', { name: 'Completed', exact: true }).click();
    await expect(page.getByTestId('library-book-card')).toHaveCount(1);
    await expect(page.getByTestId('library-book-card').first()).toContainText('Novel 2');

    // Reset to All and search
    await page.getByRole('button', { name: 'All', exact: true }).click();
    await expect(page.getByTestId('library-book-card')).toHaveCount(3);
    await page.getByLabel('Search novels').fill('xianxia');
    await expect(page.getByTestId('library-book-card')).toHaveCount(1);
    await expect(page.getByTestId('library-book-card').first()).toContainText('Novel 3');

    // Clear search and toggle to List view
    await page.getByLabel('Clear search').click();
    await page.getByLabel('List view').click();
    await expect(page.getByTestId('library-list')).toBeVisible();
    await expect(page.getByTestId('library-list-row')).toHaveCount(3);

    // Sort by Most Chapters -> Novel 2 (20), Novel 3 (15), Novel 1 (10)
    await page.getByLabel('Sort novels').selectOption('chapters');
    const orderedPaths = await page.getByTestId('library-list-row').evaluateAll((rows) =>
      rows.map((el) => el.getAttribute('data-project-path'))
    );
    expect(orderedPaths).toEqual([projectPaths[1], projectPaths[2], projectPaths[0]]);
  });

  test('clicking a book switches project and opens Studio, Reader, or Novel Bible', async ({ page }) => {
    const backend = await mockBackend(page);
    await page.goto(path('library'));

    // Click Novel 2 cover -> opens Studio on Novel 2
    await page.getByRole('button', { name: 'Open Novel 2 in Studio', exact: true }).click();
    await expect(page).toHaveURL(/\/studio\?/);
    expect(new URL(page.url()).searchParams.get('project')).toBe(projectPaths[1]);
    await expect.poll(() => backend.active).toBe(1);

    // Return to Library and open Novel 3 straight into Reader
    await page.locator('header').getByRole('button', { name: 'Library', exact: true }).click();
    await expect(page).toHaveURL(/\/library/);
    await page.getByRole('button', { name: 'Read Novel 3', exact: true }).click();
    await expect(page).toHaveURL(/\/reader\?/);
    expect(new URL(page.url()).searchParams.get('project')).toBe(projectPaths[2]);
    await expect.poll(() => backend.active).toBe(2);

    // Return to Library and open Novel 1 straight into Novel Bible
    await page.locator('header').getByRole('button', { name: 'Library', exact: true }).click();
    await page.getByRole('button', { name: 'Bible for Novel 1', exact: true }).click();
    await expect(page).toHaveURL(/\/bible\?/);
    expect(new URL(page.url()).searchParams.get('project')).toBe(projectPaths[0]);
    await expect.poll(() => backend.active).toBe(0);
  });

  test('shows live Translating badge on the project currently running a background translation', async ({ page }) => {
    const backend = await mockBackend(page);
    backend.setTranslationStatus({
      is_running: true,
      active_project_path: projectPaths[1],
      active_chapter: 12,
      active_stage: 'DRAFTING',
    });

    await page.goto(path('library'));
    const translatingCard = page.locator(`[data-testid="library-book-card"][data-project-path="${projectPaths[1]}"]`);
    await expect(translatingCard).toContainText('Translating Ch.12');

    const idleCard = page.locator(`[data-testid="library-book-card"][data-project-path="${projectPaths[0]}"]`);
    await expect(idleCard).not.toContainText('Translating');
  });

  test('probes assets/cover.* fallback when backend omits cover_image field', async ({ page }) => {
    await mockBackend(page);

    // Simulate an older/un-restarted backend that omits cover_image on /api/active-project
    await page.route('**/api/active-project', async (route) => {
      if (route.request().method() !== 'GET') return route.fallback();
      const strip = (p: (typeof projects)[number]) => {
        const { cover_image: _ignored, ...rest } = p;
        return rest;
      };
      const legacyProjects = projects.map(strip);
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          success: true,
          active_project: legacyProjects[0],
          projects: legacyProjects,
          projects_dir: 'C:/novels',
        }),
      });
    });

    // Return 404 for cover.webp so LibraryView falls through to cover.jpg (200)
    await page.route('**/api/project/assets/**', async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname.endsWith('/cover.jpg')) {
        return route.fulfill({
          status: 200,
          contentType: 'image/svg+xml',
          body: '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="300"><rect width="100%" height="100%" fill="#253932"/></svg>',
        });
      }
      return route.fulfill({ status: 404, json: { detail: 'Asset not found' } });
    });

    await page.goto(path('library'));
    const firstCard = page.locator(`[data-testid="library-book-card"][data-project-path="${projectPaths[0]}"]`);
    const coverImg = firstCard.locator('img[alt="Novel 1 cover"]');
    await expect(coverImg).toBeVisible();
    await expect(coverImg).toHaveAttribute('src', /\/api\/project\/assets\/cover\.jpg\?/);
  });
});
