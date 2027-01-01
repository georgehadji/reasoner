import { test, expect } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';

// The 8 core routes (audit 8 WS9-8): the landing page, the product, what it
// costs and how it works, the docs, and the way in. spec/qa-report.md records
// the run behind this list.
const routes = ['/', '/chat', '/pricing', '/how-it-works', '/docs', '/capabilities', '/login', '/signup'];

for (const route of routes) {
  test(`no accessibility violations: ${route}`, async ({ page }) => {
    // The settled page: halfway through the headline's fade-in, axe reads the
    // blended colours as failed contrast.
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await page.goto(route);
    const results = await new AxeBuilder({ page })
      .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'])
      .analyze();
    expect(results.violations).toEqual([]);
  });

  test(`keyboard focus is visible: ${route}`, async ({ page }) => {
    await page.goto(route);
    await page.keyboard.press('Tab');
    const outline = await page.evaluate(() => {
      const el = document.activeElement as HTMLElement | null;
      if (!el) return null;
      const s = getComputedStyle(el);
      return `${s.outlineStyle}|${s.outlineWidth}|${s.boxShadow}`;
    });
    expect(outline).not.toBeNull();
    expect(outline).not.toMatch(/^none\|0px\|none$/);
  });
}
