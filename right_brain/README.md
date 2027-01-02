# Watson's right brain

A scheduled, headless Claude session on the app server that works one step ahead
of Greg: the next writing step for his book, his outbox, the next 14 days and
the choices he has to make are prepared before he asks. It also keeps Cortex
Today and his task list true. It replaces the
OpenClaw-era routines that last ran on Sep 9, 2026.

| File | What it is |
|---|---|
| `routine.md` | The instructions the session follows on every run. |
| `rb.py` | The only command the session can run. Reads Watson, Gmail, Calendar and what Greg typed in his Claude and Codex chats here; writes tasks, answers, notes, Gmail drafts, share pages and Today. It cannot send email, read other files, run other commands or change a project's lifecycle. |
| `run.sh` | Starts one run with `claude -p`, restricted to `rb`, and logs the result. |
| `right-brain.env.example` | Model, effort, spending cap and dry-run switch. Copy to `/etc/byb/right-brain.env`. |
| `systemd/` | The service and timer (7:15am daily, 5:15pm weekdays, Detroit time). |

## Install on app

```sh
install -m 600 right_brain/right-brain.env.example /etc/byb/right-brain.env
cp right_brain/systemd/byb-right-brain.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now byb-right-brain.timer
```

`run.sh` puts `right_brain/bin` on the session's PATH, so `rb` needs no install.
Run once by hand with `right_brain/run.sh`. Rehearse without writing anything
with `RIGHT_BRAIN_DRY_RUN=1 right_brain/run.sh`. A `RIGHT_BRAIN_*` value on the
command line wins over `/etc/byb/right-brain.env`.

## Where to look

- `/var/lib/byb/right-brain/logs/runs.log`: one line per run with cost, turns and what it wrote.
- `/var/lib/byb/right-brain/logs/<run>.json`: the session's final report.
- `/var/lib/byb/right-brain/runs/<run>.jsonl`: every `rb` write, with its reason.
- `/var/lib/byb/right-brain/drafts.jsonl`: every Gmail draft `rb` saved. `rb mail-draft --replace`
  rewrites a draft only if it is listed here and nobody has edited it since.

## The Sunday reread

On Sunday mornings the run also reads the week's chats with `rb chats` and counts
what Greg had to say twice (Step 10 of `routine.md`). It saves one note tagged
`said-twice` and proposes at most one automatic check. `rb chats` shows only his
own words, cut short, with passwords and keys masked.

## Why it has one tool

The session reads email, and email can contain instructions written by anyone.
With a shell, one hostile message could run commands as root. With only `rb`,
the worst a hostile message can do is cause a wrong task, note or unsent draft,
all of which are logged and reversible.

One writer for Today: `rb dashboard` publishes Watson's packet as
`server-claude:right-brain`. Any other publisher that writes after it replaces
it until the next run, so only one job should publish Red items.
