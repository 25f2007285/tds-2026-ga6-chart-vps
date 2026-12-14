# TDS 2026 Sep GA6 — Q2: The chart without a CSV

Extracts exact revenue values from the GA6 interactive night chart and publishes
them as `report.json` in the required format:

```json
{ "assignment": "YOUR-ID", "values": { "D01": 12345, "D02": 67890 } }
```

## Files

- `report.json` — `assignment` (the ID shown on the chart) and `values`
  (date codes mapped to whole-dollar integers).
- `extract.txt` — reproducible extraction script / agent instructions.
- `watch.py` — always-on watcher: polls `/night-chart-status` every 30 s and,
  when the window opens, extracts, publishes and submits until full marks.
- `extract.py` — headless-Chromium extractor for the interactive chart.
- `.github/workflows/watch.yml` — runs the watcher on GitHub Actions in
  ~6-hour jobs that queue their successor, so it is continuous without a
  personal machine being online.

## How it runs

The workflow needs two repository secrets: `GA6_EMAIL` and `GA6_QUIZSIGN`
(the signed URL parameters from the exam page). It polls, and on an open window
opens the chart page in headless Chromium, writes `report.json`, commits it with
`README.md` and `extract.txt`, and submits the commit permalink to
`/night-chart-submit`. Your best score in the window counts.

## Notes

No sign-in links, tokens, or student emails are stored in this repository.
