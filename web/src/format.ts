// The tidy view's parser (release 0.4.3): note text to a small tree of blocks and inline parts.
// A minimal hand parser, no library: item text is untrusted, and the tree is rendered by React
// as elements and text only. No HTML is ever produced or rendered from it; a tag in the text
// stays text. Every text leaf keeps its place in the source (`at`, in UTF-16 units; -1 when the
// words are Clear's own), so a fact's quote can be marked in the formatted view.
import type { components } from "./api/schema";

type S = components["schemas"];

export type Inline =
  | { t: "text"; text: string; at: number }
  | { t: "strong" | "em" | "del" | "hl"; kids: Inline[] }
  | { t: "code"; text: string; at: number }
  | { t: "link"; kids: Inline[]; url: string; at: number; safe: boolean }
  | { t: "wiki"; text: string; at: number }
  | { t: "embed"; name: string; file: string }
  | { t: "br" };

export type Line = { s: string; at: number };
export type ListItem = { check: boolean | null; blocks: Block[] };
/** A table column's alignment, from the colons of its separator (GFM); null when it has none. */
export type Align = "left" | "center" | "right" | null;
export type Block =
  | { t: "heading"; level: number; kids: Inline[] }
  | { t: "para"; kids: Inline[] }
  | { t: "list"; ordered: boolean; start: number; items: ListItem[] }
  | { t: "quote"; label: string | null; blocks: Block[] }
  | { t: "code"; info: Line | null; lines: Line[] }
  | { t: "table"; head: Inline[][]; align: Align[]; rows: Inline[][][] }
  | { t: "rule" }
  | { t: "details"; rows: { key: string; value: Inline[] }[] };

// --- inline -----------------------------------------------------------------------------------

const PUNCT = /[!-/:-@[-`{-~]/;
const SAFE_URL = /^https?:\/\//i;
const word = (c: string | undefined) => c !== undefined && /[\p{L}\p{N}_]/u.test(c);

function basename(path: string): string {
  const clean = path.split("|")[0].split("#")[0].trim();
  const parts = clean.split("/");
  let name = parts[parts.length - 1];
  try {
    name = decodeURIComponent(name);
  } catch {
    // a stray % stays as it is
  }
  return name;
}

/** A markdown link or image at `i` (s[i] is "["): its label and its destination, parentheses
 * in the destination balanced. null when it is not one. */
function linkAt(
  s: string,
  i: number,
  next: (token: string, from: number) => number,
): { label: string; url: string; urlAt: number; end: number } | null {
  const close = next("]", i + 1);
  if (close === -1 || s[close + 1] !== "(") return null;
  let k = close + 2;
  while (s[k] === " ") k += 1;
  const angle = s[k] === "<";
  if (angle) k += 1;
  const urlAt = k;
  let depth = 0;
  for (; k < s.length; k++) {
    if (k - urlAt > WINDOW) return null; // no destination is this long: not a link
    const ch = s[k];
    if (angle ? ch === ">" : /\s/.test(ch)) break;
    if (ch === "(") depth += 1;
    if (ch === ")") {
      if (depth === 0) break;
      depth -= 1;
    }
  }
  const url = s.slice(urlAt, k);
  if (angle) k += 1;
  const tail = /^(?:\s+"[^"]*")?\s*\)/.exec(s.slice(k));
  if (!tail || url === "") return null;
  return { label: s.slice(i + 1, close), url, urlAt, end: k + tail[0].length };
}

/** How far a link's destination may run. */
const WINDOW = 2000;
/** A line longer than this is shown as plain text: formatting it is not worth freezing the
 * page on a hostile or machine-made line (review I3). */
export const LONG_LINE = 10_000;

/** Inline parts of `s`, which starts at `at` in the source. Inside a link's label (`label`)
 * nothing becomes a second link or an embed. Every search for a closing mark is remembered, so
 * a line full of marks that never close is read once, not once per mark (review I3). */
export function inline(s: string, at: number, label = false): Inline[] {
  if (s.length > LONG_LINE) return s ? [{ t: "text", text: s, at }] : [];
  const out: Inline[] = [];
  // The nearest `token` at or after `from`. An answer covers every later `from` up to it, and
  // "none" covers every later `from`, so each token is searched for about once.
  const found = new Map<string, { from: number; at: number }>();
  const next = (token: string, from: number): number => {
    const m = found.get(token);
    if (m && from >= m.from && (m.at === -1 || m.at >= from)) return m.at;
    const hit = s.indexOf(token, from);
    found.set(token, { from, at: hit });
    return hit;
  };
  // The same for a valid closer of a delimiter: whether a place can close depends only on the
  // place, so the nearest valid one after `from` is reused in the same way.
  const closers = new Map<string, { from: number; at: number }>();
  const closes = (d: string, close: number) =>
    !/\s/.test(s[close - 1]) &&
    (d.length === 2 || s[close + 1] !== d) &&
    !(d[0] === "_" && word(s[close + d.length]));
  let plain = 0; // where the pending plain text starts
  let i = 0;
  const flush = (end: number) => {
    if (end > plain) out.push({ t: "text", text: s.slice(plain, end), at: at + plain });
  };
  const emit = (part: Inline, end: number) => {
    flush(i);
    out.push(part);
    i = end;
    plain = end;
  };
  const delimited = (d: string, t: "strong" | "em" | "del" | "hl"): boolean => {
    const from = i + d.length;
    if (from >= s.length || /\s/.test(s[from])) return false;
    if (d[0] === "_" && word(s[i - 1])) return false;
    const m = closers.get(d);
    let close: number;
    if (m && from + 1 >= m.from && (m.at === -1 || m.at >= from + 1)) close = m.at;
    else {
      close = next(d, from + 1);
      while (close !== -1 && !closes(d, close)) close = next(d, close + 1);
      closers.set(d, { from: from + 1, at: close });
    }
    if (close === -1) return false;
    const inner = s.slice(from, close);
    // Only delimiter characters inside ("=====") is not emphasis: the marks stay as text.
    if (![...inner].some((ch) => ch !== d[0])) return false;
    emit({ t, kids: inline(inner, at + from, label) }, close + d.length);
    return true;
  };

  while (i < s.length) {
    const c = s[i];
    const rest = s.slice(i);
    if (c === "\\" && i + 1 < s.length && PUNCT.test(s[i + 1])) {
      flush(i);
      plain = i + 1; // the escaped character is plain text from here
      i += 2;
      continue;
    }
    if (c === "`") {
      const run = /^`+/.exec(rest)![0];
      let close = next(run, i + run.length);
      while (close !== -1 && s[close + run.length] === "`") close = next(run, close + run.length + 1);
      if (close !== -1 && s[close + run.length] !== "`") {
        emit({ t: "code", text: s.slice(i + run.length, close), at: at + i + run.length }, close + run.length);
        continue;
      }
      i += run.length;
      continue;
    }
    if (!label && rest.startsWith("![[")) {
      const close = next("]]", i + 3);
      if (close !== -1) {
        const file = basename(s.slice(i + 3, close));
        emit({ t: "embed", name: file, file }, close + 2);
        continue;
      }
    }
    if (!label && rest.startsWith("![")) {
      const m = linkAt(s, i + 1, next);
      if (m) {
        const file = basename(m.url);
        emit({ t: "embed", name: m.label.trim() || file, file }, m.end);
        continue;
      }
    }
    if (rest.startsWith("[[")) {
      const close = next("]]", i + 2);
      if (close !== -1) {
        const inner = s.slice(i + 2, close);
        const bar = inner.indexOf("|");
        let part: Inline;
        if (bar !== -1) part = { t: "wiki", text: inner.slice(bar + 1), at: at + i + 2 + bar + 1 };
        else if (inner.includes("#")) {
          const [page, ...head] = inner.split("#");
          part = { t: "wiki", text: [page, ...head].filter(Boolean).join(" › "), at: -1 };
        } else part = { t: "wiki", text: inner, at: at + i + 2 };
        emit(part, close + 2);
        continue;
      }
    }
    if (!label && c === "[") {
      const m = linkAt(s, i, next);
      if (m && m.label.trim() !== "") {
        const kids = inline(m.label, at + i + 1, true);
        emit({ t: "link", kids, url: m.url, at: at + m.urlAt, safe: SAFE_URL.test(m.url) }, m.end);
        continue;
      }
    }
    if (c === "<" && !label) {
      const auto = /^<(https?:\/\/[^\s<>]+)>/i.exec(rest);
      if (auto) {
        const url = auto[1];
        emit({ t: "link", kids: [{ t: "text", text: url, at: at + i + 1 }], url, at: at + i + 1, safe: true }, i + auto[0].length);
        continue;
      }
      const br = /^<br\s*\/?>/i.exec(rest);
      if (br) {
        emit({ t: "br" }, i + br[0].length);
        continue;
      }
    }
    if (!label && (c === "h" || c === "H") && !word(s[i - 1])) {
      const m = /^https?:\/\/[^\s<>()[\]"']+/i.exec(rest);
      if (m) {
        const url = m[0].replace(/[.,;:!?]+$/, "");
        emit({ t: "link", kids: [{ t: "text", text: url, at: at + i }], url, at: at + i, safe: true }, i + url.length);
        continue;
      }
    }
    if ("*_~=".includes(c)) {
      // A run of three or more of one mark that ends at a space or the line's end ("=====",
      // "*****") is a divider or an underline, not emphasis: it stays as text.
      const run = /^([*_~=])\1*/.exec(rest)![0].length;
      if (run >= 3 && (i + run >= s.length || /\s/.test(s[i + run]))) {
        i += run;
        continue;
      }
    }
    if ((rest.startsWith("**") && delimited("**", "strong")) || (rest.startsWith("__") && delimited("__", "strong"))) continue;
    if (rest.startsWith("~~") && delimited("~~", "del")) continue;
    if (rest.startsWith("==") && delimited("==", "hl")) continue;
    if ((c === "*" || c === "_") && s[i + 1] !== c && delimited(c, "em")) continue;
    i += c === "*" || c === "_" || c === "~" || c === "=" ? /^([*_~=])\1*/.exec(rest)![0].length : 1;
  }
  flush(s.length);
  return out;
}

// --- blocks ------------------------------------------------------------------------------------

const FENCE = /^\s{0,3}(`{3,}|~{3,})(.*)$/;

/** A fence line, or null. A backtick fence whose info string holds a backtick is not a fence
 * (CommonMark 4.5): "```npm install```" is a code span in a paragraph. */
function fenceAt(s: string): RegExpExecArray | null {
  const m = FENCE.exec(s);
  if (m && m[1][0] === "`" && m[2].includes("`")) return null;
  return m;
}
const HEADING = /^(\s{0,3}#{1,6})(?:[ \t]+|$)/;
const RULE = /^\s{0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/;
const QUOTE = /^\s{0,3}>[ \t]?/;
const BULLET = /^(\s*)([-*+]|\d{1,9}[.)])(?:[ \t]+|$)/;
const TABLE_SEP = /^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/;
const CHECK = /^\[([ xX])\](?:[ \t]+|$)/;
const CALLOUT = /^\[!([^\]]+)\][+-]?[ \t]*(.*)$/;

const blank = (l: Line) => l.s.trim() === "";

function indentOf(s: string): number {
  let n = 0;
  for (const ch of s) {
    if (ch === " ") n += 1;
    else if (ch === "\t") n += 4 - (n % 4);
    else break;
  }
  return n;
}

/** The line with up to `n` columns of leading space taken off, its place kept. */
function dedent(l: Line, n: number): Line {
  let cols = 0;
  let k = 0;
  while (k < l.s.length && cols < n && (l.s[k] === " " || l.s[k] === "\t")) {
    cols += l.s[k] === "\t" ? 4 - (cols % 4) : 1;
    k += 1;
  }
  return { s: l.s.slice(k), at: l.at + k };
}

function cut(l: Line, k: number): Line {
  return { s: l.s.slice(k), at: l.at + k };
}

function splitLines(text: string, at = 0): Line[] {
  const out: Line[] = [];
  const re = /\r\n|\n|\r/g;
  let start = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) {
    out.push({ s: text.slice(start, m.index), at: at + start });
    start = m.index + m[0].length;
  }
  out.push({ s: text.slice(start), at: at + start });
  return out;
}

function isTableStart(lines: Line[], i: number): boolean {
  return (
    i + 1 < lines.length &&
    lines[i].s.includes("|") &&
    lines[i + 1].s.includes("-") &&
    (lines[i + 1].s.includes("|") || lines[i].s.trim().startsWith("|")) &&
    TABLE_SEP.test(lines[i + 1].s)
  );
}

function startsBlock(lines: Line[], i: number): boolean {
  const s = lines[i].s;
  return fenceAt(s) !== null || HEADING.test(s) || RULE.test(s) || QUOTE.test(s) || BULLET.test(s) || isTableStart(lines, i);
}

/** A table row's cells: split on pipes, but not on an escaped one or one inside [[…]]. */
function cells(l: Line): Inline[][] {
  const s = l.s;
  const out: Inline[][] = [];
  let start = 0;
  let depth = 0;
  const trimmed = s.trim();
  const lead = s.indexOf(trimmed);
  let from = lead + (trimmed.startsWith("|") ? 1 : 0);
  const to = lead + trimmed.length - (trimmed.endsWith("|") && trimmed.length > 1 ? 1 : 0);
  start = from;
  const push = (end: number) => {
    const raw = s.slice(start, end);
    const inner = raw.trim();
    out.push(inline(inner, l.at + start + raw.indexOf(inner)));
  };
  for (; from < to; from++) {
    if (s.startsWith("[[", from)) depth += 1;
    if (s.startsWith("]]", from) && depth > 0) depth -= 1;
    if (s[from] === "|" && s[from - 1] !== "\\" && depth === 0) {
      push(from);
      start = from + 1;
    }
  }
  push(to);
  return out;
}

/** Each column's alignment: ":--" left, ":-:" centre, "--:" right, "---" none. */
function aligns(l: Line): Align[] {
  const trimmed = l.s.trim().replace(/^\|/, "").replace(/\|$/, "");
  return trimmed.split("|").map((c) => {
    const cell = c.trim();
    const left = cell.startsWith(":");
    const right = cell.endsWith(":");
    if (left && right) return "center";
    if (right) return "right";
    return left ? "left" : null;
  });
}

/** A row padded with empty cells to `width`. Never cut: GFM drops a cell past the header's
 * width, but Clear shows every word it holds (FR-20.3), so the table is as wide as its widest
 * row. Also used for CSV rows. */
export function pad<T>(row: T[], width: number, empty: () => T): T[] {
  const out = [...row];
  while (out.length < width) out.push(empty());
  return out;
}

function paraKids(lines: Line[]): Inline[] {
  const kids: Inline[] = [];
  lines.forEach((l, n) => {
    if (n > 0) kids.push({ t: "br" });
    const d = dedent(l, 3);
    const body = d.s.replace(/[ \t]+$/, "");
    kids.push(...inline(body, d.at));
  });
  return kids;
}

const KEY = /^([\p{L}_][\p{L}\p{N}_ .-]*?)\s*:(?:\s+|$)(.*)$/u;

/** Front matter as a Details list. Every line is kept (FR-20.3): `key: value` rows (any
 * script), `  - item` lines joined to their key, other indented lines (nested keys, block
 * scalars) added to the row above on their own line, and anything else (a comment, stray
 * words) as a row with no key. A block with no `key:` line at all is not front matter: a note
 * that starts with a rule, a line and a rule keeps that line as text. */
function frontMatter(lines: Line[]): { block: Block; next: number } | null {
  if (lines.length < 2 || lines[0].s.replace(/^\ufeff/, "").trimEnd() !== "---") return null;
  const end = lines.findIndex((l, n) => n > 0 && /^(---|\.\.\.)\s*$/.test(l.s));
  if (end === -1) return null;
  const body = lines.slice(1, end);
  if (!body.some((l) => KEY.test(l.s))) return null;
  const rows: { key: string; value: Inline[] }[] = [];
  for (const l of body) {
    if (blank(l)) continue;
    const last = rows.length > 0 ? rows[rows.length - 1] : null;
    const item = /^\s+-\s+(.*)$/.exec(l.s);
    if (item && last && last.key !== "") {
      const v = unquote(item[1], l.at + l.s.length - item[1].length);
      if (last.value.length > 0) last.value.push({ t: "text", text: ", ", at: -1 });
      last.value.push(...v);
      continue;
    }
    if (/^\s/.test(l.s) && last) {
      const text = l.s.trim();
      if (last.value.length > 0) last.value.push({ t: "br" });
      last.value.push({ t: "text", text, at: l.at + l.s.indexOf(text) });
      continue;
    }
    const kv = KEY.exec(l.s);
    if (kv) rows.push({ key: kv[1], value: unquote(kv[2], l.at + l.s.length - kv[2].length) });
    else rows.push({ key: "", value: [{ t: "text", text: l.s.trimEnd(), at: l.at }] });
  }
  return { block: { t: "details", rows }, next: end + 1 };
}

function unquote(v: string, at: number): Inline[] {
  const s = v.trimEnd();
  if (s.length >= 2 && (s[0] === '"' || s[0] === "'") && s[s.length - 1] === s[0]) {
    return [{ t: "text", text: s.slice(1, -1), at: at + 1 }];
  }
  return s ? [{ t: "text", text: s, at }] : [];
}

function blocks(lines: Line[]): Block[] {
  const out: Block[] = [];
  let i = 0;
  while (i < lines.length) {
    const l = lines[i];
    if (blank(l)) {
      i += 1;
      continue;
    }
    const fence = fenceAt(l.s);
    if (fence) {
      const mark = fence[1];
      // The info string (a language, a label) is kept and shown, never dropped.
      const infoText = fence[2].trim();
      const info = infoText ? { s: infoText, at: l.at + l.s.indexOf(infoText, l.s.indexOf(mark) + mark.length) } : null;
      const body: Line[] = [];
      const ind = indentOf(l.s);
      i += 1;
      while (i < lines.length && !new RegExp(`^\\s{0,3}${mark[0] === "`" ? "`" : "~"}{${mark.length},}\\s*$`).test(lines[i].s)) {
        body.push(dedent(lines[i], ind));
        i += 1;
      }
      i += 1; // the closing fence, or the end
      out.push({ t: "code", info, lines: body });
      continue;
    }
    const heading = HEADING.exec(l.s);
    if (heading) {
      const level = heading[1].trim().length;
      let body = l.s.slice(heading[0].length);
      body = body.replace(/(?:^|[ \t]+)#+[ \t]*$/, "").replace(/[ \t]+$/, "");
      out.push({ t: "heading", level, kids: inline(body, l.at + heading[0].length) });
      i += 1;
      continue;
    }
    if (RULE.test(l.s)) {
      out.push({ t: "rule" });
      i += 1;
      continue;
    }
    if (isTableStart(lines, i)) {
      const sep = aligns(lines[i + 1]);
      const raw: Inline[][][] = [];
      let head = cells(l);
      i += 2;
      while (i < lines.length && !blank(lines[i]) && lines[i].s.includes("|")) {
        raw.push(cells(lines[i]));
        i += 1;
      }
      const width = raw.reduce((w, r) => Math.max(w, r.length), head.length);
      head = pad(head, width, () => []);
      const align = head.map((_, n) => sep[n] ?? null);
      const rows = raw.map((r) => pad(r, width, () => []));
      out.push({ t: "table", head, align, rows });
      continue;
    }
    if (QUOTE.test(l.s)) {
      const inner: Line[] = [];
      while (i < lines.length && QUOTE.test(lines[i].s)) {
        inner.push(cut(lines[i], QUOTE.exec(lines[i].s)![0].length));
        i += 1;
      }
      let label: string | null = null;
      const callout = inner.length > 0 ? CALLOUT.exec(inner[0].s) : null;
      if (callout) {
        const kind = callout[1].trim();
        label = callout[2].trim() || kind.charAt(0).toUpperCase() + kind.slice(1);
        inner.shift();
      }
      out.push({ t: "quote", label, blocks: blocks(inner) });
      continue;
    }
    const bullet = BULLET.exec(l.s);
    if (bullet) {
      const ordered = /\d/.test(bullet[2]);
      const base = indentOf(bullet[1]);
      const list: Extract<Block, { t: "list" }> = {
        t: "list",
        ordered,
        start: ordered ? parseInt(bullet[2], 10) : 1,
        items: [],
      };
      while (i < lines.length) {
        const m = BULLET.exec(lines[i].s);
        if (!m || indentOf(m[1]) > base + 1 || /\d/.test(m[2]) !== ordered) break;
        let first = cut(lines[i], m[0].length);
        let check: boolean | null = null;
        const box = CHECK.exec(first.s);
        if (box) {
          check = box[1] !== " ";
          first = cut(first, box[0].length);
        }
        const body: Line[] = [first];
        const col = indentOf(m[1]) + 2;
        i += 1;
        while (i < lines.length) {
          const next = lines[i];
          if (blank(next)) {
            let ahead = i + 1;
            while (ahead < lines.length && blank(lines[ahead])) ahead += 1;
            const after = lines[ahead];
            if (after && indentOf(after.s) >= col) {
              body.push(next);
              i += 1;
              continue;
            }
            break;
          }
          if (indentOf(next.s) >= col || (indentOf(next.s) > base && BULLET.test(next.s))) {
            body.push(dedent(next, col));
            i += 1;
            continue;
          }
          break;
        }
        list.items.push({ check, blocks: blocks(body) });
      }
      out.push(list);
      continue;
    }
    const para: Line[] = [l];
    i += 1;
    while (i < lines.length && !blank(lines[i]) && !startsBlock(lines, i)) {
      para.push(lines[i]);
      i += 1;
    }
    out.push({ t: "para", kids: paraKids(para) });
  }
  return out;
}

/** A note (markdown or plain text) as blocks; front matter first, as a Details list. */
export function parseNote(text: string): Block[] {
  const lines = splitLines(text);
  const front = frontMatter(lines);
  if (front === null) return blocks(lines);
  return [front.block, ...blocks(lines.slice(front.next))];
}

// --- readings ----------------------------------------------------------------------------------

const LONG = 600;

/** Plain paragraphs: split on blank lines, line breaks kept; a very long run of text with no
 * line break (a scan read as one line) is split at sentence ends into tidy paragraphs. */
export function parseParagraphs(text: string): Block[] {
  const out: Block[] = [];
  let group: Line[] = [];
  const close = () => {
    if (group.length === 0) return;
    if (group.length === 1 && group[0].s.length > LONG) {
      const l = group[0];
      const re = /[.!?۔。]["')\]]?\s+/gu;
      let start = 0;
      let m: RegExpExecArray | null;
      while ((m = re.exec(l.s)) !== null) {
        const end = m.index + m[0].length;
        if (end - start >= 300) {
          const piece = l.s.slice(start, end).trimEnd();
          out.push({ t: "para", kids: [{ t: "text", text: piece, at: l.at + start }] });
          start = end;
        }
      }
      if (start < l.s.length) {
        out.push({ t: "para", kids: [{ t: "text", text: l.s.slice(start), at: l.at + start }] });
      }
    } else {
      const kids: Inline[] = [];
      group.forEach((g, n) => {
        if (n > 0) kids.push({ t: "br" });
        kids.push({ t: "text", text: g.s, at: g.at });
      });
      out.push({ t: "para", kids });
    }
    group = [];
  };
  for (const l of splitLines(text)) {
    if (blank(l)) close();
    else group.push(l);
  }
  close();
  return out;
}

/** What was read from a photo comes from a model and may use markdown: it is formatted like a
 * note. PDF and Word text and transcripts keep their paragraphs. */
export function parseReading(text: string, kind: S["ReadingView"]["kind"]): Block[] {
  return kind === "image-text" ? parseNote(text) : parseParagraphs(text);
}

// --- external text -----------------------------------------------------------------------------

export type ContentKind = "note" | "csv" | "code";

/** A note is formatted; CSV becomes a table; anything else held as text (HTML, a script) is a
 * tidy monospace block, never formatted. */
export function contentKind(mediaType: string): ContentKind {
  const main = mediaType.split(";")[0].trim().toLowerCase();
  if (main === "" || main === "text/markdown" || main === "text/x-markdown" || main === "text/plain") return "note";
  if (main === "text/csv" || main === "text/tab-separated-values") return "csv";
  return "code";
}

/** CSV rows (quotes understood; comma, semicolon or tab), or null when it is not a table. */
export function parseCsv(text: string): string[][] | null {
  const firstLine = text.split(/\r?\n/, 1)[0] ?? "";
  const counts = [",", ";", "\t"].map((d) => [d, firstLine.split(d).length - 1] as const);
  const [sep, n] = counts.reduce((a, b) => (b[1] > a[1] ? b : a));
  if (n === 0) return null;
  const rows: string[][] = [];
  let row: string[] = [];
  let field = "";
  let quoted = false;
  for (let k = 0; k < text.length; k++) {
    const ch = text[k];
    if (quoted) {
      if (ch === '"' && text[k + 1] === '"') {
        field += '"';
        k += 1;
      } else if (ch === '"') quoted = false;
      else field += ch;
    } else if (ch === '"' && field === "") quoted = true;
    else if (ch === sep) {
      row.push(field);
      field = "";
    } else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && text[k + 1] === "\n") k += 1;
      row.push(field);
      rows.push(row);
      row = [];
      field = "";
    } else field += ch;
  }
  if (field !== "" || row.length > 0) {
    row.push(field);
    rows.push(row);
  }
  return rows.length > 0 ? rows : null;
}

// --- facts -------------------------------------------------------------------------------------

/** A code-point offset (as the engine counts) as a UTF-16 offset (as JavaScript counts). */
export function cpToUnit(text: string, cp: number): number {
  let units = 0;
  let n = 0;
  for (const ch of text) {
    if (n >= cp) break;
    units += ch.length;
    n += 1;
  }
  return units;
}

const GROUPS: { type: S["FactView"]["type"]; label: string }[] = [
  { type: "date", label: "Dates" },
  { type: "amount", label: "Amounts" },
  { type: "person", label: "People" },
  { type: "place", label: "Places" },
  { type: "commitment", label: "Promises and tasks" },
];

export type FactGroup = { type: S["FactView"]["type"]; label: string; facts: S["FactView"][] };

/** Facts in a fixed order of kinds; an empty kind is left out. */
export function groupFacts(facts: readonly S["FactView"][]): FactGroup[] {
  return GROUPS.map((g) => ({ ...g, facts: facts.filter((f) => f.type === g.type) })).filter(
    (g) => g.facts.length > 0,
  );
}

/** The words a fact was found in: from the item's text, or from the reading it names. */
export function factQuote(
  fact: S["FactView"],
  text: string | null,
  readings: readonly { id: string; text: string }[],
): string | null {
  const source = fact.reading_id === null ? text : (readings.find((r) => r.id === fact.reading_id)?.text ?? null);
  if (source === null) return null;
  const chars = Array.from(source);
  if (fact.span_start < 0 || fact.span_end > chars.length || fact.span_end <= fact.span_start) return null;
  return chars.slice(fact.span_start, fact.span_end).join("");
}
