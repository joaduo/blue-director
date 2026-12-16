/** Markdown → sanitized HTML for plan drafts, plus highlight.js
 * highlighting for raw sources. One highlighter serves both fenced
 * code blocks inside the render and the `markdown` grammar of the raw
 * view. Plan files are agent-generated, so every HTML string leaving
 * this module has been through DOMPurify before it reaches `v-html`. */
import { Marked } from 'marked'
import hljs from 'highlight.js/lib/common'
import DOMPurify from 'dompurify'

function escapeHtml(s: string): string {
  return s
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

/** Highlight `code` as `lang` (auto-detect when unknown/absent is
 * skipped — plain escaped text reads better than a wrong guess). */
export function highlight(code: string, lang?: string | null): string {
  const l = (lang ?? '').trim().split(/\s+/)[0].toLowerCase()
  if (l && hljs.getLanguage(l)) {
    return hljs.highlight(code, { language: l, ignoreIllegals: true }).value
  }
  return escapeHtml(code)
}

const marked = new Marked({
  gfm: true,
  renderer: {
    code({ text, lang }) {
      const l = (lang ?? '').trim().split(/\s+/)[0]
      const cls = l ? ` language-${escapeHtml(l)}` : ''
      return `<pre><code class="hljs${cls}">${highlight(text, l)}</code></pre>\n`
    },
  },
})

/** Rendered, sanitized HTML for a markdown document. Links open in a
 * new tab so a click never navigates the app away. */
export function renderMarkdown(src: string): string {
  const html = marked.parse(src, { async: false }) as string
  const clean = DOMPurify.sanitize(html)
  return clean.replace(/<a /g, '<a target="_blank" rel="noopener noreferrer" ')
}

/** Raw markdown source with markdown syntax highlighting (sanitized
 * for parity — hljs output is already escaped). */
export function highlightMarkdownSource(src: string): string {
  return DOMPurify.sanitize(highlight(src, 'markdown'))
}
