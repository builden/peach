import assert from 'node:assert/strict';
import { resolve } from 'node:path';
import { describe, it } from 'node:test';
import type { Browser } from 'playwright-core';
import { layout, settle, VIEWPORTS } from './harness.ts';
import { catalogVideo, installDesignBrowser, openCatalogFixture } from './design-fixture.ts';

const bylineCard = catalogVideo(91_100, {
  is_jav: true, code: 'MIAA-155', name: '演示作品', performers: ['篠田优'],
  performer_total: 1, release_date: '2019-09-13', performer_age_at_release: 27, size: 6549825126,
});

describe('作品卡片署名信息行', () => {
  let browser: Browser;
  installDesignBrowser(next => { browser = next });
  it('密集卡片放大文字后日期和体积仍完整，元信息不裁切', { timeout:60_000 }, async () => {
    const opened = await openCatalogFixture(browser, { items: [bylineCard] });
    try {
      await opened.page.evaluate(() => {
        document.body.dataset.density = 'dense';
        document.body.style.setProperty('--fs-xs','18px');
      });
      await settle(opened.page);
      const card = opened.page.locator('#grid [data-media-card]').first();
      const fits = await card.evaluate(el => {
        const box = (name: string) => el.querySelector(`[data-media-${name}]`)!.getBoundingClientRect();
        const size = box('size'), line = box('byline'), date = box('release'), pic = box('pic');
        return size.width > 0 && size.right <= line.right + 1 && size.bottom <= line.bottom + 1
          && size.bottom <= box('meta').bottom + 1 && date.width > 0 && date.right <= pic.right
          && box('age').top >= box('badge').bottom && date.right <= box('duration').left;
      });
      assert.ok(fits);
    } finally { await opened.close() }
  });
  it('密集窄卡的署名保持一行：放不下的让出去，不压标签、不越出行框', { timeout: 60_000 }, async () => {
    const opened = await openCatalogFixture(browser, {
      items: [{ ...bylineCard, performers: ['篠田优', '水野葵', '森田优'], performer_total: 12, tags: ['巨乳', '中出'],
        watch_later: true, liked: true, duration: 7272 }],
    });
    try {
      await opened.page.evaluate(() => { document.body.dataset.density = 'dense' });
      for (const tile of ['300px', '168px']) {
        await opened.page.evaluate(value => document.documentElement.style.setProperty('--tile', value), tile);
        await settle(opened.page);
        const rows = await opened.page.locator('#grid [data-media-card]').first().evaluate(card => {
          const line = card.querySelector('[data-media-byline]')!.getBoundingClientRect();
          const box = (name: string) => card.querySelector(`[data-media-${name}]`)!.getBoundingClientRect();
          const date = box('release'), status = box('status'), duration = box('duration');
          const shown = [...card.querySelectorAll('[data-media-byline] > *, [data-media-facts] > *')]
            .filter(node => node.getClientRects().length > 0).map(node => node.getBoundingClientRect());
          return { text: card.querySelector('[data-media-text]')!.getBoundingClientRect().width,
            line: line.height, outside: shown.filter(box => box.top < line.top - 1 || box.bottom > line.bottom + 1 || box.right > line.right + 1).length,
            date: date.width > 0 && date.right < duration.left
              && Math.abs(date.top - duration.top) < 1 && Math.abs(date.bottom - duration.bottom) < 1,
            marks: status.left > box('badge').right && status.bottom < date.top,
            tag: card.querySelector('[data-media-tag]')!.getBoundingClientRect().top, bottom: line.bottom };
        });
        assert.ok(rows.text < 360, `这张卡应当是窄卡：${JSON.stringify(rows)}`);
        assert.equal(rows.outside, 0, `署名行的内容折行或越界：${JSON.stringify(rows)}`);
        assert.ok(rows.date && rows.marks, `${tile} 宽的卡应错开日期、时长与状态图标`);
        assert.ok(rows.tag >= rows.bottom, `标签压在署名上：${JSON.stringify(rows)}`);
      }
    } finally { await opened.close() }
  });
  for (const viewport of VIEWPORTS) {
    it(`${viewport.name} 姓名靠左，发行年龄在日期上方，日期与时长同行`, { timeout: 60_000 }, async () => {
      const opened = await openCatalogFixture(browser, { items: [bylineCard] });
      try {
        await opened.page.setViewportSize({ width: viewport.width, height: viewport.height });
        await settle(opened.page);
        const card = opened.page.locator('#grid [data-media-card]').first();
        for (const [field, glyph] of [['who', 'user-round'], ['size', 'hard-drive']]) {
          assert.equal(await card.locator(`[data-media-${field}] svg use`).getAttribute('href'), `#i-${glyph}`);
          const icon = card.locator(`[data-media-${field}] svg`);
          assert.equal(await icon.isVisible(), true);
          // 与文字同行的图标取 `--icon-inline`（1.2em），按所在文字字号算出应有的边长。
          {
            const [width, inline] = await icon.evaluate(node => [node.getBoundingClientRect().width,
              parseFloat(getComputedStyle(node).fontSize) * 1.2]);
            assert.ok(Math.abs(width - inline) < 0.5, `${field} 图标 ${width}px，应为 ${inline}px`);
          }
        }
        const geometry = await card.evaluate(element => {
          const who = element.querySelector('[data-media-who]')!;
          const byline = element.querySelector('[data-media-byline]')!;
          const box = (name: string) => element.querySelector(`[data-media-${name}]`)!.getBoundingClientRect();
          const date = box('release'), age = box('age'), duration = box('duration');
          const style = getComputedStyle(who);
          return { align: style.textAlign, width: who.getBoundingClientRect().width, available: byline.getBoundingClientRect().width,
            stacked: age.top >= box('badge').bottom && age.bottom <= date.top && date.right < duration.left,
            aligned: Math.abs(date.left - box('badge').left) < 1 && Math.abs(age.left - date.left) < 1
              && Math.abs(date.top - duration.top) < 1 && Math.abs(date.bottom - duration.bottom) < 1,
            height: byline.clientHeight, content: byline.scrollHeight };
        });
        assert.equal(geometry.align, 'left');
        assert(geometry.width < geometry.available / 2);
        assert.ok(geometry.stacked && geometry.aligned, JSON.stringify(geometry));
        assert(geometry.content <= geometry.height + 1, JSON.stringify(geometry));
        const size = await layout(opened.page);
        assert.equal(size.viewportWidth, viewport.width);
        assert(size.scrollWidth <= size.viewportWidth + 1, JSON.stringify(size));
        assert.deepEqual(size.offenders, []);
        await opened.page.screenshot({ path: resolve('../build', `byline-${viewport.name}.png`) });
        assert.deepEqual(opened.problems, []);
      } finally { await opened.close() }
    });
  }
});
