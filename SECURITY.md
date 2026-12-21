# Security Policy

## Reporting a vulnerability

Do not open a public issue for a security vulnerability: a public issue
discloses the problem before a fix exists.

Use GitHub private vulnerability reporting:

1. Open the repository's **Security** tab.
2. Choose **Report a vulnerability**.
3. Describe the impact and the steps to reproduce it.

You will get an acknowledgement, a fix, and a disclosure timeline agreed with you.

## Scope

fleetwatch is a local terminal tool with no network service. It reads Claude
session metadata and transcripts under your home directory, indexes them
locally, and can open a terminal window to resume a session. Its only network
use is the read-only `gh api` calls and source URL fetches that `fleetwatch watch run`
makes for watches you declare, and the first download of the embedding models. It starts
background jobs (launchd or systemd) only when you run a `schedule install`
command, and it posts desktop notifications only when you run `fleetwatch notify`. The realistic
surface is path handling, parsing of untrusted transcript or document content,
the privacy scanner that scrubs indexed text, ownership changes made by
`index transfer`, and the commands it launches.
Reports in any of those areas are welcome.

Source watch destinations must resolve inside a docs root of an index owned by the calling
session. The runner refuses fleetwatch's config, state and data trees, Claude's metadata tree,
dot paths and any destination an index would ingest when the source is marked non-indexed or
sensitive. Refusal checks account for case-insensitive file systems, OCR images, plain index
folder globs and existing folder symlinks. An indexed source must have an included output.
Browser downloads require an exact label-to-URL approval in the owner's
`settings.toml` `[watch.downloads]`; a session's status file cannot approve them. Source
history stays in fleetwatch state and is always excluded from index discovery.

On macOS, local presence uses a root-owned helper and a Secure Enclave key. The key blob is
readable but cannot sign without device owner authentication. The trusted policy pins its public
key and helper path. Each protected action uses a new challenge and a fresh prompt; failures
refuse the action. Caller session records must also match a live process and its kernel start time.

`index transfer` limits session-initiated moves to unprotected groups and refuses a move that
would grant the target or an added transcript session new read access, or access to the
transferred index itself. That guarantee covers the target and added IDs only: a former owner may
keep read access through the `transcripts.sessions` fallback until that list is changed. Adding transcripts from
unrelated sessions and moving protected indexes require the owner at a terminal. Boundary-enforced
groups additionally require presence. A registry
entry changed during a transfer is refused before it is replaced.

## Boundary-enforced groups

The root-owned policy file can require a presence check for fleetwatch commands that read or
change an index in a named group on macOS. Run `fleetwatch presence enforce GROUP` as your normal user;
fleetwatch prints the proposed change and asks sudo only to copy the policy file. Use
`--dry-run` to inspect the diff without installing it. `fleetwatch presence grant GROUP
--reader OTHER_GROUP` and `--extra-reader INDEX=SESSION` add trusted read grants.
`fleetwatch presence release GROUP` removes enforcement and that group's pinned index names.
`fleetwatch presence enforce --index NAME` pins one index without enforcing its whole group;
`fleetwatch presence release --index NAME` removes the pin. Enforcement is refused off macOS,
where local presence is unavailable.
Changing a pinned index's registry group does not remove enforcement. The approved bytes are
streamed over stdin to a fixed root command, installed through an adjacent root-owned temporary
file, and compared after installation. A mismatch restores the previous bytes.

An enforced index's owner session reads without a prompt only when the entry records its
session ID, its account-home record matches, and the process binding succeeds. A process running
as the same user can still edit that account-home session record. Changes, including a transfer
by that session, require one presence prompt naming the action. A terminal owner can pass the
same check.
Listings and dry runs do not prompt; handover prompts once for the enforced indexes it moves.
`fleetwatch search --all` does not prompt. It skips each index that needs a presence check and
reports the count, so that index can be searched separately with `--index NAME`.

This boundary guards fleetwatch's own commands. A process running as the same user can still
read index files directly from disk. Use filesystem permissions or encryption if those files
must be protected from other processes running under the same account.

The policy lives at `/Library/Application Support/fleetwatch/policy.toml` on macOS and
`/etc/fleetwatch/policy.toml` elsewhere. fleetwatch trusts its grants and helper settings
only when the file and every parent directory are root-owned and not group- or world-writable.
An untrusted file can still name enforced groups, which restricts access. The
`FLEETWATCH_POLICY_FILE` environment variable can only add enforcement; it cannot replace the
system policy or supply grants, key or helper settings.

## Supported versions

Fixes go to the latest release on the default branch.

## Installing with verified hashes

`pyproject.toml` pins every dependency by version, and `uv.lock` records each
artifact's hash. A plain `pip install` checks neither the hashes nor the spaCy
model wheel, which comes from a GitHub release URL. To install exactly the
locked artifacts, use `uv sync --locked --extra search --extra memory` from a
checkout.
