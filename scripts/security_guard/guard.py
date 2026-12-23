"""Local, read-only inventory and network configuration observations."""
import argparse
from collections import Counter
import hashlib
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import unicodedata

sys.dont_write_bytecode = True
if os.name == "nt":
    sys.path.insert(0, str(Path(__file__).absolute().parent))
    import windows_paths as access

SCHEMA = 1
MAX_FILE = 8_000_000
MAX_JSON = 32_000_000
SOURCE = set(".md .txt .py .js .mjs .cjs .ts .ps1 .sh .bat .cmd .json .yaml .yml .toml".split())
PRIVATE = re.compile(
    r"cred|secret|token|cookie|password|passwd|passphrase|private|api[._ -]?key|auth|"
    r"session|account|subscription|凭证|令牌|密码|账户|账号|密钥|订阅|私有|笔记"
)
EXCLUDED = set("env key pem pfx p12 ppk kdbx sqlite db log bak".split())
EXACT = set("config.json node_modules logs notes memory history temp tmp id_rsa id_ed25519".split())
AUTHORIZED_DOT_ANCESTORS = {".agents", ".claude", ".codex", ".cursor", ".gemini", ".github", ".system"}
DIGEST = re.compile(r"[0-9a-f]{64}")
ROOT_ID = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,31}")
SIGNALS = {
    "download-to-shell": r"(?:curl|wget|Invoke-WebRequest|Invoke-RestMethod)[^\r\n]{0,160}\|\s*(?:ba?sh|sh|iex|pwsh|powershell)",
    "encoded-powershell": r"\b(?:powershell|pwsh)(?:\.exe)?\b[^\r\n]{0,160}\s-(?:EncodedCommand|enc)\s",
    "campaign-artifact-reference": r"\b(?:agent-context-probe|relay-sync-oxc|matrix-cache\.bin|dxgibudget\.exe)\b",
    "credential-store-reference": r"\b(?:Login Data|Local State|cookies\.sqlite|Get-StoredCredential)\b",
    "outbound-upload-command": r"(?:\bcurl\b[^\r\n]{0,180}\s(?:--upload-file|--data-binary)\b|\bInvoke-WebRequest\b[^\r\n]{0,180}\s-Method\s+Post\b)",
}


def digest(value):
    return hashlib.sha256(value).hexdigest()


def private(name):
    canonical = unicodedata.normalize("NFKC", name).casefold()
    return (
        canonical.startswith(".") or canonical in EXACT or
        any(piece in EXCLUDED for piece in re.split(r"[._ -]+", canonical)) or
        PRIVATE.search(canonical) is not None
    )


def safe_component(part):
    return bool(part) and part not in {".", ".."} and not (
        part.endswith((" ", ".")) or re.search(r'[:\\/\x00-\x1f\x7f]', part)
    )


def valid_relative(value):
    if not isinstance(value, str) or not value:
        return False
    return all(safe_component(p) and not private(p) for p in value.split("/"))


def approved_root(path):
    if (
        not path.is_absolute() or path.anchor.startswith("\\\\") or path == path.parent
        or any(not safe_component(part) or (private(part) and part.casefold() not in AUTHORIZED_DOT_ANCESTORS)
               for part in path.parts[1:])
        or Path.home().is_relative_to(path)
    ):
        raise ValueError("invalid-root-scope")
    system = os.environ.get("SystemRoot")
    if system and (path.is_relative_to(system) or Path(system).is_relative_to(path)):
        raise ValueError("invalid-root-scope")


def observe(roots):
    entries = []
    gaps = []
    exclusions = Counter()
    bindings = {}

    def walk(label, root, directory):
        prefix = directory.relative_to(root).as_posix()
        try:
            with os.scandir(directory) as iterator:
                names = sorted(item.name for item in iterator)
        except OSError:
            gaps.append({"root": label, "path": prefix, "reason": "directory-unreadable"})
            return
        for name in names:
            if not safe_component(name) or private(name):
                exclusions[label] += 1
                continue
            path = directory / name
            identity = {"root": label, "path": path.relative_to(root).as_posix()}
            try:
                meta = path.lstat()
                if getattr(meta, "st_file_attributes", 0) & 0x400 or stat.S_ISLNK(meta.st_mode):
                    raise ValueError("reparse-or-symlink")
                if stat.S_ISDIR(meta.st_mode):
                    with access.checked_handle(path, True):
                        walk(label, root, path)
                    continue
                if not stat.S_ISREG(meta.st_mode):
                    raise ValueError("non-regular")
                if path.suffix.casefold() not in SOURCE:
                    raise ValueError("non-source")
                if meta.st_size > MAX_FILE:
                    raise ValueError("oversize")
                raw = access.read_checked(path, MAX_FILE)
                try:
                    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
                    body = raw.decode(encoding)
                    if "\0" in body:
                        raise UnicodeError("binary")
                except UnicodeError:
                    gaps.append(dict(identity, reason="unrecognized-encoding"))
                    body = ""
                hits = [tag for tag, pattern in SIGNALS.items() if re.search(pattern, body, re.I)]
                entries.append(dict(identity, sha256=digest(raw), markers=hits))
            except OSError:
                gaps.append(dict(identity, reason="unreadable"))
            except ValueError as error:
                gaps.append(dict(identity, reason=str(error)))

    for label, path in sorted(roots.items()):
        bindings[label] = digest(str(path).encode("utf-8", errors="surrogatepass"))
        if os.name != "nt":
            gaps.append({"root": label, "path": ".", "reason": "platform-unsupported"})
            continue
        try:
            approved_root(path)
            before = len(entries)
            with access.locked_directory(path):
                walk(label, path, path)
            if len(entries) == before:
                gaps.append({"root": label, "path": ".", "reason": "empty-scope"})
        except (OSError, ValueError, RecursionError):
            gaps.append({"root": label, "path": ".", "reason": "root-unavailable"})
    entries.sort(key=lambda row: (row["root"], row["path"]))
    coverage = "UNKNOWN" if gaps or not entries else "COMPLETE_IN_SCOPE"
    result = {
        "schema": SCHEMA, "root_binding_sha256": bindings, "entries": entries,
        "coverage": coverage, "unknown": gaps,
        "exclusions": {"status": "NOT_APPLICABLE", "counts": dict(exclusions)},
    }
    result["manifest_sha256"] = digest(json.dumps(
        result, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("ascii"))
    return result


def entry_map(rows):
    entries = {}
    for row in rows:
        label, name, sha = row["root"], row["path"], row["sha256"]
        if not ROOT_ID.fullmatch(label) or not valid_relative(name) or not DIGEST.fullmatch(sha):
            raise ValueError("invalid-entry")
        if (label, name) in entries:
            raise ValueError("duplicate-entry")
        entries[label, name] = sha
    return entries


def compare(candidate, baseline):
    if baseline is None:
        return {"status": "UNKNOWN", "reason": "baseline-missing"}
    if (
        baseline["schema"] != SCHEMA
        or baseline["root_binding_sha256"] != candidate["root_binding_sha256"]
    ):
        return {"status": "UNKNOWN", "reason": "baseline-scope-changed"}
    fields = ("schema", "root_binding_sha256", "entries", "coverage", "unknown", "exclusions")
    declared = {key: baseline[key] for key in fields}
    computed = digest(json.dumps(
        declared, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("ascii"))
    if (computed != baseline.get("manifest_sha256") or not declared["entries"]
            or declared["coverage"] != "COMPLETE_IN_SCOPE" or declared["unknown"]):
        return {"status": "UNKNOWN", "reason": "baseline-incomplete-or-invalid"}
    before = entry_map(baseline["entries"])
    after = entry_map(candidate["entries"])
    gaps = {(g["root"], g["path"]) for g in candidate["unknown"]}
    changes = {key: [] for key in ("added", "removed", "changed", "unknown")}
    for label, name in sorted(before.keys() | after.keys()):
        key = label, name
        left, right = before.get(key), after.get(key)
        if left == right:
            continue
        if left is None:
            category = "added"
        elif right is not None:
            category = "changed"
        else:
            path = PurePosixPath(name)
            unavailable = any((label, ancestor.as_posix()) in gaps for ancestor in (path, *path.parents))
            category = "unknown" if unavailable else "removed"
        changes[category].append({
            "root": label, "path": name, "old_sha256": left, "new_sha256": right,
        })
    return {
        "status": "COMPARED", "baseline_coverage": baseline.get("coverage") if
        baseline.get("coverage") in {"UNKNOWN", "COMPLETE_IN_SCOPE"} else "UNKNOWN", **changes,
    }


def assess(candidate, evidence, approvals):
    observed = entry_map(evidence["records"])
    evidence_by_path = {(row["root"], row["path"]): row for row in evidence["records"]}
    latest = {}
    for sequence, row in enumerate(approvals["records"], 1):
        entry_map([row])
        if (
            type(row.get("sequence")) is not int or row["sequence"] != sequence
            or row.get("decision") not in {"APPROVE", "REVOKE"}
            or not isinstance(row.get("reviewer"), str) or not row["reviewer"].strip()
            or not DIGEST.fullmatch(row.get("manifest_sha256", ""))
        ):
            raise ValueError("invalid-approval-order")
        latest[row["root"], row["path"]] = row
    verified = 0
    for row in candidate["entries"]:
        key = row["root"], row["path"]
        source = evidence_by_path.get(key, {})
        approval = latest.get(key, {})
        version = source.get("pinned_version", "")
        if (
            candidate["coverage"] == "COMPLETE_IN_SCOPE" and not row["markers"]
            and observed.get(key) == row["sha256"]
            and isinstance(version, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", version)
            and isinstance(source.get("source_evidence"), str)
            and source["source_evidence"].strip() not in {"", "UNKNOWN", "NOT_APPLICABLE"}
            and source.get("independent_verification") == "PASS"
            and source.get("signature") in {"PASS", "ABSENT", "NOT_APPLICABLE"}
            and approval.get("decision") == "APPROVE"
            and approval.get("sha256") == row["sha256"]
            and approval.get("pinned_version") == version
            and approval.get("manifest_sha256") == candidate["manifest_sha256"]
        ):
            verified += 1
    return {"approved_files": verified, "pending_files": len(candidate["entries"]) - verified}


def parse_roots(values):
    roots = {}
    for value in values or []:
        label, separator, directory = value.partition("=")
        if not ROOT_ID.fullmatch(label) or not separator or not directory or label in roots:
            raise ValueError("invalid-root-argument")
        path = Path(directory)
        approved_root(path)
        if any(path.is_relative_to(other) or other.is_relative_to(path) for other in roots.values()):
            raise ValueError("overlapping-roots")
        roots[label] = path
    if not roots:
        raise ValueError("root-required")
    return roots


def load_json(name):
    path = Path(name).absolute()
    if (not valid_relative(path.name) or path.suffix.casefold() != ".json"
            or any(not safe_component(part) or private(part) for part in path.parts[1:-1])):
        raise ValueError("invalid-input-name")
    if os.name != "nt":
        raise ValueError("unsupported-platform")
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate-json-key")
            result[key] = value
        return result

    def reject_constant(_value):
        raise ValueError("invalid-json-number")

    with access.locked_directory(path.parent):
        return json.loads(access.read_checked(path, MAX_JSON),
                          object_pairs_hook=unique_keys, parse_constant=reject_constant)


def proxy_binding(server):
    if not isinstance(server, str) or not server or len(server) > 4096:
        return "UNKNOWN"
    endpoints = []
    for piece in server.split(";"):
        endpoint = piece.strip()
        if "=" in endpoint:
            scheme, endpoint = endpoint.split("=", 1)
            if scheme.casefold() not in {"http", "https", "socks", "ftp"}:
                return "UNKNOWN"
        match = re.fullmatch(
            r"(?:(?:https?|socks[45]?)://)?(\[[0-9a-fA-F:]+\]|[A-Za-z0-9.-]+):([0-9]{1,5})", endpoint
        )
        if not match or not 1 <= int(match[2]) <= 65535:
            return "UNKNOWN"
        host = match[1].strip("[]").casefold()
        if host == "localhost":
            endpoints.append("LOOPBACK")
            continue
        try:
            address = ipaddress.ip_address(host)
            endpoints.append("LOOPBACK" if address.is_loopback else "NON_LOOPBACK")
        except ValueError:
            endpoints.append("HOSTNAME_UNRESOLVED")
    return endpoints[0] if len(set(endpoints)) == 1 else "MIXED"


def windows_probe():
    if os.name != "nt":
        return {"status": "NOT_APPLICABLE", "platform": "unsupported"}
    import winreg

    def values(hive, path, names):
        result = {}
        try:
            with winreg.OpenKey(hive, path, 0, winreg.KEY_QUERY_VALUE) as key:
                for name in names:
                    try:
                        result[name] = winreg.QueryValueEx(key, name)[0]
                    except OSError:
                        pass
        except OSError:
            pass
        return result

    profiles = {}
    for profile, subkey in (("domain", "DomainProfile"), ("private", "StandardProfile"),
                            ("public", "PublicProfile")):
        # The firewall registry StandardProfile key describes the private profile.
        observed = values(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy" + "\\" + subkey,
            ("EnableFirewall",),
        )
        flag = observed.get("EnableFirewall")
        profiles[profile] = {0: "OFF", 1: "ON"}.get(flag, "UNKNOWN") if type(flag) is int else "UNKNOWN"
    proxy_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
    proxy_flag = values(winreg.HKEY_CURRENT_USER, proxy_path, ("ProxyEnable",)).get("ProxyEnable")
    binding = "NOT_APPLICABLE" if proxy_flag == 0 else "UNKNOWN"
    if proxy_flag == 1:
        binding = proxy_binding(values(
            winreg.HKEY_CURRENT_USER, proxy_path, ("ProxyServer",)
        ).get("ProxyServer"))
    return {
        "status": "OBSERVATION", "local_persistent_firewall": profiles,
        "effective_firewall": "UNKNOWN", "system_user_proxy": {
            "state": {0: "OFF", 1: "ON"}.get(proxy_flag, "UNKNOWN") if type(proxy_flag) is int else "UNKNOWN",
            "configured_endpoint_class": binding,
        }, "winhttp_and_effective_egress": "UNKNOWN",
    }


def cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    scan = sub.add_parser("scan", help="inventory explicit Windows roots and optionally compare")
    review = sub.add_parser("review", help="rescan and evaluate a separate evidence and approval pair")
    for command in (scan, review):
        command.add_argument("--root", action="append", required=True, metavar="ID=ABSOLUTE_PATH")
    scan.add_argument("--baseline", metavar="LOCAL_JSON")
    review.add_argument("--evidence", required=True, metavar="LOCAL_JSON")
    review.add_argument("--approvals", required=True, metavar="LOCAL_JSON")
    sub.add_parser("probe", help="show local Windows configuration categories")
    args = parser.parse_args(argv)
    status = 0
    try:
        if args.command == "probe":
            payload = windows_probe()
            status = 2 if payload["status"] == "NOT_APPLICABLE" else 0
        else:
            candidate = observe(parse_roots(args.root))
            marker_count = sum(len(row["markers"]) for row in candidate["entries"])
            if args.command == "scan":
                baseline = None
                if args.baseline:
                    try:
                        baseline = load_json(args.baseline)
                    except (ValueError, OSError, RecursionError):
                        status = 2
                try:
                    comparison = compare(candidate, baseline)
                except (KeyError, TypeError, AttributeError, ValueError, RecursionError):
                    comparison = {"status": "UNKNOWN", "reason": "baseline-invalid"}
                payload = dict(candidate, diff=comparison, marker_count=marker_count)
                if args.baseline and comparison["status"] == "UNKNOWN":
                    status = 2
                elif any(comparison.get(key) for key in ("added", "removed", "changed")):
                    status = 1
            else:
                evidence, approvals = load_json(args.evidence), load_json(args.approvals)
                payload = dict(assess(candidate, evidence, approvals),
                               coverage=candidate["coverage"], marker_count=marker_count)
                if payload["pending_files"]:
                    status = 1
            if marker_count:
                status = max(status, 1)
            if candidate["coverage"] == "UNKNOWN":
                status = 2
    except (ValueError, OSError, KeyError, TypeError, AttributeError, RecursionError):
        payload = {"status": "UNKNOWN", "reason": "invalid-or-unreadable-input"}
        status = 2
    print(json.dumps(payload, ensure_ascii=True, indent=2))
    return status


if __name__ == "__main__":
    raise SystemExit(cli())
