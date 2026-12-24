import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const read = f => readFileSync(new URL(f, import.meta.url), 'utf8')

test('the Google tag is in the page exactly once', () => {
  assert.equal(read('../index.html').split('googletagmanager.com/gtm.js?id=GTM-WFTKTVLQ').length, 2)
})

test('the page tells visitors about it: note, policy link, and a way to reach it from the map', () => {
  const app = read('./App.jsx')
  assert.match(app, /id="privacy"/)
  assert.match(app, /Google Analytics/)
  assert.match(app, /https:\/\/crashfreeindia\.org\/privacy-policy/)
  assert.match(app, /onClick=\{openPrivacy\}/)
})
