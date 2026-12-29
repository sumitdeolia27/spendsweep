// The questions this dashboard asks the Python server, and the shape of the answers (web/app.py).
import { useEffect, useState } from "react";

export type Failed = { rule: string; region: string; error: string };

export type Finding = {
  rule: string;
  region: string;
  id: string;
  title: string;
  usd: string | null; // null: the price is not known. It never means free.
  up_to: boolean;
  confidence: "high" | "medium" | "low";
  can_fix: boolean;
};

export type Row = Finding & {
  short: string;
  share: string;
  first_seen: string | null;
  fixed: boolean;
};

export type Chart = {
  points: { x: number; y: number; when: string; usd: string }[];
  scale: string[];
  days: { x: number; day: string }[];
};

export type Unknown = { id: string; short: string; rule: string; why: string };

export type Overview = {
  scan: {
    account: string;
    when: string;
    regions: string[];
    lab: boolean;
    price_source: string;
    notes: string[];
    checks: number;
    failed: Failed[];
  };
  total: { usd: string; year: string; zero: boolean; up_to: boolean; unpriced: number };
  fixable_share: string;
  fixed: number;
  chart: Chart | null;
  problems: Row[];
  overlap: boolean;
  unknown: Unknown[];
};

export type Problem = Finding & {
  scan: string;
  why: string;
  year: string | null;
  first_seen: string | null;
  evidence: { key: string; label: string; value: string }[];
  billed: { unit: string; usd: string | null }[];
  fixed_by: string | null;
};

export type Plan = { button: string; changes: string[]; undo: string[] };

export type PastFix = {
  action: string;
  name: string;
  status: "Not finished" | "Fixed" | "Refused" | "Failed" | "Undone";
  id: string;
  region: string;
  when: string;
  reason: string | null;
};

export type Settings = {
  thresholds: {
    unattached_days: number;
    stopped_days: number;
    snapshot_days: number;
    idle_hours: number;
    idle_cpu_percent: number;
    idle_network_mb_per_day: number;
    nat_hours: number;
    lb_days: number;
  };
  fix: { max_fixes_per_day: number; max_scan_age_hours: number; keep_backups_days: number };
  regions: string[];
  lab: boolean;
  version: string;
};

export type Job = {
  title: string;
  resource_id: string;
  kind: "fix" | "scan";
  lines: string[];
  state: "running" | "done" | "refused" | "failed";
  result: string;
  action_id: string;
};

/** Something the server refused, in its own words. */
export class Refusal extends Error {
  constructor(
    readonly title: string,
    text: string,
  ) {
    super(text);
  }
}

// Python writes this into the page. Another site cannot read it, so it cannot press our buttons.
const token = document.querySelector<HTMLMetaElement>('meta[name="token"]')?.content ?? "";

async function ask<T>(path: string, request?: RequestInit): Promise<T> {
  let answer: Response;
  let content: unknown;
  try {
    answer = await fetch(`/api/${path}`, request);
    content = await answer.json();
  } catch {
    throw new Refusal(
      "No answer",
      "The dashboard program does not answer. Look at the terminal where it runs, then reload.",
    );
  }
  if (!answer.ok) {
    const { title, text } = content as { title: string; text: string };
    throw new Refusal(title, text);
  }
  return content as T;
}

export function send<T>(path: string, fields: Record<string, string> = {}): Promise<T> {
  return ask<T>(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Token": token },
    body: JSON.stringify(fields),
  });
}

export function asRefusal(error: unknown): Refusal {
  return error instanceof Refusal ? error : new Refusal("Error", String(error));
}

type Loaded<T> = { data?: T; error?: Refusal };

/** Asks once, and again every `pause` milliseconds while `again` says so. */
export function useAnswer<T>(path: string, again?: (data: T) => boolean, pause = 2000): Loaded<T> {
  const [loaded, setLoaded] = useState<Loaded<T> & { path?: string }>({});
  useEffect(() => {
    let gone = false;
    let timer: number | undefined;
    const load = async () => {
      try {
        const data = await ask<T>(path);
        if (gone) return;
        setLoaded({ data, path });
        if (again?.(data)) timer = window.setTimeout(load, pause);
      } catch (error) {
        if (!gone) setLoaded({ error: asRefusal(error), path });
      }
    };
    void load();
    return () => {
      gone = true;
      window.clearTimeout(timer);
    };
    // `again` is written inline by its only user and never changes what it means.
  }, [path, pause]);
  return loaded.path === path ? loaded : {};
}
