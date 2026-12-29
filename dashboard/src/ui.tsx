// The parts that several pages use.
import { useState, type ReactNode } from "react";
import { asRefusal, send, type Failed, type Finding, type Refusal, type Row } from "./api";
import { go, Link } from "./router";

const dot = (cx: number, cy: number, r: number) => <circle cx={cx} cy={cy} r={r} />;

const SHAPES = {
  home: <path d="M4 11l8-7 8 7v9h-5v-6H9v6H4z" />,
  problems: <path d="M12 4L3 20h18zM12 10v4M12 17v.1" />,
  fixes: (
    <path d="M20 7a5 5 0 0 1-6.500 5.500L7 19a2 2 0 0 1-3-3l6.500-6.500A5 5 0 0 1 16 4l-2.500 3 3 3z" />
  ),
  progress: <path d="M20 12a8 8 0 1 1-8-8M12 8v4l3 2" />,
  settings: (
    <>
      <path d="M4 7h9M17 7h3M4 17h3M11 17h9" />
      {dot(15, 7, 2)}
      {dot(9, 17, 2)}
    </>
  ),
  about: (
    <>
      {dot(12, 12, 8.5)}
      <path d="M12 11v5M12 8v.1" />
    </>
  ),
  back: <path d="M20 12H4M10 6l-6 6 6 6" />,
  grid: <path d="M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z" />,
  check: <path d="M5 12.500l4.500 4.500L19 7.500" />,
  money: (
    <path d="M12 3v18M16.500 7.500C15 5.500 8 5 8 8.700c0 4 8.500 2.300 8.500 6.500 0 3.800-7.500 3.300-9 .8" />
  ),
  question: <path d="M9 9a3 3 0 1 1 4.500 2.600c-1 .6-1.500 1.200-1.500 2.400M12 17.500v.1" />,
  globe: (
    <>
      {dot(12, 12, 8.5)}
      <path d="M3.500 12h17M12 3.500c5 5 5 12 0 17M12 3.500c-5 5-5 12 0 17" />
    </>
  ),
  search: (
    <>
      {dot(11, 11, 6)}
      <path d="M15.500 15.500L20 20" />
    </>
  ),
  play: <path d="M8 5l11 7-11 7z" />,
  undo: <path d="M5 5v5h5M5.500 10A7.500 7.500 0 1 1 5 14" />,
  calendar: <path d="M4 6h16v14H4zM4 10h16M8 3v4M16 3v4" />,
  file: <path d="M6 3h8l4 4v14H6zM9 12h6M9 16h6" />,
  disk: <path d="M4 14l2.500-9h11L20 14v5H4zM4 14h16M7.500 16.500h.1" />,
  snapshot: (
    <>
      <path d="M4 7h4l1.500-2h5L16 7h4v12H4z" />
      {dot(12, 13, 3.5)}
    </>
  ),
  server: <path d="M4 5h16v6H4zM4 13h16v6H4zM7.500 8h.1M7.500 16h.1" />,
  network: <path d="M9 4h6v5H9zM3 15h6v5H3zM15 15h6v5h-6zM12 9v3M6 15v-3h12v3" />,
};
export type IconName = keyof typeof SHAPES;

export function Icon({ name }: { name: IconName }) {
  return (
    <svg className="icon" viewBox="0 0 24 24" aria-hidden="true">
      {SHAPES[name]}
    </svg>
  );
}

export function iconOf(finding: Finding): IconName {
  if (finding.rule === "EBS-003") return "snapshot";
  if (finding.rule.startsWith("EBS")) return "disk";
  return finding.rule.startsWith("EC2") ? "server" : "network";
}

export const linkTo = ({ rule, region, id }: Finding) =>
  `/problem?${new URLSearchParams({ rule, region, id })}`;

export const many = (count: number, unit: string) => `${count} ${unit}${count === 1 ? "" : "s"}`;

/** One line of a list of facts. */
export function Fact({ icon, name, children }: { icon?: IconName; name: string; children: ReactNode }) {
  return (
    <div>
      <dt>
        {icon && <Icon name={icon} />}
        {name}
      </dt>
      <dd>{children}</dd>
    </div>
  );
}

export function Message({ title, text }: { title: string; text: string }) {
  return (
    <div className="middle" role="alert">
      <title>{title}</title>
      <span className="wheel refused">
        <svg viewBox="0 0 96 96" aria-hidden="true">{dot(48, 48, 42)}</svg>
        <Icon name="problems" />
      </span>
      <h1>{title}</h1>
      <p>{text}</p>
      <Link className="button" href="/problems">
        All problems
      </Link>
    </div>
  );
}

/** What a page shows while it has no answer: nothing yet, or what went wrong. */
export function Waiting({ error }: { error?: Refusal }) {
  return error ? <Message title={error.title} text={error.message} /> : <div aria-busy="true" />;
}

/** Sends one request at a time, so that a second click does nothing. */
export function useSend<T>(path: string, done: (answer: T) => void) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Refusal>();
  const run = async (fields?: Record<string, string>) => {
    if (busy) return;
    setBusy(true);
    try {
      done(await send<T>(path, fields));
    } catch (problem) {
      setError(asRefusal(problem));
    } finally {
      setBusy(false);
    }
  };
  return { busy, error, run };
}

export function ScanButton({ children }: { children: ReactNode }) {
  const { busy, error, run } = useSend("scan", () => go("/fix/progress"));
  return (
    <>
      {error && <span role="alert">{error.message}</span>}
      <button type="button" disabled={busy} onClick={() => run()}>
        <Icon name="play" />
        {children}
      </button>
    </>
  );
}

export function FailedChecks({ failed }: { failed: Failed[] }) {
  if (!failed.length) return null;
  return (
    <div className="alert">
      <Icon name="problems" />
      <p>
        <strong>{many(failed.length, "check")} failed, so there may be more waste.</strong>
        {failed.map((check) => (
          <span key={check.rule + check.region}>
            {check.rule} in {check.region}: {check.error}
          </span>
        ))}
      </p>
    </div>
  );
}

const FILTERS = [
  { key: "all", icon: "grid", name: "All problems" },
  { key: "fix", icon: "fixes", name: "Can be fixed here" },
  { key: "report", icon: "about", name: "Report only" },
] as const;
type Filter = (typeof FILTERS)[number]["key"];

/** The filter buttons, and the rows that they leave. */
export function useFilter(rows: Row[]) {
  const [shown, setShown] = useState<Filter>("all");
  const fixable = rows.filter((row) => row.can_fix).length;
  const buttons = fixable > 0 && fixable < rows.length && (
    <fieldset className="filters">
      <legend className="hide">Show</legend>
      {FILTERS.map(({ key, icon, name }) => (
        <label key={key}>
          <input
            type="radio"
            name="show"
            checked={shown === key}
            onChange={() => setShown(key)}
          />
          <Icon name={icon} />
          {name}
        </label>
      ))}
    </fieldset>
  );
  const left = rows.filter((row) => shown === "all" || row.can_fix === (shown === "fix"));
  return { buttons, left };
}

function Amount({ finding }: { finding: Finding }) {
  if (finding.usd === null) return "unknown";
  return (
    <>
      {finding.up_to && "up to "}
      <strong>${finding.usd}</strong> / mo
    </>
  );
}

function State({ row }: { row: Row }) {
  if (row.fixed) return <span className="pill done">Fixed</span>;
  if (!row.can_fix) return <span className="pill plain">Report only</span>;
  return (
    <Link className="pill" href={linkTo(row)}>
      Fix available
    </Link>
  );
}

export function ProblemList({ rows, regions, full }: { rows: Row[]; regions: number; full?: boolean }) {
  return (
    <table className="list">
      <thead className={full ? undefined : "hide"}>
        <tr>
          <th>Problem</th>
          <th>Share</th>
          <th className="num">USD a month</th>
          {full && <th>First seen</th>}
          <th>Fix</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((row) => {
          const share = Number(row.share); // only the length of the bar
          const level = share >= 50 ? "high" : share >= 15 ? "medium" : "low";
          return (
            <tr key={linkTo(row)} className={row.fixed ? `${level} fixed` : level}>
              <td className="what">
                <div className="name">
                  <span className="mark">
                    <Icon name={iconOf(row)} />
                  </span>
                  <div>
                    <Link href={linkTo(row)}>{row.title}</Link>
                    <span className="id">
                      {row.short}
                      {regions > 1 && `, ${row.region}`}
                      {row.confidence === "low" && ", not certain"}
                    </span>
                  </div>
                </div>
              </td>
              <td className="share">
                <svg className="bar" aria-hidden="true">
                  <rect width="100%" height="100%" rx="4" className="rail" />
                  <rect width={`${row.share}%`} height="100%" rx="4" />
                </svg>
              </td>
              <td className="num">
                <Amount finding={row} />
              </td>
              {full && <td className="seen">{row.first_seen}</td>}
              <td className="fix">
                <State row={row} />
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}
