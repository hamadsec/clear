// One line of links at the top. Only pages that exist are linked (Today comes in a later phase).
import { href, type Route } from "./routes";

const LINKS: { label: string; to: Route }[] = [
  { label: "Capture", to: { page: "capture" } },
  { label: "My items", to: { page: "items" } },
  { label: "Ask", to: { page: "ask" } },
];

function section(r: Route): Route["page"] {
  // An item and the people and places found in the items are parts of My items.
  return r.page === "item" || r.page === "people" || r.page === "person" ? "items" : r.page;
}

export default function Nav({ route }: { route: Route }) {
  return (
    <nav className="nav" aria-label="Main">
      <ul>
        {LINKS.map((l) => (
          <li key={l.label}>
            <a href={href(l.to)} aria-current={section(route) === l.to.page ? "page" : undefined}>
              {l.label}
            </a>
          </li>
        ))}
      </ul>
    </nav>
  );
}
