# Oracle VM Monitor

A private Automation Hub dashboard for monitoring the Oracle VM, reviewing incidents, and approving verified service repairs. Existing installations can use the activation steps immediately below. GitHub’s update timer deploys revisions merged to `main`.

Open **Study planner** in the same dashboard to sync Purdue Brightspace deadlines, publish Google Calendar study blocks, and log actual work time. The planner runs in its own container. [Study planner setup](docs/study-planner.md)

## Quick demo tests

Run these on a demo VM you control, with the monitor online. Start with **Run check** and confirm the target check is healthy.

### Stop FreshRSS and verify recovery

```bash
sudo docker stop --timeout 20 freshrss
```

Click **Run check**, open the FreshRSS incident, and select **Approve start**. The incident should reach **Verified** after two healthy follow-up checks. If you end the demo before approving the repair, run `sudo docker start freshrss` to restore the service. Use `audiobookshelf` in both commands for the Audiobookshelf demo.

### Flag a synthetic security warning

Start with the **Kernel log** check clear. Write a labeled warning and confirm it reached the journal.

```bash
printf '%s\n' '<4>Oracle VM Monitor TEST: security alert for demo' \
  | sudo tee /dev/kmsg >/dev/null

sudo journalctl -k -p warning --since '2 minutes ago' --no-pager \
  | grep -F 'Oracle VM Monitor TEST'
```

Click **Run check**. Expect a **Kernel log** incident for manual review and a phone notification if ntfy is configured. The warning ages out of the monitor's 12-minute window.

See the [demo runbook](docs/demo.md) for full steps and expected results.

## Activate the monitor on the existing VM

After the PR is merged, run these commands on the Oracle VM. The update service deploys the dashboard and worker. The second command installs the VM host agent from that deployed revision.

```bash
sudo systemctl start oracle-automations-update.service
sudo bash /opt/oracle-automations/current/deploy/install-observer.sh
```

Open your tailnet dashboard and click **Run check**. The service list should populate, and **Monitor online** should appear. Confirm the expected services, latest scan, and notification status before approving a repair. If the dashboard says **Host agent offline**, check the host observer journal.

```bash
sudo systemctl status oracle-automations-observer.service --no-pager
sudo journalctl -u oracle-automations-observer.service -n 30 --no-pager
curl -fsS http://127.0.0.1:18740/healthz
```

The configured `ANTHROPIC_API_KEY` is reused. Rerun the host agent installer after a release changes its Python file or systemd unit.

Follow the [publication guide](docs/publication.md) to export the source with fresh Git history.

## What it checks

| Source | Checks |
|---|---|
| Audiobookshelf and FreshRSS | Docker state and recent logs, local application readiness, and the public Funnel endpoints as reached from the VM |
| Immich | Docker state, Docker health, recent server logs, and `/api/server/ping` on local port 2283. The observer also verifies that Tailscale Serve on HTTPS port 8445 is tailnet-only and gets the expected Immich response. |
| Open WebUI | Docker state and logs when installed, and an application health probe if the usual host-network or published port is available |
| Automation Hub | Web health response, worker container state and health, container logs, and the expected tailnet Serve route |
| Study planner | Worker heartbeat, sync failures and timeouts, failed announcement feeds, and overdue syncs when automatic sync is enabled |
| Personal website | HTTPS homepage content and the résumé PDF at `coltonhatfield.com` |
| VM and system services | Free root disk space, Docker daemon, Tailscale daemon, GitHub deployment timer, and recent Docker, deployment, Tailscale, SSH and kernel journal entries |

The monitor scans roughly every two minutes and inspects a bounded 12-minute log window. It opens one incident per ongoing failure or log category for each source. Haiku receives only service labels, categorized signals and counts, health status, and the supported proposal. Log messages, credentials, and response bodies stay on the VM. It uses `claude-haiku-5-5` when new incidents arrive, up to eight API calls in a rolling 24 hours, and shows local diagnostics when the API is unavailable. Healthy scans make zero model calls.

The Immich checks expect the standard `immich_server` container on this VM and the existing Tailscale Serve proxy from port 8445 to `http://127.0.0.1:2283`. Immich incidents are for manual review. The API ping checks availability without credentials or photo-library access.

Study planner checks use local status from the existing sync. The monitor reads no course content or credentials and makes no extra calls to Brightspace or Google Calendar. Study planner incidents are for manual review.

SSH alerts report accepted OpenSSH logins for accounts other than `ubuntu`. Failed attempts and successful `ubuntu` logins remain in the SSH journal. The SSH check reports when it cannot read that journal.

## Approvals and verification

Open an incident from **Incidents** or **Notifications**. The report shows the observation, diagnosis, suggested next step, and proposed action when available. **Approve start** and **Approve restart** authorize one action on the specified Audiobookshelf, FreshRSS, or Open WebUI container. The host agent checks the exact container instance and failure immediately before running the action. It skips an action if service health returns or the state no longer matches. After a Docker action, the monitor requires two healthy follow-up checks of that instance. Failure, timeout, or interruption is recorded and reported for manual review.

Approvals expire after 24 hours. A decline or unsuccessful repair remains associated with the same incident while the fault persists. Log-only findings, host issues, routing problems, and faults without a supported repair receive manual guidance. The web container has no Docker socket or host observer mount. The worker uses a Unix socket that accepts only the fixed observer operations.

## Notifications

The dashboard keeps an unread history. **Enable browser alerts** lets a compatible browser show new notifications while the dashboard is open.

For alerts with the dashboard closed, provision a private ntfy topic with a publishing token and subscribe with your phone or another client. Put the topic URL and token in the VM's `/opt/oracle-automations/runtime.env` alongside the existing settings.

```dotenv
OPS_NTFY_URL=https://YOUR_NTFY_HOST/YOUR_PRIVATE_TOPIC
OPS_NTFY_TOKEN=YOUR_PUBLISHING_TOKEN
OPS_DASHBOARD_URL=
```

```bash
sudo /opt/oracle-automations/update.sh --reapply
```

Push messages identify the issue. The observer detects the local Tailscale hostname for incident links. Set `OPS_DASHBOARD_URL` to override it with a private HTTPS address. Approve or decline from the signed-in dashboard. Delivery failures remain visible in the dashboard and get up to three delivery attempts. See [ntfy publishing](https://docs.ntfy.sh/publish/) and [access control](https://docs.ntfy.sh/config/#access-control).

An optional external Healthchecks.io check can email you when the VM or monitor stops reporting. See the [self-hosted ntfy and external heartbeat guide](docs/phone-alerts.md) for both setups. The HTTP checks cover application readiness and route availability. Playback, feed refresh, and other account-level functions require separately configured checks.

## 1. Create your private GitHub repository

On GitHub, open [New repository](https://github.com/new). Name it **oracle-automations**, choose **Private**, and create it empty. Leave the README, license, and gitignore options unchecked.

Open the repository source folder, where `README.md` and `compose.yaml` are. Open **PowerShell on your laptop** in that folder. Install [Git for Windows](https://git-scm.com/install/windows) first if `git --version` fails.

```powershell
git --version
git init -b main
git add .
git status --short
git commit -m "Build Automation Hub v1"
```

If Git requests a commit identity, configure it and retry the commit. You can use the no-reply address shown under [GitHub email settings](https://github.com/settings/emails).

```powershell
git config user.name "YOUR_NAME"
git config user.email "YOUR_GITHUB_COMMIT_EMAIL"
git commit -m "Build Automation Hub v1"
```

After the commit succeeds, set the remote and push.

```powershell
$githubUser = Read-Host "Your GitHub username"
git remote add origin "https://github.com/$githubUser/oracle-automations.git"
git push -u origin main
```

Complete the GitHub sign-in if Git prompts you. Refresh the repository on GitHub. You should see `compose.yaml`, `app.py`, and `deploy/`. See [GitHub's guide to pushing an existing project](https://docs.github.com/en/migrations/importing-source-code/using-the-command-line-to-import-source-code/adding-locally-hosted-code-to-github).

## 2. Open the repo in Codex

**On this computer:** In the ChatGPT desktop app, select **Codex**, open the `automation-hub` folder as a project, and choose **This computer**. The same folder has the private GitHub remote you configured above. Codex can edit and test the code in that checkout. Review changes and commit and push them, or have Codex prepare the Git changes when you ask.

**From the web:** Open [Codex](https://chatgpt.com/codex) and choose **Work in → Cloud → Select environment → Create environment**. Connect GitHub when prompted, grant access to the private `oracle-automations` repo, and select it. Choose **Get started**, review the setup, then **Publish** the environment with access set to **Only me**. Start a task in that environment. If GitHub was connected before the repo existed, add `oracle-automations` to the integration's allowed repositories. Review changes and merge the resulting PR into `main` to deploy. See [Codex Cloud environments](https://learn.chatgpt.com/docs/environments/cloud-environments).

## 3. Check your Oracle VM

SSH in as usual. If you need the laptop command, use the same SSH key and hostname you use for your existing Oracle VM.

```powershell
ssh -i "PATH_TO_YOUR_ORACLE_SSH_KEY" ubuntu@YOUR_ORACLE_IP_OR_TAILSCALE_NAME
```

All remaining command blocks use **Bash on the Oracle VM**, except where stated.

```bash
uname -m
nproc
free -h
df -h /
sudo docker version --format '{{.Server.Version}}'
sudo docker compose version
tailscale status
sudo ss -ltn '( sport = :18740 )'
```

Your VM was previously identified as Ubuntu on ARM (`aarch64`). This app uses an ARM-compatible Python image. Use Docker Engine 28 or newer for localhost port publishing. If Docker and Compose already report compatible versions, continue to the next section. If Docker exists but Compose is missing, install the Compose plugin from the same package source as Docker.

- Docker’s official apt repository: `sudo apt-get update && sudo apt-get install -y docker-compose-plugin`
- Ubuntu’s `docker.io` package: `sudo apt-get update && sudo apt-get install -y docker-compose-v2`

For a fresh Ubuntu host with no Docker installation, run:

```bash
sudo apt-get update
sudo apt-get install -y docker.io docker-compose-v2
sudo systemctl enable --now docker
sudo docker version --format '{{.Server.Version}}'
sudo docker compose version
```

If the installed Engine version is older than 28, run `sudo apt-get update` and upgrade from the package source you already use. For Ubuntu packages, run `sudo apt-get install --only-upgrade docker.io`. For Docker's official apt repository, run `sudo apt-get install --only-upgrade docker-ce docker-ce-cli`. Docker upgrades can briefly interrupt other containers. Check the Engine version again after upgrading.

These steps assume the app's loopback port `18740` is available. If the port check shows another listener, change `18740` in `compose.yaml` locally, push the change, and substitute your chosen port in the checks below. See [Docker Compose installation](https://docs.docker.com/compose/install/linux/) and [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/).

## 4. Connect the Oracle VM to GitHub

Create a deploy key for just this repository. The VM uses this key for unattended fetches.

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl git openssh-client openssl
sudo install -d -m 0750 /opt/oracle-automations /opt/oracle-automations/releases
sudo install -d -m 0700 /opt/oracle-automations/ssh
sudo ssh-keygen -t ed25519 -N '' -C oracle-automations-deploy -f /opt/oracle-automations/ssh/id_ed25519
sudo cat /opt/oracle-automations/ssh/id_ed25519.pub
```

In the GitHub repo, go to **Settings → Deploy keys → Add deploy key**. Title it **Oracle VM**, paste the entire public key line, leave **Allow write access** unchecked, and add it. See [GitHub deploy keys](https://docs.github.com/en/authentication/connecting-to-github-with-ssh/managing-deploy-keys).

Back on the VM, run the following. The host key line is GitHub’s published Ed25519 key. [Verify it against GitHub’s SSH fingerprints.](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints)

```bash
printf '%s\n' 'github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl' | sudo tee /opt/oracle-automations/ssh/known_hosts >/dev/null
read -r -p 'Your GitHub username: ' github_user
ssh_command='ssh -i /opt/oracle-automations/ssh/id_ed25519 -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/opt/oracle-automations/ssh/known_hosts'
sudo git -c core.sshCommand="$ssh_command" clone --branch main "git@github.com:$github_user/oracle-automations.git" /opt/oracle-automations/repo
sudo git -C /opt/oracle-automations/repo config core.sshCommand "$ssh_command"
sudo git -C /opt/oracle-automations/repo log -1 --oneline
```

## 5. Deploy the app and enable automatic updates

Generate a dashboard password once and save it in your password manager. You’ll sign in as `admin`. The password and Anthropic key live in `/opt/oracle-automations/runtime.env` on the VM.

```bash
sudo bash -c 'umask 077; set -o noclobber; printf "DASHBOARD_PASSWORD=%s\nANTHROPIC_API_KEY=\n" "$(openssl rand -hex 24)" > /opt/oracle-automations/runtime.env'
sudo sed -n 's/^DASHBOARD_PASSWORD=//p' /opt/oracle-automations/runtime.env
sudo install -m 0750 /opt/oracle-automations/repo/deploy/update.sh /opt/oracle-automations/update.sh
sudo install -m 0644 /opt/oracle-automations/repo/deploy/oracle-automations-update.service /etc/systemd/system/oracle-automations-update.service
sudo install -m 0644 /opt/oracle-automations/repo/deploy/oracle-automations-update.timer /etc/systemd/system/oracle-automations-update.timer
sudo systemctl daemon-reload
sudo systemctl start oracle-automations-update.service
```

The first build may take a minute or two. If `systemctl start` reports a failure, run the log command below before continuing. The three files installed under `/opt` and `/etc/systemd/system` are the deployment bootstrap. App and Compose changes deploy automatically. If you edit the bootstrap itself, install those files again from the active release and run `sudo systemctl daemon-reload`.

```bash
sudo journalctl -u oracle-automations-update.service -n 60 --no-pager
```

Once the journal shows `Deployed <commit>`, enable the timer and check the app.

```bash
sudo systemctl enable --now oracle-automations-update.timer
sudo systemctl list-timers oracle-automations-update.timer
sudo docker ps --filter label=com.docker.compose.project=oracle-automations
curl -fsS http://127.0.0.1:18740/healthz
```

Expect a scheduled timer, two healthy containers, and a JSON response with `"status": "ok"` and the deployed commit.

## 6. Open the dashboard privately over Tailscale

Check current Serve and Funnel routes first so you can choose a free port.

```bash
sudo tailscale serve status
sudo tailscale funnel status
sudo tailscale serve --bg --https=9443 http://127.0.0.1:18740
sudo tailscale serve status
```

The host observer detects its own Tailscale hostname at runtime. The dashboard uses a separate HTTPS port from your existing services. If `9443` is already in use, update the expected dashboard port and link in the observer and monitor configuration before using another port. If Tailscale prompts you to enable HTTPS certificates, follow the printed link and rerun the Serve command. From a device on your tailnet, open the URL printed by Serve, including `:9443`, and sign in as `admin`. If you use a custom tailnet access policy, allow your devices to reach this VM on TCP 9443. See [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve).
