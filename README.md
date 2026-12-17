# Pulse

Phone dashboard (home-screen web app) for my Claude scheduled tasks and projects: what runs when, whether it ran, what got posted, what is pending, stats, usage limits and problems.

- `collect.py` runs on the Mac (every 10 min via launchd), reads the Claude app's scheduler records and the project files, and writes `data.enc.json`.
- The data is encrypted (AES-GCM, PBKDF2 passphrase). The passphrase lives only in `.secret` on the Mac (not in git) and on the phone after first unlock.
- Add a project tab: write a `tab_<name>()` in `collect.py` and add it to `TABS`.
