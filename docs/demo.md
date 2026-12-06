# Monitoring and recovery demos

Use a VM or service instance you control and can briefly take offline. Start with **Run check** and confirm the service you plan to stop is healthy. During a screen share, show the monitor dashboard after signing in and use a separate terminal with a generic prompt for the commands.

## Stop a service and approve a verified repair

Run one example at a time. Both use the container names in the observer's inventory. Docker gives the service up to 20 seconds to shut down cleanly.

```bash
sudo docker stop --timeout 20 freshrss
```

Or use Audiobookshelf.

```bash
sudo docker stop --timeout 20 audiobookshelf
```

1. Click **Run check** and open the incident for the stopped container. The incident offers **Approve start**. If ntfy is configured, a phone notification also links to the incident.
2. Select **Approve start**. The host observer checks that the failure still applies to the same container before starting it.
3. Watch the incident history for the verification result. **Verified** means two follow-up health checks passed. If the repair cannot be verified, the monitor reports an incident for manual review.

If you decline the action or finish the demo early, start the same container manually and run another check.

```bash
sudo docker start freshrss
# Or, if you used Audiobookshelf:
sudo docker start audiobookshelf
```

## Trigger a synthetic security warning

This writes one labeled warning to the VM's kernel log buffer. Start with the **Kernel log** check clear so the new entry can create its own incident.

```bash
printf '%s\n' '<4>Oracle VM Monitor TEST: security alert for demo' \
  | sudo tee /dev/kmsg >/dev/null

sudo journalctl -k -p warning --since '2 minutes ago' --no-pager \
  | grep -F 'Oracle VM Monitor TEST'
```

Click **Run check** and open the **Kernel log** incident. This is a manual-review example. The monitor classifies the message as a security warning and can notify your phone. The log check looks back 12 minutes. Run another check after the message ages out to show the finding clear.

## Suggested interview walkthrough

1. Show the healthy dashboard and explain which checks run on the VM host.
2. Stop one demo container, then show the incident, approval, and verification history.
3. Trigger the labeled warning and show how the monitor presents evidence for manual review.
4. Explain that the host observer executes fixed Docker actions after approval. The model receives bounded categories and counts, and its output is displayed as guidance.
