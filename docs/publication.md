# Publish a source snapshot

Use a new repository with fresh history for the portfolio copy. A snapshot contains the files tracked in the chosen revision. Private deployment history, pull request discussions, Actions logs, runtime environment files and local screenshots stay with the original repository or machine. [GitHub guidance on removing sensitive history](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository)

1. On GitHub, create a new empty **private** repository named `oracle-vm-monitor`. Leave the README, license and gitignore options unchecked.
2. From the private deployment repository's local checkout, run the commands below in PowerShell. Use the reviewed cleanup commit or its merge commit. Obtain your GitHub no-reply commit address under [email settings](https://github.com/settings/emails).

```powershell
git fetch origin
$reviewedCommit = Read-Host "Reviewed commit SHA"
$sourceExport = Join-Path ([System.IO.Path]::GetTempPath()) ("oracle-vm-monitor-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $sourceExport | Out-Null
$archive = Join-Path $sourceExport "source.zip"
$sourceDir = Join-Path $sourceExport "repo"
git archive --format=zip --output=$archive $reviewedCommit
if ($LASTEXITCODE -ne 0) { throw "The Git archive failed." }
Expand-Archive -LiteralPath $archive -DestinationPath $sourceDir
git -C $sourceDir init -b main
git -C $sourceDir config user.name (Read-Host "Public Git author name")
git -C $sourceDir config user.email (Read-Host "GitHub no-reply commit email")
git -C $sourceDir add --all
git -C $sourceDir diff --cached --name-only
```

3. Review the staged files and the public-facing docs. Keep private runtime settings, tokens, SSH keys, OAuth JSON and logs outside the exported tree. Then commit and push the snapshot to the new private repository.

```powershell
git -C $sourceDir commit -m "Publish Oracle VM Monitor source snapshot"
git -C $sourceDir log -1 --format=fuller
git -C $sourceDir rev-list --count HEAD
$githubUser = Read-Host "Your GitHub username"
git -C $sourceDir remote add origin "https://github.com/$githubUser/oracle-vm-monitor.git"
git -C $sourceDir push -u origin main
```

4. Confirm the commit count is `1` and the commit uses the no-reply address. Check the new repository's Files, Branches and Actions views, then make the **snapshot repository** public in its settings. Link that repository from the portfolio and résumé. [GitHub repository visibility](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/managing-repository-settings/setting-repository-visibility)

For a live demo, use your existing private deployment. The [demo runbook](demo.md) includes a service recovery and a synthetic log alert.
