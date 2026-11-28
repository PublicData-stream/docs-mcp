import { unified } from 'unified'
import remarkParse from 'remark-parse'
import remarkGfm from 'remark-gfm'
import { visit } from 'unist-util-visit'
import type { Root } from 'mdast'
import { parseFragment } from 'parse5'

const parser = unified().use(remarkParse).use(remarkGfm)

export function outsideCode(text: string, transform: (part: string) => string): string {
  let output = ''
  let previous = 0
  visit(parser.parse(text), 'code', (node) => {
    const start = node.position!.start.offset!
    const end = node.position!.end.offset!
    output += transform(text.slice(previous, start)) + text.slice(start, end)
    previous = end
  })
  return output + transform(text.slice(previous))
}

export function canonicalLink(url: string, route: string): string {
  if (!url || url.startsWith('#') || /^[a-z][a-z0-9+.-]*:/i.test(url)) return url
  return new URL(url, `https://docs.github.com${route}`).href
}

// Use source offsets for the URL changes so normalization leaves fenced
// content, alerts, and upstream Markdown formatting intact.
export function finishMarkdown(markdown: string, route: string): string {
  const edits: { start: number; end: number; value: string }[] = []
  const tree = parser.parse(markdown) as Root
  visit(tree, (node) => {
    if (node.type === 'text' && /\{[%{][\s\S]*?(?:%\}|\}\})/.test(node.value)) {
      const raw = markdown.slice(node.position!.start.offset, node.position!.end.offset)
      if (/\{[%{][\s\S]*?(?:%\}|\}\})/.test(raw)) {
        throw new Error(`Unresolved Liquid in article ${route}`)
      }
    }
    if (node.type !== 'html') return
    const offset = node.position!.start.offset!
    const fragment = parseFragment(node.value, { sourceCodeLocationInfo: true })
    function attributes(element: (typeof fragment.childNodes)[number]) {
      if (!('attrs' in element)) return
      for (const attribute of element.attrs) {
        if (!['href', 'src'].includes(attribute.name)) continue
        const at = element.sourceCodeLocation?.attrs?.[attribute.name]
        if (!at) continue
        const canonical = canonicalLink(attribute.value, route)
        if (canonical !== attribute.value) {
          const escaped = canonical.replaceAll('&', '&amp;').replaceAll('"', '&quot;')
          edits.push({ start: offset + at.startOffset, end: offset + at.endOffset,
            value: `${attribute.name}="${escaped}"` })
        }
      }
      for (const child of element.childNodes) attributes(child)
    }
    for (const child of fragment.childNodes) attributes(child)
  })
  for (const { start, end, value } of edits.sort((a, b) => b.start - a.start)) {
    markdown = markdown.slice(0, start) + value + markdown.slice(end)
  }
  return markdown
}
