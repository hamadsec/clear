// One line of links at the top: Capture, Today, My items, Ask. Calendar and Reminders are
// reached from Today (Phase 5 Task 6).
import { href, type Route } from "./routes";

const LINKS: { label: string; to: Route }[] = [
  { label: "Capture", to: { page: "capture" } },
  { label: "Today", to: { page: "today" } },
  { label: "My items", to: { page: "items" } },
  { label: "Ask", to: { page: "ask" } },
];

function section(r: Route): Route["page"] {
  // An item and the people and places found in the items are parts of My items; the
  // work-through, the Calendar and Reminders are parts of Today.
  if (r.page === "item" || r.page === "people" || r.page === "person") return "items";
  if (r.page === "work" || r.page === "calendar" || r.page === "reminders") return "today";
  return r.page;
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
