const MINUTE = 60_000;
const RETRY = 5 * MINUTE;
const POLL = 2 * MINUTE;

async function github(env, path, body) {
  if (!env.PATCH_CHECK_TOKEN) throw new Error("Missing PATCH_CHECK_TOKEN");
  const response = await fetch(`https://api.github.com/repos/${env.GITHUB_REPO}/actions/${path}`, {
    method: body ? "POST" : "GET",
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${env.PATCH_CHECK_TOKEN}`,
      "Content-Type": "application/json",
      "User-Agent": "stellasora-patch-scheduler",
      // This API version returns workflow_run_id on dispatch.
      "X-GitHub-Api-Version": "2026-03-10",
    },
    body: JSON.stringify(body),
    redirect: "manual",
    signal: AbortSignal.timeout(15_000),
  });
  // A deleted run must not leave the alarm polling the same ID forever.
  if (!body && response.status === 404) return { status: "completed", conclusion: "missing" };
  if (!response.ok) throw new Error(`GitHub ${path} returned HTTP ${response.status}`);
  return response.json();
}

export class PatchCheckScheduler {
  constructor(ctx, env) {
    this.storage = ctx.storage;
    this.env = env;
  }

  // Internal binding only. A cron tick must never reset a healthy alarm.
  async fetch() {
    if ((await this.storage.getAlarm()) === null) {
      const next = await this.storage.get("next");
      await this.storage.setAlarm(next?.at ?? Date.now());
    }
    return new Response(null, { status: 204 });
  }

  async schedule(at, runId) {
    await this.storage.put("next", { at, runId });
    await this.storage.setAlarm(at);
  }

  async alarm() {
    const { at, runId } = (await this.storage.get("next")) ?? {};
    // Alarm delivery is at least once. Ignore an old delivery after rescheduling.
    if (at > Date.now()) {
      await this.storage.setAlarm(at);
      return;
    }

    // Persist a retry before network I/O, including when the Worker is restarted.
    await this.schedule(Date.now() + RETRY, runId);
    try {
      if (!runId) {
        const result = await github(this.env, "workflows/check-patch-updates.yml/dispatches", {
          ref: "master",
        });
        const id = result.workflow_run_id;
        if (!Number.isSafeInteger(id) || id <= 0) throw new Error("Missing GitHub workflow run ID");
        await this.schedule(Date.now() + POLL, id);
        console.log(`Dispatched patch check #${id}`);
        return;
      }

      const run = await github(this.env, `runs/${runId}`);
      if (run.status !== "completed") {
        await this.schedule(Date.now() + POLL, runId);
      } else if (run.conclusion !== "success") {
        await this.schedule(Date.now() + RETRY);
        console.error(`Patch check #${runId} ended with ${run.conclusion}, retrying in 5 minutes`);
      } else {
        // Leave at least 25 minutes for runner queues and retries.
        const minutes = 61 + Math.floor(Math.random() * 35);
        const next = Date.now() + minutes * MINUTE;
        await this.schedule(next);
        console.log(`Patch check #${runId} succeeded, next check at ${new Date(next).toISOString()}`);
      }
    } catch (error) {
      console.error("Patch check scheduler will retry in 5 minutes", error.message);
    }
  }
}
