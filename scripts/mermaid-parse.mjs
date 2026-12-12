// The mermaid parse behind scripts/check-pages.py; the rules for pages are on the almanac's contributing page.
//
// Reads [{page, line, body}] as JSON on stdin and runs mermaid.parse on each body, under a jsdom
// window. On a failure it prints exactly "page:line: mermaid does not parse", plus " (block line N)"
// when the error matches the fixed pattern "on line (\d+)": only the number is taken. It never
// prints the parser's message, because the message can quote the block and the almanac's CI logs
// are public. Every console method is silenced so no library can print either.
//
// Exit: 0 every block parses, 1 a block does not parse, 2 cannot run (the error's type only, on
// stderr).
//
// Usage: node scripts/mermaid-parse.mjs < blocks.json   (after npm ci --ignore-scripts --prefix scripts)
import { json } from 'node:stream/consumers';

for (const name of ['log', 'info', 'warn', 'error', 'debug', 'trace', 'dir', 'table']) {
  console[name] = () => {};
}

try {
  const items = await json(process.stdin);
  const { JSDOM } = await import('jsdom');
  const { window } = new JSDOM('<!doctype html><html><body></body></html>');
  globalThis.window = window;
  globalThis.document = window.document;
  globalThis.DOMParser = window.DOMParser;
  globalThis.Element = window.Element;
  globalThis.HTMLElement = window.HTMLElement;
  globalThis.Node = window.Node;
  const mermaid = (await import('mermaid')).default;
  mermaid.initialize({ startOnLoad: false, logLevel: 'fatal' });

  let failed = 0;
  for (const item of items) {
    try {
      await mermaid.parse(String(item.body));
    } catch (error) {
      failed += 1;
      const blockLine = /on line (\d+)/.exec(String(error?.message ?? ''));
      const suffix = blockLine ? ` (block line ${blockLine[1]})` : '';
      process.stdout.write(`${item.page}:${Number(item.line)}: mermaid does not parse${suffix}\n`);
    }
  }
  process.exitCode = failed ? 1 : 0;
} catch (error) {
  process.stderr.write(`mermaid-parse: cannot run (${error?.constructor?.name ?? 'Error'})\n`);
  process.exitCode = 2;
}
