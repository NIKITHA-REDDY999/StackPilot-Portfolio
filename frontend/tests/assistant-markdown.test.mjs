import assert from "node:assert/strict";
import test from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { AssistantReplyText } from "../lib/assistant-markdown.ts";

test("assistant replies render CommonMark headings, emphasis, lists and code", () => {
  const answer = "## What happened\n\n**Check logs** before retrying.\n\n1. Read the `error`.\n2. Retry.\n\n```text\nexample\n```";
  const html = renderToStaticMarkup(AssistantReplyText({ answer }));
  assert.match(html, /<h3>What happened<\/h3>/);
  assert.match(html, /<strong>Check logs<\/strong>/);
  assert.match(html, /<ol>[\s\S]*<li>Read the <code>error<\/code>/);
  assert.match(html, /<pre><code class="language-text">example/);
});

test("assistant replies cannot execute raw HTML or load remote assets", () => {
  const answer = "<script>alert('fixture')</script>\n\n[Read more](https://example.invalid)\n\n![image](https://example.invalid/image)";
  const html = renderToStaticMarkup(AssistantReplyText({ answer }));
  assert.match(html, /Read more/);
  assert.doesNotMatch(html, /<script|<img|<a\b|example\.invalid|alert\(/);
});
