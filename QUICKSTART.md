# Quickstart

## 1. Install
On macOS or Linux, clone the source and run the installer as your ordinary user; it prepares the required tools. On Linux, add `--prepare-system` to also set up the sandbox; it asks for sudo.
```bash
git clone https://github.com/R0k1e/perdura-agent.git && cd perdura-agent && ./scripts/install.sh
```

## 2. Start
Open a new terminal, then start Perdura. It opens the Dashboard in your default browser on port 8420; add `--port 0` to use any free port.
```bash
perdura start
```
To use a different browser, or when no browser can open on this computer (for example over SSH), run `perdura start --no-open` and open the sign-in link it prints. The link works once; `perdura dashboard --no-open` prints a new one. A phone or a browser on another computer connects through **Settings → Connection** instead; see [Remote Dashboard](docs/usage.md#remote-dashboard).

## 3. Connect a model
Dashboard setup lists a Codex or Claude Code subscription when it detects one; select **Start** for it. If you just signed in with `codex login` or `claude login`, select **Check for subscriptions again**. Otherwise fill in Provider, Model and API key under **Connect a model** and select **Connect**. For a compatible endpoint such as OpenRouter or a local model server, choose the API style it speaks as Provider and also fill in **API base** with its address, for example `https://openrouter.ai/api/v1`; the hint under the field says whether that Provider's address includes `/v1`. Leave API base blank for the provider's own service. After the connection test, manage models in **Settings → Models**.

Web browsing is optional. To add it, run `./scripts/install.sh --with-browser` from the checkout; Settings → Execution environment also shows this when the browser is unavailable.

## 4. Hand off a task
On your first visit to **Home**, select a starter or write a request. After work starts, use the side conversation to send requests. **Home** shows what each workspace is doing and lets you answer pending decisions. Open **Receipts** and pick a day or range to see the Work that started, delivered or ended in it and what it delivered. A workspace’s **Overview** shows its own Work and receipts beside its conversation.

### Try a job that waits

In Terminal, create a folder and write the first CSV.

```bash
demo_dir="$(mktemp -d "$HOME/perdura-csv.XXXXXX")"
cat > "$demo_dir/expected.csv" <<'CSV'
sku,quantity
A,2
B,3
CSV
printf '%s\n' "$demo_dir"
```

On **Home**, open **Create work** and select **Use an existing folder**.
Choose the folder printed by Terminal and paste this into **Goal**.

> Wait for `received.csv` to appear in this workspace. Compare its
> quantities by SKU with `expected.csv`. If a SKU appears more than once,
> ask me whether to sum its rows or flag it for review. Deliver a Markdown
> table showing each discrepancy with its expected and received quantities.

When the workspace shows that it is waiting, run this in the same terminal.

```bash
cat > "$demo_dir/received.csv" <<'CSV'
sku,quantity
A,1
A,1
B,2
CSV
```

When Perdura asks, tell it to sum the rows. Open **Receipts** and select the
work. Check the delivered table for SKU B, with 3 expected and 2 received,
and open the recorded steps to see what happened. Keep the Host running on
an awake computer while the job waits.

## 5. Update
Stop the running Host, apply the update, and start it again.

```bash
perdura stop
perdura update --yes
perdura start
```

If the running Host predates `perdura stop`, use **Ctrl+C** in the terminal that
started it. The update also repairs a missing or incompatible Dashboard at the
current revision. Once the Host is ready, reload the Dashboard page.

A new version that stores your data in a new format first backs it up, however
you installed it, and tells you where. `perdura status` shows the backup;
`perdura update --rollback` returns to it, without what was done since, and
`perdura update --remove-backup` removes it. The backup holds your stored
conversations, settings, values and secrets, so keep it as safe as the instance.
Files in workspaces are not in it; they stay where they are. Neither are secrets
you keep in the system keyring. If something could
not be read, Perdura still starts and names what the backup lacks. The backup
needs about as much free disk space as the stored data.

## 6. Uninstall
With Perdura stopped, run the command below. It prints what it will remove and what it keeps before it removes anything, then each removal as it happens; add `--keep-data` to keep your instance.
```bash
perdura uninstall --yes
```
Uninstall never deletes the source checkout you installed from, because it may hold your own files. It lists the checkout as kept with the command that removes it, for example `rm -rf ~/perdura-agent`; run that yourself if you want it gone.

`~/.perdura` holds read-only runtime trees, so remove it with `perdura uninstall` (or run `chmod -R u+w ~/.perdura` first) rather than a plain `rm -rf`.

[Usage guide](docs/usage.md) · [SDK and programmatic runs](docs/sdk.md) · [Permissions and sandbox](docs/usage.md#permissions-and-sandbox)
