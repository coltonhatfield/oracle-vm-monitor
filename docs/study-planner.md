# Purdue study planner

## Preview the Brightspace feed

1. Open the private dashboard over Tailscale and select **Study planner**. Sign in as `admin` with your existing Automation Hub password.
2. Open **Setup**. In Brightspace, open **Calendar → Settings** and enable calendar feeds if needed. Select **Subscribe → All Calendars and Tasks** and copy the URL. Paste it into **Brightspace calendar subscription URL** and save. A blank field keeps the existing subscription. Treat the URL as a credential.
3. Click **Run sync**. Review **Assignments** and compare the due time and link for a couple of courses with Brightspace. The preview uses the configured study hours. Availability from your other calendars comes in after you connect Google.
4. For announcements, open a course's **Announcements → RSS** and copy the RSS page URL. Paste one URL per line into **Additional announcement RSS URLs**, save, and run sync. Repeat for each course with RSS available. A sign-in or an expired feed appears as a warning. Use **Add assignment** for work published only in a syllabus, a separate homework service, or an announcement.

[Brightspace calendar feeds](https://community.d2l.com/brightspace/kb/articles/33719-manage-course-events-with-the-calendar-tool) · [Brightspace announcement feeds](https://community.d2l.com/brightspace/kb/articles/1800-subscribe-to-an-announcements-rss-feed)

## Connect your Google Calendar

1. Sign in to Google Cloud with the Google account where you want the calendars. Open [Personal mode setup](https://console.cloud.google.com/auth/overview/personal), create a project for your own use, choose **Desktop app**, and download its OAuth client JSON. Save it to `Downloads` as `study-google-client.json`. Enable [Google Calendar API](https://console.cloud.google.com/apis/library/calendar-json.googleapis.com) in the same project if it is disabled. Personal mode avoids the seven-day expiration for External testing tokens. [Google Auth Platform setup](https://support.google.com/cloud/answer/15544987?hl=en)
2. In PowerShell on your laptop, use the Automation Hub checkout. Run the script below. Approve both requested Calendar permissions in the browser using the same account.

```powershell
python .\study_google_connect.py "$env:USERPROFILE\Downloads\study-google-client.json" "$env:USERPROFILE\Downloads\study-google-connection.json"
```

3. In **Study planner → Setup → Google Calendar**, select `study-google-connection.json` and click **Save Google connection**. The file contains a refresh token. Upload it only through the private dashboard and keep your local backup private.
4. Click **Run sync**. Confirm that **Purdue Deadlines & Announcements** and **Purdue Study Blocks** appear in Google Calendar. The deadline and announcement entries are free, and the study sessions are busy. The planner checks your primary calendar. For another calendar, copy its **Calendar ID** from **Google Calendar → Settings → [calendar name] → Integrate calendar**, then add it under **Additional Google busy calendar IDs**. If you already subscribe to the original Brightspace calendar in Google, hide that subscription for a single view of deadlines.
5. After a successful manual publication, open **Setup**, turn on **Sync automatically every 15 minutes**, and save. Run sync again if the dashboard indicates more Calendar changes are waiting. The planner only manages its own events. Separate Google OAuth permissions cover busy-time lookup and writing calendars created by this app. [Calendar API scopes](https://developers.google.com/workspace/calendar/api/auth)

## Study time and completion

- Start with the default study window of **5–10 p.m. Eastern**, up to **180 minutes a day**, or set your own hours under **Setup**. The planner schedules work up to 21 days ahead and reports minutes that could not fit before a deadline. All-day deadlines keep their date in Google Calendar, and the planner aims to finish before that date begins. Calendar changes can move future study blocks. Completed and past study blocks stay in Google Calendar.
- Open **Details & time** to add missing instructions or override an estimate. Under **Total minutes worked**, enter your cumulative study time across all sessions. Use **Save progress** to record work in progress or **Mark done** to complete the assignment. Completed tasks with logged time calibrate later estimates for similar assignments. You can correct the logged total or reopen a task.
- **Claude estimates** are optional. Turn them on in **Setup** if you want Claude to use assignment titles, available instructions, and your notes for a workload estimate and short plan. The worker uses the existing `ANTHROPIC_API_KEY`, limits the number of requests, and keeps built-in estimates available if Claude is unavailable. Calendar access and scheduling stay in the Hub.

## Deployment and retry behavior

The existing VM update timer deploys this from `main`. Docker Compose starts a separate `study` worker. It shares the Hub's persistent state volume and has no host-observer mount. The feed URLs and Google connection live in the private `study-runtime.json` in that volume. Planner history lives in `study.sqlite3`. Back up these files privately if you back up the planner.

The first write runs on demand. Each source item keeps the same Calendar identity across edits. The worker saves a new event ID before sending it and can recover when Google accepted the write but the request timed out. Events removed from a healthy Brightspace calendar feed need to be missing in two consecutive nonempty imports before the planner removes future copies. Announcement items remain available if their feed briefly fails or they roll out of the feed. Repeated syncs converge on the current schedule.

If Calendar reports HTTP 403, verify that the project has Google Calendar API enabled and that you approved both permissions. If authorization expires, generate and upload a new connection for the same Google account. If Brightspace details are missing, open the source link and add the relevant notes in the Hub. The feed can only supply what Purdue publishes to it.
