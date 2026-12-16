/** Dictation pinned to its conversation: a transcript whose upload
 * was still in flight when the user switched conversations lands in
 * the ORIGINAL conversation's stored draft — never leaking into the
 * newly shown one's composer. /agent/transcribe is faked; the upload
 * is held until released. Mic is Chromium's fake capture device. */
import type { Page, Route } from '@playwright/test'
import { test, expect } from '../fixtures'
import { api, composer, openApp } from '../helpers'

const stamp = () => `e2e-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`
const micButton = (page: Page) => page.getByTitle(/^Record voice message/)
const stopButton = (page: Page) => page.getByTitle(/^Stop recording/)

test.use({
  launchOptions: {
    args: [
      '--use-fake-device-for-media-stream',
      '--use-fake-ui-for-media-stream',
    ],
  },
  permissions: ['microphone'],
})

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem(
      'blueclient.settings',
      JSON.stringify({
        autoSendMic: false,
        voiceMode: false,
        silenceThreshold: 1,
        trimSilences: false,
      })
    )
  })
})

test('a transcript finishing after a conversation switch lands in the original draft @fast', async ({
  page,
}) => {
  const a = await api.newConversation(`e2e dictA ${stamp()}`)
  const text = `dictated ${stamp()}`
  let held: Route | null = null
  await page.route(/\/agent\/transcribe/, (route) => {
    held = route
  })
  await openApp(page)

  // Park the caret mid-draft — the transcript must splice THERE,
  // not append at the end of A's stored draft.
  await composer(page).fill('note: hello world')
  await composer(page).evaluate((el: HTMLTextAreaElement) =>
    el.setSelectionRange(6, 6)
  )

  // Dictate in A and stop — the upload is now held mid-transcribe.
  await micButton(page).click()
  await expect(stopButton(page)).toBeVisible()
  await page.waitForTimeout(700)
  await stopButton(page).click()
  await expect.poll(() => held).not.toBeNull()

  // Switch to B while A's transcribe is still uploading.
  const b = await api.newConversation(`e2e dictB ${stamp()}`)
  await expect(page.locator(`button[title*="(${b.ref})"]`)).toBeVisible()
  await expect(composer(page)).toHaveValue('')

  held!.fulfill({
    json: { transcript: text, language: 'en', forwarded: false },
  })

  // The transcript went to A's stored draft — B's box stays empty and
  // a toast says where it landed.
  await expect(page.getByText(/Dictation saved to/)).toBeVisible()
  await expect(composer(page)).toHaveValue('')
  const drafts = await page.evaluate(
    () => JSON.parse(localStorage.getItem('blueclient.drafts') ?? '{}') as Record<string, string>
  )
  expect(drafts[`sec:${a.ref}`] ?? '').toBe(`note: ${text} hello world`)
  expect(drafts[`sec:${b.ref}`] ?? '').not.toContain(text)
})
