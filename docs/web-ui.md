# The web UI

> Pages, languages, responsive behaviour, and the front-end asset loading and
> caching policy. Extracted from `README.md` in 3.3.0.

---

## Front-end loading and caching

The front end is zero-build ES modules, with page modules **lazy-loaded per route**: the first screen
fetches only the shell plus the current page, and switching pages costs one more request. This is not
about saving bytes but about opening at all on a weak network or a flaky gateway — issuing 25 module
requests at once means any single failure prevents the whole module graph from loading (a real incident,
see `docs/TESTING.md` §7).

Static assets are cached in four tiers by URL:

| URL | Cache-Control | Why |
| --- | --- | --- |
| `/`, `*.html` | `no-store` | HTML must be current, or the version number will not match |
| `*.js?v=<build>` | `max-age=31536000, immutable` | The URL carries a build fingerprint, so changed content changes the URL |
| `*.js` (ES submodules) | `max-age=60, stale-while-revalidate=600` | Relative imports carry no query, so only a short cache is possible |
| `?cb=` / `?_cb=` | `no-store` | The user pressed "force reload", explicitly asking to bypass the cache |

Measured: 14 requests on first open; **zero bytes transferred on refresh** (everything hits the cache).
After deploying a new version the entry `app.js?v=` changes (file mtime feeds the fingerprint), so it
invalidates automatically.

**Boot fallback** (the inline script in `index.html`): when a script fails to load it retries the whole
page automatically, up to 3 times; only then does it show the diagnostics page (probing
`/api/v1/ping` to tell "your network is down" from "the service or gateway is unreachable", and listing
the URL and UA for reporting).
> Retrying cannot use `location.reload()`: that forces revalidation of every subresource, and a dozen
> 304s still cross the gateway. Instead it navigates to "the same path with a different `__r=` query",
> so cached modules hit directly and only the failed one is re-downloaded.

---

---

## Web UI

Zero-build, pure ES modules, served directly by FastAPI as static assets:

```
web/
  index.html
  css/tokens.css       design tokens (colour/spacing/radius/shadow/font size/motion), light + dark themes
  css/base.css         reset, typography, app grid shell, responsive rules
  css/components.css   btn / card / badge / stage / step / log / toast / modal / pager …
  js/dom.js            h() construction, renderList incremental diff, formatting, debounce
  js/api.js            uniform requests (timeouts / error envelope / SSE reconnect backoff)
  js/store.js          state and theme (localStorage)
  js/router.js         hash routing (/ , /releases , /runs/:id , /workflows , /modules , /credentials , /component-templates , /ledger-templates , /ops)
  js/components.js     reusable components (status badge / version badge / release table row / stage cell / step / log / artifact …)
  js/ledger-view.js    the evidence grid, shared by the run detail tab and the template editor's preview
  js/i18n/             interface languages: index.js + zh-CN / zh-TW translations (English is the source)
  js/pages/*.js        releases (default landing page) / components home / run list / run detail / pipelines / modules / credentials / members / operations / component + ledger templates
```

Seven navigation items — **Releases** (the default landing page), **Components**, **Pipelines**,
**Runs**, **Modules**, **Credentials**, **Operations** — plus two application-admin entries inside
the Components group (**Component templates**, **Release evidence**) that members do not see, and a
**Personal → My credentials** entry that appears for any signed-in account. The run list
has exactly one entry, `#/runs`
(the run detail `#/runs/<id>` highlights "Runs"); the Releases page is pure evidence — for every
execution record go to Runs.

- **First run**: when the application has no components or pipelines yet, the Components and Releases
  pages render an **onboarding guide** — the component → pipeline → run relationship in three steps,
  plus a line saying where to get a workflow: copy one from `examples/` into this application's
  workflow directory, or point the application at a git repository. Nothing is installed for you;
  the guide never creates files or rows. Components are created with "+ New component". Under every
  page title, "What is this?" expands the concept explanation.
- **Components home**: a card grid where each card shows the current version / next version / latest
  release status / bound pipelines (the default one marked `★`); clicking a card (or "Release") opens
  the release dialog — **pick the pipeline first** (the default binding is preselected and can be made
  default in one click), the version is prefilled with a suggestion, extra params may be passed, and
  submitting jumps to the Releases page. Cards respond to Enter/Space.
- **Releases page**: a **release table**, refreshed live by status (SSE with 5s polling as a fallback):
  one row per release, with columns `status / component·version / pipeline` plus **one column per stage**
  (build, deploy, verify, release, post-release) whose cells show status + duration, and actions at the
  end (detail; cancel while running). There is no "environment" column — environment is not a dimension
  of the tool; **there is no "delete" button — the release evidence is an audit record and cannot be
  deleted**; disk cleanup belongs to retention on the Operations page. The sidebar "Releases" badge
  shows the number in progress. All pipeline executions live on the **Runs** page (filter, paginate,
  start a run).
- **Irreversible actions**: for confirmation dialogs such as delete run / delete release / cancel / run
  cleanup, pressing confirm puts the button into loading and disables every button (including the × in
  the corner); the dialog closes only when the request completes. On failure it stays open with the
  error in a red box at the bottom and can be retried directly — no double submission, and no toast that
  vanishes on its own.
- **Modules page** (**system administrators only**): cards for the custom modules discovered under
  `modules/` (description / type / whether the documentation is complete / relative path); "Detail"
  opens the option list, usage examples, and source — useful to compare against when writing a new
  module. Modules are code the deployment owner drops into place, and the page only reports on them,
  so nobody else gets the entry: a workflow author calls `module: <name>` and never needs to know
  where the file sits. The route also answers 403, and opening the URL directly lands on a lock
  rather than a failed request.
- **Run detail · Context tab**: every key produced by this run, grouped by "initial variables / each
  stage", each showing scope, status, and **a summary of the value** — short scalars shown in full,
  objects/arrays as a shape (`{ … } 8 fields`), long text as a length (`… long text 401+ chars`); only
  clicking the key or "View" opens the full JSON (with scope / stage / step / seq metadata, copyable). A
  step result is easily hundreds of characters, and it used to be laid out inline — a screenful of raw
  JSON.
- **Run detail · Raw data tab**: collapsed by default into one explanatory card (line count + size),
  rendered only on "Expand"; "Copy" becomes available after expanding. A run's snapshot can reach
  thousands of lines.
- **Accounts page**: every account in this instance (visible to system admins only). Each row shows the
  owning application, status, and last login, with actions "reset password / disable / make system admin
  / delete". The create dialog lets you pick the application and role, and the initial password is shown
  once. Deleting the account of an application's only admin is refused first (409); after confirming,
  it proceeds with the consequence "nobody administers this application" spelled out.
- **Credentials page**: two tabs. "Credentials" lists them grouped by type, each row showing type,
  non-secret fields, and update time; in the create/edit dialog secret fields render as `password`
  inputs with an `$encrypted$` placeholder hint. "Credential types" shows the fields and injectors of the
  built-in types and lets you create your own. When encryption is not enabled, a warning sits at the top
  of the page.
- **My credentials page** (Personal group, one per person): the Jenkins / Jira tokens that belong to
  the signed-in account, with type, expiry and last use. A credential is named after its type, so
  the add form asks for a type (not a name) and switches to "you already have this one, saving
  replaces its token" when a row of that type exists. No administrator and no other member sees
  this list; the token is used only by runs that person starts, or by a schedule they own. The Run
  dialog checks the workflow's `user_credentials` here before starting.

Features: SSE incremental log rendering with auto-scroll, cursor pagination and filtering for lists,
keyboard reachability with a visible focus ring, empty / skeleton / error states, light and dark themes.

**Visual rules (the "restrained" 2026-10 redesign)**: in one sentence — *one solid button per screen;
everything else relies on hierarchy and whitespace*.

| Item | Rule |
| --- | --- |
| Brand colour | Teal `--brand-500: #159e91` (the only accent, used for the primary button / selected state / links) |
| Status | **Dot + very light background + mid-tone text** (`StatusBadge`). Shape semantics are reserved for `StatusIcon` in step rows / stage headers / toasts — one at a time there, so it reads; dozens of badges per screen with icons would just be noise |
| Radius | Two levels only: cards `14px`, elements inside a card `10px`; pills use `--radius-pill` |
| Shadow | Cards uniformly `--shadow-card` (one hairline plus a very faint glow); overlays only use `--shadow-md` / `--shadow-lg` |
| Buttons | Three levels: `btn--primary` solid (one per screen), `.btn` light grey with no border, `.btn--ghost` text only |
| Icons | Sidebar on a 24 grid / 1.6 stroke / round caps; component cards and brand blocks use the app-icon feel of "gradient rounded square + top inner highlight + soft shadow", with component icon colours assigned stably by hashing the name |
| Typography | Headings 700 with negative tracking (`-0.4 ~ -0.7px`); all numbers `tabular-nums` |

### Interface languages (Simplified Chinese / Traditional Chinese / English)

A language dropdown sits at the right of the top bar (collapsed into the "⋯" menu on small screens);
switching takes effect instantly without a reload, and the choice is stored locally
(`clearflight.ui.prefs.locale`). The first visit guesses from `navigator.language`:
`zh-TW/zh-HK/zh-MO/zh-Hant` → traditional, any other `zh` → simplified, everything else → English.

```
web/js/i18n/
  index.js    t(key, vars) / setLocale / onLocaleChange / localizeError
  zh-CN.js    Simplified Chinese: English key → Chinese
  zh-TW.js    Traditional: bulk-converted from simplified with OpenCC s2tw
  en.js       English is the source: the key is the copy; only short labels such as err.* live here
```

A few conventions:

- **The key is the English text** (`t('Release a component')`). English is the baseline language, so a
  missing translation falls back to the key and the UI still shows a readable English sentence; Chinese
  and traditional translations live in `zh-CN.js` / `zh-TW.js`.
- **Interpolation uses `{p0}` / `{n}` placeholders**: `t('{p0} components', { p0: list.length })`.
  Non-semantic names are deliberate — the same sentence orders its parts differently in three languages,
  and positional numbering is the least troublesome.
- **Do not evaluate at module top level**: `const T = t('...')` freezes the language at load time. Use a
  getter for constants (see `STATUS_TEXT`) or fetch each time (see `titlesOf()`).
- **Switching language rebuilds the whole shell** (sidebar/top-bar copy is evaluated at construction
  time) and remounts the page for the current route; `.app` is replaced rather than the page being
  remounted wholesale, and the `toasts` container hangs off `body`, so nothing is lost.
- **Backend messages are English**: source, logs, and exception messages are all English, and common
  errors with a mapping in `error.code` are localised for the interface (`not_found` / `bad_request` /
  …) while the rest pass through verbatim. Component descriptions in yml, workflow descriptions, and log
  content count as "content" and are out of scope for translation.

**Cache strategy for a zero-build front end**: static files carry no content fingerprint, so after a
redesign the browser may well mix half-old and half-new modules (old `app.js` with new `pages/*.js`, or
the reverse), and mismatched ES module export names break the entire module graph — the symptom is **a
blank page**. The server therefore has three layers of protection:

| Layer | Approach |
| --- | --- |
| Response headers | js / css always `Cache-Control: no-cache, must-revalidate` (revalidate every time; an ETag hit costs a 304, negligible); `index.html` is `no-store` |
| Version | `index.html` is rendered by the server and the css / js references automatically carry `?v=<fingerprint of the web directory contents>` |
| Page fallback | A built-in boot guard: when a module fails to load it shows the reason and a "Force reload" button (a one-off `?_cb=` to bypass the cache) instead of a blank page |

### Responsive and mobile

At `≤900px` the layout becomes a single column and the sidebar collapses into a **drawer**:

- A hamburger appears at the left of the top bar (44×44 touch target, `≤600px`); tapping slides in a
  300px drawer with a translucent scrim
- Tapping the scrim, pressing `Esc`, or tapping any nav item closes it (and route changes close it
  automatically)
- The drawer is its own scroll container: `max-height: calc(100dvh - brand area - top bar)`, so at
  390×667 all ten nav items are reachable (using `dvh` rather than `vh`; with `vh` the collapsing mobile
  address bar over-counts and the last item is always 60px short)
- Nav items are at least 44px tall, meeting touch-accessibility guidance
- Nav icons are inline SVG (emoji render as boxes on some Android and desktop browsers)
- The top-bar subtitle is hidden on small screens to keep the title from wrapping

On desktop (`>900px`) nothing changes: the sidebar is permanent and neither the hamburger nor the scrim
is rendered.

**When the top bar collapses into "⋯" — measured, not guessed** (before 2.5.1 this was a `1000px`
breakpoint):
A breakpoint can only be a guess: at the same 1024px, Chinese fits while English overflows by 36px; a
longer application name or account name changes it again. So `fitTopbar()` (`web/js/app.js`) compares the
right edge of the last control on the right against the top bar's padding box on mount, on resize, and
once fonts are ready, adding `is-cramped` to `.app__topbar` when it overflows, which lets CSS collapse
the inline group and reveal "⋯". When the window grows, the class is removed before measuring, so it
restores itself.

| Width | Right-hand content |
| --- | --- |
| Fits | Status dot · user chip · application switcher · **language dropdown + register + theme ◐ + API** (inline) |
| Does not fit | Status dot · user chip · application switcher · **"⋯" menu** (register / theme / API docs / three-language buttons) |
| `≤900px` | Drawer (hamburger 44×44) |
| `≤420px` | The account chip keeps only avatar + name (role text hidden, name ellipsised), switcher 104px |
| `≤380px` | Switcher 84px, chip 84px |

Both DOMs are rendered; only visibility toggles — no nodes are rebuilt, so focus and `aria-expanded` are
never lost. Any new top-bar control must follow the same rule, or narrow screens overflow at once.

**Wide tables**: `table--sticky-actions` pins the action column to the right, and at `≤700px` the four
inline buttons collapse into one "⋯"; any horizontally overflowing `.table-wrap` automatically gains a
"swipe left and right to see the other columns →" hint and an inner shadow at the right edge
(`polish.js`), because "there is more table to the right" has no scrollbar to show on a touch screen.

**Contrast**: body and secondary text are always ≥4.5:1 (large text ≥3:1); `--fg-subtle` is `#5f6b78`
(5.44:1) in light and `#8b98a5` (5.84:1) in dark. Change colours only in `tokens.css`;
`tests/test_uiux_250.py` measures them on the real rendering.

**Copy**: when the interface language is Chinese, no full English sentence appears on the page. Sentences
**generated by the backend** — run verdicts (`All stages succeeded`), stage messages, cron descriptions —
are translated in the front end (`runMessage` / `cron-text.js`); API fields stay English, for scripts.
Failure details (the business command's own output) are shown verbatim, neither translated nor summarised.

---
