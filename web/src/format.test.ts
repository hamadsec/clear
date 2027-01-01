// The tidy formatter's parser (release 0.4.3). Every text here is made up.
import { expect, test } from "vitest";
import type { components } from "./api/schema";
import {
  contentKind,
  cpToUnit,
  factQuote,
  groupFacts,
  parseCsv,
  parseNote,
  parseReading,
  type Block,
  type Inline,
} from "./format";

type Fact = components["schemas"]["FactView"];

/** The words of inline parts, as a reader sees them. */
function words(parts: Inline[]): string {
  return parts
    .map((p) => {
      switch (p.t) {
        case "text":
        case "code":
        case "wiki":
          return p.text;
        case "br":
          return "\n";
        case "embed":
          return `[embed ${p.name}]`;
        case "link":
          return `${words(p.kids)}<${p.url}>`;
        default:
          return words(p.kids);
      }
    })
    .join("");
}

/** Every text leaf keeps its place in the source, so a fact's span can be marked. */
function leavesMatchSource(blocks: Block[], source: string) {
  const walk = (parts: Inline[]) => {
    for (const p of parts) {
      if ((p.t === "text" || p.t === "code" || p.t === "wiki") && p.at >= 0) {
        expect(source.slice(p.at, p.at + p.text.length)).toBe(p.text);
      }
      if ("kids" in p) walk(p.kids);
    }
  };
  const visit = (b: Block) => {
    if (b.t === "heading" || b.t === "para") walk(b.kids);
    if (b.t === "list") b.items.forEach((i) => i.blocks.forEach(visit));
    if (b.t === "quote") b.blocks.forEach(visit);
    if (b.t === "table") [b.head, ...b.rows].forEach((r) => r.forEach(walk));
    if (b.t === "details") b.rows.forEach((r) => walk(r.value));
    if (b.t === "code") b.lines.forEach((l) => expect(source.slice(l.at, l.at + l.s.length)).toBe(l.s));
  };
  blocks.forEach(visit);
}

test("headings, paragraphs and emphasis", () => {
  const src = "# Made-up **Plan**\n\nFirst *line*\nsecond ~~old~~ ==new== line\n\n### Small";
  const b = parseNote(src);
  expect(b.map((x) => x.t)).toEqual(["heading", "para", "heading"]);
  expect(b[0]).toMatchObject({ t: "heading", level: 1 });
  expect(words((b[0] as { kids: Inline[] }).kids)).toBe("Made-up Plan");
  const para = (b[1] as { kids: Inline[] }).kids;
  expect(words(para)).toBe("First line\nsecond old new line");
  expect(para.some((p) => p.t === "em")).toBe(true);
  expect(para.some((p) => p.t === "del")).toBe(true);
  expect(para.some((p) => p.t === "hl")).toBe(true);
  expect(b[2]).toMatchObject({ level: 3 });
  leavesMatchSource(b, src);
});

test("lists, nested lists and read-only checkboxes", () => {
  const src = "- [ ] buy made-up bread\n- [x] done\n  - nested one\n\t- nested tab\n1. first\n2. second";
  const b = parseNote(src);
  expect(b.map((x) => x.t)).toEqual(["list", "list"]);
  const first = b[0] as Extract<Block, { t: "list" }>;
  expect(first.ordered).toBe(false);
  expect(first.items.map((i) => i.check)).toEqual([false, true]);
  const nested = first.items[1].blocks.find((x) => x.t === "list") as Extract<Block, { t: "list" }>;
  expect(nested.items.length).toBe(2);
  const second = b[1] as Extract<Block, { t: "list" }>;
  expect(second).toMatchObject({ ordered: true, start: 1 });
  leavesMatchSource(b, src);
});

test("quotes, callouts, code and rules", () => {
  const src = "> a made-up quote\n> more\n\n> [!tip] Made-up tip\n> inside\n\n```js\nlet x = `1`;\n```\n\n---\nend `span`";
  const b = parseNote(src);
  expect(b.map((x) => x.t)).toEqual(["quote", "quote", "code", "rule", "para"]);
  expect(b[1]).toMatchObject({ label: "Made-up tip" });
  expect((b[2] as Extract<Block, { t: "code" }>).lines.map((l) => l.s)).toEqual(["let x = `1`;"]);
  const end = (b[4] as { kids: Inline[] }).kids;
  expect(end.find((p) => p.t === "code")).toMatchObject({ text: "span" });
  leavesMatchSource(b, src);
});

test("tables", () => {
  const src = "| Day | Made-up task |\n|---|:-:|\n| Mon | **call** |\n| Tue | [[Page|alias]] |";
  const b = parseNote(src);
  expect(b.map((x) => x.t)).toEqual(["table"]);
  const t = b[0] as Extract<Block, { t: "table" }>;
  expect(t.head.map(words)).toEqual(["Day", "Made-up task"]);
  expect(t.rows.map((r) => r.map(words))).toEqual([
    ["Mon", "call"],
    ["Tue", "alias"],
  ]);
  leavesMatchSource(b, src);
});

test("tables: the widest row sets the width, nothing is cut (FR-20.3), columns keep their alignment", () => {
  const src = "Made-up intro line\n| Item | Made-up note | Sum |\n|:--|:-:|--:|\n| pen |\n| cup | a \\| b | 3 | extra |";
  const b = parseNote(src);
  // A table may follow a paragraph line with no blank line between (GFM).
  expect(b.map((x) => x.t)).toEqual(["para", "table"]);
  const t = b[1] as Extract<Block, { t: "table" }>;
  // A cell past the header's width is kept: the header gains an empty cell for it.
  expect(t.head.map(words)).toEqual(["Item", "Made-up note", "Sum", ""]);
  expect(t.align).toEqual(["left", "center", "right", null]);
  expect(t.rows.map((r) => r.map(words))).toEqual([
    ["pen", "", "", ""],
    ["cup", "a | b", "3", "extra"],
  ]);
  leavesMatchSource(b, src);
});

test("tables: a column with no colon has no alignment; a lone row of pipes is not a table", () => {
  const t = parseNote("| a | b |\n| --- | --- |\n| 1 | 2 |")[0] as Extract<Block, { t: "table" }>;
  expect(t.align).toEqual([null, null]);
  expect(parseNote("a | b\nnot a separator").map((x) => x.t)).toEqual(["para"]);
});

test("links: text with the URL; only http(s) is safe", () => {
  const b = parseNote("see [the guide](https://example.org/g) and [bad](javascript:alert(1)) and https://example.net/x.");
  const kids = (b[0] as { kids: Inline[] }).kids;
  const links = kids.filter((p) => p.t === "link") as Extract<Inline, { t: "link" }>[];
  expect(links.map((l) => [words(l.kids), l.url, l.safe])).toEqual([
    ["the guide", "https://example.org/g", true],
    ["bad", "javascript:alert(1)", false],
    ["https://example.net/x", "https://example.net/x", true],
  ]);
});

test("wiki links are plain text and embeds are named", () => {
  const src = "go to [[Made-up Page]] or [[Other|the other]] or [[Third#Part]]\n![[pics/made-up view.jpg|300]] ![alt](media/made-up.png)";
  const kids = (parseNote(src)[0] as { kids: Inline[] }).kids;
  expect(kids.filter((p) => p.t === "wiki").map((p) => (p as { text: string }).text)).toEqual([
    "Made-up Page",
    "the other",
    "Third › Part",
  ]);
  expect(kids.filter((p) => p.t === "embed").map((p) => (p as { name: string }).name)).toEqual([
    "made-up view.jpg",
    "alt",
  ]);
  leavesMatchSource(parseNote(src), src);
});

test("front matter becomes a Details list", () => {
  const src = '---\ntitle: "Made-up"\ntags:\n  - one\n  - two\ndate: 2026-05-01\n---\n# Body';
  const b = parseNote(src);
  expect(b.map((x) => x.t)).toEqual(["details", "heading"]);
  const d = b[0] as Extract<Block, { t: "details" }>;
  expect(d.rows.map((r) => [r.key, words(r.value)])).toEqual([
    ["title", "Made-up"],
    ["tags", "one, two"],
    ["date", "2026-05-01"],
  ]);
  leavesMatchSource(b, src);
});

test("raw HTML stays text", () => {
  const src = '<script>alert(1)</script>\n<img src=x onerror="alert(1)">';
  const kids = (parseNote(src)[0] as { kids: Inline[] }).kids;
  expect(words(kids)).toBe(src);
});

test("readings: photos as notes, others as paragraphs; a long single line is split", () => {
  expect(parseReading("**Made-up Receipt**\n- milk", "image-text").map((b) => b.t)).toEqual(["para", "list"]);
  const pdf = parseReading("Para one line one\nline two\n\n\nPara two", "pdf-text");
  expect(pdf.map((b) => b.t)).toEqual(["para", "para"]);
  expect(words((pdf[0] as { kids: Inline[] }).kids)).toBe("Para one line one\nline two");
  const long = "Made-up sentence number one goes here. ".repeat(40).trim();
  const scan = parseReading(long, "scan-text");
  expect(scan.length).toBeGreaterThan(2);
  leavesMatchSource(scan, long);
  expect(parseReading("- not a list *here*", "pdf-text").map((b) => b.t)).toEqual(["para"]);
});

test("which text is formatted", () => {
  expect(contentKind("text/markdown; charset=utf-8")).toBe("note");
  expect(contentKind("text/plain; charset=utf-8")).toBe("note");
  expect(contentKind("text/csv; charset=utf-8")).toBe("csv");
  expect(contentKind("text/html; charset=utf-8")).toBe("code");
  expect(contentKind("text/x-python; charset=utf-8")).toBe("code");
});

test("CSV: quotes, semicolons, and none when it is not a table", () => {
  expect(parseCsv('a,b\n"1,5","say ""hi"""\n')).toEqual([
    ["a", "b"],
    ["1,5", 'say "hi"'],
  ]);
  expect(parseCsv("x;y\n1;2")).toEqual([
    ["x", "y"],
    ["1", "2"],
  ]);
  expect(parseCsv("just one column\nrow")).toBeNull();
});

test("code points to UTF-16 units", () => {
  expect(cpToUnit("a😀b", 2)).toBe(3);
  expect(cpToUnit("abc", 9)).toBe(3);
});

function fact(over: Partial<Fact>): Fact {
  return {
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
  } as Fact;
}

test("facts group in a fixed order and show their quotes", () => {
  const groups = groupFacts([
    fact({ id: "a", type: "person" }),
    fact({ id: "b", type: "date" }),
    fact({ id: "c", type: "commitment" }),
  ]);
  expect(groups.map((g) => g.label)).toEqual(["Dates", "People", "Promises and tasks"]);
  const text = "😀 call Made-up Person";
  expect(factQuote(fact({ span_start: 2, span_end: 6 }), text, [])).toBe("call");
  const reading = { id: "r1", text: "made-up reading words" };
  expect(factQuote(fact({ reading_id: "r1", span_start: 8, span_end: 15 }), null, [reading])).toBe("reading");
  expect(factQuote(fact({ span_start: 50, span_end: 60 }), text, [])).toBeNull();
});

// --- review of 0.4.3 (I1, I2, I3 and Minors) -------------------------------------------------

function detailRows(src: string): [string, string][] {
  const d = parseNote(src).find((b) => b.t === "details") as Extract<Block, { t: "details" }> | undefined;
  return d ? d.rows.map((r) => [r.key, words(r.value)]) : [];
}

test("I1: front matter keeps Unicode keys, nested keys, block scalars, comments and other lines", () => {
  const src =
    "---\npäivä: maanantai\nمصنف: علی\nmeta:\n  source: web\n  tags: [a, b]\ndesc: |\n  line one\n  line two\n# a made-up comment\njust words\n---\nbody";
  const rows = detailRows(src);
  expect(rows).toContainEqual(["päivä", "maanantai"]);
  expect(rows).toContainEqual(["مصنف", "علی"]);
  expect(rows).toContainEqual(["meta", "source: web\ntags: [a, b]"]);
  expect(rows).toContainEqual(["desc", "|\nline one\nline two"]);
  expect(rows).toContainEqual(["", "# a made-up comment"]);
  expect(rows).toContainEqual(["", "just words"]);
  leavesMatchSource(parseNote(src), src);
});

test("I1: rule, one line, rule is not front matter: the line is kept", () => {
  const b = parseNote("---\nImportant made-up words here\n---\nbody");
  expect(b.some((x) => x.t === "details")).toBe(false);
  const all = b.map((x) => ("kids" in x ? words(x.kids) : "")).join(" ");
  expect(all).toContain("Important made-up words here");
  expect(all).toContain("body");
});

test("I2: a backtick line with a backtick after the mark is inline code, not a fence", () => {
  const b = parseNote("Run this:\n\n```npm install clear```\n\nThen the rest.\n\n# Heading");
  expect(b.map((x) => x.t)).toEqual(["para", "para", "para", "heading"]);
  const code = (b[1] as { kids: Inline[] }).kids.find((p) => p.t === "code");
  expect(code).toMatchObject({ text: "npm install clear" });
});

test("I2: a real fence keeps its info string", () => {
  const src = "```python made-up label\nprint(1)\n```";
  const b = parseNote(src);
  expect(b[0]).toMatchObject({ t: "code" });
  const c = b[0] as Extract<Block, { t: "code" }>;
  expect(c.info?.s).toBe("python made-up label");
  expect(c.lines.map((l) => l.s)).toEqual(["print(1)"]);
  leavesMatchSource(b, src);
});

const quick = (label: string, f: () => unknown, limit = 1500) => {
  const a = performance.now();
  f();
  const ms = performance.now() - a;
  expect(ms, `${label} took ${Math.round(ms)} ms`).toBeLessThan(limit);
};

test("I3: a hostile 100 KB line and a 5 MB note parse in bounded time", () => {
  const n = 100_000;
  quick("em", () => parseNote("*a ".repeat(n / 3)));
  quick("strong", () => parseNote("**a ".repeat(n / 4)));
  quick("tilde", () => parseNote("~~a ".repeat(n / 4)));
  quick("highlight", () => parseNote("==a ".repeat(n / 4)));
  quick("backtick", () => parseNote("` ".repeat(n / 2)));
  quick("bracket", () => parseNote("[a".repeat(n / 2)));
  quick("wiki", () => parseNote("[[".repeat(n / 2)));
  quick("loose list", () => parseNote("- a\n\n".repeat(20000)));
  quick("5 MB note", () => parseNote("Some **bold** text and a [link](https://x.org) here.\n".repeat(100_000)), 5000);
});

test("Minor 1: runs of delimiter characters stay as they are", () => {
  // (A line of only "*****" is a rule, and "~~~~~ x" a tilde fence, as CommonMark says.)
  for (const run of ["=====", "x ***** y", "x ~~~~~ y", "a ===== b"]) {
    expect(words((parseNote(run)[0] as { kids: Inline[] }).kids)).toBe(run);
  }
});

test("Minor 7: a URL inside a link label is not a second link", () => {
  const kids = (parseNote("[https://a.example](https://b.example)")[0] as { kids: Inline[] }).kids;
  const link = kids.find((p) => p.t === "link") as Extract<Inline, { t: "link" }>;
  expect(link.url).toBe("https://b.example");
  expect(link.kids.some((p) => p.t === "link")).toBe(false);
});
