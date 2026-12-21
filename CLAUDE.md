# Pulse folder: quick status session

When the owner asks "is all okay?" (or "status", "all good?", "kya sab theek hai", anything like it):
1. Run exactly one command: `.venv/bin/python collect.py --status --push --force` in this folder.
2. Reply with only the lines it printed after "built ..." / "pushed" (today per page, the next 2 days, problems, usage).
   No extra checks, no other files, no browser. If something says "needs your OK" or "NOT POSTED", add one short line on what to do.

Rules: never read or print `.secret`; only the collector pushes, and it pushes only the encrypted `data.enc.json`.
Name posts by date and time, not "Day N".
