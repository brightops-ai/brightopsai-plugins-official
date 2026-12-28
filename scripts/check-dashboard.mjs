#!/usr/bin/env node
// Builds, lints and tests the marketplace-scout dashboard in a temporary copy, with the packages its
// lockfile pins and no others. Run from the repository root: node scripts/check-dashboard.mjs
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { cpSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync } from 'node:fs'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const SKILL = 'plugins/marketplace-scout/skills/marketplace-scout'
const SAMPLE = readFileSync(join(SKILL, 'examples/sample-output.csv'), 'utf8')
const app = realpathSync(mkdtempSync(join(tmpdir(), 'dashboard-check-')))
process.on('exit', () => rmSync(app, { recursive: true, force: true }))

function run(name, command, ...args) {
  return new Promise((resolve, reject) => {
    const child = spawn(command, args, { cwd: app })
    let output = ''
    child.stdout.on('data', data => { output += data })
    child.stderr.on('data', data => { output += data })
    child.on('error', reject)
    child.on('close', code => {
      if (code === 0) resolve(console.log(`ok   ${name}`))
      else reject(new Error(`${name} failed (exit ${code})\n${output}`))
    })
  })
}

const text = html => html.replace(/<[^>]*>/g, '').trim()

/** Controls in the HTML that a screen reader would announce without a name. */
function unnamed(html) {
  const found = []
  for (const [control, attributes, content] of html.matchAll(/<(?:button|a)\b([^>]*)>([\s\S]*?)<\/(?:button|a)>/g)) {
    if (!/aria-label="[^"]/.test(attributes) && !text(content)) found.push(control.slice(0, 160))
  }
  const labels = [...html.matchAll(/<label\b[^>]*>[\s\S]*?<\/label>/g)].filter(([label]) => text(label)).join('')
  for (const [control] of html.matchAll(/<(?:input|select|textarea)\b[^>]*>/g)) {
    if (!/aria-label="[^"]/.test(control) && !labels.includes(control)) found.push(control)
  }
  return found
}

async function tests() {
  const need = createRequire(join(app, 'package.json'))
  const { createServer } = await import(pathToFileURL(join(app, 'node_modules/vite/dist/node/index.js')))
  const { createElement } = need('react')
  const { renderToStaticMarkup } = need('react-dom/server')
  const vite = await createServer({ root: app, server: { middlewareMode: true, ws: false }, appType: 'custom', logLevel: 'error' })
  const load = path => vite.ssrLoadModule(path)
  const cases = {
    async 'every row of the sample is read'() {
      const { loadListingsFromCsv } = await load('/src/utils/csv.ts')
      globalThis.fetch = async () => new Response(SAMPLE.replaceAll(',facebook,', ',ebay,'))
      const listings = await loadListingsFromCsv('/data/x.csv')
      assert.equal(listings.length, SAMPLE.trim().split('\n').length - 1)
      for (const listing of listings) {
        assert.equal(listing.platform, 'ebay', 'the platform comes from its own column')
        assert.ok(listing.title && listing.price > 0 && listing.gradeBreakdown.priceValue)
      }
    },
    async 'a failed request is an error, not a list'() {
      const { loadListingsFromCsv } = await load('/src/utils/csv.ts')
      for (const status of [404, 500]) {
        globalThis.fetch = async () => new Response('<h1>Not found</h1>', { status })
        await assert.rejects(loadListingsFromCsv('/data/x.csv'), new RegExp(status))
      }
    },
    async 'a filter keeps only what is known to pass it'() {
      const { applyFilters, createDefaultFilters } = await load('/src/utils/filters.ts')
      const listings = [null, 0, 3.9, 4, 5].map(sellerRating => ({ grade: 'A', price: 10, redFlags: [], sellerRating }))
      const kept = applyFilters(listings, { ...createDefaultFilters(), minSellerRating: 4 })
      assert.deepEqual(kept.map(l => l.sellerRating), [4, 5])
      assert.equal(applyFilters(listings, createDefaultFilters()).length, listings.length)
    },
    async 'every control has a name'() {
      const { loadListingsFromCsv } = await load('/src/utils/csv.ts')
      const { createDefaultFilters } = await load('/src/utils/filters.ts')
      globalThis.fetch = async () => new Response(SAMPLE)
      const listings = await loadListingsFromCsv('/data/x.csv')
      const nothing = () => {}
      // One set of props for all components: each takes what it knows.
      const flips = { totalProfit: 1, totalInvestment: 1, avgRoi: 1, itemCount: 1, estTurnaroundDays: '3-5' }
      const session = id => ({ id, timestamp: '2026-01-01T10:00:00Z', label: id, listingCount: 1, gradeDistribution: { A: 1 } })
      const props = {
        listings, listing: listings[0], bestDeal: listings[0], totalCount: listings.length, sessions: [session('a'), session('b')],
        filters: createDefaultFilters(), searchTerms: ['a', 'b'], conditions: ['New'], priceRange: [0, 10], activeSearchId: 'a',
        sortField: 'grade', sortAsc: true, viewMode: 'grid', theme: 'light', activeTab: 'scouts', flipCount: 1, grade: 'A',
        gradeDistribution: { A: 1 }, avgPriceVsMarket: -5, top10FlipStats: flips, allFlipStats: flips,
        onChange: nothing, onClick: nothing, onClose: nothing, onSelect: nothing, onSort: nothing, onSelectSearch: nothing,
        onToggleCollapse: nothing, onToggleTheme: nothing, updateFilter: nothing,
      }
      const wrong = []
      let controls = 0
      for (const folder of ['components', 'views']) {
        for (const file of readdirSync(join(app, 'src', folder)).sort()) {
          const { default: Component } = await load(`/src/${folder}/${file}`)
          for (const collapsed of [false, true]) {
            const html = renderToStaticMarkup(createElement(Component, { ...props, collapsed }))
            controls += html.match(/<(button|a|input|select)\b/g)?.length ?? 0
            wrong.push(...unnamed(html).map(control => `${file}: ${control}`))
          }
        }
      }
      assert.ok(controls > 40, `only ${controls} controls were drawn`)
      assert.deepEqual([...new Set(wrong)], [])
    },
  }
  const failed = []
  for (const [name, test] of Object.entries(cases)) {
    try {
      await test()
      console.log(`ok   ${name}`)
    } catch (error) {
      failed.push(`${name}\n${error.stack}`)
    }
  }
  await vite.close()
  if (failed.length > 0) throw new Error(failed.join('\n\n'))
}

cpSync(join(SKILL, 'assets/dashboard'), app, { recursive: true, filter: path => !/\/(node_modules|dist)(\/|$)/.test(path) })
try {
  await run('install', 'npm', 'ci', '--ignore-scripts', '--no-audit', '--no-fund')
  const results = await Promise.allSettled([
    run('types and build', 'npm', 'run', 'build'),
    run('lint, warnings included', 'npm', 'run', 'lint', '--', '--max-warnings', '0'),
    tests(),
  ])
  const failures = results.filter(result => result.status === 'rejected')
  for (const { reason } of failures) console.error(`FAIL ${reason.message}`)
  process.exitCode = failures.length > 0 ? 1 : 0
} catch (error) {
  console.error(`FAIL ${error.message}`)
  process.exitCode = 1
}
