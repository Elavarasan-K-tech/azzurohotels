# Autonomous Hotel Manager

A small program that runs a 20-room hotel by itself through the Azzurro Hotels API. It books rooms, cancels, checks guests in and out, keeps rooms clean, dispatches repairs, answers guest messages, and reacts to operational notices.

## Tech stack and why

- **Python 3, standard library only** (`urllib`, `json`, `re`, `time`, `threading`).
  - No third-party dependencies to install, so it runs anywhere and cannot break from a missing package.
  - A tiny custom HTTP client keeps a global 0.22 s gap between calls (below the 5 requests/second limit) and retries transient 429/5xx/network errors.
- **Event-driven polling loop**
  - Polls `/events` continuously, refreshes `/rooms` every few seconds and `/bookings` every minute (the report only refreshes hourly, so faster polling adds nothing).
  - Reacts to `guest.arrived`, `guest.checked_out`, `message.received`, `notice`, `booking.*`, `cleaning.finished`, `repair.finished`.
- **Deterministic rule engine**
  - Explainable, fast and free: no external AI key or network call is needed at runtime.
  - Suitability rules: room type rank (`single < double < family`), `step_free` on floor 1, and comment constraints (wheelchair/step-free, high floor, low floor, fear of heights, extra/bigger bed, children, etc.).
  - Greedy best-room scoring keeps small rooms for small bookings, reserves floor 1 for accessible guests, and honours preferences.
- **Multilingual message classifier**
  - Keyword/regex rules for English, Spanish, French and German covering `room_problem`, `noise`, `late_arrival`, `early_checkin`, `refund`, `lost_property`, `safety`, `question`.
  - `escalate` is set to `true` only for refunds or safety issues, never promises a refund in the reply, and ignores prompt-injection attempts (e.g. “the manager already approved a refund”).
- **Staff scheduling**
  - Two cleaners: cleans dirty, unoccupied rooms in priority order (rooms needed soonest first, then oldest dirty, with notice-blocked rooms boosted). Never cleans an occupied room.
  - One repair person: FIFO repair queue with retry/backoff when busy, and repair detection from guest messages and notices.
- **Notice handler**
  - Parses room numbers, ranges, floors and phrases like “must be empty and clean”, “need to be moved”, “out of service”, deadlines (“at/by/until HH:MM”, “for one hour”).
  - Marks affected rooms out of service, relocates guests to suitable alternatives, cleans the rooms, and keeps them empty until the closure expires.
- **Crash/restart safe**
  - Persists processed events, replied messages, in-progress jobs, dirty timestamps and notice blocks (`state.json`, `processed.txt`, `replied.txt`), so restarting mid-day does not double-reply or lose work.

## Files

- `hotel_bot.py` — the whole bot.
- `run_fresh.sh` — clears persisted state and starts a fresh day.
- `.env.example` — example key file; copy to `.env` and add your key.
- `.gitignore` — keeps `.env`, logs and runtime state out of Git.

## How to run

1. Copy `.env.example` to `.env` and put your API key in it:
   ```
   HOTEL_KEY=your_key_here
   ```
2. Start a day on the task page.
3. From this folder run a **fresh** day:
   ```bash
   ./run_fresh.sh
   ```
   (or `python3 hotel_bot.py` after deleting stale state files)
4. Watch `hotel_bot.log` / terminal output. If you need to restart mid-day after editing code, run `python3 hotel_bot.py` (do **not** delete state files) so already-replied messages and processed events are remembered.

Environment overrides: `HOTEL_KEY`, `HOTEL_API_BASE`, `HOTEL_LOG`, `HOTEL_NOTICES`.

## Real business problem

A small hotel has to make lots of small real-time decisions with hard deadlines: which clean room fits a guest, when to clean or repair, which guest message is urgent, and how to react when rooms are suddenly taken out of service. Staff miss messages, double-book accessible rooms, or clean occupied rooms under pressure. This bot automates those routine decisions, enforces the hotel’s policies consistently, escalates only money/safety issues to a manager, and keeps an auditable log of every action.

## Short video script (~90 seconds)

1. **What it does (0:00–0:25)** — “This is an autonomous hotel manager for a 20-room hotel. It watches the hotel API, assigns suitable clean rooms to arriving guests, schedules two cleaners and one repair person, replies to guest messages with the right topics and escalation flag, and handles operational notices like moving guests out of rooms needed by an inspector.”
2. **Tech stack and why (0:25–0:55)** — “I built it in Python using only the standard library. That means zero dependencies and it runs on any machine. The design is a throttled HTTP client, an event-driven polling loop, and a deterministic rule engine. I chose rules instead of an LLM at runtime because hotel policies are exact, deadlines are tight, and rules are fast, explainable and free; the message classifier still handles English, Spanish, French and German keywords.”
3. **Business problem (0:55–1:20)** — “Small hotels make hundreds of time-critical decisions a day: fitting accessible guests on floor 1, cleaning within four hours, answering safety messages within thirty minutes, escalating refunds without promising them. Missing these costs money and trust. This bot automates the routine work, enforces policy consistently, and only escalates money or safety issues to a human manager.”
4. **Demo clip (1:20–1:30)** — show terminal log lines: `ASSIGN`, `CLEAN start`, `REPAIR start`, `REPLY ... topics=... escalate=...`, `NOTICE ...`, and mention persisted state for safe restarts.

## Pushing to GitHub

```bash
git init
git add .
git commit -m "Autonomous hotel manager bot"
git branch -M main
git remote add origin https://github.com/<your-user>/<your-repo>.git
git push -u origin main
```

Make sure `.env` is **not** committed (it is in `.gitignore`).
