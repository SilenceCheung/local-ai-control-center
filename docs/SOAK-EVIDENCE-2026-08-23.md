# Serial soak evidence — skipped

Date: 2026-08-23 (re-checked same day after v0.5 gap-close)

Runtime was not running (18080 not listening; 8080 not listening).
`scripts/soak_agent_serial.py` printed `skipped: runtime down` and did not Start or Stop 27B.

Re-run after the user starts the official DFlash2 recipe:

```bash
.venv/bin/python scripts/soak_agent_serial.py
```

Success criteria: 20 serial tool turns, zero 429, `/gateway/stats` `active=0 / waiting=0` between turns.
