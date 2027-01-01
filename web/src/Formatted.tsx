// The tidy view (release 0.4.3): the parsed tree rendered as React elements and text only.
// Item text is untrusted. Nothing here sets inner HTML; a tag in the text is shown as text.
import { type CSSProperties, type ReactNode } from "react";
import { contentKind, pad, parseCsv, parseNote, type Align, type Block, type Inline } from "./format";

/** A [start, end) range in UTF-16 units of the source text, to be marked. */
export type Mark = readonly [number, number] | null;

type Ctx = { mark: Mark; pictureUrl?: (file: string) => string | null };

const PICTURE = /\.(jpe?g|png|gif|webp|heic|heif|bmp|tiff?|avif|svg)$/i;

/** A text leaf, with the part inside the mark wrapped in <mark>. */
function leaf(text: string, at: number, mark: Mark, key: string | number): ReactNode {
  if (at < 0 || mark === null) return text;
  const a = Math.max(mark[0], at);
  const b = Math.min(mark[1], at + text.length);
  if (a >= b) return text;
  return (
    <span key={key}>
      {text.slice(0, a - at)}
      <mark>{text.slice(a - at, b - at)}</mark>
      {text.slice(b - at)}
    </span>
  );
}

function inlines(parts: Inline[], ctx: Ctx): ReactNode[] {
  return parts.map((p, k) => {
    switch (p.t) {
      case "text":
        return leaf(p.text, p.at, ctx.mark, k);
      case "strong":
        return <strong key={k}>{inlines(p.kids, ctx)}</strong>;
      case "em":
        return <em key={k}>{inlines(p.kids, ctx)}</em>;
      case "del":
        return <del key={k}>{inlines(p.kids, ctx)}</del>;
      case "hl":
        return (
          <span key={k} className="hl">
            {inlines(p.kids, ctx)}
          </span>
        );
      case "code":
        return <code key={k}>{leaf(p.text, p.at, ctx.mark, 0)}</code>;
      case "wiki":
        return (
          <span key={k} className="wiki">
            {leaf(p.text, p.at, ctx.mark, 0)}
          </span>
        );
      case "br":
        return <br key={k} />;
      case "embed": {
        const url = PICTURE.test(p.file) ? (ctx.pictureUrl?.(p.file) ?? null) : null;
        if (url) return <img key={k} className="embed-picture" src={url} alt={`picture: ${p.name}`} />;
        const what = PICTURE.test(p.file) ? "picture" : "file";
        return (
          <span key={k} className="embed-note">
            {what}: {p.name === p.file ? `${p.name} (not in Clear)` : `${p.name} (${p.file}, not in Clear)`}
          </span>
        );
      }
      case "link": {
        const text = inlines(p.kids, ctx);
        const sameAsUrl = p.kids.length === 1 && p.kids[0].t === "text" && p.kids[0].text === p.url;
        if (p.safe) {
          return (
            <span key={k}>
              <a href={p.url} rel="noopener noreferrer" target="_blank">
                {text}
              </a>
              {!sameAsUrl && <span className="url"> ({leaf(p.url, p.at, ctx.mark, 0)})</span>}
            </span>
          );
        }
        return (
          <span key={k}>
            {text}
            {!sameAsUrl && <span className="url"> ({leaf(p.url, p.at, ctx.mark, 0)})</span>}
          </span>
        );
      }
    }
  });
}

/** A list's direction, from its first letter: its bullets then sit on the side the words
 * start from. (dir="auto" cannot do it: it skips children that carry their own dir.) */
function listDir(b: Block): "rtl" | "ltr" {
  const first = /\p{L}/u.exec(plainText(b));
  return first && /[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufeff]/.test(first[0]) ? "rtl" : "ltr";
}

function plainText(b: Block | Inline): string {
  switch (b.t) {
    case "text":
    case "wiki":
      return b.text;
    case "code":
      return "text" in b ? b.text : "";
    case "heading":
    case "para":
    case "strong":
    case "em":
    case "del":
    case "hl":
    case "link":
      return b.kids.map(plainText).join("");
    case "list":
      return b.items.map((i) => i.blocks.map(plainText).join(" ")).join(" ");
    case "quote":
      return b.blocks.map(plainText).join(" ");
    default:
      return "";
  }
}

function block(b: Block, key: number, ctx: Ctx): ReactNode {
  switch (b.t) {
    case "heading": {
      const H = `h${Math.min(6, b.level)}` as "h1";
      return (
        <H key={key} dir="auto">
          {inlines(b.kids, ctx)}
        </H>
      );
    }
    case "para":
      return (
        <p key={key} dir="auto">
          {inlines(b.kids, ctx)}
        </p>
      );
    case "list": {
      const items = b.items.map((it, n) => (
        <li key={n} className={it.check === null ? undefined : "task"}>
          {it.check !== null && (
            <input type="checkbox" checked={it.check} disabled readOnly aria-label={it.check ? "Done" : "Not done"} />
          )}
          <div className="li-body" dir="auto">
            {it.blocks.length === 1 && it.blocks[0].t === "para"
              ? inlines(it.blocks[0].kids, ctx)
              : it.blocks.map((c, m) => block(c, m, ctx))}
          </div>
        </li>
      ));
      return b.ordered ? (
        <ol key={key} dir={listDir(b)} start={b.start === 1 ? undefined : b.start}>
          {items}
        </ol>
      ) : (
        <ul key={key} dir={listDir(b)}>
          {items}
        </ul>
      );
    }
    case "quote":
      return (
        <blockquote key={key} dir="auto" className={b.label ? "callout" : undefined}>
          {b.label && <p className="callout-label">{b.label}</p>}
          {b.blocks.map((c, m) => block(c, m, ctx))}
        </blockquote>
      );
    case "code":
      return (
        <div key={key}>
          {b.info && (
            <p className="code-info" dir="auto">
              {leaf(b.info.s, b.info.at, ctx.mark, 0)}
            </p>
          )}
          <pre className="tidy-code" dir="ltr">
          <code>
            {b.lines.map((l, n) => (
              <span key={n}>
                {n > 0 && "\n"}
                {leaf(l.s, l.at, ctx.mark, 0)}
              </span>
            ))}
          </code>
          </pre>
        </div>
      );
    case "table":
      return (
        <TableBox key={key}>
          <thead>
            <tr>
              {b.head.map((c, n) => (
                <th key={n} scope="col" dir="auto" style={alignStyle(b.align[n])}>
                  {inlines(c, ctx)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {b.rows.map((r, n) => (
              <tr key={n}>
                {r.map((c, m) => (
                  <td key={m} dir="auto" style={alignStyle(b.align[m])}>
                    {inlines(c, ctx)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </TableBox>
      );
    case "rule":
      return <hr key={key} />;
    case "details":
      if (b.rows.length === 0) return null;
      return (
        <section key={key} className="details" aria-label="Details">
          <p className="details-label">Details</p>
          <dl>
            {b.rows.map((r, n) => (
              <div key={n}>
                <dt dir="auto">{r.key}</dt>
                <dd dir="auto">{inlines(r.value, ctx)}</dd>
              </div>
            ))}
          </dl>
        </section>
      );
  }
}

export function Formatted({
  blocks,
  mark,
  pictureUrl,
}: {
  blocks: Block[];
  mark: Mark;
  pictureUrl?: (file: string) => string | null;
}) {
  const ctx: Ctx = { mark, pictureUrl };
  return <div className="tidy">{blocks.map((b, n) => block(b, n, ctx))}</div>;
}

/** A table in a box that scrolls sideways on a narrow screen. The box can take focus, so a
 * keyboard can scroll it too, and it is named for a screen reader (WCAG 2.1.1). */
function TableBox({ children }: { children: ReactNode }) {
  return (
    <div className="table-wrap" role="region" aria-label="Table" tabIndex={0}>
      <table>{children}</table>
    </div>
  );
}

/** A column's alignment as a style; none when the note gave none, so the text's own
 * direction decides. */
function alignStyle(a: Align | undefined): CSSProperties | undefined {
  return a ? { textAlign: a } : undefined;
}

const CSV_ROWS = 200;

/** External data held as text: a CSV as a simple table, anything else as a monospace block. */
function External({ text, csv, mark }: { text: string; csv: boolean; mark: Mark }) {
  const rows = csv ? parseCsv(text) : null;
  if (rows && rows.length > 0) {
    const [first, ...body] = rows;
    const shownRaw = body.slice(0, CSV_ROWS);
    // As wide as the widest row shown: a cell past the header's width is never cut (FR-20.3).
    const width = shownRaw.reduce((w, r) => Math.max(w, r.length), first.length);
    const head = pad(first, width, () => "");
    const shown = shownRaw.map((r) => pad(r, width, () => ""));
    return (
      <div className="tidy">
        <TableBox>
          <thead>
            <tr>
              {head.map((c, n) => (
                <th key={n} scope="col" dir="auto">
                  {c}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {shown.map((r, n) => (
              <tr key={n}>
                {r.map((c, m) => (
                  <td key={m} dir="auto">
                    {c}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </TableBox>
        {body.length > CSV_ROWS && (
          <p className="hint">
            The first {CSV_ROWS} of {body.length} rows. "Show original exactly" has all of it.
          </p>
        )}
      </div>
    );
  }
  return (
    <div className="tidy">
      <pre className="tidy-code" dir="ltr">
        {leaf(text, 0, mark, 0)}
      </pre>
    </div>
  );
}

/** An item's text, tidied: a note formatted, external data shown plain. */
export function Content({
  text,
  mediaType,
  mark,
  pictureUrl,
}: {
  text: string;
  mediaType: string;
  mark: Mark;
  pictureUrl?: (file: string) => string | null;
}) {
  const kind = contentKind(mediaType);
  if (kind === "note") return <Formatted blocks={parseNote(text)} mark={mark} pictureUrl={pictureUrl} />;
  return <External text={text} csv={kind === "csv"} mark={mark} />;
}
