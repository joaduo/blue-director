// File mentions — the composer's `@` flow, the mentions drawer and
// the chips both render; the journal `user_message` frame exposes the
// server-side prompt expansion (the echo agent strips trailing
// `[System note: …]` blocks before replying, so the reply itself
// can't carry it — the frame's `data.text` is the proof).
import { test, expect } from '../fixtures'
import { bubbles, composer, openApp } from '../helpers'

const popup = (page: import('@playwright/test').Page) =>
  page.getByTestId('mention-popup')
const chips = (page: import('@playwright/test').Page) =>
  page.getByTestId('mention-chips')

test.describe('file mentions', () => {
  test.beforeEach(async ({ page }) => {
    await openApp(page)
  })

  test('@ flow: scope, pick, chip, send expands into the prompt @fast', async ({
    page,
    bus,
  }) => {
    const box = composer(page)
    await box.click()
    await page.keyboard.type('@')
    await expect(popup(page)).toBeVisible()
    // Field 1 filters projects; the click advances to field 2.
    await page.keyboard.type('proj')
    await popup(page).getByText('proj1').click()
    // Field 2 lists the seeded tree — dirs and files under proj1.
    await expect(popup(page).getByText('README.md')).toBeVisible()
    await popup(page).getByText('README.md').click()
    await expect(chips(page)).toContainText('README.md')
    // The picked `@query` text collapsed back to nothing.
    await expect(box).toHaveValue('')
    await page.keyboard.type('check this')
    // The turn's first journal frame is the user_message — it carries
    // the expanded prompt the backend saw plus the normalized chips.
    bus.drain()
    const userFrame = bus.next('journal', 15_000)
    await page.keyboard.press('Enter')
    const frame = (await userFrame).frame as {
      kind: string
      data: { text: string; mentions?: { path: string }[] }
    }
    expect(frame.kind).toBe('user_message')
    expect(frame.data.text).toContain('file mentions')
    expect(frame.data.text).toContain('@proj1 README.md')
    expect(frame.data.text).toContain('# proj1')
    expect(frame.data.mentions?.[0]?.path).toBe('README.md')
    // The bubble shows the user's text clean (trailing note stripped)
    // with the chip row on it; the echo reply still lands.
    await expect(
      page.getByTitle('Mentioned file — proj1 README.md')
    ).toBeVisible()
    await expect(bubbles(page).last()).toContainText('check this', {
      timeout: 15_000,
    })
  })

  test('a space after the @ exits mention mode — literal text stays @fast', async ({
    page,
  }) => {
    const box = composer(page)
    await box.click()
    await page.keyboard.type('mail me at user@')
    await expect(popup(page)).toBeVisible()
    await page.keyboard.type('example.com now')
    await expect(popup(page)).toBeHidden()
    await expect(box).toHaveValue('mail me at user@example.com now')
    await expect(chips(page)).toBeHidden()
  })

  test('mentions drawer: project → file row → chip @fast', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1280, height: 800 })
    await page.getByTitle(/^Mentions —/).click()
    const drawer = page.locator('aside').first()
    await expect(drawer).toBeVisible()
    await page.getByTestId('mentions-field-project').click()
    await drawer.getByText('proj1', { exact: true }).click()
    // Narrow the scope to src/ via field 2, then chip a body row.
    await page
      .getByTestId('mentions-scope-rows')
      .getByText('src/', { exact: true })
      .click()
    await drawer.getByText('src/util.py', { exact: true }).click()
    await expect(chips(page)).toContainText('proj1 src util.py')
  })

  test('drawer file view: click lines to pick a range @fast', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1280, height: 800 })
    await page.getByTitle(/^Mentions —/).click()
    const drawer = page.locator('aside').first()
    await page.getByTestId('mentions-field-project').click()
    await drawer.getByText('proj1', { exact: true }).click()
    // Scope the file itself through field 2 — the body becomes its
    // content with clickable line numbers.
    await page.getByTestId('mentions-field-path').click()
    await page
      .getByTestId('mentions-scope-rows')
      .getByText('src/util.py', { exact: true })
      .click()
    await expect(drawer.getByText('def helper():')).toBeVisible()
    await drawer.getByText('return 42').click()
    await page.getByTestId('mentions-insert-range').click()
    await expect(chips(page)).toContainText('proj1 src util.py:2')
  })

  test('#plans pseudo-project lists plan drafts @fast', async ({ page }) => {
    const box = composer(page)
    await box.click()
    await page.keyboard.type('@')
    await expect(popup(page)).toBeVisible()
    await popup(page).getByText('#plans').click()
    await expect(popup(page).getByText('seed-plan.md')).toBeVisible()
    await popup(page).getByText('seed-plan.md').click()
    await expect(chips(page)).toContainText('#plans seed-plan.md')
  })

  test('typing in the path field filters live — no refocus needed @fast', async ({
    page,
  }) => {
    const box = composer(page)
    await box.click()
    await page.keyboard.type('@')
    await popup(page).getByText('proj1').click()
    // Picking the project moved focus into the editable path field.
    await expect(
      popup(page).getByTestId('mention-field-path')
    ).toBeFocused()
    await page.keyboard.type('util')
    await expect(
      popup(page).getByText('src/util.py', { exact: true })
    ).toBeVisible()
    await expect(popup(page).getByText('README.md')).toBeHidden()
    // Enter chips the top row; focus lands back in the composer.
    await page.keyboard.press('Enter')
    await expect(chips(page)).toContainText('proj1 src util.py')
    await expect(box).toBeFocused()
  })

  test('directory mention: pinned "mention dir/" row chips the dir @fast', async ({
    page,
  }) => {
    const box = composer(page)
    await box.click()
    await page.keyboard.type('@')
    await popup(page).getByText('proj1').click()
    // A single click on the dir scopes into it; the pinned row
    // mentions the directory itself.
    await popup(page).getByText('src/', { exact: true }).click()
    await page.getByTestId('mention-dir-self').click()
    await expect(chips(page)).toContainText('proj1 src/')
  })

  test('drawer: typing in field 2 filters its rows @fast', async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1280, height: 800 })
    await page.getByTitle(/^Mentions —/).click()
    const drawer = page.locator('aside').first()
    const rows = page.getByTestId('mentions-scope-rows')
    await page.getByTestId('mentions-field-project').click()
    // Field 1 is a live filter too.
    await page.keyboard.type('proj2')
    await expect(drawer.getByText('proj1', { exact: true })).toBeHidden()
    await drawer.getByText('proj2', { exact: true }).click()
    // The pick moved focus to field 2; typing narrows its rows.
    await expect(
      page.getByTestId('mentions-field-path')
    ).toBeFocused()
    await page.keyboard.type('notes')
    await expect(rows.getByText('notes.md')).toBeVisible()
    await page.keyboard.press('Enter')
    // Enter commits the row — the body shows the file's content.
    await expect(drawer.getByText('# notes')).toBeVisible()
  })
})
