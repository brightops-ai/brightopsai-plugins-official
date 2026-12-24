// Run by `verify.py use` through `playwright-cli run-code`, on a tab at <stub>/blank#<addresses as JSON>.
// Uses the marketplace-scout dashboard and the print-audit viewer as a person would, and returns what went
// wrong as JSON. Screenshots go to .playwright-cli/verify/. The numbers follow from the input in programs.py.
async (page) => {
  const out = '.playwright-cli/verify'
  const at = JSON.parse(decodeURIComponent(new URL(page.url()).hash.slice(1)))
  const problems = [], done = [], known = {}   // known: bug name in KNOWN of verify.py -> still there?
  let steps = 0, shots = 0, fonts = 0, saved = null
  const expect = (ok, text) => { if (!ok) throw new Error(`expected ${text}`) }
  const same = (got, want, what) => expect(JSON.stringify(got) === JSON.stringify(want), `${what} to be ${JSON.stringify(want)}, got ${JSON.stringify(got)}`)

  // Reads screenshots in the first tab, since a page's own 3D canvas cannot be read back.
  // changed: share of pixels that differ from `before`. red, cyan, blue: share with clearly that colour.
  const measure = (png, before) => page.evaluate(async ([a, b]) => {
    const read = async b64 => {
      const img = await createImageBitmap(await (await fetch(`data:image/png;base64,${b64}`)).blob())
      const c = new OffscreenCanvas(img.width, img.height).getContext('2d')
      c.drawImage(img, 0, 0)
      return c.getImageData(0, 0, img.width, img.height).data
    }
    const now = await read(a), old = b && await read(b), n = now.length / 4, sum = { changed: 0, red: 0, cyan: 0, blue: 0 }
    for (let i = 0; i < now.length; i += 4) {
      const [r, g, bl] = [now[i], now[i + 1], now[i + 2]]
      if (r > 110 && r > g * 1.7 && r > bl * 1.7) sum.red++
      if (g > 110 && bl > 110 && r < g * 0.55 && bl < g * 1.3) sum.cyan++
      if (bl > 120 && bl > r * 1.6 && bl > g * 1.3) sum.blue++
      if (old && Math.abs(r - old[i]) + Math.abs(g - old[i + 1]) + Math.abs(bl - old[i + 2]) > 30) sum.changed++
    }
    return Object.fromEntries(Object.entries(sum).map(([k, v]) => [k, Math.round(v / n * 10000) / 10000]))
  }, [png, before])

  // Each flow is its own visitor. Nothing leaves this machine: any outside request is refused and fails,
  // except the dashboard's Google Fonts, which are refused and counted.
  const flow = async (name, options, body) => {
    const context = await page.context().browser().newContext({
      viewport: { width: 1440, height: 900 }, reducedMotion: 'reduce', colorScheme: 'light', acceptDownloads: true, ...options,
    })
    context.setDefaultTimeout(10000)
    let where = 'start', mine = 0
    const problem = text => { mine++; problems.push(`${name} / ${where}: ${text}`) }
    const isFont = url => /^https:\/\/fonts\.(googleapis|gstatic)\.com\//.test(url)
    const inside = Object.values(at).map(u => new URL(u).origin)
    await context.route(u => /^(https?|wss?):$/.test(u.protocol) && !inside.includes(u.origin.replace(/^ws/, 'http')), route => {
      const url = route.request().url()
      if (name.startsWith('dashboard') && isFont(url)) { fonts++; return route.fulfill({ contentType: 'text/css', body: '' }) }
      problem(`request to the outside: ${route.request().method()} ${url}`)
      return route.abort()
    })
    const tab = await context.newPage()
    tab.on('pageerror', e => problem(`uncaught ${e.message}`))
    tab.on('console', m => { if (m.type() === 'error') problem(`console error: ${m.text().slice(0, 300)}`) })
    tab.on('response', r => { if (r.status() >= 400) problem(`HTTP ${r.status()} ${r.url()}`) })
    tab.on('requestfailed', r => { if (r.failure()?.errorText !== 'net::ERR_ABORTED') problem(`failed ${r.url()} ${r.failure()?.errorText}`) })
    const t = {
      tab,
      step: async (title, fn) => {
        steps++
        where = title
        const before = mine
        try { await fn() } catch (e) {
          problem(e.message.split('\n').slice(0, 3).join(' '))
          await tab.screenshot({ path: `${out}/FAILED-${name}-${title.replace(/\W+/g, '-')}.png` }).catch(() => {})
          await tab.reload().catch(() => {})   // the next step starts from a clean page
        }
        if (mine === before) done.push(`${name} / ${title}`)
      },
      text: async selector => (await tab.locator(selector).first().innerText()).replace(/\s+/g, ' ').trim(),
      texts: async selector => (await tab.locator(selector).allInnerTexts()).map(s => s.replace(/\s+/g, ' ').trim()),
      // Waits until the elements read exactly `want`.
      reads: async (selector, want) => {
        let got
        for (let i = 0; i < 30; i++) {
          got = await t.texts(selector)
          if (JSON.stringify(got) === JSON.stringify(want)) return
          await tab.waitForTimeout(100)
        }
        same(got, want, selector)
      },
      // The dashboard's stylesheet applies only once its Google Fonts import is answered.
      styled: () => tab.waitForFunction(() => getComputedStyle(document.body).getPropertyValue('--color-bg')),
      view: async (canvas = '#canvas-primary') => {
        let last = ''
        for (let i = 0; i < 50; i++) {
          const png = (await tab.locator(canvas).screenshot()).toString('base64')
          if (png === last) return png
          last = png
          await tab.waitForTimeout(150)
        }
        throw new Error('expected the 3D view to come to rest')
      },
      // Runs fn and expects it to change the 3D view by at least `least` of its pixels.
      moves: async (what, fn, least = 0.003) => {
        const before = await t.view()
        await fn()
        await tab.waitForTimeout(600)
        const m = await measure(await t.view(), before)
        expect(m.changed > least, `${what} to change the 3D view, got ${JSON.stringify(m)}`)
        return m
      },
      // Nothing cut off: no sideways scroll, no control beyond the edge, no control covered by another element.
      fits: async () => {
        const [over, cut, covered] = await tab.evaluate(() => {
          const scrolls = e => e && (/auto|scroll/.test(getComputedStyle(e).overflowX) || scrolls(e.parentElement))
          const label = e => `"${(e.innerText || e.id || e.ariaLabel || e.tagName).trim().slice(0, 30)}"`
          const all = [...document.querySelectorAll('button, a, input, select, h1, h2, h3')]
            .filter(e => e.checkVisibility({ visibilityProperty: true, opacityProperty: true }) && e.getBoundingClientRect().width > 1)
          return [document.documentElement.scrollWidth - innerWidth,
            all.filter(e => { const b = e.getBoundingClientRect(); return (b.right > innerWidth + 1 || b.left < -1) && !scrolls(e.parentElement) }).map(label),
            document.querySelector('.panel-overlay') ? [] : all.filter(e => {
              const b = e.getBoundingClientRect(), x = b.x + b.width / 2, y = b.y + b.height / 2, top = document.elementFromPoint(x, y)
              return top && x > 0 && x < innerWidth && y > 0 && y < innerHeight && !e.contains(top) && !top.contains(e) && !e.closest('label')?.contains(top)
            }).map(label)]
        })
        expect(over <= 0, `no sideways scroll, got ${over} px`)
        expect(!cut.length, `nothing cut off at the side, got ${cut.slice(0, 5).join(', ')}`)
        expect(!covered.length, `no control covered, got ${covered.slice(0, 5).join(', ')}`)
      },
      // Takes the picture, and expects every piece of text in it to stand out from what is behind it.
      shot: async file => {
        await tab.waitForTimeout(400)
        const texts = await tab.evaluate(() => [...document.querySelectorAll('body *')].filter(e =>
          [...e.childNodes].some(n => n.nodeType === 3 && /[\p{L}\p{N}]/u.test(n.data)) && !e.closest(':disabled, script, style, option')
          && e.checkVisibility({ visibilityProperty: true })).map(e => {
          const b = e.getBoundingClientRect(), top = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2)
          return { text: e.textContent.trim().slice(0, 30), x: b.x, y: b.y, w: b.width, h: b.height, seen: b.width > 4 && b.height > 4 && b.x >= 0 && b.y >= 0 && b.right <= innerWidth && b.bottom <= innerHeight && (top === e || e.contains(top)) }
        }).filter(x => x.seen))
        const png = (await tab.screenshot({ path: `${out}/${file}.png` })).toString('base64')
        shots++
        const faint = await page.evaluate(async ([b64, list, width]) => {
          const img = await createImageBitmap(await (await fetch(`data:image/png;base64,${b64}`)).blob())
          const c = new OffscreenCanvas(img.width, img.height).getContext('2d'), k = img.width / width
          c.drawImage(img, 0, 0)
          const light = v => { v /= 255; return v <= 0.04 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4 }
          return list.map(x => {
            const p = c.getImageData(x.x * k, x.y * k, Math.max(1, x.w * k), Math.max(1, x.h * k)).data
            let lo = 1, hi = 0
            for (let i = 0; i < p.length; i += 4) {
              const l = 0.2126 * light(p[i]) + 0.7152 * light(p[i + 1]) + 0.0722 * light(p[i + 2])
              lo = Math.min(lo, l); hi = Math.max(hi, l)
            }
            return { text: x.text, contrast: (hi + 0.05) / (lo + 0.05) }
          }).filter(x => x.contrast < 2)
        }, [png, texts, tab.viewportSize().width])
        if (texts.length < 4) problem(`expected text on ${file}.png, got ${texts.length} pieces`)
        if (faint.length) problem(`expected readable text on ${file}.png, got ${faint.slice(0, 5).map(x => `"${x.text}" at ${x.contrast.toFixed(1)}:1`).join(', ')}`)
      },
    }
    try { await body(t) } finally { await context.close() }
  }

  // ---- marketplace-scout dashboard: 8 invented bikes, 2 lamps ----
  const prices = '.listing-card-price'
  const byGrade = ['$200', '$500', '$100', '$1,000', '$300', '$80', '$150', '$50']

  const dashboard = () => flow('dashboard', { viewport: { width: 1440, height: 1250 } }, async ({ tab, step, styled, text, texts, reads, fits, shot }) => {
    const chip = name => tab.locator('.sidebar .chip').getByText(name, { exact: true })
    await step('newest search, best grade first', async () => {
      await tab.goto(`${at.dashboard}/`)
      await styled()
      await reads(prices, byGrade)
      await reads('.main-toolbar .mono-label', ['8 LISTINGS'])
      await reads('.search-tabs-wrapper .tab-count', ['2', '8'])
      same(await text('.listing-card-title'), 'Trail bike, 29 in <b>large</b>', 'a title with markup, as text')
      expect(await tab.locator('.listing-card-image').evaluate(i => i.naturalWidth) === 2, 'the listing picture')
      const look = name => tab.locator('.search-tabs-wrapper .tab').filter({ hasText: name }).evaluate(e => getComputedStyle(e).backgroundColor)
      expect(await look('Road bikes') !== await look('Desk lamps'), 'the chosen search to look different')
      await fits()
      await shot('dashboard')
    })
    await step('sums worked out by hand', async () => {
      // Profit = median - 13% - shipping - price, over the four that make one: 133 + 171 + 64 + 106.
      await reads('.hero-stat-value', ['$474', '$474'])
      same((await texts('.hero-stat-meta')).slice(1), ['$1,800 invested 26% avg ROI 7-14 days'], 'the investment')
      same(await texts('.stats-grade-pill'), ['A+:1', 'A:1', 'B:2', 'C:2', 'D:1', 'F:1'], 'grades')
      same(await texts('.stats-secondary-value'), ['8', '-34%', '$50'], 'count, average, best deal')
    })
    await step('sorting the cards', async () => {
      for (const [name, want] of [
        ['Price Low', ['$50', '$80', '$100', '$150', '$200', '$300', '$500', '$1,000']],
        ['Price High', ['$1,000', '$500', '$300', '$200', '$150', '$100', '$80', '$50']],
        ['Nearest', ['$300', '$80', '$500', '$50', '$200', '$1,000', '$150', '$100']],
        ['Best Grade', byGrade],
      ]) {
        await tab.getByRole('button', { name, exact: true }).click()
        await reads(prices, want)
      }
    })
    await step('each filter', async () => {
      const look = name => chip(name).evaluate(e => getComputedStyle(e).backgroundColor)
      await chip('F').click()
      await reads(prices, byGrade.slice(0, 7))
      await tab.mouse.move(0, 0)   // a chip under the pointer looks different anyway
      await tab.waitForTimeout(300)
      expect(await look('A') !== await look('F'), 'a chosen grade to look different')
      expect(await look('Good') === await look('F'), 'a condition that is not chosen to look like it')
      await chip('F').click()
      const [least, most] = [tab.locator('.filter-price-range input').first(), tab.locator('.filter-price-range input').last()]
      await least.fill('100')
      await most.fill('300')
      await reads(prices, ['$200', '$100', '$300', '$150'])
      await least.fill('')
      await most.fill('')
      await chip('Fair').click()
      await reads(prices, ['$80', '$150', '$50'])
      await tab.getByText('Hide flagged').click()
      await reads(prices, ['$80'])
      await tab.getByText('Hide flagged').click()
      await chip('Fair').click()
      await tab.locator('.sidebar select').selectOption('4.5')
      await reads(prices, ['$200', '$500', '$100', '$1,000'])
      await reads('.stats-secondary-value', ['4', '-40%', '$200'])
      await tab.locator('.sidebar select').selectOption('')
      await reads(prices, byGrade)
    })
    await step('details of one listing', async () => {
      await tab.locator('.listing-card').filter({ hasText: 'Folding bike' }).click()
      await reads('.panel-title', ['Folding bike'])
      await reads('.grade-row-value', ['D', 'D', 'D', 'D', 'D'])
      await reads('.red-flag-item', ['Stock photos', 'Vague text'])
      const range = await text('.panel-chips')
      expect(/\$160$/.test(range), `nothing after the median, got ${range}`)
      same(await tab.locator('.panel-actions a').first().getAttribute('href'), 'https://example.com/listing/5', 'the link')
      await fits()
      await shot('dashboard-details')
      await tab.getByRole('button', { name: 'Close panel' }).click()
      await reads('.panel-title', [])
      await tab.locator('.listing-card').first().click()
      await reads('.panel-title', ['Trail bike, 29 in <b>large</b>'])
      await tab.mouse.click(20, 600)
      await reads('.panel-title', [])
    })
    await step('cards by keyboard', async () => {
      const card = tab.locator('.listing-card').filter({ hasText: 'Folding bike' })
      const close = async () => {
        await reads('.panel-title', ['Folding bike'])
        await tab.getByRole('button', { name: 'Close panel' }).click()
        await reads('.panel-title', [])
      }
      // Reached with Tab, not with focus(): from the card before it, past that card's link and button.
      await tab.locator('.listing-card').filter({ hasText: 'Old cruiser' }).locator('.scout-btn').focus()
      await tab.keyboard.press('Tab')
      expect(await card.evaluate(e => e === document.activeElement), 'Tab to reach the next card')
      await tab.keyboard.press('Enter')
      await close()
      await card.focus()
      await tab.keyboard.press('Space')
      await close()
      for (const key of ['Enter', 'Space']) {
        await card.locator('.scout-btn').focus()
        await tab.keyboard.press(key)
        await close()
      }
      await card.locator('.scout-btn').click()
      await close()
      // A link in a card stays a link.
      await card.locator('.link-btn').first().evaluate(a => a.addEventListener('click', e => { window.followed = true; e.preventDefault() }))
      await card.locator('.link-btn').first().focus()
      await tab.keyboard.press('Enter')
      expect(await tab.evaluate(() => window.followed), 'Enter to follow the link')
      await reads('.panel-title', [])
    })
    await step('Escape closes the details and gives the focus back', async () => {
      const card = tab.locator('.listing-card').filter({ hasText: 'Folding bike' })
      const focused = async what => expect(await card.evaluate(e => e === document.activeElement), `the focus on the card after ${what}`)
      await card.focus()
      await tab.keyboard.press('Enter')
      await reads('.panel-title', ['Folding bike'])
      await tab.getByRole('button', { name: 'Close panel' }).focus()
      await tab.keyboard.press('Escape')
      await reads('.panel-title', [])
      await focused('Escape')
      await tab.keyboard.press('Enter')
      await reads('.panel-title', ['Folding bike'])
      await tab.getByRole('button', { name: 'Close panel' }).click()
      await reads('.panel-title', [])
      await focused('the close button')
    })
    await step('sorting the table by keyboard', async () => {
      await tab.getByRole('button', { name: 'Table view' }).click()
      const sorts = () => tab.locator('th').evaluateAll(all => all.filter(e => e.ariaSort).map(e => `${e.innerText.trim().toLowerCase()} ${e.ariaSort}`))
      same(await sorts(), ['grade ascending'], 'the sort state at first')
      // Reached with Tab, from the header before it.
      await tab.getByRole('columnheader', { name: 'Title' }).getByRole('button').focus()
      await tab.keyboard.press('Tab')
      await tab.keyboard.press('Enter')
      await reads('.table-cell-price', ['$50', '$80', '$100', '$150', '$200', '$300', '$500', '$1,000'])
      same(await sorts(), ['price ascending'], 'the sort state after Enter')
      await shot('dashboard-table-focus')
      await tab.keyboard.press('Space')
      await reads('.table-cell-price', ['$1,000', '$500', '$300', '$200', '$150', '$100', '$80', '$50'])
      same(await sorts(), ['price descending'], 'the sort state after Space')
      const grade = tab.getByRole('columnheader', { name: 'Grade' })
      await grade.click()
      await reads('.table-cell-price', byGrade)
      await tab.getByRole('button', { name: 'Grid view' }).click()
    })
    await step('the table', async () => {
      await tab.getByRole('button', { name: 'Table view' }).click()
      await reads('.table-cell-price', byGrade)
      const price = tab.locator('th').filter({ hasText: 'Price' })
      await price.click()
      await reads('.table-cell-price', ['$50', '$80', '$100', '$150', '$200', '$300', '$500', '$1,000'])
      await price.click()
      await reads('.table-cell-price', ['$1,000', '$500', '$300', '$200', '$150', '$100', '$80', '$50'])
      await tab.locator('th').filter({ hasText: 'Title' }).click()
      await reads('.table-cell-title >> nth=0', ['Cargo bike with a long name that has to wrap or be cut off neatly'])
      await price.click()
      await fits()
      await shot('dashboard-table')
      await tab.locator('tbody tr').nth(1).focus()
      await tab.keyboard.press('Enter')
      await reads('.panel-title', ['Old cruiser'])
      await tab.getByRole('button', { name: 'Close panel' }).click()
      await tab.getByRole('button', { name: 'Grid view' }).click()
    })
    await step('flips and the profit slider', async () => {
      await reads('.nav-tab-count', ['4'])
      await tab.getByRole('tab', { name: 'Flips' }).click()
      await reads('.flip-profit', ['$133', '$64', '$171', '$106'])
      await reads('.flip-roi', ['67%', '64%', '34%', '11%'])
      await reads('.flips-summary-value', ['4 items', '$1,800', '$474', '26%'])
      await fits()
      await shot('dashboard-flips')
      await tab.getByLabel('Minimum profit threshold').fill('130')
      await reads('.flip-profit', ['$133', '$171'])
      await reads('.flips-summary-value', ['2 items', '$700', '$304', '43%'])
    })
    await step('a link in a flips row by keyboard', async () => {
      await tab.getByRole('tab', { name: 'Flips' }).click()
      await tab.getByLabel('Minimum profit threshold').fill('0')
      const row = tab.locator('tbody tr').filter({ hasText: 'City bike' })
      await row.locator('a').evaluate(a => a.addEventListener('click', e => { window.flipFollowed = true; e.preventDefault() }))
      await row.locator('a').focus()
      await tab.keyboard.press('Enter')
      await tab.waitForTimeout(200)
      same([await tab.evaluate(() => window.flipFollowed === true), await texts('.panel-title')], [true, []], 'Enter on the link: followed, details open')
      await row.focus()
      await tab.keyboard.press('Enter')
      await reads('.panel-title', ['City bike'])
      await tab.getByRole('button', { name: 'Close panel' }).click()
    })
    await step('analytics, light and dark', async () => {
      await tab.getByRole('tab', { name: 'Analytics' }).click()
      await reads('.analytics-hero-value', ['8', '$298', '-34%', '4', '$474', '26%'])
      const widths = await tab.locator('.grade-chart-bar').evaluateAll(b => b.map(x => Math.round(x.getBoundingClientRect().width / x.parentElement.getBoundingClientRect().width * 100)))
      same(widths, [50, 50, 100, 100, 50, 50], 'the width of the grade bars, in %')
      await shot('dashboard-analytics')
      await tab.getByRole('button', { name: 'Switch to dark mode' }).click()
      await tab.reload()
      await styled()
      await reads('.header-title', ['Marketplace Scout'])
      same(await tab.locator('html').getAttribute('data-theme'), 'dark', 'the theme after a reload')
      await reads(prices, byGrade)
      await shot('dashboard-dark')
    })
    await step('an older search', async () => {
      await tab.locator('.search-tabs-wrapper .tab').filter({ hasText: 'Desk lamps' }).click()
      await reads(prices, ['$20', '$60'])
    })
    await step('a slow answer for the search before', async () => {
      // The page asks for latest.csv until it knows the searches. Here that answer is the lamps, and late.
      let answered = 0
      await tab.route('**/data/latest.csv', async route => {
        const lamps = await route.fetch({ url: `${at.dashboard}/data/marketplace_results_2026-01-11_10-00.csv` })
        await tab.waitForTimeout(1500)
        await route.fulfill({ response: lamps })
        answered++
      })
      await tab.reload()
      await styled()
      await reads(prices, byGrade)
      same(answered, 0, 'late answers before the list is there')
      for (let i = 0; i < 50 && !answered; i++) await tab.waitForTimeout(100)
      await tab.waitForTimeout(500)
      expect(answered, 'the late answer to arrive')
      await reads(prices, byGrade)
      await tab.unroute('**/data/latest.csv')
    })
  })

  const phone = () => flow('dashboard-phone', { viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true }, async ({ tab, step, styled, reads, fits, shot }) => {
    const list = async width => {
      await tab.goto(`${at.dashboard}/`)
      await styled()
      // A phone page is first laid out 980 px wide, and shows latest.csv before it knows the searches.
      await tab.waitForFunction(w => innerWidth === w && document.querySelectorAll('.search-tabs-wrapper .tab').length === 2, width)
      await tab.waitForTimeout(500)
      await reads(prices, byGrade)
      // All eight listings, not a strip of them: the page scrolls, the list does not.
      const [inner, whole] = await tab.locator('.main-content').evaluate(e => [e.clientHeight, e.scrollHeight])
      expect(inner > 1000 && inner >= whole, `the whole list on the page, got ${inner} of ${whole} px`)
      await tab.locator('.listing-card').last().tap({ position: { x: 20, y: 20 } })
      await reads('.panel-title', ['Racing bike'])
      await tab.getByRole('button', { name: 'Close panel' }).tap()
      await fits()
    }
    for (const [width, height] of [[390, 844], [320, 640]]) {
      await step(`list, flips, details and analytics at ${width} px`, async () => {
        await tab.setViewportSize({ width, height })
        await list(width)
        await tab.evaluate(() => scrollTo(0, 0))
        await shot(`dashboard-${width}`)
        await tab.locator('.listing-card').first().evaluate(e => e.scrollIntoView())
        await shot(`dashboard-${width}-list`)
        await tab.getByRole('button', { name: 'Table view' }).tap()
        await reads('.table-cell-price', byGrade)
        await fits()
        await tab.getByRole('tab', { name: 'Flips' }).tap()
        await fits()
        await shot(`dashboard-${width}-flips`)
        await tab.locator('.table-cell-title, td').getByText('City bike').first().tap()
        await reads('.panel-title', ['City bike'])
        await fits()
        await shot(`dashboard-${width}-details`)
        await tab.getByRole('button', { name: 'Close panel' }).tap()
        await tab.getByRole('tab', { name: 'Analytics' }).tap()
        await fits()
        await shot(`dashboard-${width}-analytics`)
      })
    }
    await step('the list with the phone on its side', async () => {
      await tab.setViewportSize({ width: 844, height: 390 })
      await list(844)
      await tab.locator('.listing-card').first().evaluate(e => e.scrollIntoView())
      await shot('dashboard-844-list')
    })
  })

  // ---- print-audit viewer: bad.stl has five findings, one of them a block floating at (9, 9, 8) ----
  const count = '#findings-count'

  const viewer = () => flow('viewer', {}, async ({ tab, step, text, texts, reads, view, moves, fits, shot }) => {
    const box = id => tab.locator(`#${id}`)
    await step('the report and the model', async () => {
      await tab.goto(`${at.bad}/`)
      await reads('#report-title', ['Print Audit: bad.stl'])
      await reads(count, ['5'])
      const pills = await texts('.pill')
      same([pills[0], pills.at(-1)], ['Basic PLA (0.4mm)', 'Support-Free: FAIL'], 'the first and last pill')
      expect((await text('.finding-card')).startsWith('CRIT bad P1 (9.0, 9.0, 8.0) [F1] Mid-air floating island'), `the floating block first, got ${await text('.finding-card')}`)
      const m = await measure(await view())
      expect(m.blue > 0.1, `the model, got ${JSON.stringify(m)}`)
      await fits()
      await shot('viewer')
    })
    await step('from below: overhangs red, bed contact cyan', async () => {
      await moves('the Bottom button', () => tab.getByRole('button', { name: 'Bottom' }).click(), 0.05)
      const m = await measure(await view())
      expect(m.red > 0.03 && m.cyan > 0.001, `red and cyan faces, got ${JSON.stringify(m)}`)
      await shot('viewer-bottom')
      await moves('Pins', () => box('toggle-pins').uncheck(), 0.001)
      await moves('Overhangs', () => box('toggle-overhang').uncheck(), 0.03)
      await moves('Bed', () => box('toggle-bed').uncheck(), 0.001)
      const none = await measure(await view())
      expect(none.red < 0.001 && none.cyan < 0.001, `no red or cyan left, got ${JSON.stringify(none)}`)
      for (const id of ['toggle-pins', 'toggle-overhang', 'toggle-bed']) await box(id).check()
    })
    await step('camera buttons and dragging', async () => {
      for (const name of ['Top', 'Front', 'Right', 'Iso']) await moves(name, () => tab.getByRole('button', { name, exact: true }).click(), 0.02)
      const b = await box('canvas-primary').boundingBox()
      await moves('dragging', async () => {
        await tab.mouse.move(b.x + 100, b.y + 150)
        await tab.mouse.down()
        await tab.mouse.move(b.x + 300, b.y + 170, { steps: 5 })
        await tab.mouse.up()
      }, 0.02)
      await moves('Reset', () => tab.getByRole('button', { name: 'Reset', exact: true }).click(), 0.02)
    })
    await step('findings: filter and fly to one', async () => {
      await tab.locator('[data-sev="high"]').click()
      await reads(count, ['4 / 5'])
      await tab.locator('[data-sev="medium"]').click()
      await reads(count, ['1 / 5'])
      await moves('the neck finding', () => tab.locator('.finding-card').click(), 0.02)
      expect((await texts('.legend-item')).includes('Neck'), 'the neck in the legend')
      same(await tab.locator('.finding-card.selected').count(), 1, 'selected findings')
      await tab.locator('[data-sev="all"]').click()
      await reads(count, ['5'])
      await tab.locator('#btn-reset-cam').click()
    })
    await step('split preview', async () => {
      await moves('the split preview', () => box('toggle-split-preview').check(), 0.02)
      await moves('lifting the upper half', () => box('split-explode-slider').fill('40'), 0.02)
      await reads('#split-explode-val', ['40'])
      await shot('viewer-split')
      await box('toggle-split-preview').uncheck()
    })
    await step('choosing fixes and saving the plan', async () => {
      const pick = id => tab.locator(`[data-rec-id="${id}"]`)
      expect((await text('#combined-summary')).startsWith('Selected (1): Rigid: +21.1%'), `the first fix chosen, got ${await text('#combined-summary')}`)
      await pick('rec_slicer_tree_supports').check()
      await pick('rec_cad_chamfer_teardrop').check()
      expect((await text('.conflict-inline-banner')).includes('Tree Supports'), 'a warning about two fixes that exclude each other')
      await pick('rec_slicer_tree_supports').uncheck()
      same(await tab.locator('.conflict-inline-banner').count(), 0, 'warnings left')
      // 21.1 + 0.55 * 12, the second fix at reduced weight.
      expect((await text('#combined-summary')).startsWith('Selected (2): Rigid: +27.7%'), `both added up, got ${await text('#combined-summary')}`)
      await box('btn-save-plan').click()
      await tab.locator('#save-toast').getByText('Saved 2 fix(es) to selected_fixes.json').waitFor()
      expect((await box('handoff-textarea').inputValue()).startsWith('Apply the following 2 approved'), 'the prompt for the agent')
      await shot('viewer-plan')
      saved = ['rec_slicer_4walls_gyroid', 'rec_cad_chamfer_teardrop']
    })
  })

  const comparison = () => flow('viewer-compare', {}, async ({ tab, step, text, texts, reads, view, moves, fits, shot }) => {
    await step('before and after, side by side and as a ghost', async () => {
      await tab.goto(`${at.compare}/`)
      await reads('#report-title', ['Print Audit: bad.stl → fixed.stl'])
      same((await texts('.diff-stat')).slice(0, 3), ['Floating Islands: 1 → 0 (-1)', 'Cantilevers: 2 → 1 (-1)', 'Overhang mm²: 2400 → 2200 (-200)'], 'the differences')
      const m = await measure(await view('#canvas-secondary'), await view())
      expect(m.changed > 0.001, `two different models, got ${JSON.stringify(m)}`)
      await fits()
      await shot('viewer-compare')
      await tab.locator('[data-ds="before"]').click()
      await tab.locator('#filter-focused-plate').uncheck()
      await reads(count, ['5'])
      await tab.locator('#btn-mode-ghost').click()
      expect(await tab.locator('#pane-secondary').isHidden(), 'one view in ghost mode')
      expect((await text('#badge-primary')).startsWith('Ghost Overlay'), 'the ghost label')
      await shot('viewer-ghost')
      await moves('Top', () => tab.getByRole('button', { name: 'Top', exact: true }).click(), 0.02)
    })
  })

  // The exported file must need nothing beside it: every request but the file itself fails.
  const standalone = () => flow('viewer-file', {}, async ({ tab, step, reads, view, fits, shot }) => {
    await step('the exported HTML file on its own', async () => {
      const asked = []
      tab.on('request', r => { if (!/^(data|blob):/.test(r.url())) asked.push(r.url()) })
      await tab.goto(`${at.stub}/standalone.html`)
      await reads('#report-title', ['Print Audit: bad.stl'])
      await reads(count, ['5'])
      const m = await measure(await view())
      expect(m.blue > 0.1, `the model, got ${JSON.stringify(m)}`)
      same(asked, [`${at.stub}/standalone.html`], 'the requests')
      const [d] = await Promise.all([tab.waitForEvent('download'), tab.locator('#btn-save-plan').click()])
      same(d.suggestedFilename(), 'selected_fixes.json', 'the downloaded plan')
      await fits()
      await shot('viewer-file')
    })
  })

  const flows = await Promise.allSettled([dashboard(), phone(), viewer(), comparison(), standalone()])
  for (const f of flows) if (f.status === 'rejected') problems.push(`the script itself failed: ${f.reason?.message}`)
  return JSON.stringify({ problems, done, steps, shots, fonts, saved, known })
}
