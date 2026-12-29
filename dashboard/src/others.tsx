// The smaller pages: earlier fixes, the running job, settings and about.
import { useAnswer, type Job, type PastFix, type Settings } from "./api";
import { Link } from "./router";
import { Fact, Icon, many, Waiting, type IconName } from "./ui";

const PILL: Partial<Record<PastFix["status"], string>> = { Fixed: "done", Undone: "plain" };

export function Fixes() {
  const { data, error } = useAnswer<PastFix[]>("fixes");
  if (!data) return <Waiting error={error} />;
  return (
    <>
      <title>Fixes</title>
      <h1>Fixes</h1>
      {data.length ? (
        <ul className="history">
          {data.map((fix) => (
            <li key={fix.action}>
              <span className={`pill ${PILL[fix.status] ?? "wrong"}`}>{fix.status}</span>
              <div>
                <strong>{fix.name}</strong>
                <span className="id">
                  {fix.id}, {fix.region}, {fix.when}
                </span>
                {fix.status === "Fixed" ? (
                  <span>
                    Undo: <code>spendsweep undo {fix.action} --apply</code>
                  </span>
                ) : (
                  fix.reason && <span>{fix.reason}</span>
                )}
              </div>
            </li>
          ))}
        </ul>
      ) : (
        <>
          <p>No fixes yet. Open a problem that says “Fix available” to start one.</p>
          <Link className="button" href="/problems">
            All problems
          </Link>
        </>
      )}
    </>
  );
}

type State = Job["state"] | "none";

function titleOf(state: State, scanning: boolean): string {
  switch (state) {
    case "none":
      return "Nothing is running";
    case "running":
      return scanning ? "Scan running…" : "Fix running…";
    case "done":
      return scanning ? "Scan finished" : "Fixed and checked";
    case "refused":
      return "Refused";
    case "failed":
      return "Not finished";
  }
}

export function Progress() {
  const { data: job, error } = useAnswer<Job | null>("progress", (now) => now?.state === "running");
  if (job === undefined) return <Waiting error={error} />;
  const scanning = job?.kind === "scan";
  const state = job?.state ?? "none";
  const title = titleOf(state, scanning);
  const icons: Record<State, IconName> = {
    none: "progress",
    running: scanning ? "search" : "fixes",
    done: "check",
    refused: "problems",
    failed: "problems",
  };
  const circle = { cx: 48, cy: 48, r: 42 };
  return (
    <div className="middle" role="status">
      <title>{title}</title>
      <span className={`wheel ${state}`}>
        <svg viewBox="0 0 96 96" aria-hidden="true">
          <circle {...circle} className="rail" />
          {job && <circle {...circle} pathLength="100" />}
        </svg>
        <Icon name={icons[state]} />
      </span>
      <h1>{title}</h1>
      {!job && <p>A fix or a scan that you start here shows up on this page.</p>}
      {job?.resource_id && (
        <p>
          {job.title} (ID: {job.resource_id})
        </p>
      )}
      {state === "running" && (
        <div className="moving" aria-hidden="true">
          <i />
        </div>
      )}
      {job && job.lines.length > 0 && (
        <ol className="steps">
          {job.lines.map((line, i) => (
            <li key={i}>{line}</li>
          ))}
        </ol>
      )}
      {job && <Outcome job={job} />}
    </div>
  );
}

function Outcome({ job }: { job: Job }) {
  if (job.state === "running") {
    return (
      <p className="tinted note">
        <Icon name="about" />
        {job.kind === "scan" ? (
          <span>This only reads from AWS. It may take a minute.</span>
        ) : (
          <span>
            A backup of a big disk can take a long time. You can close this page, but keep{" "}
            <code>spendsweep serve</code> running.
          </span>
        )}
      </p>
    );
  }
  if (job.state !== "done") {
    return (
      <p className="alert">
        <Icon name="problems" />
        <span>{job.result}</span>
      </p>
    );
  }
  if (job.kind === "scan") {
    return (
      <Link className="button" href="/">
        See the result
      </Link>
    );
  }
  return (
    <p className="tinted note">
      <Icon name="undo" />
      <span>
        AWS shows the change. To undo it, run this in the terminal:{" "}
        <code>spendsweep undo {job.action_id} --apply</code>
      </span>
    </p>
  );
}

export function SettingsPage() {
  const { data, error } = useAnswer<Settings>("settings");
  if (!data) return <Waiting error={error} />;
  const { thresholds: t, fix } = data;
  return (
    <>
      <title>Settings</title>
      <h1>Settings</h1>
      <p>
        These come from your settings file. Change them there, then start the dashboard again.
      </p>
      <div className="two">
        <section>
          <h2>When something counts as waste</h2>
          <dl>
            <Fact name="Disk without a server">{many(t.unattached_days, "day")}</Fact>
            <Fact name="Stopped server">{many(t.stopped_days, "day")}</Fact>
            <Fact name="Leftover snapshot">{many(t.snapshot_days, "day")}</Fact>
            <Fact name="Idle server, watched for">{many(t.idle_hours, "hour")}</Fact>
            <Fact name="Idle server, CPU below">{t.idle_cpu_percent}%</Fact>
            <Fact name="Idle server, network below">{t.idle_network_mb_per_day} MB a day</Fact>
            <Fact name="NAT gateway without traffic">{many(t.nat_hours, "hour")}</Fact>
            <Fact name="Empty load balancer">{many(t.lb_days, "day")}</Fact>
          </dl>
        </section>
        <section>
          <h2>Limits for fixes</h2>
          <dl>
            <Fact name="Fixes a day, at most">{fix.max_fixes_per_day}</Fact>
            <Fact name="A scan is too old after">{many(fix.max_scan_age_hours, "hour")}</Fact>
            <Fact name="Backups are kept for">{many(fix.keep_backups_days, "day")}</Fact>
          </dl>
          <h2>Where it looks</h2>
          <dl>
            <Fact name="Regions">{data.regions.join(", ")}</Fact>
            <Fact name="Lab mode">{data.lab ? "yes" : "no"}</Fact>
          </dl>
        </section>
      </div>
    </>
  );
}

export function About() {
  const { data, error } = useAnswer<Settings>("settings");
  if (!data) return <Waiting error={error} />;
  return (
    <>
      <title>About</title>
      <h1>About SpendSweep</h1>
      <p>
        SpendSweep finds AWS resources that cost money and do nothing, prices them, and fixes them
        only after you approve.
      </p>
      <dl className="narrow">
        <Fact name="Version">{data.version}</Fact>
        <Fact name="Who can open this page">Only this computer</Fact>
        <Fact name="Scans">Only read from AWS</Fact>
      </dl>
    </>
  );
}
