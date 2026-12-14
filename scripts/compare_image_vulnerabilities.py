"""Enforce absolute or PR-differential policy on complete Trivy image reports."""

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Accept both image families when comparing candidates and historical baselines.
SUPPORTED_OS_FAMILIES = {"alpine", "debian"}
SEVERITIES = {"UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL"}


@dataclass(frozen=True, order=True)
class Finding:
    ecosystem: str
    scope: str
    package: str
    version: str
    advisory: str
    severity: str
    fixed_version: str = field(compare=False)


@dataclass(frozen=True)
class Report:
    scanner_version: str
    findings: frozenset[Finding]


def required_text(value, description):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing or invalid {description}")
    return value


def package_version(package, ecosystem):
    version = required_text(package.get("Version"), "package version")
    if ecosystem == "debian":
        # Trivy splits dpkg inventory versions into epoch, upstream version,
        # and Debian revision, but findings contain the complete version.
        release = package.get("Release", "")
        epoch = package.get("Epoch", 0)
        if not isinstance(release, str):
            raise ValueError("Invalid Debian package release")
        if type(epoch) is not int or epoch < 0:
            raise ValueError("Invalid Debian package epoch")
        if release:
            version = f"{version}-{release}"
        if epoch:
            version = f"{epoch}:{version}"
    return version


def parse_report(data):
    if not isinstance(data, dict) or data.get("SchemaVersion") != 2:
        raise ValueError("Expected a Trivy schema 2 report")
    if data.get("ArtifactType") != "container_image":
        raise ValueError("Expected a container image report")
    scanner = data.get("Trivy")
    if not isinstance(scanner, dict):
        raise ValueError("Missing scanner metadata")
    scanner_version = required_text(scanner.get("Version"), "scanner version")
    metadata = data.get("Metadata")
    if not isinstance(metadata, dict) or not isinstance(metadata.get("OS"), dict):
        raise ValueError("Missing operating-system metadata")
    os_info = metadata["OS"]
    os_family = required_text(os_info.get("Family"), "operating-system family")
    if os_family not in SUPPORTED_OS_FAMILIES or os_info.get("EOSL"):
        raise ValueError("Expected a supported Alpine or Debian image")
    os_version = required_text(os_info.get("Name"), "operating-system version")
    results = data.get("Results")
    if not isinstance(results, list) or not results:
        raise ValueError("Missing scan results")

    findings = set()
    scanned_types = set()
    for result in results:
        if not isinstance(result, dict):
            raise ValueError("Invalid scan result")
        ecosystem = required_text(result.get("Type"), "package ecosystem")
        target = required_text(result.get("Target"), "scan target")
        packages = result.get("Packages")
        if not isinstance(packages, list) or not packages:
            raise ValueError(f"Missing package inventory for {ecosystem}")
        inventory = set()
        for package in packages:
            if not isinstance(package, dict):
                raise ValueError("Invalid package inventory entry")
            inventory.add(
                (
                    required_text(package.get("Name"), "package name"),
                    package_version(package, ecosystem),
                )
            )
        scanned_types.add(ecosystem)
        vulnerabilities = result.get("Vulnerabilities", [])
        if not isinstance(vulnerabilities, list):
            raise ValueError("Invalid vulnerability list")
        for vulnerability in vulnerabilities:
            if not isinstance(vulnerability, dict):
                raise ValueError("Invalid vulnerability entry")
            severity = vulnerability.get("Severity")
            if not isinstance(severity, str) or severity not in SEVERITIES:
                raise ValueError("Missing or invalid vulnerability severity")
            name = required_text(vulnerability.get("PkgName"), "affected package")
            version = required_text(
                vulnerability.get("InstalledVersion"), "affected version"
            )
            advisory = required_text(vulnerability.get("VulnerabilityID"), "advisory")
            if (name, version) not in inventory:
                raise ValueError("Finding is absent from the scanned package inventory")
            if severity not in {"HIGH", "CRITICAL"}:
                continue
            # OS Target contains the image tag, which differs for base/candidate.
            scope = f"{os_family}:{os_version}" if ecosystem == os_family else target
            package_path = vulnerability.get("PkgPath", "")
            if not isinstance(package_path, str):
                raise ValueError("Invalid affected package path")
            findings.add(
                Finding(
                    ecosystem,
                    f"{scope}:{package_path}",
                    name,
                    version,
                    advisory,
                    severity,
                    vulnerability.get("FixedVersion") or "no fix listed",
                )
            )
    if not {os_family, "node-pkg", "python-pkg"}.issubset(scanned_types):
        raise ValueError("Incomplete OS, Node, or Python vulnerability coverage")
    return Report(scanner_version, frozenset(findings))


def compare_reports(candidate, baseline=None):
    if baseline is not None and candidate.scanner_version != baseline.scanner_version:
        raise ValueError("Baseline and candidate scanner versions differ")
    previous = baseline.findings if baseline is not None else frozenset()
    return {
        "introduced": candidate.findings - previous,
        "existing": candidate.findings & previous,
        "resolved": previous - candidate.findings,
    }


def image_annotation(candidate, comparison, baseline):
    title = "title=Image release readiness"
    if not candidate.findings:
        return f"::notice {title}::Candidate passes the image vulnerability gate."

    verdict = "Publication blocked by the image gate."
    if baseline is not None:
        new = len(comparison["introduced"])
        inherited = len(comparison["existing"])
        verdict += f" New: {new}, inherited: {inherited}."
    packages = sorted(
        {
            f"{finding.package} {finding.version} (fix: {finding.fixed_version})"
            for finding in candidate.findings
        }
    )
    message = verdict + " " + ", ".join(packages)
    # Escape workflow-command data sourced from the scan report.
    message = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::warning {title}::{message}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--pr-annotation", action="store_true")
    args = parser.parse_args()
    try:
        candidate = parse_report(json.loads(args.candidate.read_text()))
        baseline = (
            parse_report(json.loads(args.baseline.read_text()))
            if args.baseline is not None
            else None
        )
        comparison = compare_reports(candidate, baseline)
        mode = "PR comparison" if baseline is not None else "absolute gate"
        lines = [f"## Image vulnerabilities ({mode})", ""]
        for category, findings in comparison.items():
            lines.append(
                f"{category.capitalize()}: {len(findings)} high/critical findings"
            )
            for finding in sorted(findings):
                # JSON escaping keeps package names and paths on one log line.
                lines.append(f"- {json.dumps(finding.__dict__, sort_keys=True)}")
        if comparison["existing"]:
            lines += ["", "Existing findings remain tracked and still block releases."]
        if args.pr_annotation:
            print(image_annotation(candidate, comparison, baseline))
        status = int(bool(comparison["introduced"]))
    except (OSError, ValueError) as error:
        lines = [f"Image vulnerability check failed: {error}"]
        status = 2
    message = "\n".join(lines) + "\n"
    print(message, end="")
    if args.summary is not None:
        with args.summary.open("a") as summary:
            summary.write(message)
    return status


if __name__ == "__main__":
    sys.exit(main())
