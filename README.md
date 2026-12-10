# Job poller

A free, hourly checker for new entry-level IT postings. It runs on GitHub Actions, reads employer job boards directly (Workday, Greenhouse, SmartRecruiters, governmentjobs.com, AppliTrack, Taleo) plus the official USAJOBS API, and pushes each new match to your phone with the free **ntfy** app.

- **Areas** (in priority order): Colorado Springs, Buffalo, Fort Collins/Loveland, Helena, San Antonio, remote, then Denver metro (low priority).
- **Titles**: help desk, NOC, network, SOC, OT/SCADA, data center, cloud, access/GRC, sysadmin, field tech and IT analyst. Senior, Level III, manager, intern, software, clinical and other off-target titles are skipped.
- **Colorado Springs defense contractors** (Northrop, RTX, Boeing, Booz Allen, Leidos, GDIT, KBR, Parsons, Amentum, L3Harris, Peraton and more; see the end of `config.yaml`): same IT titles, plus **entry-level software** titles (Associate / Junior / Entry / I). These are marked `software: true`. Most need a clearance: "ability to obtain" is fine, "active clearance required" is not.
- **Employers that commonly hire CSU CS grads** (Lockheed Martin, United Launch Alliance, Comcast, Charles Schwab, Spectrum; CACI was added to the defense boards too; marked `(CSU employer)` in `config.yaml`). Lockheed and ULA also let entry-level software titles through. Big-tech sites (Amazon, Microsoft, Google, IBM, Apple, HPE) aren't readable by this script.
- **Freshness**: you only get an alert the first time a posting appears, and only if it is 3 days old or less (when the board shows a date).
- **Cost**: free. A public repo gets unlimited GitHub Actions minutes, and ntfy.sh is free.

It does **not** judge the experience line or pay. Your weekday Claude run still screens each match before it goes in your tracker.

## Setup (about 15 minutes)

1. **Phone alerts.** Install **ntfy** (App Store or Google Play). Tap **+** and subscribe to your topic name. Use a hard-to-guess name: anyone who knows it can read or send to it.
2. **Repo.** Create a new **public** repository on GitHub (for example `job-poller`) and put these files in it, including the `.github/workflows/poll.yml` folder path.
3. **Secrets.** In the repo, go to **Settings → Secrets and variables → Actions → New repository secret** and add:
   - `NTFY_TOPIC`: your ntfy topic name (required).
   - `USAJOBS_API_KEY` and `USAJOBS_EMAIL`: optional, for federal jobs. Request a free key at <https://developer.usajobs.gov/apirequest/> and use the same email you requested it with. Until you add them, the USAJOBS sources are just skipped.
4. **Start it.** Open the **Actions** tab, enable workflows if GitHub asks, pick **job-poller**, and tap **Run workflow**. In a minute or two you should get a "Job poller is live" alert.

The first run only records what's already open (the baseline), so it sends no job alerts. Every run after that alerts on new postings. It runs hourly from about 5am to 10pm Mountain.

## Files it keeps in `data/`

- `latest.json`: matches from the last 14 days. `baseline: true` means the job was already open when the poller started watching that board. Your Claude job-search run reads this file.
- `health.json`: which boards worked on the last run. A board that fails 3 runs in a row also sends you one warning alert.
- `seen.json`: posting IDs already handled, so you never get the same alert twice.

## Adding an employer

Edit `config.yaml` on GitHub (the pencil icon) and add two lines under `sources:`:

```yaml
  - name: Some Employer
    url: https://someemployer.wd5.myworkdayjobs.com/External
```

Paste the careers-site address the employer's **Apply** button takes you to. Workday (`myworkdayjobs.com` / `myworkdaysite.com`), Greenhouse, Lever and SmartRecruiters addresses are detected automatically. For any other job-list page, add `type: page` and `area: cos` (or `buf`, `foco`, `hel`, `sa`, `remote`).

## Changing things

- **Schedule:** edit the `cron` line in `.github/workflows/poll.yml`. The times are UTC; Mountain time is UTC−7 in winter.
- **Alert rules:** see `settings`, `areas` and `titles` in `config.yaml`.
- **Turning it off:** Actions tab → job-poller → **…** → Disable workflow.

If GitHub ever emails that the scheduled workflow was disabled for inactivity, open the Actions tab and enable it again.

## Testing locally (optional)

```bash
pip install -r requirements.txt pytest
python -m pytest -q                   # offline tests
python poller.py --dry-run            # live check; sends nothing, saves nothing
python poller.py --dry-run --only usaa
```
