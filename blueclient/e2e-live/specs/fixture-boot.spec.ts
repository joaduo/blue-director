/** Fixture-boot spec — pairs with `scripts/e2e/e2e-env-reset.sh <env> --profile
 * fixture`: a home restored from tests/fixtures/e2e-home/ must boot
 * over its canned state — the fixture's conversations are listed and
 * its plan draft shows in the plans drawer. Tagged @reset: expects
 * the fixture state to be present, so it only runs right after a
 * fixture-profile reset. Expected titles are read from the fixture
 * itself, keeping this spec in sync with the canned home. */
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { test, expect } from '../fixtures'
import { authModal, openApp } from '../helpers'

const FIXTURE_HOME = fileURLToPath(
  new URL('../../../tests/fixtures/e2e-home/', import.meta.url)
)

interface SessionIndex {
  recent?: { ref: string; title?: string }[]
}

const titles = (() => {
  const index = JSON.parse(
    readFileSync(
      `${FIXTURE_HOME}.storage/conversations-v2/index.json`,
      'utf8'
    )
  ) as SessionIndex
  return (index.recent ?? [])
    .map((e) => e.title)
    .filter((t): t is string => Boolean(t))
})()

test.describe('fixture boot @reset', () => {
  test('the canned conversations are listed in the drawer', async ({
    page,
    liveAuth,
  }) => {
    await openApp(page)
    await expect(authModal(page)).toHaveCount(0)

    await page
      .getByTitle(/^Secretary — conversations/)
      .first()
      .click()
    const drawer = page.locator('aside').first()
    await expect(drawer).toBeVisible()
    for (const title of titles) {
      await expect(drawer.getByText(title)).toBeVisible()
    }
    expect(liveAuth.user).toBeTruthy()
  })

  test('the canned plan draft is listed under its conversation', async ({
    page,
    liveAuth,
  }) => {
    await openApp(page)
    await page.getByTitle(/^Plan drafts/).first().click()
    const drawer = page.locator('aside').first()
    await expect(drawer).toBeVisible()
    // The fixture plan belongs to a fixture conversation — flip the
    // drawer from current-only to all groups.
    await page.getByTitle(/^All conversations/).first().click()
    // PlanRow renders the file name — base('…/grocery-trip-draft.md').
    await expect(
      drawer.getByText('grocery-trip-draft.md')
    ).toBeVisible()
    expect(liveAuth.user).toBeTruthy()
  })
})
