import { useEffect, useState, type FormEvent } from "react";
import { useAnswer, type Overview, type Plan, type Problem } from "./api";
import { NoScan } from "./home";
import { go, Link, useAddress } from "./router";
import {
  Fact,
  FailedChecks,
  Icon,
  iconOf,
  Message,
  ProblemList,
  useFilter,
  useSend,
  Waiting,
  type IconName,
} from "./ui";

export function Problems() {
  const { data, error } = useAnswer<Overview | { scan: null }>("overview");
  if (!data) return <Waiting error={error} />;
  return data.scan ? <AllProblems data={data} /> : <NoScan />;
}

function AllProblems({ data: { scan, problems, unknown } }: { data: Overview }) {
  const { buttons, left } = useFilter(problems);
  const { hash } = useAddress();
  useEffect(() => {
    if (hash === "#unknown") document.getElementById("unknown")?.scrollIntoView();
  }, [hash]);
  return (
    <>
      <title>Problems</title>
      <h1>Problems</h1>
      <FailedChecks failed={scan.failed} />
      {problems.length > 0 ? (
        <>
          {buttons}
          <ProblemList rows={left} regions={scan.regions.length} full />
        </>
      ) : (
        !scan.failed.length && <p>No waste found in the last scan.</p>
      )}
      {unknown.length > 0 && (
        <>
          <h2 id="unknown">Could not be judged</h2>
          <table>
            <thead>
              <tr>
                <th>Resource</th>
                <th>Check</th>
                <th>Why</th>
              </tr>
            </thead>
            <tbody>
              {unknown.map(({ id, rule, why }) => (
                <tr key={rule + id}>
                  <td>{id}</td>
                  <td>{rule}</td>
                  <td>{why}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </>
  );
}

export function ProblemPage() {
  const { search } = useAddress();
  const { data, error } = useAnswer<Problem>(`problem${search}`);
  // The key: another problem starts without the plan of the last one.
  return data ? <OneProblem key={search} problem={data} /> : <Waiting error={error} />;
}

function OneProblem({ problem }: { problem: Problem }) {
  const [plan, setPlan] = useState<Plan>();
  const check = useSend<Plan>("fix/check", (answer) => {
    setPlan(answer);
    window.scrollTo(0, 0);
  });
  const { scan, rule, id } = problem;
  if (check.error) return <Message title={check.error.title} text={check.error.message} />;
  if (plan) return <FixPlan problem={problem} plan={plan} back={() => setPlan(undefined)} />;
  return (
    <>
      <title>{problem.title}</title>
      <Link className="back" href="/problems">
        <Icon name="back" />
        Back
      </Link>
      <section className="head">
        <span className="tile red">
          <Icon name={iconOf(problem)} />
        </span>
        <div>
          <h1>{problem.title}</h1>
          <p className="id">ID: {id}</p>
        </div>
        <p className="price">
          {problem.usd === null ? (
            <strong>Unknown price</strong>
          ) : (
            <>
              <strong>
                {problem.up_to && "up to "}${problem.usd} / mo
              </strong>
              ≈ ${problem.year} / year
            </>
          )}
        </p>
        <p className="why">{problem.why}</p>
      </section>
      <div className="two">
        <Evidence problem={problem} />
        <Verdict problem={problem} />
      </div>
      {problem.can_fix && !problem.fixed_by && (
        <div className="action">
          <button type="button" disabled={check.busy} onClick={() => check.run({ scan, rule, id })}>
            <Icon name="search" />
            {check.busy ? "Checking…" : "Check this fix"}
          </button>
          <p className="quiet">See what will happen first. Nothing changes yet.</p>
        </div>
      )}
    </>
  );
}

function signOf(key: string): IconName {
  if (/^(target_)?(iops|throughput)$|^size_gb$/.test(key)) return "disk";
  if (/_(at|days|hours)$/.test(key)) return "calendar";
  return key === "public_ip" || key === "network_mb_per_day" ? "network" : "file";
}

function Evidence({ problem }: { problem: Problem }) {
  return (
    <section>
      <h2>Evidence</h2>
      <dl>
        <Fact icon="check" name="Check">
          {problem.rule}
        </Fact>
        <Fact icon="globe" name="Region">
          {problem.region}
        </Fact>
        {problem.first_seen && (
          <Fact icon="calendar" name="First seen">
            {problem.first_seen}
          </Fact>
        )}
        {problem.evidence.map(({ key, label, value }) => (
          <Fact key={key} icon={signOf(key)} name={label}>
            {value}
          </Fact>
        ))}
      </dl>
      {problem.billed.length > 1 && (
        <>
          <h2>What is billed</h2>
          <dl>
            {problem.billed.map(({ unit, usd }) => (
              <Fact key={unit} name={unit}>
                {usd === null ? "unknown price" : `$${usd}`}
              </Fact>
            ))}
          </dl>
        </>
      )}
    </section>
  );
}

function Verdict({ problem }: { problem: Problem }) {
  const { can_fix, fixed_by, confidence } = problem;
  return (
    <aside className="tinted verdict">
      <span className="art">
        <Icon name={iconOf(problem)} />
        <span>
          <Icon name={fixed_by ? "check" : can_fix ? "fixes" : "search"} />
        </span>
      </span>
      {fixed_by ? (
        <>
          <p>Fixed. To undo it, run this in the terminal:</p>
          <code>spendsweep undo {fixed_by} --apply</code>
        </>
      ) : can_fix ? (
        <p>This waste can be fixed from here.</p>
      ) : (
        <p>Report only. SpendSweep does not fix this problem, so decide in the AWS console.</p>
      )}
      {confidence !== "high" && !fixed_by && (
        <p className="quiet">
          SpendSweep has {confidence} confidence in this one. Check it yourself first.
        </p>
      )}
    </aside>
  );
}

function FixPlan({ problem, plan, back }: { problem: Problem; plan: Plan; back: () => void }) {
  const [typed, setTyped] = useState("");
  const { busy, error, run } = useSend("fix/apply", () => go("/fix/progress"));
  const { scan, rule, id } = problem;
  if (error) return <Message title={error.title} text={error.message} />;
  // The server compares the typed ID too. That guard is the one that counts.
  const submit = (event: FormEvent) => {
    event.preventDefault();
    void run({ scan, rule, id, typed });
  };
  return (
    <>
      <title>Check the fix</title>
      <button type="button" className="back" onClick={back}>
        <Icon name="back" />
        Back
      </button>
      <section className="head">
        <span className="tile blue">
          <Icon name="fixes" />
        </span>
        <div>
          <h1>{plan.button}</h1>
          <p className="id">ID: {id}</p>
        </div>
        <p className="why">
          Every safety check passed, and nothing has changed yet. The checks run again before the
          change.
        </p>
      </section>
      <div className="two">
        <section>
          <h2>What will change?</h2>
          <ul className="ticks">
            {plan.changes.map((line) => (
              <li key={line}>
                <Icon name="check" />
                {line}
              </li>
            ))}
          </ul>
        </section>
        {plan.undo.length > 0 && (
          <aside className="tinted undo">
            <Icon name="undo" />
            <div>
              <h2>How to undo?</h2>
              {plan.undo.map((line) => (
                <p key={line}>{line}</p>
              ))}
              <p>The command for it is shown after the fix.</p>
            </div>
          </aside>
        )}
      </div>
      <form className="confirm" onSubmit={submit}>
        <label htmlFor="typed">
          To confirm, type the full ID <code>{id}</code>
        </label>
        <input
          id="typed"
          value={typed}
          onChange={(event) => setTyped(event.target.value)}
          autoComplete="off"
          autoCapitalize="off"
          spellCheck={false}
          required
        />
        <button disabled={busy}>
          <Icon name="play" />
          Run fix
        </button>
      </form>
    </>
  );
}
