# Free phone alerts and external heartbeat

Use self-hosted ntfy for service incident notifications and optionally Healthchecks.io email for a missed monitor check-in. They cover different failures. When the VM goes offline, the ntfy server on that VM goes offline too.

## 1. Deploy the portfolio checks and heartbeat support

After merging the PR, run on the Oracle VM.

```bash
sudo systemctl start oracle-automations-update.service
sudo bash /opt/oracle-automations/current/deploy/install-observer.sh
```

Click **Run check** in the dashboard. Look for **Portfolio website** and **Portfolio résumé PDF**. These verify the public HTTPS homepage content and the PDF signature, respectively. Site failures create manual-review incidents.

## 2. Run a private ntfy server on the VM

Check `sudo tailscale serve status` and `sudo tailscale funnel status` first. The example assumes HTTPS port 9445 is free and publishes ntfy only to your tailnet. Keep Tailscale connected on your iPhone for this option.

Create the configuration file on the VM. Replace `your-node.your-tailnet.ts.net` with your own machine's Tailscale HTTPS hostname wherever it appears.

```bash
sudo install -d -m 0755 /opt/oracle-ntfy
sudo tee /opt/oracle-ntfy/server.yml >/dev/null <<'YAML'
base-url: "https://your-node.your-tailnet.ts.net:9445"
listen-http: ":80"
cache-file: "/var/lib/ntfy/cache.db"
auth-file: "/var/lib/ntfy/auth.db"
auth-default-access: "deny-all"
enable-login: true
enable-signup: false
behind-proxy: true
upstream-base-url: "https://ntfy.sh"
YAML

sudo docker run -d --name oracle-ntfy --restart unless-stopped \
  --publish 127.0.0.1:18890:80 \
  --mount type=bind,src=/opt/oracle-ntfy/server.yml,dst=/etc/ntfy/server.yml,readonly \
  --mount type=volume,src=oracle-ntfy-data,dst=/var/lib/ntfy \
  binwiederhier/ntfy:v2.38.3 serve

curl -fsS --retry 5 --retry-all-errors --retry-delay 1 --max-time 5 \
  http://127.0.0.1:18890/v1/health
```

Set unique passwords when the two `user add` commands prompt. Save the `monitor-phone` password in your password manager. Copy the token printed by the last command for the monitor configuration.

```bash
sudo docker exec -it oracle-ntfy ntfy user add oracle-monitor
sudo docker exec -it oracle-ntfy ntfy user add monitor-phone
sudo docker exec oracle-ntfy ntfy access oracle-monitor oracle-alerts write
sudo docker exec oracle-ntfy ntfy access monitor-phone oracle-alerts read
sudo docker exec oracle-ntfy ntfy token add --label="Oracle VM Monitor" oracle-monitor

curl -sS -o /dev/null -w '%{http_code}\n' \
  'http://127.0.0.1:18890/oracle-alerts/json?poll=1'
```

Expect HTTP 401 or 403 from the unauthenticated request. Then enable the HTTPS route.

```bash
sudo tailscale serve --bg --https=9445 http://127.0.0.1:18890
sudo tailscale serve status
```

Use the same HTTPS base URL in the ntfy server config and on the phone. The monitor uses the local Docker address below. The iOS relay receives a wake-up request. The ntfy app fetches the alert contents from your VM. The named Docker volume holds the topic cache and access database. [ntfy Docker installation](https://docs.ntfy.sh/install/#docker) · [Authentication and iOS delivery](https://docs.ntfy.sh/config/)

### Subscribe on your iPhone

1. Install [ntfy for iOS](https://apps.apple.com/app/ntfy/id1625396347) and allow notifications.
2. Under **Settings → Users**, add the server's HTTPS base URL, user `monitor-phone` and its password.
3. Tap **+** to add a subscription. Select **Use another server**, enter that same base URL, then subscribe to `oracle-alerts`.
4. Lock the phone. On the VM, send a test using the publisher account's password when curl prompts.

```bash
curl -fsS --max-time 10 --user oracle-monitor --data 'Oracle VM phone alert test' \
  'https://your-node.your-tailnet.ts.net:9445/oracle-alerts'
```

Verify the phone alert arrives. Check iOS **Settings → Notifications → ntfy → Lock Screen** if it only appears in the app. For Serve, also confirm the phone stays on Tailscale. [ntfy phone setup](https://docs.ntfy.sh/subscribe/phone/)

### Connect the monitor to ntfy

Attach the running ntfy container to the monitor's Docker network. If you recreate the ntfy container, run the network connect command again.

```bash
sudo docker network connect oracle-automations_default oracle-ntfy
sudo docker exec oracle-automations-worker-1 python -c \
  'from urllib.request import ProxyHandler, build_opener; print(build_opener(ProxyHandler({})).open("http://oracle-ntfy/v1/health", timeout=5).status)'
```

Expect `200`. Docker resolves `oracle-ntfy` on the shared bridge. The monitor sends alerts over that bridge and the phone retrieves them via Tailscale Serve.

## 3. Optional external heartbeat

Skip this section to use phone alerts alone. Leave `OPS_HEARTBEAT_URL` unset or blank.

1. Sign up at [Healthchecks.io](https://healthchecks.io/) on the free **Hobbyist** plan.
2. Create a **Simple** check called **Oracle VM Monitor**. Set **Period** to **5 minutes** and **Grace Time** to **5 minutes**.
3. Under **Integrations**, add or verify **Email**, confirm the recipient address if prompted, and enable it for this check. Turn on notifications for that mailbox in your iPhone mail app.
4. Copy the check's HTTPS ping URL. It is a secret. Anyone with it can report a check-in.

The worker pings after a completed scan, even when a monitored service has an incident. A missed ping indicates the observer, worker, VM, or their connection to Healthchecks.io stopped reporting. With this schedule, expect an email about ten minutes after the last ping. [Plans](https://healthchecks.io/pricing/) · [Check settings](https://healthchecks.io/docs/configuring_checks/) · [Notifications](https://healthchecks.io/docs/configuring_notifications/)

## 4. Configure the monitor

Open the VM's runtime environment. Edit any entries that already exist and preserve your other settings.

```bash
sudoedit /opt/oracle-automations/runtime.env
```

```dotenv
OPS_NTFY_URL=http://oracle-ntfy/oracle-alerts
OPS_NTFY_TOKEN=REPLACE_WITH_ORACLE_MONITOR_TOKEN
OPS_HEARTBEAT_URL=
```

Set `OPS_HEARTBEAT_URL` to the secret ping URL only if you set up the optional heartbeat. Apply the settings.

```bash
sudo /opt/oracle-automations/update.sh --reapply
```

If you configured a heartbeat, run a scan and check that Healthchecks.io shows **Up**. Repeat your synthetic log test after the previous incident has cleared and confirm a new incident notification appears on the locked iPhone. Tapping its link requires your phone to be on Tailscale to reach the monitor dashboard.

To test the down email without interrupting the VM, create a second temporary Healthchecks.io check with a one-minute period and one-minute grace time. Enable the email integration for it. Copy that check's separate ping URL and issue one ping.

```bash
read -r -s -p 'Temporary check ping URL: ' monitor_ping_url
printf '\n'
curl -fsS --max-time 8 -X POST "$monitor_ping_url"
unset monitor_ping_url
```

Wait about two minutes for the temporary check to go **Down** and send an email. Remove the temporary check after the test.
