# Threat model and operational boundaries

The user controls the root list and local evidence. Files inside the roots and
snapshot JSON are untrusted inputs. Use a dedicated source directory whose files you
have authority to inspect. Never select a drive, home directory, or credential
directory. An explicit root authorizes local reads of the supported files it
contains. The tool does not write to roots, configure the firewall, or add any
background process.

Windows reads use non-reparse handles. Ancestor directory handles stay open during
enumeration and reading, deny share-delete, and are checked against the resolved
path. Source file handles check type, link count, final path, and length before
reading. This rejects known reparse points, junctions, symlinks, multiply linked files,
device or network paths, alternate stream syntax, and paths that fail exact resolved
identity. Use the path's actual case. Do not run during installation or sync.
This is a bounded inspection, not atomic filesystem snapshotting or a defense
against privileged changes, kernel drivers, and all concurrent filesystem changes.

Filename rules deliberately err on the side of refusing reads. They can skip
legitimate helpers with names resembling credentials. Arbitrarily named files may
still contain secrets; keep such data out of the designated source folders. Reports
contain relative paths, file hashes, and a digest binding local root locations.
Treat all three as sensitive local metadata. Do not upload, share, or commit
reports, baselines, or approval inputs.
Directory names, excluded content and binary files are never evaluated as code.
Unsupported formats, archives, ambiguous encodings, unreadable files, failed roots,
and oversize files remain UNKNOWN. Content matching is lexical and limited to
recognized text formats. Obfuscation, runtime fetching, dependencies, cross-file
instructions and historical behavior can escape detection. Absence of a marker
is an observation about this scan, not a security conclusion.

The Windows probe reads local persisted profile configuration and the current
user's proxy flag. If enabled, it classifies the configured proxy value locally
without returning raw hosts, userinfo, ports or addresses. Effective firewall
policy, active profile, WinHTTP, PAC, DNS, IPv6, WebRTC and application egress
remain unverified. An endpoint's loopback category does not verify its listener or
rule out forwarding. An optional future live comparison would require explicit
opt-in, a fixed reviewed endpoint, no user credentials or cookies, comparison-only
output, and separate authorization for connection-loss tests. A required proxy
path should fail closed during tests rather than quietly use direct routing.

## Design references

- Least privilege, tool boundaries and provenance. [OWASP AI Agent Security Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/AI_Agent_Security_Cheat_Sheet.html)
- Threat categories for skill distribution. [OWASP Agentic Skills Top 10](https://owasp.org/projects/agentic-skills-top-10)
- Static scanner design reference. This module does not install or incorporate its code. [Cisco Skill Scanner](https://github.com/cisco-ai-defense/skill-scanner)
- Independent verification of source claims. The guard does not attest to a SLSA level. [SLSA v1.2 source verification](https://slsa.dev/spec/v1.2/verifying-source)
- Secure development and release review. [NIST SSDF SP 800-218](https://csrc.nist.gov/pubs/sp/800/218/final)
- Windows operational guidance for separately authorized logging. [Microsoft firewall logging](https://learn.microsoft.com/en-us/windows/security/operating-system-security/network-security/windows-firewall/configure-logging)
- Preserve repository secret protection during release. [GitHub push protection](https://docs.github.com/en/code-security/concepts/secret-security/push-protection)
