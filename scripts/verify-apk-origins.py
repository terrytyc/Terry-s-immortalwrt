"""Reconcile selected APK bytes with the package manifest of the delivered image."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import luci_cohort
import core_releases


def require(condition, message):
    if not condition:
        raise ValueError(message)


def installed_packages(database):
    records = {}
    for stanza in database.read_text(encoding="utf-8").split("\n\n"):
        if not stanza.strip():
            continue
        fields = {}
        directory = ""
        for line in stanza.splitlines():
            if line.startswith("F:"):
                directory = line[2:].strip("/")
            if line.startswith("R:"):
                require(directory + "/" + line[2:] not in core_releases.ADGUARD_FILES,
                        "An APK contains an AdGuard Home core or active receipt")
            if line[:2] in {"P:", "V:", "A:", "C:"}:
                key, value = line.split(":", 1)
                require(value and key not in fields, "Invalid package field in the installed database.")
                fields[key] = value
        require(fields.keys() == {"P", "V", "A", "C"} and fields["P"] not in records,
                "Incomplete or duplicate installed package.")
        records[fields["P"]] = fields
    require(records, "Empty installed APK database.")
    return records


def payload_identities(root, archives):
    # apk mkndx computes the full ADB metadata digest from each actual archive.
    # This is different from both the archive SHA256 and apk adbdump's internal info.hashes.
    apk = root / "staging_dir/host/bin/apk"
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "packages.adb"
        subprocess.run([apk, "mkndx", "--allow-untrusted", "--output", index, *archives],
                       check=True, stdout=subprocess.DEVNULL)
        data = json.loads(subprocess.check_output([apk, "adbdump", "--format", "json", index]))
    identities = {}
    for entry in data["packages"]:
        key = (entry["name"], entry["version"], entry["arch"])
        require(key not in identities, f"Duplicate APK identity for {entry['name']}.")
        identities[key] = entry["hashes"]
    return identities


def verify_passwall(packages):
    main, zh = "luci-app-passwall", "luci-i18n-passwall-zh-cn"
    pair = {p["name"]: p for p in packages if p["name"] in (main, zh)}
    if not pair:
        return
    require(len(pair) == 2 and all(p["kind"] == "third-party" and p["arch"] == "noarch" for p in pair.values()),
            "Incomplete PassWall release pair")
    version = pair[zh]["version"]
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
            and re.fullmatch(re.escape(version) + r"-r[0-9]+", pair[main]["version"])
            and pair[main]["source"].rsplit("/", 1)[0] == pair[zh]["source"].rsplit("/", 1)[0],
            "PassWall translation and main package must come from the same release")


def collect(root, manifest, database):
    receipt = json.loads((root / ".terry-apk-origins.json").read_bytes())
    require(receipt.get("schema") == 1, "Unexpected APK origins schema.")
    by_identity = {}
    for row in receipt["packages"]:
        key = (row["name"], row["version"])
        require(row["kind"] in {"source", "official", "third-party", "upstream-core"} and row["source"]
                and row["arch"] in {"noarch", "x86_64"} and row.get("path")
                and all(re.fullmatch(r"[0-9a-f]{64}", row[field]) for field in ("sha256", "index_hash")),
                f"Invalid origin for {key}.")
        old = by_identity.setdefault(key, row)
        require(all(old[field] == row[field] for field in ("sha256", "index_hash", "arch", "kind", "source")),
                f"Conflicting APK origins for {key}.")
    installed = installed_packages(database)
    require(not installed.keys() & core_releases.LEGACY, "Unexpected legacy AdGuard Home package")
    packages = []
    archives = []
    seen = set()
    for line in manifest.read_text().splitlines():
        name, separator, version = line.partition(" - ")
        require(separator and name and version and name not in seen, "Invalid image package manifest.")
        seen.add(name)
        row = by_identity.get((name, version))
        require(row, f"No matching APK provenance for installed {name} {version}.")
        record = installed.get(name)
        require(record and record["V"] == version and record["A"] == row["arch"],
                f"Installed package version or architecture disagrees with the manifest or receipt for {name}.")
        # apk-tools writes the first 20 bytes of the index identity in its legacy Q1 base64 representation.
        identity = "Q1" + base64.b64encode(bytes.fromhex(row["index_hash"])[:20]).decode("ascii")
        require(record["C"] == identity, f"Installed APK identity disagrees with its verified provider for {name}.")
        relative = Path(row["path"])
        require(not relative.is_absolute() and ".." not in relative.parts, f"Invalid APK path for {name}.")
        apk = (root / relative).resolve(strict=True)
        require(apk.is_relative_to(root / "bin") and apk.is_file() and apk.suffix == ".apk",
                f"Invalid installed APK path for {name}.")
        with apk.open("rb") as f:
            require(hashlib.file_digest(f, "sha256").hexdigest() == row["sha256"],
                    f"APK bytes changed during image assembly for {name}.")
        archives.append(apk)
        packages.append({k: v for k, v in row.items() if k != "path"})
    require(packages, "Empty firmware manifest.")
    require(seen == installed.keys(), "Image package manifest and installed APK database list different packages.")
    verify_passwall(packages)
    if seen & core_releases.MANAGER:
        manager = [p for p in packages if p["name"] in core_releases.MANAGER]
        gh = core_releases.github
        versions = {p["name"]: p["version"] for p in manager}
        version = versions.get(gh.MANAGER_ZH, "")
        require(gh.belongs("adguardhome", "v" + version) and versions.get(gh.MANAGER_MAIN) == version + "-r1" and
                all(p["kind"] == "third-party" and p["arch"] == ("x86_64" if p["name"] == gh.MANAGER_MAIN else "noarch")
                    and p["source"] == gh.public_url("terrytyc/luci-app-adguardhome", "v" + version,
                                                     gh.manager_asset(p["name"], version))
                    for p in manager), "Unexpected AdGuard Home Manager provider")
    luci_cohort.verify(root, packages)
    cores = {p["name"]: p for p in packages if p["kind"] == "upstream-core"}
    selected = core_releases.selected(root) if (root / ".config").exists() else {}
    require(cores.keys() == selected.keys() and all(
        cores[n]["version"] == data["version"] and cores[n]["source"] == data["url"]
        and cores[n]["arch"] == "x86_64" for n, data in selected.items()), "Unexpected upstream core provider.")
    expected = {(r["name"], r["version"], r["arch"]): r["index_hash"] for r in packages}
    require(payload_identities(root, archives) == expected, "APK archive metadata differs from the verified origins.")
    return sorted(packages, key=lambda row: row["name"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "manifest", "installed_db", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    packages = collect(args.root.resolve(), args.manifest, args.installed_db)
    counts = {kind: sum(p["kind"] == kind for p in packages)
              for kind in ("official", "third-party", "source", "upstream-core")}
    result = {"schema": 1, "counts": counts, "packages": packages}
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    message = ("成品已安装 %d 个包，官方稳定 APK %d 个，指定上游发布 APK %d 个，源码构建 %d 个，上游核心本地封装 %d 个。"
               % (len(packages), counts["official"], counts["third-party"], counts["source"], counts["upstream-core"]))
    print(message)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as f:
            print(message, file=f)


if __name__ == "__main__":
    main()
