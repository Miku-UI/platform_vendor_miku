#!/usr/bin/env python3
# Copyright (C) 2012-2013, The CyanogenMod Project
# Copyright (C) 2012-2015, SlimRoms Project
# Copyright (C) 2016-2017, AOSiP
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import base64
import datetime
import glob
import json
import netrc
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

DEBUG = False

CUSTOM_LOCAL_MANIFEST = ".repo/local_manifests/diva.xml"
CUSTOM_DEFAULT_REVISION = os.getenv("ROOMSERVICE_DEFAULT_BRANCH", "Cinderella_v2")
CUSTOM_DEPENDENCIES = "miku.dependencies"
ORG_MANIFEST = "diva"
ORG_DISPLAY = "Diva-Room"
DEFAULT_ORG_FETCH = "https://github.com/Diva-Room"
HTTP_TIMEOUT = 30
GIT_TIMEOUT = 30


def debug(*args, **kwargs):
    if DEBUG:
        print(*args, **kwargs)


def default_revision():
    """Return the active target branch, allowing runtime env overrides."""
    return os.getenv("ROOMSERVICE_DEFAULT_BRANCH") or CUSTOM_DEFAULT_REVISION


def add_auth(req):
    """Attach GitHub API headers and token or netrc credentials if present."""
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "miku-roomservice")

    token = (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or "").strip()
    if token:
        req.add_header("Authorization", f"Bearer {token}")
        return

    try:
        auth = netrc.netrc().authenticators("api.github.com")
    except (FileNotFoundError, netrc.NetrcParseError, OSError):
        auth = None
    if auth and (auth[0] is not None or auth[2] is not None):
        creds = f"{auth[0] or ''}:{auth[2] or ''}".encode("utf-8")
        encoded = base64.b64encode(creds).decode("ascii")
        req.add_header("Authorization", f"Basic {encoded}")


def _extract_error_message(body):
    if not body:
        return ""
    try:
        data = json.loads(body)
    except ValueError:
        return ""
    if isinstance(data, dict):
        msg = data.get("message")
        if isinstance(msg, str):
            return msg.strip()
    return ""


def github_get_json(url):
    """Fetch JSON from GitHub REST API, reporting rate limits cleanly."""
    req = urllib.request.Request(url)
    add_auth(req)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        msg = _extract_error_message(body)
        remaining = exc.headers.get("X-RateLimit-Remaining") if exc.headers else None
        if exc.code == 403 and (remaining == "0" or "rate limit" in body.lower()):
            reset_hdr = exc.headers.get("X-RateLimit-Reset") if exc.headers else None
            reset_info = ""
            if reset_hdr:
                try:
                    reset_ts = int(reset_hdr)
                except ValueError:
                    reset_ts = None
                if reset_ts is not None:
                    reset_str = datetime.datetime.fromtimestamp(reset_ts).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )
                    reset_info = f" (resets at {reset_str})"
            print(
                f"GitHub API rate limit exceeded{reset_info}. "
                f"Set GITHUB_TOKEN or add the repository to {CUSTOM_LOCAL_MANIFEST}.",
                file=sys.stderr,
            )
        else:
            detail = f": {msg}" if msg else ""
            print(
                f"GitHub API request failed: HTTP {exc.code} {exc.reason}{detail}",
                file=sys.stderr,
            )
        return None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        print(f"GitHub API request failed: {exc}", file=sys.stderr)
        return None


def indent(elem, level=0):
    """In-place XML pretty formatter."""
    i = "\n" + "  " * level
    if len(elem):
        if not elem.text or not elem.text.strip():
            elem.text = i + "  "
        if not elem.tail or not elem.tail.strip():
            elem.tail = i
        for child in elem:
            indent(child, level + 1)
        if not elem.tail or not elem.tail.strip():
            elem.tail = i
    else:
        if level and (not elem.tail or not elem.tail.strip()):
            elem.tail = i


def load_manifest(manifest):
    """Load an XML manifest file or return an empty <manifest/> root."""
    try:
        return ET.parse(manifest).getroot()
    except (OSError, ET.ParseError):
        return ET.Element("manifest")


def load_all_manifest_state(repo_dir=".repo"):
    """Parse main and local manifests into (projects_by_path, remotes)."""
    projects_by_path = {}
    by_name = {}
    remotes = {}
    visited = set()
    manifests_dir = os.path.join(repo_dir, "manifests")

    def parse_file(path):
        real = os.path.realpath(path)
        if real in visited or not os.path.isfile(path):
            return
        visited.add(real)
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError):
            return
        for el in root:
            tag = el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""
            if tag == "remote":
                name = el.get("name") or ""
                fetch = el.get("fetch") or ""
                if name and fetch:
                    remotes[name] = fetch
            elif tag == "include":
                inc_name = el.get("name") or ""
                if not inc_name:
                    continue
                rel = os.path.join(os.path.dirname(path), inc_name)
                if os.path.isfile(rel):
                    parse_file(rel)
                else:
                    parse_file(os.path.join(manifests_dir, inc_name))
            elif tag == "remove-project":
                name = el.get("name") or ""
                proj_path = (el.get("path") or "").strip("/")
                if not proj_path and name:
                    proj_path = by_name.get(name, "")
                if proj_path and proj_path in projects_by_path:
                    removed_name = projects_by_path.pop(proj_path)
                    if removed_name and by_name.get(removed_name) == proj_path:
                        del by_name[removed_name]
                if name and name in by_name:
                    del by_name[name]
            elif tag == "project":
                name = el.get("name") or ""
                proj_path = (el.get("path") or name).strip("/")
                if proj_path:
                    projects_by_path[proj_path] = name
                    if name:
                        by_name[name] = proj_path

    parse_file(os.path.join(repo_dir, "manifest.xml"))
    local_dir = os.path.join(repo_dir, "local_manifests")
    if os.path.isdir(local_dir):
        for fname in sorted(os.listdir(local_dir)):
            if fname.endswith(".xml"):
                parse_file(os.path.join(local_dir, fname))
    return projects_by_path, remotes


def is_in_manifest(project_path):
    """Return True if project_path is declared in any active repo manifest."""
    projects_by_path, _ = load_all_manifest_state()
    return project_path.strip("/") in projects_by_path


def get_remote_fetch(remote_name):
    """Look up a remote fetch URL from manifests, falling back for diva."""
    _, remotes = load_all_manifest_state()
    if remote_name in remotes:
        return remotes[remote_name]
    if remote_name == ORG_MANIFEST:
        return DEFAULT_ORG_FETCH
    return None


def get_device_tree(device_name):
    """Locate a device tree path in local manifest, all manifests, or workspace."""
    suffix = f"/{device_name.strip('/')}"
    if os.path.exists(CUSTOM_LOCAL_MANIFEST):
        root = load_manifest(CUSTOM_LOCAL_MANIFEST)
        for el in root.findall("project"):
            lp = (el.get("path") or el.get("name") or "").strip("/")
            if lp.startswith("device/") and lp.endswith(suffix):
                return lp

    projects_by_path, _ = load_all_manifest_state()
    for lp in sorted(projects_by_path):
        if lp.startswith("device/") and lp.endswith(suffix):
            return lp

    for candidate in sorted(glob.glob(f"device/*/{device_name.strip('/')}")):
        if os.path.isdir(candidate):
            return candidate
    return None


def add_to_manifest(repos, fallback_branch=None):
    """Atomically append missing repositories to the local diva manifest."""
    lm = load_manifest(CUSTOM_LOCAL_MANIFEST)
    projects_by_path, _ = load_all_manifest_state()
    known_paths = set(projects_by_path)
    changed = False

    for repo in repos:
        repo_name = repo["repository"]
        repo_path = repo["target_path"].strip("/")
        repo_branch = repo.get("branch") or fallback_branch or default_revision()
        if repo.get("remote"):
            repo_remote = repo["remote"]
        elif "/" not in repo_name:
            repo_remote = ORG_MANIFEST
        else:
            repo_remote = "github"

        if repo_path in known_paths:
            print(f"already exists: {repo_path}")
            continue

        print(
            "Adding dependency:\n"
            f"Repository: {repo_name}\n"
            f"Branch: {repo_branch}\n"
            f"Remote: {repo_remote}\n"
            f"Path: {repo_path}\n"
        )

        project = ET.Element(
            "project",
            attrib={
                "path": repo_path,
                "remote": repo_remote,
                "name": repo_name,
            },
        )

        clone_depth = os.getenv("ROOMSERVICE_CLONE_DEPTH")
        if clone_depth:
            project.set("clone-depth", clone_depth)
        if repo_branch is not None:
            project.set("revision", repo_branch)
        if repo.get("clone-depth") is not None:
            print(f"Setting clone-depth to {repo['clone-depth']} for {repo_name}")
            project.set("clone-depth", str(repo["clone-depth"]))

        lm.append(project)
        known_paths.add(repo_path)
        changed = True

    if not changed:
        return

    indent(lm)
    xml_body = ET.tostring(lm, encoding="unicode")
    if not xml_body.endswith("\n"):
        xml_body += "\n"
    raw_xml = '<?xml version="1.0" encoding="UTF-8"?>\n' + xml_body

    parent_dir = os.path.dirname(CUSTOM_LOCAL_MANIFEST)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent_dir or ".",
            prefix=".diva.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(raw_xml)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, CUSTOM_LOCAL_MANIFEST)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _resolve_repo_cmd():
    repo_bin = shutil.which("repo")
    if repo_bin:
        return [repo_bin]
    bundled = os.path.join(".repo", "repo", "repo")
    if os.access(bundled, os.X_OK):
        return [bundled]
    if os.path.isfile(bundled):
        return [sys.executable, bundled]
    return None


def sync_repos(paths):
    """Sync the specified project paths via repo and fail on non-zero exit."""
    if not paths:
        return
    repo_cmd = _resolve_repo_cmd()
    if not repo_cmd:
        print("repo command not found.", file=sys.stderr)
        sys.exit(1)

    cmd = [
        *repo_cmd,
        "sync",
        "--force-sync",
        "--no-tags",
        "--current-branch",
        "--no-clone-bundle",
        *paths,
    ]
    proc = subprocess.run(cmd, check=False)
    if proc.returncode != 0:
        print(
            f"repo sync failed with exit code {proc.returncode}: {' '.join(paths)}",
            file=sys.stderr,
        )
        sys.exit(proc.returncode)


def fetch_dependencies(repo_path, fallback_branch=None, visited=None):
    """Recursively resolve, manifest, and sync miku.dependencies."""
    if visited is None:
        visited = set()
    norm_path = repo_path.strip("/")
    if not norm_path or norm_path in visited:
        return
    visited.add(norm_path)

    print("Looking for dependencies")

    dep_p = os.path.join(norm_path, CUSTOM_DEPENDENCIES)
    if not os.path.exists(dep_p):
        print(f"{norm_path} has no additional dependencies.")
        return

    try:
        with open(dep_p, encoding="utf-8") as dep_f:
            dependencies = json.load(dep_f)
    except (OSError, ValueError) as exc:
        print(f"Failed to read {dep_p}: {exc}", file=sys.stderr)
        sys.exit(1)

    if isinstance(dependencies, dict) and not dependencies:
        dependencies = []
    if not isinstance(dependencies, list):
        print(f"Invalid dependencies format in {dep_p}", file=sys.stderr)
        sys.exit(1)

    fetch_list = []
    syncable_repos = []
    all_dep_paths = []

    for dependency in dependencies:
        if (
            not isinstance(dependency, dict)
            or not dependency.get("target_path")
            or not dependency.get("repository")
        ):
            print(f"Invalid dependency entry in {dep_p}: {dependency}", file=sys.stderr)
            sys.exit(1)

        target_path = dependency["target_path"].strip("/")
        all_dep_paths.append(target_path)
        if not is_in_manifest(target_path):
            dep = dict(dependency)
            if not dep.get("branch"):
                dep["branch"] = fallback_branch or default_revision()
            fetch_list.append(dep)
            syncable_repos.append(target_path)
        else:
            print(
                f"Dependency already present in manifest: {dependency['repository']} => {target_path}"
            )
            if not os.path.isdir(target_path):
                syncable_repos.append(target_path)

    if fetch_list:
        print("Adding dependencies to manifest\n")
        add_to_manifest(fetch_list, fallback_branch)

    if syncable_repos:
        print("Syncing dependencies")
        sync_repos(syncable_repos)

    for deprepo in all_dep_paths:
        if os.path.isdir(deprepo):
            fetch_dependencies(deprepo, fallback_branch, visited)


def detect_revision(repo_name, repo_url=None):
    """Verify the target branch exists on the remote via git ls-remote."""
    revision = default_revision()
    if repo_url:
        url = repo_url
    else:
        base = (get_remote_fetch(ORG_MANIFEST) or DEFAULT_ORG_FETCH).rstrip("/")
        url = f"{base}/{repo_name}.git"

    print("Checking branch info")
    print(f"Calculated revision: {revision}")

    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            ["git", "ls-remote", "--heads", "--exit-code", url, f"refs/heads/{revision}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=GIT_TIMEOUT,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Failed to query branch {revision} for {repo_name}: {exc}", file=sys.stderr)
        sys.exit(1)

    if proc.returncode == 0:
        return revision
    if proc.returncode == 2:
        print(f"Branch {revision} not found in {repo_name}", file=sys.stderr)
        sys.exit(1)

    err = proc.stderr.strip()
    detail = f": {err}" if err else f" (exit code {proc.returncode})"
    print(f"Failed to query branch {revision} for {repo_name}{detail}", file=sys.stderr)
    sys.exit(1)


def main():
    global DEBUG
    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} <product> [depsonly]", file=sys.stderr)
        sys.exit(2)

    depsonly = len(sys.argv) > 2 and sys.argv[2].lower() in ("true", "1")
    if os.getenv("ROOMSERVICE_DEBUG"):
        DEBUG = True

    product = sys.argv[1]
    device = product[product.find("_") + 1 :] if "_" in product else product
    if not device:
        device = product

    if depsonly:
        repo_path = get_device_tree(device)
        if repo_path:
            fetch_dependencies(repo_path)
        else:
            debug(f"No device tree found for {device} in depsonly mode.")
        sys.exit(0)

    print(
        f"Device {device} not found. Attempting to retrieve device repository from "
        f"{ORG_DISPLAY} Github (https://github.com/{ORG_DISPLAY})."
    )

    query = urllib.parse.urlencode(
        {
            "q": f"{device} user:{ORG_DISPLAY} in:name fork:true",
            "per_page": 100,
        }
    )
    url = f"https://api.github.com/search/repositories?{query}"
    result = github_get_json(url)
    if result is None:
        sys.exit(1)

    for repository in result.get("items", []):
        repo_name = repository.get("name", "")
        if not (
            repo_name.startswith("Miku_device_") and repo_name.endswith("_" + device)
        ):
            continue

        manufacturer = repo_name[len("Miku_device_") : -(len(device) + 1)]
        if not manufacturer:
            continue

        print(f"Found repository: {repo_name}")
        fallback_branch = detect_revision(repo_name, repository.get("clone_url"))
        repo_path = f"device/{manufacturer}/{device}"
        add_to_manifest(
            [{"repository": repo_name, "target_path": repo_path}], fallback_branch
        )

        print("Syncing repository to retrieve project.")
        sync_repos([repo_path])
        print("Repository synced!")

        fetch_dependencies(repo_path, fallback_branch)
        print("Done")
        sys.exit(0)

    print(
        f"Repository for {device} not found in the {ORG_DISPLAY} Github repository list.",
        file=sys.stderr,
    )
    print(
        f"If this is in error, you may need to manually add it to your {CUSTOM_LOCAL_MANIFEST}",
        file=sys.stderr,
    )
    sys.exit(1)


if __name__ == "__main__":
    main()
