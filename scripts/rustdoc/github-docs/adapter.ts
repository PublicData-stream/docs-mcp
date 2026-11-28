import { createHash } from 'node:crypto'
import { lstat, readFile, readdir, writeFile } from 'node:fs/promises'
import { basename, dirname, join, relative, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { collect, trackFeatureFlags } from './provenance'
import { finishMarkdown } from './markdown'

const VERSION = 'free-pro-team@latest'
const SCOPE = '/en/get-started'
const MAX_DOCUMENT = 1024 * 1024
const MAX_SNAPSHOT = 32 * MAX_DOCUMENT
const MAX_ARTIFACT = 40 * MAX_DOCUMENT

type Origin = { kind: 'repository'; path: string; line: number | null }
type PageReview = { route: string; path: string; sha256: string; origins: Origin[] }
type Exclusion = { route: string; reason: string }
type Manifest = {
  format: 1
  files: { path: string; oid: string }[]
  pages: PageReview[]
  exclusions: Exclusion[]
}

function sorted(paths: Iterable<string>) {
  return [...paths].sort()
}

function inScope(route: string) {
  return route === SCOPE || route.startsWith(`${SCOPE}/`)
}

function writeJson(path: string, data: unknown, maxBytes: number) {
  const json = JSON.stringify(data)
  if (Buffer.byteLength(json) > maxBytes) throw new Error('GitHub Docs output exceeds its byte budget')
  return writeFile(path, json, { flag: 'wx' })
}

async function inventory(workspace: string, format: 'sha1' | 'sha256') {
  const files = new Map<string, string>()
  let bytes = 0
  async function visit(directory: string) {
    for (const entry of await readdir(join(workspace, directory), { withFileTypes: true })) {
      const path = join(directory, entry.name)
      if (entry.isDirectory()) {
        await visit(path)
      } else if (entry.isFile()) {
        if (!/^(content|data|assets)\//.test(path)) throw new Error(`Unsupported Git input: ${path}`)
        const fullPath = join(workspace, path)
        const info = await lstat(fullPath)
        bytes += info.size
        if (files.size >= 16384 || bytes > 96 * MAX_DOCUMENT) {
          throw new Error('GitHub Docs checkout exceeds the file or byte budget')
        }
        const body = await readFile(fullPath)
        const oid = createHash(format).update(`blob ${body.length}\0`).update(body).digest('hex')
        files.set(path, oid)
      } else {
        throw new Error(`GitHub Docs checkout has a non-regular entry: ${path}`)
      }
    }
  }
  await visit('')
  return sorted(files.keys()).map((path) => ({ path, oid: files.get(path)! }))
}

async function main() {
  const args = process.argv.slice(2)
  const preparing = args[0] === '--prepare'
  if (args.length !== (preparing ? 5 : 3)) {
    throw new Error('Usage: adapter.ts [--prepare] WORKSPACE MANIFEST ARTIFACT [COMMIT]')
  }
  const [workspace, manifestPath, artifactPath] = args.slice(preparing ? 1 : 0, preparing ? 4 : 3).map((path) => resolve(path))
  const checked = preparing ? undefined : JSON.parse(await readFile(manifestPath, 'utf8')) as Manifest
  const commit = preparing ? args[4] : checked?.pages[0]?.path.split('/')[3]?.slice(4)
  if (!commit || !/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(commit)) throw new Error('Missing exact Git revision')
  const files = await inventory(workspace, commit.length === 40 ? 'sha1' : 'sha256')
  if (checked && (checked.format !== 1 || checked.files.length !== files.length ||
    checked.files.some((file, index) => file.path !== files[index].path || file.oid !== files[index].oid))) {
    throw new Error('GitHub Docs checkout differs from the approved manifest')
  }
  const filePaths = new Set(files.map((file) => file.path))

  // Upstream source/config stays in the immutable image. Content, reusables
  // and template inputs are loaded exclusively from the reviewed Git bundle.
  process.chdir(resolve(dirname(fileURLToPath(import.meta.url)), '../..'))
  process.env.ROOT = workspace
  process.env.ENABLED_LANGUAGES = 'en'
  Object.assign(process.env, { NODE_ENV: 'production' })
  process.env.THROW_ON_EMPTY = 'true'
  process.env.DOCS_MCP_GITHUB_BUILDER = '1'
  delete process.env.TRANSLATIONS_FIXTURE_ROOT

  const { default: warmServer } = await import('@/frame/lib/warm-server')
  const { versionMatcher } = await import('@/article-api/middleware/pagelist')
  const { getArticleBody } = await import('@/article-api/middleware/article-body')
  const { transformerRegistry } = await import('@/article-api/transformers')
  const { ArticleTransformer } = await import('@/article-api/transformers/article-transformer')
  const { getFeaturesByVersion } = await import('@/versions/middleware/features')
  const { getDeepDataByLanguage } = await import('@/data-directory/lib/get-data')
  const { pages, redirects } = await warmServer(['en'])

  // Prime only the eagerly loaded indexes. The patched read sites record
  // the individual feature, table or data access during each actual render.
  trackFeatureFlags(getFeaturesByVersion(VERSION))
  getDeepDataByLanguage('tables', 'en')

  const exclusions: Exclusion[] = []
  const reviews: PageReview[] = []
  const documents = []
  let totalBytes = 0
  for (const route of sorted(Object.keys(pages).filter(inScope))) {
    const page = pages[route]
    if (!versionMatcher(route, VERSION, 'en')) continue
    const primary = relative(workspace, page.fullPath)
    if (!filePaths.has(primary) || page.languageCode !== 'en' ||
        !page.permalinks.some((link) => link.href === route && link.pageVersion === VERSION)) {
      throw new Error(`Unexpected source or noncanonical GitHub Docs route: ${route}`)
    }
    if (basename(primary) === 'index.md') {
      exclusions.push({ route, reason: page.layout?.endsWith('-landing') ? 'landing' : 'navigation' })
      continue
    }
    if (!(transformerRegistry.findTransformer(page) instanceof ArticleTransformer)) {
      exclusions.push({ route, reason: 'generated' })
      continue
    }

    const contributors = new Set<string>()
    const rendered = await collect(contributors, () => getArticleBody({
      query: {},
      pageinfo: { page, pathname: route },
    }))
    const markdown = finishMarkdown(rendered, route)
    const size = Buffer.byteLength(markdown)
    totalBytes += size
    if (!size || size > MAX_DOCUMENT || totalBytes > MAX_SNAPSHOT) {
      throw new Error(`GitHub Docs article exceeds its byte budget: ${route}`)
    }
    contributors.delete(primary)
    if (contributors.size >= 64 || [...contributors].some((file) => !filePaths.has(file))) {
      throw new Error(`GitHub Docs article exceeds its reviewed origin set: ${route}`)
    }
    const origins: Origin[] = [{ kind: 'repository', path: primary, line: 1 },
      ...sorted(contributors).map((path) => ({ kind: 'repository' as const, path, line: null }))]
    const path = `github-docs/en/free-pro-team/git-${commit}/${route.slice('/en/'.length)}.md`
    const sha256 = createHash('sha256').update(markdown).digest('hex')
    reviews.push({ route, path, sha256, origins })
    const title = /^# ([^\r\n]+)/.exec(markdown)?.[1]
    if (!title) throw new Error(`GitHub Docs article lacks its rendered title: ${route}`)
    documents.push({ path, item: title, kind: 'article', markdown, origins })
  }
  const aliases = new Set<string>()
  for (const [from, destination] of Object.entries(redirects)) {
    if (!destination.startsWith('/') || destination.startsWith('//')) continue
    const unversioned = from.replace(/^\/free-pro-team@latest(?=\/)/, '')
    const route = unversioned.startsWith('/en/') ? unversioned : `/en${unversioned}`
    const target = destination.split('#')[0]
    const targetRoute = target.startsWith('/en') ? target : `/en${target}`
    if (inScope(route) && !(route in pages) && inScope(targetRoute) && targetRoute in pages &&
        /^\/en\/get-started(?:\/[a-z0-9]+(?:-[a-z0-9]+)*)+$/.test(route)) {
      aliases.add(route)
    }
  }
  for (const route of aliases) exclusions.push({ route, reason: 'alias' })
  // Routes are ASCII canonical permalinks. Use byte order throughout.
  exclusions.sort((a, b) => a.route < b.route ? -1 : a.route > b.route ? 1 : 0)
  if (!reviews.length) throw new Error('The GitHub Docs partition has no eligible articles')
  if (checked) {
    const matches = checked.pages.length === reviews.length && checked.pages.every((page, index) => {
      const result = reviews[index]
      return page.route === result.route && page.path === result.path && page.sha256 === result.sha256 &&
        page.origins.length === result.origins.length && page.origins.every((origin, position) => {
          const expected = result.origins[position]
          return origin.kind === expected.kind && origin.path === expected.path && origin.line === expected.line
        })
    })
    if (!matches || checked.exclusions.length !== exclusions.length ||
      checked.exclusions.some((entry, index) => entry.route !== exclusions[index].route ||
        entry.reason !== exclusions[index].reason)) {
      throw new Error('Rendered GitHub Docs inventory differs from the reviewed partition')
    }
  } else {
    await writeJson(manifestPath, { format: 1, files, pages: reviews, exclusions }, 8 * MAX_DOCUMENT)
  }
  await writeJson(artifactPath, { format: 1, documents }, MAX_ARTIFACT)
}

await main()
