# AIHub Security Guard

An offline, read-only check for individual developers and small Windows workstations
that use AI agents. It records what is in explicitly selected skill, plugin, or local
MCP source folders, highlights selected risky instructions, and snapshots a few
Windows firewall and proxy settings as categories. It uses Python's standard library,
requires no administrator rights, and makes no outbound network requests.

Use it before enabling an unfamiliar agent extension and again after updates. The
guard is an observation tool. Agent loading and tool permissions are controlled by
the host. This module provides no execution interception, antivirus, endpoint
detection and response, DLP, packet inspection, or proof of clean egress.

## Three-minute quick start

Use Windows and Python 3.12. Run from the module directory in PowerShell. Replace the
example absolute path with the exact project folder the tool may inspect. Pick a
stable label and reuse it for later snapshots.

~~~powershell
python -I -B -S .\guard.py --help
python -I -B -S .\guard.py scan --root 'demo=C:\Projects\Example\skills'
python -I -B -S .\guard.py probe
python -I -B -S .\test_guard.py
~~~

The CLI emits JSON to stdout. If you want a baseline, redirect an initial scan to a
new JSON file **outside the scanned roots** and retain it locally. A later comparison
uses the same label and path. Root binding hashes, relative paths, and file hashes
are sensitive local metadata. Keep reports and approval inputs on the workstation.
Do not upload, share, or commit them.

~~~powershell
python -I -B -S .\guard.py scan --root 'demo=C:\Projects\Example\skills' > baseline.json
python -I -B -S .\guard.py scan --root 'demo=C:\Projects\Example\skills' --baseline baseline.json
~~~

The second run compares SHA-256 of raw bytes, including LF/CRLF differences. Review
all additions, removals and changes. A file hidden by a current coverage gap is
UNKNOWN. A baseline records bytes and scope for comparison. It confers no trust.

### Exit status

| Code | Meaning |
|---|---|
| 0 | Command completed without a flag requiring review under that command's rules. A scan without a baseline reports comparison UNKNOWN. Probe status 0 means a configuration observation was produced. |
| 1 | Static review signal, observed file drift, or file awaiting human approval. |
| 2 | Invalid input, incomplete scan coverage, or unusable requested baseline. Coverage uncertainty takes priority over review signals. |

Inspect the JSON even after status 0. COMPLETE_IN_SCOPE describes the readable,
supported subset. Intentional exclusions are counted as NOT_APPLICABLE. The tool
rejects an all-empty or incomplete baseline for comparison. Static signals are
reasons to review a path. No result classifies a system as infected.

## Match threats to checks

| Developer risk | Check and acceptance evidence |
|---|---|
| Malicious skills, plugins or local MCP sources | Scan an explicitly authorized source directory. Inspect relative paths, marker IDs and UNKNOWN entries. Verify the exact source and fixed version before adopting it. Remote MCP services and binary extensions remain outside scope. |
| Instructions that fetch and execute unfamiliar material | Review every download-to-shell or encoded-command signal. Code examples and security documentation can generate the same signal. The scanner opens files for static inspection and does not follow any command. |
| Permission creep or credential disclosure | Check the agent's tool permissions in its host. The scanner skips common credential and private names before opening them and emits no matched text. It cannot determine whether a benign-looking file contains sensitive data. |
| Drift in agent files or local network settings | Compare a fresh byte inventory with the saved baseline. Use probe to record local persisted firewall flags and whether the configured user proxy endpoint is loopback, non-loopback, a hostname, or mixed. |
| Unexpected direct traffic | Use host policy and a separately authorized test plan if required. The probe performs no DNS lookup, endpoint handshake or traffic collection. An address category and persistent firewall flag cannot establish effective egress or inbound reachability. |

## Human approval

The review command rescans and accepts two separate local JSON inputs. Start with
an empty records array in each to see the pending count.

~~~json
{"records": []}
~~~

An evidence record contains root (the chosen label), path (the reported relative
path), sha256, pinned_version (a full 40- or 64-hex version identifier),
source_evidence (a safe reference to independent evidence),
independent_verification (PASS after human verification), and signature
(PASS, ABSENT, or NOT_APPLICABLE). Keep authentication material out of evidence.
A machine-local copy or identical bytes under another root do not establish
publisher identity. Fix version identifiers and file hash together.

An approval record contains root, path, sha256, pinned_version, manifest_sha256
(from the scan), reviewer, sequence, and decision (APPROVE or REVOKE). Append with
contiguous sequence numbers starting at 1. One file's approval cannot be inherited
by a different root or path. To revoke, append REVOKE. Store the two files under
appropriate filesystem access controls and version them separately from the module.
An ordered record is not an authenticated append-only log.

~~~powershell
python -I -B -S .\guard.py review --root 'demo=C:\Projects\Example\skills' --evidence evidence.json --approvals approvals.json
~~~

File approval is contingent on a current matching, complete in-scope scan and
matching independent evidence and manifest. For rollback to previously approved
bytes, revoke the prior approval first if it should no longer apply.

See [SECURITY.md](SECURITY.md) for the threat model and limitations.
