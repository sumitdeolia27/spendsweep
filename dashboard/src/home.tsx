import { useAnswer, type Chart, type Overview } from "./api";
import { Link } from "./router";
import { FailedChecks, Icon, many, ProblemList, ScanButton, useFilter, Waiting } from "./ui";

export function Home() {
  const { data, error } = useAnswer<Overview | { scan: null }>("overview");
  if (!data) return <Waiting error={error} />;
  return data.scan ? <LastScan data={data} /> : <NoScan />;
}

export function NoScan() {
  return (
    <div className="middle">
      <span className="art">
        <Icon name="calendar" />
        <span>
          <Icon name="progress" />
        </span>
      </span>
      <h1>No scan yet</h1>
      <p>Run a scan to find problems and see how much you can save. It only reads from AWS.</p>
      <ScanButton>Run scan</ScanButton>
    </div>
  );
}

function Headline({ data: { scan, total, problems } }: { data: Overview }) {
  if (problems.length) {
    return (
      <h1>
        {many(problems.length, "problem")} {problems.length === 1 ? "wastes" : "waste"}{" "}
        {total.up_to && "up to "}
        <span className="keep">${total.usd}</span> a month
      </h1>
    );
  }
  // A check that failed must never look clean.
  if (scan.failed.length) return <h1>No problems found, but not every check ran</h1>;
  return <h1>No waste found</h1>;
}

function Ring({ share }: { share: string }) {
  const circle = { cx: 60, cy: 60, r: 53 };
  return (
    <div className="ring">
      <svg viewBox="0 0 120 120" aria-hidden="true">
        <circle {...circle} className="rail" />
        {share !== "0" && (
          <circle
            {...circle}
            pathLength="100"
            strokeDasharray={`${share} 100`}
            transform="rotate(-90 60 60)"
          />
        )}
      </svg>
      <p>
        <strong>{Math.round(Number(share))}%</strong> of the waste can be fixed from here
      </p>
    </div>
  );
}

function Trend({ chart: { points, scale, days } }: { chart: Chart }) {
  const line = points.map(({ x, y }) => `${x} ${y}`);
  const name = `From $${points[0]?.usd} to $${points.at(-1)?.usd} a month over ${points.length} scans`;
  return (
    <svg viewBox="-52 -30 494 212" role="img" aria-label={name}>
      <defs>
        <linearGradient id="under" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0" stopColor="#2563ff" stopOpacity=".28" />
          <stop offset="1" stopColor="#2563ff" stopOpacity=".03" />
        </linearGradient>
      </defs>
      {scale.map((usd, i) => (
        <g key={i}>
          <path className="grid" d={`M0 ${i * 75}H420`} />
          <text className="scale" x="-14" y={i * 75 + 4}>
            ${usd}
          </text>
        </g>
      ))}
      <path className="under" d={`M0 150L${line.join("L")}V150z`} />
      <polyline points={line.join(",")} />
      {days.map(({ x, day }) => (
        <text key={x} className="day" x={x} y="174">
          {day}
        </text>
      ))}
      {points.map(({ x, y, when, usd }, i) => {
        const tip = Math.min(Math.max(x, 36), 402); // keeps the label inside the drawing
        return (
          <g key={x} className={i === points.length - 1 ? "point now" : "point"}>
            <title>{`${when}: $${usd}`}</title>
            <circle className="reach" cx={x} cy={y} r="17" />
            <circle cx={x} cy={y} r="4.500" />
            <g className="tip">
              <rect x={tip - 36} y={y - 36} width="72" height="25" rx="7" />
              <text x={tip} y={y - 19}>
                ${usd}
              </text>
            </g>
          </g>
        );
      })}
    </svg>
  );
}

function LastScan({ data }: { data: Overview }) {
  const { scan, total, chart, problems, unknown } = data;
  const { buttons, left } = useFilter(problems);
  const more = unknown.length - 2;
  return (
    <>
      <title>SpendSweep</title>
      <div className="bar-top">
        <span className="account" title="The last four digits of the AWS account">
          **** {scan.account}
        </span>
        <span>Scan: {scan.when}</span>
        <ScanButton>Scan again</ScanButton>
      </div>
      <div className="hero">
        <div>
          <Headline data={data} />
          {data.fixed > 0 && (
            <p className="good">
              {data.fixed} fixed since this scan. Scan again to see the new total.
            </p>
          )}
          {buttons}
        </div>
        {!total.zero && <Ring share={data.fixable_share} />}
      </div>

      <FailedChecks failed={scan.failed} />

      <div className="facts">
        <section className="card trend">
          <h2>Monthly waste trend</h2>
          {chart ? (
            <Trend chart={chart} />
          ) : (
            <p className="quiet">
              The trend starts with the second scan that can be compared with this one.
            </p>
          )}
        </section>
        <section className="card">
          <span className="badge slate">
            <Icon name="check" />
          </span>
          <p>
            <strong>
              {scan.checks - scan.failed.length} of {scan.checks}
            </strong>{" "}
            checks ran
          </p>
        </section>
        <section className="card">
          <span className="badge green">
            <Icon name="money" />
          </span>
          <p>
            {total.up_to && "up to "}
            <strong>${total.year}</strong> a year, if nothing changes
          </p>
        </section>
        <section className="card wide tinted">
          <span className="badge blue">
            <Icon name="question" />
          </span>
          <p>
            <strong>{unknown.length}</strong> could not be judged
            {unknown.length > 0 && ": "}
            {unknown
              .slice(0, 2)
              .map(({ short, why }) => `${short} (${why})`)
              .join(", ")}{" "}
            {more > 0 && <Link href="/problems#unknown">and {more} more</Link>}
          </p>
        </section>
      </div>

      {problems.length > 0 && (
        <>
          <h2>Problem list</h2>
          <ProblemList rows={left} regions={scan.regions.length} />
        </>
      )}
      <footer>
        <p>
          <Icon name="about" />
          <span>
            {data.overlap && "Some problems share a disk. The total counts each disk once. "}
            {total.unpriced > 0 && `${total.unpriced} with an unknown price, not in the total. `}
            {scan.lab && "Waiting times are shortened for the lab. "}
            {[`Prices: ${scan.price_source}.`, ...scan.notes].join(" ")}
          </span>
        </p>
        <p>
          <Icon name="globe" />
          <span>Region: {scan.regions.join(", ")}</span>
        </p>
      </footer>
    </>
  );
}
