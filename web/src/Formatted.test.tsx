// The tidy view, rendered to markup (release 0.4.3). Item text is untrusted: nothing in it may
// become live HTML. Every text here is made up.
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test } from "vitest";
import type { components } from "./api/schema";
import { FactsFound, OriginalExactly } from "./ItemParts";
import { Content, Formatted } from "./Formatted";
import { parseNote } from "./format";

type Fact = components["schemas"]["FactView"];

const html = (src: string, pictureUrl?: (file: string) => string | null) =>
  renderToStaticMarkup(<Formatted blocks={parseNote(src)} mark={null} pictureUrl={pictureUrl} />);

test("the formatter renders each element", () => {
  const out = html(
    "---\nauthor: Made-up\n---\n# Head\n\nSome **bold** and *it*.\n\n- [x] done\n- [ ] open\n\n1. one\n\n> quoted\n\n`span`\n\n```\nblock\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n---",
  );
  for (const tag of ["<h1", "<p", "<strong>bold</strong>", "<em>it</em>", "<ul", "<ol", "<blockquote", "<code>span</code>", "<pre", "<table", "<th", "<td", "<hr"]) {
    expect(out).toContain(tag);
  }
  expect(out).toContain("Details");
  expect(out).toMatch(/<dt[^>]*>author<\/dt>/);
  // Checkboxes are shown, never editable.
  expect(out.match(/type="checkbox"/g)?.length).toBe(2);
  expect(out).toMatch(/checked=""[^>]*disabled=""|disabled=""[^>]*checked=""/);
});

test("script, img onerror, javascript: links and raw HTML come out inert as text", () => {
  const out = html(
    '<script>alert(1)</script>\n\n<img src=x onerror="alert(1)">\n\n[click](javascript:alert(1)) [ok](https://example.org/a)\n\n<a href="javascript:alert(2)">x</a>',
  );
  expect(out).not.toContain("<script");
  expect(out).not.toContain("<img");
  expect(out).not.toMatch(/<a [^>]*href="javascript/i);
  expect(out).toContain("&lt;script&gt;alert(1)&lt;/script&gt;");
  expect(out).toContain("&lt;img src=x onerror=");
  // The unsafe link is text with its URL beside it; the safe one opens safely.
  expect(out).toContain("click");
  expect(out).toContain("javascript:alert(1)");
  expect(out).toMatch(/<a href="https:\/\/example.org\/a" rel="noopener noreferrer" target="_blank">ok<\/a>/);
  expect(out).toContain("https://example.org/a");
  expect((out.match(/<a /g) ?? []).length).toBe(1);
});

test("wiki links are plain text; an embed is a note unless Clear holds the picture", () => {
  const out = html("see [[Made-up Page]]\n\n![[made-up view.jpg]] ![[absent.png]]", (f) =>
    f === "made-up view.jpg" ? "/v1/items/abc/original" : null,
  );
  expect(out).toContain("Made-up Page");
  expect(out).not.toContain("[[");
  expect(out).toContain("picture: absent.png (not in Clear)");
  expect(out).toMatch(/<img [^>]*src="\/v1\/items\/abc\/original"/);
});

test("external text is not formatted", () => {
  const csv = renderToStaticMarkup(
    <Content text={'a,b\n1,"**2**"'} mediaType="text/csv" mark={null} />,
  );
  expect(csv).toContain("<table");
  expect(csv).toContain("**2**");
  expect(csv).not.toContain("<strong>");
  const page = renderToStaticMarkup(
    <Content text={"<h1>Hi</h1>\n# not a heading"} mediaType="text/html" mark={null} />,
  );
  expect(page).toContain("&lt;h1&gt;Hi&lt;/h1&gt;");
  expect(page).not.toContain("<h1");
  expect(page).toContain("<pre");
});

const unescape = (s: string) =>
  s
    .replace(/<[^>]*>/g, "")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#x27;/g, "'")
    .replace(/&amp;/g, "&");

test("Show original exactly shows the verbatim text byte-for-byte", () => {
  const text = "---\na: 1\n---\n# Made-up  **raw**\r\n\t- [ ] <b>x</b> & \"q\" 'y'\n\nمیرا نوٹ 😀\n";
  const out = renderToStaticMarkup(<OriginalExactly text={text} readings={[]} mark={null} startOpen />);
  const pre = out.match(/<pre[^>]*class="verbatim"[^>]*>([\s\S]*?)<\/pre>/);
  expect(pre).not.toBeNull();
  expect(unescape(pre![1])).toBe(text);
  const closed = renderToStaticMarkup(<OriginalExactly text={text} readings={[]} mark={null} />);
  expect(closed).toContain("Show original exactly");
  expect(closed).not.toContain("<pre");
});

const fact = (over: Partial<Fact>): Fact =>
  ({
    id: "f1",
    type: "date",
    value: "1 May 2026",
    iso_date: "2026-05-01",
    amount: null,
    currency: null,
    span_start: 0,
    span_end: 1,
    reading_id: null,
    proposal_id: "p",
    confidence: 0.9,
    ...over,
  }) as Fact;

test("facts show their quotes, grouped; none is a calm line", () => {
  const text = "Pay made-up rent on the first of May";
  const out = renderToStaticMarkup(
    <FactsFound
      facts={[
        fact({ id: "d", type: "date", value: "1 May", span_start: 20, span_end: 36 }),
        fact({ id: "c", type: "commitment", value: "Pay rent", span_start: 0, span_end: 16, confidence: 0.3 }),
      ]}
      text={text}
      readings={[]}
      chosen="d"
      onChoose={() => {}}
    />,
  );
  expect(out).toContain("Dates");
  expect(out).toContain("Promises and tasks");
  expect(out).toContain("the first of May");
  expect(out).toContain("Pay made-up rent");
  expect(out).toContain("unsure");
  expect(out).toContain('aria-pressed="true"');
  const none = renderToStaticMarkup(
    <FactsFound facts={[]} text={text} readings={[]} chosen={null} onChoose={() => {}} />,
  );
  expect(none).toContain("Nothing to note here");
});

test("a chosen fact's quote is marked in the formatted text", () => {
  const src = "# Made-up\n\nPay **the rent** today";
  const at = src.indexOf("the rent");
  const out = renderToStaticMarkup(<Formatted blocks={parseNote(src)} mark={[at, at + 8]} />);
  expect(out).toContain("<mark>the rent</mark>");
});

test("RTL Urdu paragraphs get dir=auto", () => {
  const out = html("# عنوان\n\nیہ **خیالی** متن ہے\n\n- ایک");
  expect(out).toMatch(/<h1 dir="auto"/);
  expect(out).toMatch(/<p dir="auto"/);
  expect(out).toMatch(/<ul dir="rtl"/);
  expect(out).toMatch(/<div class="li-body" dir="auto"/);
});

test("a table is a real table: column headers, alignment, and a box that scrolls sideways", () => {
  const out = html("| Made-up item | Sum |\n|---|--:|\n| pen | 3 |");
  expect(out).toMatch(/<th scope="col"[^>]*>Made-up item<\/th>/);
  expect(out).toMatch(/<td[^>]*style="text-align:right"[^>]*>3<\/td>/);
  // On a narrow screen the table scrolls inside its box, which a keyboard can reach and scroll.
  expect(out).toMatch(/<div class="table-wrap" role="region" aria-label="Table" tabindex="0"><table>/);
  const csv = renderToStaticMarkup(<Content text={"a,b\n1,2"} mediaType="text/csv" mark={null} />);
  expect(csv).toMatch(/<th scope="col"[^>]*>a<\/th>/);
  expect(csv).toContain('role="region"');
});

test("a table cell is inline text only: no HTML from the note becomes live", () => {
  const out = html("| a | b |\n|---|---|\n| <img src=x onerror=alert(1)> | **bold** |");
  expect(out).not.toContain("<img");
  expect(out).toContain("&lt;img src=x onerror=alert(1)&gt;");
  expect(out).toContain("<strong>bold</strong>");
});

test("a person or place links to its page, found by Clear; other facts link nowhere", () => {
  const out = renderToStaticMarkup(
    <FactsFound
      facts={[
        fact({ id: "p", type: "person", value: "Made-up Aila", entity_id: 12 }),
        fact({ id: "q", type: "place", value: "Made-up Town", entity_id: 13 }),
        fact({ id: "r", type: "person", value: "Made-up Not Yet", entity_id: null }),
        fact({ id: "d", type: "date", value: "1 May" }),
      ]}
      text="Made-up Aila in Made-up Town on 1 May"
      readings={[]}
      chosen={null}
      onChoose={() => {}}
    />,
  );
  expect(out).toContain('<a class="fact-link" href="#/people/12">All items with this person</a>');
  expect(out).toContain('<a class="fact-link" href="#/people/13">All items with this place</a>');
  expect(out.match(/class="fact-link"/g)?.length).toBe(2);
  // A link is never inside the fact's button.
  expect(out).not.toMatch(/<button[^>]*>(?:(?!<\/button>).)*<a /s);
});

test("a row wider than the header keeps its cells, under an empty column header", () => {
  const out = html("| Day | Made-up task |\n|---|---|\n| Mon | call | ring back after 5 |");
  expect(out).toContain("ring back after 5");
  expect(out).toMatch(/<th scope="col" dir="auto"><\/th><\/tr>/);
  const csv = renderToStaticMarkup(<Content text={"a,b\n1,2,3"} mediaType="text/csv" mark={null} />);
  expect(csv).toContain(">3</td>");
  expect(csv).toMatch(/<th scope="col" dir="auto"><\/th><\/tr>/);
  const short = renderToStaticMarkup(<Content text={"a,b,c\n1"} mediaType="text/csv" mark={null} />);
  expect(short.match(/<td/g)?.length).toBe(3);
});

test("I2: a fence's info string is shown as a label", () => {
  const out = html("```python made-up label\nprint(1)\n```");
  expect(out).toContain("python made-up label");
});

test("Minor 6: every unsafe scheme is inert and no remote picture is fetched", () => {
  const vectors = [
    "[a](JaVaScRiPt:alert(1))",
    "[a](data:text/html,x)",
    "[a](vbscript:x)",
    "[a](//evil.example)",
    "[a](&#106;avascript:x)",
    "[a]( javascript:x)",
    "[a](\u0001https://x.example)",
    "[a](<javascript:x>)",
    "<javascript:alert(1)>",
    "[a](https:evil.example)",
  ];
  for (const v of vectors) {
    const out = html(v);
    expect(out, v).not.toMatch(/<a /);
  }
  const pic = html("![](https://tracker.example/p.gif?id=1) ![alt](https://tracker.example/q.png)");
  expect(pic).not.toContain("<img");
});

test("Minor 11: an embed with alt text also names its file", () => {
  expect(html("![my made-up alt](folder/pic.png)")).toContain("picture: my made-up alt (pic.png, not in Clear)");
});
