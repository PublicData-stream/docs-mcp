import assert from 'node:assert/strict'
import test from 'node:test'
import { canonicalLink, finishMarkdown, outsideCode } from './markdown'

test('normalization leaves the original blank lines inside quoted fences', () => {
  const markdown = 'before\n\n\n> ```text\n> one\n>\n>\n> two\n> ```\n\n\nafter'
  assert.equal(outsideCode(markdown, (part) => part.replace(/\n{3,}/g, '\n\n')),
    'before\n\n> ```text\n> one\n>\n>\n> two\n> ```\n\nafter')
})

test('resolves links and assets while retaining local anchors and code', () => {
  const route = '/en/get-started/fixture'
  assert.equal(canonicalLink('#example', route), '#example')
  assert.equal(canonicalLink('another#example', route),
    'https://docs.github.com/en/get-started/another#example')
  const markdown = '<img class="pic" src="/assets/photo.png">\n\n`<img src="/assets/literal.png">`'
  assert.equal(finishMarkdown(markdown, route),
    '<img class="pic" src="https://docs.github.com/assets/photo.png">\n\n`<img src="/assets/literal.png">`')
})

test('rejects unresolved prose and preserves Liquid examples in code', () => {
  const route = '/en/get-started/fixture'
  assert.throws(() => finishMarkdown('Unrendered {{ variable }}', route), /Unresolved Liquid/)
  const examples = '`{{ variable }}`\n\n```text\n{% if true %}\n```'
  assert.equal(finishMarkdown(examples, route), examples)
})
