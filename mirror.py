#!/usr/bin/env python3
"""Mirror reviewed container images into a registry and ask the low NiFi, by webhook, to carry them across
a one-way link; or export them as tar files by hand and import them into a registry on the far side."""

import argparse
import atexit
import functools
import hashlib
import io
import json
import math
import os
import random
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TAG = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}"
DIGEST = r"sha256:[0-9a-f]{64}"
HOST = r"(?:localhost|[a-z0-9-]+(?:\.[a-z0-9-]+)+)(?::[0-9]+)?|[a-z0-9-]+:[0-9]+"  # a dot, a port or localhost
SOURCE = re.compile(rf"(?P<host>{HOST})/(?P<repo>[a-z0-9._/-]+):(?P<tag>{TAG})")
# A chart in a classic Helm repository: the URL helm repo add takes, a slash, the chart name and its version.
CHART_SOURCE = re.compile(rf"(?P<url>https?://[^\s@#]+)/(?P<chart>[A-Za-z0-9][A-Za-z0-9._-]*):(?P<tag>{TAG})")
TARGET = re.compile(r"[a-z0-9][a-z0-9_-]*(?:/[a-z0-9]+(?:[._-]+[a-z0-9]+)*)+")
REFERENCE = re.compile(rf"(?:(?P<host>{HOST})/)?(?P<repo>[a-z0-9._/-]+?)(?::(?P<tag>{TAG}))?")
IMAGE_CONFIGS = ("application/vnd.oci.image.config.v1+json", "application/vnd.docker.container.image.v1+json")
IMAGE_LAYER = re.compile(r"application/vnd\.oci\.image\.layer\.(?:nondistributable\.)?v1\.tar(?:\+gzip|\+zstd)?"
                         r"|application/vnd\.docker\.image\.rootfs\.(?:foreign\.)?diff\.tar(?:\.gzip)?")
MANIFESTS = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")
INDEXES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
CHART_CONFIG = "application/vnd.cncf.helm.config.v1+json"
CHART_LAYERS = ("application/vnd.cncf.helm.chart.content.v1.tar+gzip", "application/vnd.cncf.helm.chart.provenance.v1.prov")
SBOM_PACKAGE = "registry-mirror-sbom"  # the sync job keeps each image's SBOM and scan report here, by digest
SBOM_VERSION = "v1"  # one package version, one file name per digest: sync prunes digests it no longer lists
LEDGER_PACKAGE, LEDGER_VERSION, LEDGER_NAME = "registry-mirror-ledger", "v2", "ledger.json"
EXPORT_INDEX = "export.json"
DOWNLOAD_LIMIT = 512 << 20  # a Helm repository index or chart; the largest public indexes are tens of MiB
VERSION = "0.1.0"
# Docker Hub's pull limit: 429 with errcode TOOMANYREQUESTS, which skopeo prints as "toomanyrequests: ...".
RATE_LIMITED = re.compile(r"toomanyrequests|too many requests", re.IGNORECASE)
# A dropped or slow connection, often a proxy under load: a rerun of the pipeline usually works.
NETWORK_ERROR = re.compile(r"TLS handshake timeout|i/o timeout|connection reset by peer|unexpected EOF|"
                           r"Client\.Timeout exceeded|"
                           r"50[234] (?:Bad Gateway|Service Unavailable|Gateway Timeout)", re.IGNORECASE)
NETWORK_RETRIES = (5, 20, 60)  # seconds before each try again, with jitter
rate_limit_deadline = None  # set by the first rate-limited command: the whole run waits at most this long


class MirrorError(Exception):
    pass


class UsageError(MirrorError):
    """A setting that is wrong before any work starts: exit 2, like a bad option."""


class Partial(MirrorError):
    """Some images were held or failed and every other one was done: exit 3, which CI shows as a warning."""


TRUE_WORDS = ("1", "yes", "y", "true", "t", "on")
FALSE_WORDS = ("0", "no", "n", "false", "f", "off")


def env_flag(name, default=False):
    """A boolean environment variable: 1 yes y true t on, or 0 no n false f off, any case. Unset or empty is
    default; anything else is a usage error."""
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    if value in TRUE_WORDS:
        return True
    if value in FALSE_WORDS:
        return False
    raise UsageError(f"{name}={os.environ[name]!r} is not a boolean; use 1, yes, y, true, t, on or 0, no, n, false, f, off")


QUIET = False


def prog():
    """The name this program was started as, so help and messages match how it is run."""
    return Path(sys.argv[0]).name or "registry-mirror"


def progress(message):
    """What the program is doing, on stderr so stdout carries data only. -q silences it."""
    if not QUIET:
        print(message, file=sys.stderr, flush=True)


def warn(message):
    print(f"{prog()}: warning: {message}", file=sys.stderr, flush=True)


def fail(message):
    print(f"{prog()}: {message}", file=sys.stderr, flush=True)


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        flag = {"MIRROR_REGISTRY": "--registry", "MIRROR_SOURCE_REGISTRY": "--source-registry"}.get(name)
        raise MirrorError(f"{flag} or {name} is required" if flag else f"{name} is required")
    return value.rstrip("/")


def registry(side):
    value = required_env(side)
    match = re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]{1,5})?", value)
    if not match:
        raise MirrorError(f"{side} must be a registry host[:port], without scheme or path")
    return match.group(0)


def safe_path(value):
    """A catalog, file or directory the operator named. No .. segment and no leading dash.
    Callers use only the regex match."""
    text = os.fspath(value)
    segment = r"(?!\.\.(?:/|$))(?!-)[^/\x00-\x1f\x7f\\]+"
    match = re.fullmatch(rf"/?{segment}(?:/{segment})*", text)
    if not match:
        raise UsageError(f"path {text!r} is not allowed")
    return Path(match.group(0))


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w") as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def format_hint():
    return ("each line is: <registry>/<repository>:<tag>@sha256:<64 hex> <org>/<repository>, for example\n"
            "  docker.io/prom/prometheus:v3.5.0@sha256:<digest> team/prom/prometheus\n"
            f"{prog()} add <registry>/<repository>:<tag> <org>/<repository> writes a correct line for you")


def image_problem(source, target, pinned=True):
    """What is wrong with a source and target pair, in words a first-time user can act on, or None."""
    name, separator, digest = source.partition("@")
    match = SOURCE.fullmatch(name)
    if re.match(r"https?://", name):
        if not CHART_SOURCE.fullmatch(name):
            return (f"chart source {name} is not <Helm repository URL>/<chart>:<version>, for example "
                    "https://charts.jetstack.io/cert-manager:v1.15.0")
    elif not re.match(rf"(?:{HOST})/", name):
        return f"source {name} has no registry host; give the full reference, for example {normalise(name)}"
    elif not match:
        return (f"source {name} is not <registry>/<repository>:<tag>; the repository is lowercase and the tag "
                "comes after a colon")
    elif any(part in ("", ".", "..") for part in match["repo"].split("/")):
        return f"source {name} has an empty, . or .. part in its repository path"
    if pinned and not separator:
        return f"source {name} has no @sha256:<digest>; {prog()} add looks the digest up and writes the line"
    if pinned and not re.fullmatch(DIGEST, digest):
        return f"digest {digest} is not sha256: followed by 64 lowercase hex characters"
    if not target:
        return "the target is missing; give the repository path in MIRROR_REGISTRY, for example team/prom/prometheus"
    if not TARGET.fullmatch(target):
        return (f"target {target} is not <org>/<repository>: it needs at least one slash, lowercase letters, "
                "digits and . _ - only, and no tag")
    return None


def parse_image(source, target):
    problem = image_problem(source, target)
    if problem:
        raise MirrorError(problem)
    match = source_match(source.partition("@")[0])
    return {"source": source, "target": target, "tag": match["tag"], "digest": source.partition("@")[2]}


def source_match(name):
    return SOURCE.fullmatch(name) or CHART_SOURCE.fullmatch(name)


def catalog(path, unpinned=None):
    """Every image in the catalog. Every bad line is reported at once, by file and line number. A line
    with no digest yet is left out with a warning, and added to unpinned when given: Renovate pins it."""
    images, seen, problems = [], {}, []
    path = safe_path(path)
    for number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        if len(fields) != 2:
            problems.append(f"{path.name} line {number}: expected 2 fields (source and target), found "
                            f"{len(fields)}: {line}")
            continue
        if "@" not in fields[0] and not image_problem(*fields, pinned=False):
            if unpinned is None:
                warn(f"{path.name} line {number}: {fields[0]} has no digest yet, skipped until Renovate's merge "
                     f"request pins it (or {prog()} add writes it)")
            else:
                unpinned.append(fields[0])
            continue
        try:
            image = parse_image(*fields)
        except MirrorError as error:
            problems.append(f"{path.name} line {number}: {error}\n    {line}")
            continue
        key = f"{image['target']}:{image['tag']}"
        if key in seen:
            problems.append(f"{path.name} line {number}: duplicate target tag {key}, first on line {seen[key]}")
            continue
        seen[key] = number
        images.append(image)
    if problems:
        raise MirrorError(f"{path} has {len(problems)} invalid line(s); fix or remove them:\n  "
                          + "\n  ".join(problems) + "\n" + format_hint())
    return images


def rate_limit_wait():
    text = os.environ.get("MIRROR_RATE_LIMIT_WAIT", "").strip() or "900"
    try:
        seconds = float(text)
    except ValueError:
        seconds = -1
    if not math.isfinite(seconds) or seconds < 0:
        raise UsageError(f"MIRROR_RATE_LIMIT_WAIT={text!r} is not a number of seconds")
    return seconds


def say(message):
    if env_flag("MIRROR_VERBOSE"):
        # A URL may carry credentials, as --nifi-url can: never print them.
        print(re.sub(r"://[^/@\s]+@", "://", message), file=sys.stderr, flush=True)


def run(*args, live=False):
    """Run a command and return its stdout. With live and -v, its stdout (skopeo copy's blob by blob
    progress) goes straight to stderr instead."""
    say("+ " + " ".join(args))
    shown = live and env_flag("MIRROR_VERBOSE")
    # skopeo already waits out a registry's Retry-After a few times before it gives up on a 429 and never
    # prints the header. Past that, back off 15, 30, 60 ... 300 s with jitter, until MIRROR_RATE_LIMIT_WAIT
    # seconds after the run's first rate limit, so later images fail fast instead of each waiting it out.
    global rate_limit_deadline
    attempt = dropped = 0
    while True:
        result = subprocess.run(args, stdout=sys.stderr if shown else subprocess.PIPE, stderr=subprocess.PIPE, check=False)
        errors = result.stderr.decode(errors="replace")
        if not result.returncode:
            return result.stdout
        if not RATE_LIMITED.search(errors) and NETWORK_ERROR.search(errors) and dropped < len(NETWORK_RETRIES):
            delay = NETWORK_RETRIES[dropped] * random.uniform(0.75, 1.25)
            dropped += 1
            warn(f"{args[0]} {args[1]} network error; attempt {dropped + 1} in {delay:.0f} s: {errors.strip()[-200:]}")
            time.sleep(delay)
            continue
        if not RATE_LIMITED.search(errors):
            break
        if rate_limit_deadline is None:
            rate_limit_deadline = time.monotonic() + rate_limit_wait()
        backoff = min(300, 15 * 2 ** attempt)
        delay = backoff / 2 + random.uniform(0, backoff / 2)
        attempt += 1
        if time.monotonic() + delay > rate_limit_deadline:
            errors += f" (still rate limited after {attempt} attempt(s); MIRROR_RATE_LIMIT_WAIT is spent)"
            break
        warn(f"{args[0]} {args[1]} rate limited; attempt {attempt + 1} in {delay:.0f} s")
        time.sleep(delay)
    raise MirrorError(f"{args[0]} {args[1]} failed: {errors[-500:].strip()}")


# Credentials come from skopeo's default auth file, written by `skopeo login` or
# `podman login`. REGISTRY_AUTH_FILE moves it for both the login and this script.
def options(side, direction="", reference=""):
    if side and not env_flag(f"{side}_TLS_VERIFY", True):
        return [f"--{direction}tls-verify=false"]
    return [f"--{direction}cert-dir={cert_dir(host_of(reference))}"] if ca_files() else []


def host_of(reference):
    return reference.split("://", 1)[-1].split("/", 1)[0]


# Where skopeo looks for a registry's own CA and client certificates, first match wins.
CERTS_D = (Path.home() / ".config/containers/certs.d", Path("/etc/containers/certs.d"), Path("/etc/docker/certs.d"))


@functools.cache
def cert_dir(host):
    """skopeo --cert-dir for host. --cert-dir replaces the host's certs.d directory, so link that
    directory's files in beside MIRROR_CA_BUNDLE: what the system already trusts, and any client certificate,
    keeps working."""
    base = ca_files()[1]
    own = next((d / host for d in CERTS_D if host and (d / host).is_dir()), None)
    if own is None:
        return base
    directory = base / re.sub(r"[^A-Za-z0-9.-]", "_", host)
    directory.mkdir()
    shutil.copyfile(base / "ca.crt", directory / "mirror-ca-bundle.crt")
    for item in own.iterdir():
        (directory / item.name).symlink_to(item.resolve())
    return directory


@functools.cache
def ca_files(variable="MIRROR_CA_BUNDLE"):
    """MIRROR_CA_BUNDLE, a PEM file of one or more CA (or self-signed server) certificates. Every connection
    trusts it in addition to what the system already trusts, never instead: (the file, a skopeo cert dir,
    curl's trust arguments). None when unset."""
    setting = os.environ.get(variable, "").strip()
    if not setting:
        return None
    bundle = Path(setting).resolve()
    if not bundle.is_file():
        raise MirrorError(f"{variable} {setting} is not a file")
    directory = safe_path(tempfile.mkdtemp(prefix="mirror-ca-"))
    atexit.register(shutil.rmtree, directory, ignore_errors=True)
    shutil.copyfile(bundle, directory / "ca.crt")  # skopeo adds every *.crt in --cert-dir to the system roots
    # curl --cacert replaces the system roots, so carry them: their file, or their directory with --capath.
    system = ssl.get_default_verify_paths()
    roots = Path(system.cafile).read_bytes() if system.cafile and Path(system.cafile).is_file() else b""
    (directory / "curl.pem").write_bytes(roots + b"\n" + bundle.read_bytes())
    capath = [] if roots or not system.capath or not Path(system.capath).is_dir() else ["--capath", system.capath]
    return bundle, directory, ["--cacert", str(directory / "curl.pem"), *capath]


def raw_digest(reference, side):
    # A manifest digest is the sha256 of its exact bytes, which --raw returns.
    raw = run("skopeo", "inspect", "--raw", *options(side, reference=reference), reference)
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def present_digest(reference, side):
    """The digest a tag points at, or None when the registry has no such tag."""
    try:
        return raw_digest(reference, side)
    except MirrorError as error:
        if re.search(r"manifest unknown|name unknown|not found", str(error), re.I):
            return None
        raise  # a login, TLS or network fault is not proof the tag is absent


def side_of(reference):
    """Which registry's settings read a reference: MIRROR_REGISTRY or MIRROR_SOURCE_REGISTRY when its host is
    that registry, else None (defaults: TLS verified, no login)."""
    host = reference.split("://", 1)[-1].split("/", 1)[0]
    for side in ("MIRROR_REGISTRY", "MIRROR_SOURCE_REGISTRY"):
        if host and host == os.environ.get(side, "").strip().rstrip("/"):
            return side
    return None


def fetch_manifest(reference, side=None):
    """The manifest bytes at reference@digest, checked against that digest."""
    raw = run("skopeo", "inspect", "--raw", *options(side or side_of(reference), reference=reference), reference)
    if "sha256:" + hashlib.sha256(raw).hexdigest() != reference.rsplit("@", 1)[1]:
        raise MirrorError(f"manifest digest mismatch: {reference}")
    return raw


def transport_reference(source):
    name, separator, digest = source.partition("@")
    return name.rsplit(":", 1)[0] + "@" + digest if separator else name


def copy(source, destination, source_side=None, destination_side=None):
    # Quay answers 503 UNAVAILABLE while its garbage collector holds a new blob's BLOB_DELETE lock, up to
    # 120 s. skopeo backs off 1, 2, 4 ... s, so 7 retries wait 127 s and outlast it.
    args = ["skopeo", "copy", "--all", "--preserve-digests", f"--retry-times={os.environ.get('MIRROR_RETRY_TIMES') or 7}"]
    if source.startswith("docker://"):
        args += options(source_side, "src-", source)
    if destination.startswith("docker://"):
        args += options(destination_side, "dest-", destination)
    run(*args, source, destination, live=True)


def tls_context(verify=True):
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if not verify:
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    for bundle in {ca_files() and str(ca_files()[0]), os.environ.get("CI_SERVER_TLS_CA_FILE")} - {None, ""}:
        context.load_verify_locations(cafile=bundle)
        # Python 3.13+ also demands RFC 5280 extensions an appliance's own CA often lacks (key usage);
        # trust still comes only from this CA.
        context.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    return context


# The ledger: what sync put in MIRROR_REGISTRY and what was sent to NiFi, when and from which pipeline. In a
# GitLab CI job it is a file
# in the project's generic package registry, so nothing persists on the runner; elsewhere a local file.

def ledger_location(path):
    """Where the ledger lives: MIRROR_LEDGER (a file, "gitlab", or the https URL of the pipeline's ledger
    file, read only), else the package registry in a CI job, else .mirror-ledger.json beside the catalog."""
    setting = os.environ.get("MIRROR_LEDGER", "").strip()
    word = setting.lower()
    if re.match(r"https?://", setting):
        return setting
    if word == "gitlab" or word in TRUE_WORDS or (not setting and os.environ.get("CI_JOB_TOKEN")):
        return "gitlab"
    if setting and word not in FALSE_WORDS:
        return Path(setting)
    return path.resolve().parent / ".mirror-ledger.json"


def branch_test():
    """The branch's slug in a CI job on a branch other than the default one, else empty. Such a branch
    keeps its own ledger and posts nothing to NiFi, so it can run the whole pipeline without touching
    main's."""
    branch, default = os.environ.get("CI_COMMIT_BRANCH", ""), os.environ.get("CI_DEFAULT_BRANCH", "")
    return os.environ.get("CI_COMMIT_REF_SLUG", "") if branch and default and branch != default else ""


def ledger_version():
    """The CI ledger's package version: v2 on the default branch, v2-<branch slug> on any other."""
    return f"{LEDGER_VERSION}-{branch_test()}" if branch_test() else LEDGER_VERSION


def package_request(method, data=None, url=None):
    """The ledger file in the project's generic packages, or url (a full URL, or a path under the
    project's packages API). MIRROR_LEDGER_TOKEN (a personal, project
    or group access token) wins; in CI the job token reads and writes the job's own project."""
    api = (os.environ.get("MIRROR_GITLAB_API_URL") or os.environ.get("CI_API_V4_URL") or "").rstrip("/")
    project = os.environ.get("MIRROR_LEDGER_PROJECT") or os.environ.get("CI_PROJECT_ID") or ""
    token = os.environ.get("MIRROR_LEDGER_TOKEN")
    key, value = ("PRIVATE-TOKEN", token) if token else ("JOB-TOKEN", os.environ.get("CI_JOB_TOKEN", ""))
    absolute = bool(url) and url.startswith("http")
    if not value or not (absolute or (api and project)):
        raise MirrorError("the ledger in the package registry needs MIRROR_LEDGER_TOKEN, and MIRROR_GITLAB_API_URL and "
                          "MIRROR_LEDGER_PROJECT or its URL (a CI job supplies all of them)")
    if not absolute:  # a path under the project's packages API; none means the ledger file
        url = (f"{api}/projects/{urllib.parse.quote(project, safe='')}/packages"
               + (url or f"/generic/{LEDGER_PACKAGE}/{ledger_version()}/{LEDGER_NAME}"))
    say(f"+ {method} {url}")
    request = urllib.request.Request(url, data=data, method=method)
    request.add_unredirected_header(key, value)  # never sent on to object storage a download redirects to
    try:
        with urllib.request.urlopen(request, timeout=600, context=tls_context()) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        if method == "GET" and error.code == 404:
            return None
        raise MirrorError(f"{method} {url}: HTTP {error.code}") from error
    except urllib.error.URLError as error:
        raise MirrorError(f"{method} {url}: {error.reason}") from error


def read_package_ledger():
    """The CI ledger's bytes (None when there is none) and its name. A branch's first run starts from a
    copy of main's ledger, which it never writes."""
    raw, shown = package_request("GET"), f"package {LEDGER_PACKAGE}/{ledger_version()}/{LEDGER_NAME}"
    if raw is None and branch_test():
        raw = package_request("GET", url=f"/generic/{LEDGER_PACKAGE}/{LEDGER_VERSION}/{LEDGER_NAME}")
        if raw is not None:
            progress(f"ledger: none at {shown}, starting from a copy of {LEDGER_VERSION}'s")
    return raw, shown


def load_ledger(location, low, create=True):
    """The ledger for registry low (any registry when low is empty). None when there is none and create
    is false."""
    if location == "gitlab":
        raw, shown = read_package_ledger()
    elif isinstance(location, str):  # the pipeline's ledger by URL: read only, so it must exist
        raw, shown = package_request("GET", url=location), location
        if raw is None:
            raise MirrorError(f"no ledger at {location}")
    else:
        raw, shown = (location.read_bytes() if location.exists() else None), str(location)
    if raw is None:
        if not create:
            return None
        progress(f"ledger: none at {shown}, starting a new one")
        return {"registry": low, "synced": {}, "sent": {}, "platforms": {}}
    ledger = json.loads(raw)
    # Older ledgers kept a bare digest per tag, under "requested" (the webhook) or "sent" (tars).
    ledger["sent"] = {key: {"digest": value} if isinstance(value, str) else value
                      for key, value in {**ledger.get("sent", {}), **ledger.pop("requested", {})}.items()}
    for part in ("synced", "platforms"):
        ledger.setdefault(part, {})
    if low and ledger.get("registry") != low:
        raise MirrorError(f"the ledger at {shown} belongs to {ledger.get('registry')}, not {low}; "
                          "set MIRROR_LEDGER to another file")
    progress(f"ledger: {shown}")
    return ledger


def save_ledger(location, ledger):
    if isinstance(location, str) and location != "gitlab":
        # A ledger read by URL belongs to the pipeline: a manual run never changes it.
        say(f"ledger: {location} is read only; not updated")
        return False
    elif location == "gitlab":  # GitLab serves the newest upload of a file name
        package_request("PUT", json.dumps(ledger, indent=2, sort_keys=True).encode())
        prune_ledger()
    else:
        location.parent.mkdir(parents=True, exist_ok=True)
        write_json(location, ledger)
    return True


def ledger_uploads():
    """(created_at, file id, package id) of every upload of this ledger version's file."""
    # Each test branch adds a package version: ask for this one only, so it is never on a later page.
    found = json.loads(package_request("GET", url=f"?package_type=generic&package_name={LEDGER_PACKAGE}"
                                                  f"&package_version={ledger_version()}&per_page=100") or b"[]")
    uploads = []
    for package in found:
        if package["name"] != LEDGER_PACKAGE or package["version"] != ledger_version():
            continue
        page = 1
        while True:
            batch = json.loads(package_request(
                "GET", url=f"/{package['id']}/package_files?per_page=100&page={page}") or b"[]")
            uploads += [(f["created_at"], f["id"], package["id"]) for f in batch if f["file_name"] == LEDGER_NAME]
            if len(batch) < 100:
                break
            page += 1
    return uploads


def prune_ledger(now=None):
    """Delete uploads of the CI ledger older than MIRROR_LEDGER_KEEP_DAYS (default 7), always keeping the
    newest two. GitLab keeps every upload; an older one is a rollback point. A token that may not delete
    package files leaves them with a warning."""
    days = float(os.environ.get("MIRROR_LEDGER_KEEP_DAYS") or 7)
    cutoff = (now or datetime.now(timezone.utc)).timestamp() - days * 86400
    try:
        uploads = sorted(ledger_uploads(), reverse=True)
        old = [u for u in uploads[2:]
               if datetime.fromisoformat(u[0].replace("Z", "+00:00")).timestamp() < cutoff]
        for _, file, package in old:
            package_request("DELETE", url=f"/{package}/package_files/{file}")
        if old:
            progress(f"ledger: pruned {len(old)} upload(s) older than {days:g} day(s)")
    except MirrorError as error:
        warn(f"old ledger uploads not pruned: {error}")


def current_sent_digests(synced):
    """Per sent key (target:tag, including the .prov tag), the digests a still-current sync points at. A sent
    record whose digest is in here is what pending reads to skip a resend, so it is never pruned by age."""
    current = {}
    for s_key, record in synced.items():
        target = s_key.rsplit(":", 1)[0]
        for tag in record.get("tags", []):
            current.setdefault(f"{target}:{tag}", set()).add(record.get("digest"))
        if record.get("provenance"):
            current.setdefault(f"{target}:{provenance_tag(record['digest'])}", set()).add(record["provenance"])
    return current


def retention_days():
    """MIRROR_LEDGER_RETENTION_DAYS as a number (default 365, 0 keeps forever). A bad value is a MirrorError,
    so a run fails in preflight, never after request has already posted the webhook but before it saves."""
    setting = os.environ.get("MIRROR_LEDGER_RETENTION_DAYS", "").strip()
    try:
        days = float(setting) if setting else 365.0
    except ValueError:
        days = math.nan
    if not math.isfinite(days):  # nan would make every age comparison false and prune any old-or-new record
        raise MirrorError(f"MIRROR_LEDGER_RETENTION_DAYS is not a number: {setting!r}")
    return days


def stale_sent(ledger, now=None):
    """Send-history keys safe to prune: older than MIRROR_LEDGER_RETENTION_DAYS (default 365, 0 keeps forever)
    and no longer current, so dropping them never makes pending resend an image. An entry with no (or an
    unreadable) time is kept, since its age is unknown."""
    days = retention_days()
    if days <= 0:
        return []
    cutoff = (now or datetime.now(timezone.utc)).timestamp() - days * 86400
    current = current_sent_digests(ledger.get("synced", {}))
    stale = []
    for key, record in ledger.get("sent", {}).items():
        when = record.get("time")
        if not when:
            continue
        try:
            sent_at = datetime.strptime(when, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        if sent_at >= cutoff or record.get("digest") in current.get(key, ()):
            continue
        stale.append(key)
    return stale


def prune_sent(ledger, now=None):
    """Drop stale send-history entries from the ledger in place. Returns the keys removed."""
    stale = stale_sent(ledger, now)
    for key in stale:
        del ledger["sent"][key]
    if stale:
        progress(f"ledger: pruned {len(stale)} send record(s) older than {retention_days():g} day(s)")
    return stale


def normalise(source):
    """Expand a short name the way docker pull does: alpine:3 is docker.io/library/alpine:3.
    Only for references this program reads elsewhere (FROM lines, list files); the catalog holds every
    source in full."""
    first, _, rest = source.partition("/")
    if not rest or not ("." in first or ":" in first or first == "localhost"):
        source = "docker.io/" + source
    host, _, repo = source.partition("/")
    if host == "docker.io" and "/" not in repo:
        source = f"{host}/library/{repo}"
    return source


def runnable(manifest, fetch=None, depth=0):
    """True for an image or an image index; false for signatures and other OCI artifacts.

    A cosign signature uses the OCI image config media type, so an image is also
    recognised by its layers. With fetch, each index child is fetched and checked
    itself; without it, a child is judged by its descriptor.
    """
    if artifact(manifest):
        return False
    if chart(manifest):
        return True
    if "manifests" in manifest:
        return any(image_child(child, fetch, depth) for child in manifest["manifests"])
    layers = manifest.get("layers")
    return (manifest.get("config", {}).get("mediaType") in IMAGE_CONFIGS and isinstance(layers, list)
            and all(IMAGE_LAYER.fullmatch(str(layer.get("mediaType"))) for layer in layers))


def chart(manifest):
    """A Helm chart pushed to an OCI registry: one chart config, a chart tarball and maybe its provenance."""
    layers = manifest.get("layers")
    kinds = [layer.get("mediaType") for layer in layers] if isinstance(layers, list) else []
    return (manifest.get("config", {}).get("mediaType") == CHART_CONFIG and CHART_LAYERS[0] in kinds
            and all(kind in CHART_LAYERS for kind in kinds))


def artifact(descriptor):
    """True when artifactType names an OCI artifact. Some publishers (Chainguard) set it to the image
    config type on ordinary images, so that value still means an image."""
    return descriptor.get("artifactType") not in (None, "", *IMAGE_CONFIGS)


def referrer(child):
    """A signature or a BuildKit attestation listed beside the images of an index."""
    return bool(artifact(child) or (child.get("platform") or {}).get("os") == "unknown"
                or "vnd.docker.reference.type" in (child.get("annotations") or {}))


def image_child(child, fetch, depth):
    if referrer(child):
        return False
    kind = child.get("mediaType")
    if kind not in (*MANIFESTS, *INDEXES, None):
        return False
    if fetch and depth < 3 and re.fullmatch(DIGEST, str(child.get("digest"))):
        # A cosign signature shares the image manifest media type, so only the child itself can tell.
        return runnable(json.loads(fetch(child["digest"])), fetch, depth + 1)
    return kind in MANIFESTS or (kind is None and bool(child.get("platform")))


REPOSITORY = re.compile(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*")


def rebase(path, base):
    """path with its first segment replaced by base (team/prom/prometheus, new-org -> new-org/prom/prometheus),
    or with its first base leading segments removed when base is a number (2 -> prometheus)."""
    if not base:
        return path
    if isinstance(base, int):
        parts = path.split("/")
        if len(parts) <= base:
            raise MirrorError(f"--strip-components {base}: {path} has no path left after {base} component(s)")
        moved = "/".join(parts[base:])
        if not REPOSITORY.fullmatch(moved):
            raise MirrorError(f"--strip-components {base}: {path} becomes {moved}, not a valid repository path")
        return moved
    moved = base.strip("/") + "/" + path.split("/", 1)[-1]
    if not REPOSITORY.fullmatch(moved):
        raise MirrorError(f"--rewrite-base-path {base}: {path} becomes {moved}, not a valid repository path")
    return moved


def list_lines(file):
    """The lines of a list file ("-" is stdin), without # comments and blanks: [(name:line, text)]."""
    name = "stdin" if str(file) == "-" else Path(file).name
    text = sys.stdin.read() if str(file) == "-" else Path(file).read_text(encoding="utf-8-sig")
    lines = ((number, raw.split("#", 1)[0].strip()) for number, raw in enumerate(text.splitlines(), 1))
    return [(f"{name}:{number}", line) for number, line in lines if line]


def strip_count(text):
    """An argparse type for --strip-components: a whole number of at least 1."""
    if not re.fullmatch(r"[0-9]+", text.strip()) or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number of at least 1")
    return int(text)


def resolve_entry(source, target):
    """Pin source to the digest its tag points at now; returns the catalog image and the tags it publishes."""
    name = source.split("@", 1)[0]
    problem = image_problem(source, target, pinned=False)
    if problem:
        raise MirrorError(problem)
    if CHART_SOURCE.fullmatch(name):
        raise MirrorError(f"{name} is a Helm repository chart; write the line in images.txt without a digest "
                          "and Renovate pins it")
    raw = run("skopeo", "inspect", "--raw", *options(side_of(source), reference=source), "docker://" + transport_reference(source))
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    if not runnable(json.loads(raw), lambda child: fetch_manifest(f"docker://{name.rsplit(':', 1)[0]}@{child}")):
        raise MirrorError(f"{name} is a signature, attestation or metadata artifact, not a container image; "
                          "add the tag you run, for example :latest, instead")
    image = parse_image(name + "@" + digest, target)
    if "@" in source and source.split("@", 1)[1] != digest:
        raise MirrorError("source digest does not match the manifest")
    repository = "docker://" + name.rsplit(":", 1)[0]
    tags = publish_tags(image["tag"], platform_digest(f"{repository}@{digest}", digest, side_of(source)),
                        repository, side_of(source))
    return image, tags


def write_catalog(path, lines, drop=()):
    """Add catalog lines and keep the file sorted a to z by source. Leading comments stay at the
    top; a comment directly above an entry moves with it. An entry whose fields are in drop goes."""
    path = safe_path(path)
    header, groups, notes = [], [], []
    for raw in (path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []):
        text = raw.strip()
        if not groups and (not text or text.startswith("#")):
            header.append(raw)
        elif text.startswith("#"):
            notes.append(raw)
        elif text and tuple(text.split("#", 1)[0].split()) in drop:
            notes = []
        elif text:
            groups.append((text, notes + [raw]))
            notes = []
    groups += [(line, [line]) for line in lines]
    groups.sort(key=lambda group: group[0])
    groups += [("", notes)] if notes else []  # comments after the last entry stay last
    body = "\n".join(header + [line for _, block in groups for line in block])
    path.write_text(body + "\n" if body else "")


def add_image(path, source, target):
    progress(f"checking {path}")
    unpinned = []
    images = catalog(path, unpinned) if path.exists() else []
    progress(f"resolving {source} to the digest its tag points at now")
    image, tags = resolve_entry(source, target)
    progress(f"digest: {image['digest']}")
    same = [i for i in images if i["target"] == target and i["tag"] == image["tag"]]
    if same:
        raise MirrorError(f"{target}:{image['tag']} is already in {path.name} as {same[0]['source']}; "
                          "edit that line to move it to another digest")
    shared = [f"{i['target']}:{i['tag']}" for i in images if i["digest"] == image["digest"]]
    if shared:
        progress(f"same digest as {', '.join(shared)}: the registry stores the image once and adds this tag")
    # A line written without its digest is the same image: the pinned line replaces it.
    write_catalog(path, [f"{image['source']} {target}"], {(name, target) for name in unpinned if name == source})
    progress(f"added to {path.name}: {image['source']} {target}")
    host = os.environ.get("MIRROR_REGISTRY", "").strip().rstrip("/")
    progress(f"sync pushes it as {host + '/' if host else ''}{target}:{', :'.join(tags)}")


def list_reference(text):
    """An image named in a list file, as docker pull reads it: no registry host means docker.io
    (and library/ for a one-part name), no tag means :latest. The catalog gets the full form."""
    full = normalise(text)
    name, separator, digest = full.partition("@")
    if ":" not in name.rsplit("/", 1)[-1]:
        name += ":latest"
    full = name + separator + digest
    if full != text:
        progress(f"expanded: {text} -> {full}")
    return full


def add_files(path, files, prefix=None):
    """Add every image named in the list files ("-" is stdin), one per line. Each target is the source path
    without its registry host, under prefix. What resolves is written even when other lines fail."""
    existing = {(i["target"], i["tag"]) for i in (catalog(path) if path.exists() else [])}
    added, failed = [], []
    for where, text in (line for file in files for line in list_lines(file)):
        try:
            source = list_reference(text)
            name = source.split("@", 1)[0]
            repository, tag = name.rsplit(":", 1)
            target = repository.split("/", 1)[1]
            target = f"{prefix.strip('/')}/{target}" if prefix else target
            if (target, tag) in existing:
                progress(f"already in the catalog: {where} {source} -> {target}:{tag}")
                continue
            image, tags = resolve_entry(source, target)
            existing.add((target, tag))
            added.append(f"{image['source']} {target}")
            progress(f"added: {where} {image['source']} -> {target}:{', :'.join(tags)}")
        except MirrorError as error:
            failed.append(f"{where} {text}: {error}")
    if added:
        write_catalog(path, added)
    progress(f"{len(added)} added to {path.name}, {len(failed)} failed")
    if failed:
        raise MirrorError(f"{len(failed)} line(s) not added:\n  " + "\n  ".join(failed))


def platform_digest(reference, digest, side):
    """The digest to mirror: the whole image, or one platform's image when MIRROR_PLATFORM is set."""
    wanted = os.environ.get("MIRROR_PLATFORM", "").strip()
    if not wanted:
        return digest
    data = json.loads(run("skopeo", "inspect", "--raw", *options(side, reference=reference), reference))
    keys = ("os", "architecture", "variant")
    want = dict(zip(keys, wanted.split("/")))
    if chart(data):
        return digest  # a chart has no platform
    if data.get("manifests") == []:
        raise MirrorError(f"{reference}: is an image index that lists no images; the pin is wrong, pin the tag again")
    if "manifests" not in data:
        # A single image goes whole, but only when its config names the wanted platform.
        config = json.loads(run("skopeo", "inspect", "--config", "--raw", *options(side, reference=reference), reference))
        found = {k: config.get(k) for k in want} if isinstance(config, dict) else {}
        if found != want:
            raise MirrorError(f"{reference}: is a {'/'.join(str(v) for v in found.values())} image, not {wanted}")
        return digest
    repository = reference.rsplit("@", 1)[0]

    def platform(child):
        # Checked before the platform field: a referrer or nested index may name a platform too.
        if (child.get("mediaType") not in (*MANIFESTS, None) or referrer(child)
                or not re.fullmatch(DIGEST, str(child.get("digest")))):
            return {}  # a nested index or a referrer: not an image this index can select
        if "platform" in child:
            return child["platform"] or {}
        # The platform is optional in an index; the child image's config names it instead.
        config = json.loads(run("skopeo", "inspect", "--config", "--raw", *options(side, reference=repository),
                                f"{repository}@{child['digest']}"))
        return config if isinstance(config, dict) else {}

    matches = [child["digest"] for child in data["manifests"]
               if {k: platform(child).get(k) for k in want} == want]
    if len(matches) != 1 or not re.fullmatch(DIGEST, matches[0]):
        raise MirrorError(f"{reference}: expected one {wanted} image, found {len(matches)}")
    return matches[0]


def publish_tags(tag, transfer, repository, side):
    """The tags an image gets in MIRROR_REGISTRY: the source tag, unchanged.

    latest names no release, and once it moves the registry may garbage-collect the untagged
    old image. A latest image is therefore also tagged with the version it reports.
    """
    if tag != "latest":
        return [tag]
    version = app_version(f"{repository}@{transfer}", side)
    return ["latest", *([version] if version not in ("", "latest") else [])]


def app_version(reference, side):
    """The version an image reports about itself, for images published as latest.

    Bitnami's Docker Hub images ship only latest; every other tag is a signature or
    metadata artifact. An image that reports no version gives "". A failed lookup raises,
    so a run never reports success while the version tag is missing.
    """
    wanted = os.environ.get("MIRROR_PLATFORM", "").strip()
    os_name, _, arch = wanted.partition("/")
    override = [f"--override-os={os_name}", f"--override-arch={arch.split('/')[0]}"] if wanted else []
    try:
        if not wanted:
            # Inspect one image of an index, not whichever platform this host happens to run.
            children = json.loads(run("skopeo", "inspect", "--raw", *options(side, reference=reference), reference)).get("manifests")
            images = [child["digest"] for child in children or [] if image_child(child, None, 0)]
            reference = reference.rsplit("@", 1)[0] + "@" + images[0] if images else reference
        data = json.loads(run("skopeo", *override, "inspect", *options(side, reference=reference), reference))
    except MirrorError as error:
        raise MirrorError(f"cannot read the version of {reference}: {error}") from error
    labels = data.get("Labels") or {}
    found = [labels.get("org.opencontainers.image.version"), labels.get("app.kubernetes.io/version")]
    found += [env.split("=", 1)[1] for env in data.get("Env") or [] if env.startswith("APP_VERSION=")]
    return next((v for v in found if v and re.fullmatch(TAG, v)), "")


class Redirects(urllib.request.HTTPRedirectHandler):
    """Remembers where a download was sent, so a refusal names the host a proxy allowlist needs."""

    def __init__(self):
        self.last = None

    def redirect_request(self, request, response, code, message, headers, url):
        # Without the query: a release download is redirected to a URL signed for a few minutes.
        self.last = urllib.parse.urlsplit(url)._replace(query="", fragment="").geturl()
        say(f"+ redirected to {self.last}")
        return super().redirect_request(request, response, code, message, headers, url)


def download(url):
    say(f"+ GET {url}")
    redirects = Redirects()
    # build_opener keeps the default handlers, HTTPS_PROXY and NO_PROXY among them.
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=tls_context()), redirects)
    # Some chart hosts refuse Python's default User-Agent (charts.jetstack.io answers 403).
    request = urllib.request.Request(url, headers={"User-Agent": f"gitlab-registry-mirror/{VERSION}"})
    try:
        with opener.open(request, timeout=600) as response:
            data = response.read(DOWNLOAD_LIMIT + 1)
    except (urllib.error.URLError, OSError) as error:
        where = f"GET {url}" + (f" (redirected to {redirects.last})" if redirects.last else "")
        host = urllib.parse.urlsplit(redirects.last or url).hostname or ""
        proxy = urllib.request.getproxies().get(urllib.parse.urlsplit(url).scheme)
        if proxy and not urllib.request.proxy_bypass(host):
            where += f" through proxy {re.sub(r'://[^/@]+@', '://', proxy)}"
        reason = f"HTTP {error.code}" if isinstance(error, urllib.error.HTTPError) else getattr(error, "reason", error)
        raise MirrorError(f"{where}: {reason}") from error
    if len(data) > DOWNLOAD_LIMIT:
        raise MirrorError(f"GET {url}: larger than {DOWNLOAD_LIMIT >> 20} MiB")
    return data


def chart_url(index, digest):
    """The first URL of the index.yaml entry whose digest is digest. helm repo index writes block YAML: each
    entry is a list item with its keys, digest and urls among them, indented alike."""
    lines = index.splitlines()
    hexdigest = digest.removeprefix("sha256:")
    found = next((n for n, line in enumerate(lines)
                  if re.fullmatch(rf"\s*(?:- )?digest: *['\"]?{hexdigest}['\"]?\s*", line)), None)
    if found is None:
        raise MirrorError(f"the Helm repository index lists no chart with digest {digest}")
    keys = len(lines[found]) - len(lines[found].lstrip(" -"))
    start = found
    while start and not lines[start].startswith(" " * (keys - 2) + "- "):
        start -= 1
    end = found + 1
    while end < len(lines) and (not lines[end].strip() or len(lines[end]) - len(lines[end].lstrip()) >= keys):
        end += 1
    urls = re.search(r"^\s*(?:- )?urls:\s*\n\s*- ['\"]?([^'\"\s]+)", "\n".join(lines[start:end]), re.M)
    if not urls:
        raise MirrorError(f"the Helm repository index entry with digest {digest} has no urls")
    return urls[1]


def chart_metadata(tarball):
    """The Chart.yaml fields helm push puts in the chart's OCI config."""
    with tarfile.open(fileobj=io.BytesIO(tarball)) as archive:
        member = next((m for m in archive.getmembers() if m.isfile() and re.fullmatch(r"[^/]+/Chart\.yaml", m.name)), None)
        if member is None:
            raise MirrorError("the chart tarball has no <chart>/Chart.yaml")
        text = archive.extractfile(member).read().decode()
    fields = re.findall(r"^(apiVersion|name|version|appVersion|type|kubeVersion): *['\"]?(.*?)['\"]?\s*$", text, re.M)
    return dict(fields)


@functools.cache
def chart_layout(source):
    """A Helm repository chart as an OCI layout holding it the way helm push does, and its manifest digest.
    The repository's index.yaml gives the chart's URL, and the tarball must match the pinned digest. The same
    tarball always gives the same manifest digest."""
    match, digest = CHART_SOURCE.fullmatch(source.partition("@")[0]), source.partition("@")[2]
    repository = match["url"] + "/"
    url = urllib.parse.urljoin(repository, chart_url(download(repository + "index.yaml").decode(), digest))
    if urllib.parse.urlsplit(url).scheme not in ("http", "https") or not urllib.parse.urlsplit(url).netloc:
        raise MirrorError(f"the Helm repository index gives {url} for {digest}; only an http(s) URL is fetched")
    tarball = download(url)
    if "sha256:" + hashlib.sha256(tarball).hexdigest() != digest:
        raise MirrorError(f"{url} does not match the pinned digest {digest}")
    found = oci_layout((canonical(chart_metadata(tarball)), CHART_CONFIG), [(tarball, CHART_LAYERS[0])], match["tag"])
    progress(f"chart {url} checked against {digest}")
    return found


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def oci_layout(config, layers, tag):
    """An OCI layout holding one image manifest, tagged tag, and the manifest's digest. config and each layer
    are (bytes, media type). The same bytes always give the same digest."""
    layout = Path(tempfile.mkdtemp(prefix="mirror-layout-"))
    atexit.register(shutil.rmtree, layout, ignore_errors=True)
    (layout / "blobs/sha256").mkdir(parents=True)

    def blob(data, media_type):
        name = hashlib.sha256(data).hexdigest()
        (layout / "blobs/sha256" / name).write_bytes(data)
        return {"mediaType": media_type, "digest": "sha256:" + name, "size": len(data)}

    manifest = blob(canonical({"schemaVersion": 2, "mediaType": MANIFESTS[0], "config": blob(*config),
                               "layers": [blob(*layer) for layer in layers]}), MANIFESTS[0])
    reference = {**manifest, "annotations": {"org.opencontainers.image.ref.name": tag}}
    (layout / "index.json").write_bytes(canonical({"schemaVersion": 2, "manifests": [reference]}))
    (layout / "oci-layout").write_bytes(canonical({"imageLayoutVersion": "1.0.0"}))
    return layout, manifest["digest"]


# With MIRROR_PLATFORM, sync copies one image out of an upstream index, and the index, whose digest images.txt
# pins, never crosses. A provenance image beside it, tagged after the image's digest, carries the index's exact
# bytes and the source reference, so the far side can check offline that the image is that platform of that index.
# It is an ordinary single-layer image of that platform, so every registry and NiFi Platform Selection take it.
PROVENANCE_TAG = re.compile(r"sha256-([0-9a-f]{64})\.prov")
PROVENANCE_FILES = ("provenance.json", "index.json")


def provenance_tag(digest):
    return digest.replace(":", "-") + ".prov"


def digest_tag(tag, digest):
    """tag-<first 12 hex of digest>: a tag that never moves, so the image stays tagged, and safe from garbage
    collection, after its source tag moves. Cut to fit the 128-character tag limit."""
    return f"{tag[:115]}-{digest[7:19]}"


def digest_tags(source, tags, digest):
    """With MIRROR_DIGEST_TAGS, a digest tag for each of tags; none for a Helm repository chart."""
    if not env_flag("MIRROR_DIGEST_TAGS") or CHART_SOURCE.fullmatch(source.partition("@")[0]):
        return []
    return [digest_tag(t, digest) for t in tags]


def provenance_of(record):
    """The provenance digest a ledger record names, with MIRROR_PROVENANCE; otherwise None, so none is sent."""
    return record.get("provenance") if env_flag("MIRROR_PROVENANCE") else None


def provenance_layout(index, source, digest, platform):
    """The provenance image for digest, the platform image of the upstream index at source
    (registry/repo:tag@sha256:...), whose exact bytes are index: an OCI layout and its digest."""
    record = json.dumps({"source": source, "platform": platform, "digest": digest}, indent=2, sort_keys=True).encode()
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, data in zip(PROVENANCE_FILES, (record, index)):
            member = tarfile.TarInfo(name)  # time 0, owner root: the same input gives the same digest
            member.size, member.mode = len(data), 0o444
            tar.addfile(member, io.BytesIO(data))
    layer = archive.getvalue()
    os_name, architecture, *variant = platform.split("/")
    config = {"architecture": architecture, "os": os_name, **({"variant": variant[0]} if variant else {}),
              "rootfs": {"type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(layer).hexdigest()]}}
    return oci_layout((canonical(config), IMAGE_CONFIGS[0]), [(layer, "application/vnd.oci.image.layer.v1.tar")], "prov")


def check_provenance(directory, digest):
    """The record of the provenance image in directory (a skopeo dir: copy), once it proves digest is the
    platform image of the upstream index it names: the index's bytes hash to the digest in its source
    reference and list digest for its platform. Raises otherwise."""
    try:
        layers = json.loads((directory / "manifest.json").read_bytes()).get("layers") or []
        layer = directory / str(layers[0].get("digest"))[7:] if len(layers) == 1 else None
        if not layer or not layer.is_file() or "sha256:" + sha256(layer) != layers[0]["digest"]:
            raise MirrorError("not a provenance image: it needs one layer, present and matching its digest")
        with tarfile.open(layer, "r:") as tar:
            files = {m.name: tar.extractfile(m).read() for m in tar if m.isfile() and m.name in PROVENANCE_FILES}
        record, index = json.loads(files["provenance.json"]), files["index.json"]
        children = json.loads(index).get("manifests") or []
        source, platform = str(record["source"]), str(record["platform"])
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, tarfile.TarError) as error:
        raise MirrorError(f"not a provenance image: {error!r}") from error
    upstream = source.rpartition("@")[2]
    if record.get("digest") != digest:
        raise MirrorError(f"the provenance names {record.get('digest')}, not {digest}")
    if "sha256:" + hashlib.sha256(index).hexdigest() != upstream:
        raise MirrorError(f"the upstream index it carries does not hash to {upstream}, the digest of {source}")
    want = dict(zip(("os", "architecture", "variant"), platform.split("/")))
    # An index entry may leave out its platform; sync then chose the child by its config.
    if not any(isinstance(c, dict) and c.get("digest") == digest
               and {k: (c.get("platform") or want).get(k) for k in want} == want for c in children):
        raise MirrorError(f"the upstream index {upstream} lists no {platform} image {digest}")
    return record


def push_provenance(image, transfer, low, ledger, dry_run):
    """Put the provenance image for transfer, the platform image sync took from image's upstream index, beside
    it in MIRROR_REGISTRY, and return its digest. Upstream is read only when the tag is not where the ledger
    says."""
    key = f"{image['target']}:{provenance_tag(transfer)}"
    destination = f"docker://{low}/{key}"
    known = (ledger["synced"].get(f"{image['target']}:{image['tag']}") or {}).get("provenance")
    present = present_digest(destination, "MIRROR_REGISTRY")
    if known and present == known:
        progress(f"already in MIRROR_REGISTRY: {low}/{key}@{present}")
        return present
    index = fetch_manifest("docker://" + transport_reference(image["source"]))
    layout, digest = provenance_layout(index, image["source"], transfer, os.environ["MIRROR_PLATFORM"].strip())
    if present == digest:
        return digest
    if dry_run:
        print(f"would copy: provenance of {image['source']} -> {low}/{key}")
        return known
    progress(f"copying: provenance of {image['source']} -> {low}/{key}")
    ledger["sent"].pop(key, None)  # new, or lost in MIRROR_REGISTRY and so maybe on the high side: ask again
    copy(f"oci:{layout}:prov", destination, None, "MIRROR_REGISTRY")
    if raw_digest(destination, "MIRROR_REGISTRY") != digest:
        raise MirrorError(f"digest mismatch in MIRROR_REGISTRY: {key}")
    progress(f"pushed to MIRROR_REGISTRY: {low}/{key}@{digest}")
    return digest


def companions(host, repository, tag):
    """[(host, repository, tag)] for the digest tag and provenance image beside the image at tag, those present."""
    if PROVENANCE_TAG.fullmatch(tag):
        return []
    digest = present_digest(f"docker://{host}/{repository}:{tag}", side_of(host))
    if not digest:
        return []
    pinned, proof = digest_tag(tag, digest), provenance_tag(digest)
    return ([(host, repository, pinned)] * (present_digest(f"docker://{host}/{repository}:{pinned}", side_of(host)) == digest)
            + [(host, repository, proof)] * bool(present_digest(f"docker://{host}/{repository}:{proof}", side_of(host))))


def verify_provenance(path, entries):
    """Check each named image in MIRROR_REGISTRY, else each catalog image, against its provenance image, offline:
    one that images.txt pins at its own digest crossed whole; any other must have a provenance image proving
    it is the platform image of its upstream index, and that index must be the one images.txt pins, when it
    names the image."""
    registry("MIRROR_REGISTRY")
    pins = {f"{i['target']}:{i['tag']}": i for i in catalog(path)} if path.exists() else {}
    names = [name for text in entries for name in named(text)] or [
        key for key, i in pins.items() if not CHART_SOURCE.fullmatch(i["source"].partition("@")[0])]
    if not names:
        raise UsageError("verify-provenance needs images: name them, or give --catalog images.txt")
    checked_images, failed = 0, []
    for host, repository, tag in dict.fromkeys(found for name in names for found in export_tags(name)):
        if PROVENANCE_TAG.fullmatch(tag):
            continue
        reference = f"{host}/{repository}:{tag}"
        checked_images += 1
        try:
            digest = raw_digest(f"docker://{reference}", side_of(host))
            pinned = (pins.get(f"{repository}:{tag}") or {}).get("digest")
            if digest == pinned:
                progress(f"verified: {reference}@{digest} is the image images.txt pins, whole")
                continue
            proof = f"docker://{host}/{repository}:{provenance_tag(digest)}"
            if not present_digest(proof, side_of(host)):
                raise MirrorError(f"no provenance image {repository}:{provenance_tag(digest)} for {digest}")
            with tempfile.TemporaryDirectory(prefix="mirror-provenance-") as scratch:
                copy(proof, f"dir:{scratch}/copy", side_of(host))
                record = check_provenance(Path(scratch, "copy"), digest)
            upstream = record["source"].rpartition("@")[2]
            if pinned and upstream != pinned:
                raise MirrorError(f"its upstream index is {upstream}, but images.txt pins {pinned}")
            progress(f"verified: {reference}@{digest} is the {record['platform']} image of {record['source']}")
        except MirrorError as error:
            fail(f"{reference}: {error}")
            failed.append(reference)
    if failed:
        raise MirrorError(f"{len(failed)} of {checked_images} image(s) failed provenance: {', '.join(failed)}")
    progress(f"{checked_images} image(s) verified")


def pin(image):
    """What the ledger records per catalog tag: the approved digest and the platform choice."""
    return f"{image['digest']} {os.environ.get('MIRROR_PLATFORM', '').strip()}".strip()


def sync(path, ledger_file, dry_run=False):
    """Copy every catalog image into MIRROR_REGISTRY by digest. Safe to run any number of times: a tag
    already at its digest is left alone. The ledger records what is there, for export. With dry_run it reads
    both registries, prints what it would copy and changes nothing: no copy, no ledger save. An image that
    fails is reported and the rest carry on: exit 3 when some synced, 1 when none did."""
    low = registry("MIRROR_REGISTRY")
    images = catalog(path)
    if not images:
        raise MirrorError("catalog is empty; add an image before syncing")
    ledger = load_ledger(ledger_file, low)
    known, platforms = ledger.get("platforms", {}), {}
    platform = os.environ.get("MIRROR_PLATFORM", "").strip()
    # A tag a catalog entry pins, or pinned before its line was removed, is never a version tag.
    pinned = ledger.setdefault("pinned", [])
    loaded = json.dumps(ledger, sort_keys=True)  # a run that changes nothing, failed images included, saves nothing
    catalog_tags = {f"{i['target']}:{i['tag']}" for i in images} | set(pinned)
    copied, changed, failed = 0, [], []
    for image in images:
        key = f"{image['target']}:{image['tag']}"
        try:
            source = transport_reference(image["source"])  # by digest: a moved source tag changes nothing
            # Remember each platform and version-tag choice, so an unchanged image needs no source request.
            lookup = f"{image['digest']} {platform} {image['tag']}"
            cached = known.get(lookup)
            if isinstance(cached, list) and len(cached) == 2 and isinstance(cached[1], list):
                transfer, tags = cached
            elif CHART_SOURCE.fullmatch(image["source"].partition("@")[0]):
                transfer, tags = chart_layout(image["source"])[1], [image["tag"]]
            else:
                transfer = platform_digest("docker://" + source, image["digest"], side_of(source))
                tags = publish_tags(image["tag"], transfer, "docker://" + source.split("@")[0], side_of(source))
            if tags != ["latest"]:  # a latest image with no version yet is asked again next run
                platforms[lookup] = [transfer, tags]
            for tag in tags[1:]:
                if f"{image['target']}:{tag}" in catalog_tags:
                    warn(f"{key} reports version {tag}, which images.txt pins or once pinned; not tagging it")
            tags = [tags[0], *[t for t in tags[1:] if f"{image['target']}:{t}" not in catalog_tags]]
            tags += digest_tags(image["source"], tags, transfer)  # after the cache: a synced image gains them next run
            if key not in pinned:
                # Recorded before the first copy, so a run that fails after it still protects the tag.
                pinned.append(key)
                if not dry_run:
                    save_ledger(ledger_file, ledger)
            for number, tag in enumerate(tags):
                destination = f"docker://{low}/{image['target']}:{tag}"
                try:
                    observed = raw_digest(destination, "MIRROR_REGISTRY")
                except MirrorError as error:  # missing, deleted or expired: copy it; a real fault fails the copy
                    observed = None
                    say(f"not readable in MIRROR_REGISTRY, copying: {error}")
                if observed == transfer:
                    progress(f"already in MIRROR_REGISTRY: {low}/{image['target']}:{tag}@{transfer}")
                    continue
                if dry_run:
                    print(f"would copy: {source.split('@')[0]}@{transfer} -> {low}/{image['target']}:{tag}")
                    copied += 1
                    continue
                progress(f"copying: {source.split('@')[0]}@{transfer} -> {low}/{image['target']}:{tag}"
                         + (f" (target has {observed})" if observed else ""))
                if (ledger["sent"].get(f"{image['target']}:{tag}") or {}).get("digest") == transfer:
                    # The low registry lost what was sent, so the high one may have too: ask for it again. Saved
                    # before the copy, so a run that fails after it still asks next time.
                    del ledger["sent"][f"{image['target']}:{tag}"]
                    save_ledger(ledger_file, ledger)
                if number:  # a version tag points at the image already in MIRROR_REGISTRY
                    copy(f"docker://{low}/{image['target']}@{transfer}", destination, "MIRROR_REGISTRY", "MIRROR_REGISTRY")
                elif CHART_SOURCE.fullmatch(image["source"].partition("@")[0]):
                    copy(f"oci:{chart_layout(image['source'])[0]}:{image['tag']}", destination, None, "MIRROR_REGISTRY")
                else:
                    copy("docker://" + source.split("@")[0] + "@" + transfer, destination, side_of(source), "MIRROR_REGISTRY")
                if raw_digest(destination, "MIRROR_REGISTRY") != transfer:
                    raise MirrorError(f"digest mismatch in MIRROR_REGISTRY: {image['target']}:{tag}")
                progress(f"pushed to MIRROR_REGISTRY: {low}/{image['target']}:{tag}@{transfer}")
                copied += 1
                changed.append({"repository": image["target"], "tag": tag, "digest": transfer})
            record = {"pin": pin(image), "digest": transfer, "tags": tags}
            if platform and env_flag("MIRROR_PROVENANCE") and transfer != image["digest"] and not CHART_SOURCE.fullmatch(image["source"].partition("@")[0]):
                record["provenance"] = push_provenance(image, transfer, low, ledger, dry_run)
            ledger["synced"][key] = record
        except UsageError:
            raise
        except MirrorError as error:  # one image that still fails after retries does not stop the rest
            fail(f"{key}: {error}; continuing with the rest")
            failed.append(f"{key}: {error}")
    ledger["platforms"] = platforms
    if json.dumps(ledger, sort_keys=True) != loaded and not dry_run:
        save_ledger(ledger_file, ledger)
    prune_unlisted_sboms(images, ledger, dry_run)
    if dry_run:
        progress(f"dry run: {copied} tag(s) of {len(images)} image(s) would be copied into {low}, nothing changed")
    else:
        progress(f"synced {len(images) - len(failed)} image(s) into {low}: {copied} tag(s) copied, the rest already there")
    if failed:  # one image's failure never stops the others: only a run where nothing synced is an error
        error = Partial if len(failed) < len(images) else MirrorError
        raise error(f"{len(failed)} of {len(images)} image(s) not synced:\n  " + "\n  ".join(failed))
    return [] if dry_run else changed


def synced_images(path, ledger_file, everything=False, sbom_dir=None):
    """Images sync has put in MIRROR_REGISTRY and the webhook has not sent at that digest, or every synced one
    (everything), as low/target:tag@digest: what the pipeline scans before it sends. Helm repository charts
    hold no packages and are left out. With sbom_dir, each one's kept SBOM is downloaded there first."""
    low = registry("MIRROR_REGISTRY")
    ledger = load_ledger(ledger_file, low, create=False) or {}
    synced, sent = ledger.get("synced", {}), ledger.get("sent", {})
    for image in catalog(path):
        key = f"{image['target']}:{image['tag']}"
        record = synced.get(key) or {}
        if record.get("pin") != pin(image) or CHART_SOURCE.fullmatch(image["source"].partition("@")[0]):
            continue
        if not everything and (sent.get(key) or {}).get("digest") == record["digest"]:
            continue
        if sbom_dir:
            kept_sbom(record["digest"], sbom_dir)
        print(f"{low}/{key}@{record['digest']}")


SEVERITIES = ("Critical", "High", "Medium", "Low")
RISK_SHOWN, RISK_ROWS = 10, 30  # report's highest-risk table: Grype risk from, and rows at most


def add_risky(risky, image, found):
    """Add image's findings at Grype risk RISK_SHOWN or more, or known exploited, to risky: one entry per
    image and vulnerability, with each affected package."""
    for m in found:
        v = m["vulnerability"]
        if (v.get("risk") or 0) >= RISK_SHOWN or v.get("knownExploited"):
            row = risky.setdefault((image, v.get("id")), {"v": v, "packages": {}})
            row["packages"][m.get("artifact", {}).get("name")] = m.get("artifact", {}).get("version")


def print_risky(risky):
    """report's Highest risk table: known exploits first, then by risk, RISK_ROWS rows at most."""
    if not risky:
        return
    print(f"\n### Highest risk: {len(risky)} finding(s) at risk {RISK_SHOWN} or more, or known exploited\n\n"
          "Risk (0 to 100) is Grype's: severity weighed by the chance of an exploit (EPSS) and whether one is known (CISA's list). "
          "The gate uses severity; read these first. To hold an image anyway, press play on send with "
          "MIRROR_HOLD_IMAGES set to its Image (several: spaces, commas or lines).\n")
    print("| Risk | Exploited | Image | Vulnerability | Severity | Packages | Fix |\n|---|---|---|---|---|---|---|")
    ranked = sorted(risky.items(), key=lambda kv: (not kv[1]["v"].get("knownExploited"), -(kv[1]["v"].get("risk") or 0)))
    for (image, vid), row in ranked[:RISK_ROWS]:
        v, fix = row["v"], row["v"].get("fix") or {}
        print(f"| {v.get('risk') or 0:.0f} | {'yes' if v.get('knownExploited') else ''} | `{image}` | {vid} "
              f"| {v.get('severity')} | {', '.join(f'{n} {ver}' for n, ver in sorted(row['packages'].items()))} "
              f"| {', '.join(fix.get('versions') or []) if fix.get('state') == 'fixed' else 'none'} |")
    if len(ranked) > RISK_ROWS:
        print(f"\n{len(ranked) - RISK_ROWS} more not shown: each image's findings are in sbom/<digest>.grype.json.")


def grype_matches(file):
    """The matches in a Grype JSON report, none when there is no report; a broken one stops report."""
    try:
        return (json.loads(file.read_text()).get("matches") or []) if file.exists() else []
    except ValueError:  # an empty file is what Grype leaves when it is stopped part way
        raise MirrorError(f"{file} is empty or broken, as a stopped scan leaves it: run scripts/scan.sh again") from None


def write_junit(path, cases, level, gated):
    """report's cases as a JUnit report for GitLab's Tests tab: one test per image, failed when the gate
    holds it (or would, with MIRROR_VULN_GATE off), with the findings that hold it as the failure text."""
    import xml.etree.ElementTree as ET

    def xml_safe(text):  # XML 1.0 has no control characters: ElementTree writes them and GitLab rejects the file
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "?", text)
    cases = [{**case, "reference": xml_safe(case["reference"]), "result": xml_safe(case["result"]),
              "reasons": [xml_safe(reason) for reason in case["reasons"]]} for case in cases]
    failed = sum(bool(case["reasons"]) for case in cases)
    suites = ET.Element("testsuites")
    suite = ET.SubElement(suites, "testsuite", name=f"image scan (gate at {level})",
                          tests=str(len(cases)), failures=str(failed))
    for case in cases:
        repository, _, rest = case["reference"].partition("/")[2].rpartition("@")[0].rpartition(":")
        counts = ", ".join(f"{n} {s.lower()}" for n, s in zip(case["counts"], SEVERITIES))
        test = ET.SubElement(suite, "testcase", classname=repository, name=f"{rest}: {counts}")
        if case["reasons"]:
            failure = ET.SubElement(test, "failure", message=f"{case['result']}: {case['reasons'][0]}")
            failure.text = "\n".join([case["reference"], f"{case['result']}, gate at {level}"
                                       + ("" if gated else " (MIRROR_VULN_GATE is off: sent)")] + case["reasons"])
        else:
            ET.SubElement(test, "system-out").text = f"{case['reference']} {case['result']}"
    ET.ElementTree(suites).write(path, encoding="utf-8", xml_declaration=True)


def scan_case(reference, file, found, missing, blocked, gate, held_as):
    """One image's line in report: its findings by severity, its result, and why it is held (the findings
    at GRYPE_FAIL_ON or worse, or no SBOM)."""
    counts = [sum(m["vulnerability"].get("severity") == severity for m in found) for severity in SEVERITIES]
    reasons = []
    if reference in missing:
        result, reasons = f"{held_as}: no SBOM", ["Syft could not read the image"]
    elif reference in blocked:
        result = held_as
        reasons = [f"{m['vulnerability'].get('id')} in "
                   f"{m.get('artifact', {}).get('name')} {m.get('artifact', {}).get('version')}, "
                   + (f"fixed in {', '.join(m['vulnerability']['fix'].get('versions') or ['?'])}"
                      if (m["vulnerability"].get("fix") or {}).get("state") == "fixed" else "no fix")
                   for m in found if m["vulnerability"].get("severity") in gate] \
            or ["the scan blocked it without a finding to list: see the scan job's log"]
    elif file.exists():
        result = "passed"
    else:
        result = "not scanned (no packages)"
    return {"reference": reference, "counts": counts, "result": result, "reasons": reasons}


def report(listing, directory, junit=None):
    """The scan as a Markdown table on stdout, for a person to read before the send: one row per image in
    listing (what scan read) with its findings by severity and
    whether it passed, then the findings at Grype risk RISK_SHOWN or more or known exploited, highest first, then
    each held image's findings at GRYPE_FAIL_ON or worse. Reads DIR's Grype reports,
    blocked.txt and missing.txt. Without MIRROR_VULN_GATE nothing is held: it says what the gate would hold."""
    directory = Path(directory)

    def lines(file):
        return [line.strip() for line in file.read_text().splitlines() if line.strip()] if file.exists() else []
    blocked, missing = set(lines(directory / "blocked.txt")), set(lines(directory / "missing.txt"))
    level = os.environ.get("GRYPE_FAIL_ON", "critical").strip().capitalize()
    gate = SEVERITIES[:SEVERITIES.index(level) + 1] if level in SEVERITIES else SEVERITIES + ("Negligible", "Unknown")
    gated = env_flag("MIRROR_VULN_GATE")
    held_as = "held" if gated else "sent, the gate would hold it"
    risky, cases = {}, []
    for reference in lines(Path(listing)):
        file = directory / f"{reference.rpartition('@')[2].replace(':', '-')}.grype.json"
        found = grype_matches(file)
        add_risky(risky, reference.rpartition("@")[0], found)
        cases.append(scan_case(reference, file, found, missing, blocked, gate, held_as))
    rows = [f"| `{c['reference']}` | " + " | ".join(map(str, c["counts"])) + f" | {c['result']} |" for c in cases]
    findings = [c for c in cases if c["reference"] in blocked and c["reference"] not in missing]  # missing wins
    details = [f"- `{c['reference']}`: {reason}" for c in findings for reason in c["reasons"]]
    vulnerable = len(findings)
    unread = sum(c["reference"] in missing for c in cases)
    held, why = vulnerable + unread, f"{vulnerable} for findings, {unread} not scanned"
    if gated:
        print(f"## Scan: {len(rows) - held} of {len(rows)} image(s) can be sent, {held} held ({why})\n")
    else:
        print(f"## Scan: {len(rows)} image(s) scanned, all sent: MIRROR_VULN_GATE is off. "
              f"The gate would hold {held} ({why})\n")
    print(f"Findings by severity. "
          f"An image is {'held' if gated else 'flagged'} at {level} or worse.\n")
    print("| Image | " + " | ".join(SEVERITIES) + " | Result |")
    print("|---|" + "---|" * len(SEVERITIES) + "---|")
    print("\n".join(rows))
    print_risky(risky)
    if junit:
        write_junit(junit, cases, level, gated)
    if details:
        print(f"\n### Why each {'held' if gated else 'flagged'} image is {'held' if gated else 'flagged'}\n\n"
              + "\n".join(details))


def pending(path, ledger_file, everything=False, sbom_dir=None):
    """Catalog sources not yet in MIRROR_REGISTRY at their current digest: what sync copies next, or every
    source (everything). With sbom_dir, each one's SBOM the sync job kept is downloaded there first. Each Helm
    repository chart sync copies next is downloaded and checked now, so a merge request fails on a chart its
    pin or a proxy allowlist would stop, not the sync after the merge."""
    synced, failed = {}, []
    if not everything:  # the verify job runs outside the mirror-low environment, so it may not see MIRROR_REGISTRY
        ledger = load_ledger(ledger_file, os.environ.get("MIRROR_REGISTRY", "").strip().rstrip("/"), create=False) or {}
        synced = ledger.get("synced", {})
    for image in catalog(path):
        if everything or (synced.get(f"{image['target']}:{image['tag']}") or {}).get("pin") != pin(image):
            if sbom_dir:
                kept_sbom(image["digest"], sbom_dir)
            if not everything and CHART_SOURCE.fullmatch(image["source"].partition("@")[0]):
                try:
                    chart_layout(image["source"])
                except MirrorError as error:
                    failed.append(str(error))
            print(image["source"])
    if failed:
        raise MirrorError(f"{len(failed)} chart(s) sync cannot download:\n  " + "\n  ".join(failed))


def package_pages(query):
    """Every entry of a paged packages API list at query, a URL or a path under the packages URL."""
    entries, page = [], 1
    while True:
        batch = json.loads(package_request("GET", url=f"{query}&per_page=100&page={page}") or b"[]")
        entries += batch
        if len(batch) < 100:
            return entries
        page += 1


def prune_sboms(keep):
    """Delete each kept SBOM and scan report whose digest is not in keep (the digests sync lists), and every
    sha256-<hex> version of the package (one per digest, the layout before it); any other version stays. Only main's sync prunes: a
    test branch's ledger lists other images. The files are a cache, so a wrong delete only makes Syft run
    again. A token that may not delete leaves them with a warning."""
    api = (os.environ.get("MIRROR_GITLAB_API_URL") or os.environ.get("CI_API_V4_URL") or "").rstrip("/")
    project = os.environ.get("CI_PROJECT_ID", "")
    if branch_test() or not keep or not (api and project):
        return
    packages_url = f"{api}/projects/{project}/packages"  # report's project, never MIRROR_LEDGER_PROJECT
    try:
        packages = [p for p in package_pages(f"{packages_url}?package_type=generic&package_name={SBOM_PACKAGE}")
                    if p["name"] == SBOM_PACKAGE]
        stale = [(p["id"], f["id"]) for p in packages if p["version"] == SBOM_VERSION
                 for f in package_pages(f"{packages_url}/{p['id']}/package_files?")
                 if f["file_name"].split(".")[0].replace("-", ":", 1) not in keep]
        old = [p["id"] for p in packages if re.fullmatch(r"sha256-[0-9a-f]{64}", p["version"] or "")]
        for package, file in stale:
            package_request("DELETE", url=f"{packages_url}/{package}/package_files/{file}")
        for package in old:
            package_request("DELETE", url=f"{packages_url}/{package}")
        if stale or old:
            progress(f"kept SBOMs: pruned {len(stale)} file(s) of images sync no longer lists"
                     + (f", and {len(old)} old per-digest version(s)" if old else ""))
    except MirrorError as error:
        warn(f"kept SBOMs not pruned: {error}")


def prune_unlisted_sboms(images, ledger, dry_run):
    """prune_sboms keeping every digest sync lists: each catalog image's pin and what it synced."""
    if dry_run:
        return
    keys = {f"{i['target']}:{i['tag']}" for i in images}
    prune_sboms({r.get("digest") for k, r in ledger["synced"].items() if k in keys} | {i["digest"] for i in images})


def kept_sbom(digest, directory):
    """Download the SBOM the sync job kept for digest into directory, unless it is there already. The sbom
    job then makes only the missing ones. Not kept, or no access: nothing, and Syft makes it."""
    name = f"{digest.replace(':', '-')}.cdx.json"
    file = safe_path(Path(directory) / name)
    if file.exists():
        return
    api = (os.environ.get("MIRROR_GITLAB_API_URL") or os.environ.get("CI_API_V4_URL") or "").rstrip("/")
    project = os.environ.get("CI_PROJECT_ID", "")
    if not (api and project):
        return
    try:
        raw = package_request("GET", url=f"{api}/projects/{project}/packages/generic/{SBOM_PACKAGE}/{SBOM_VERSION}/{name}")
    except MirrorError as error:
        warn(f"kept SBOM not read, Syft makes it again: {error}")
        return
    if not raw:
        return
    try:
        usable = json.loads(raw).get("bomFormat") == "CycloneDX"
    except (ValueError, AttributeError):
        usable = False
    if not usable:  # Syft makes it again, and report uploads that one over it
        warn(f"kept SBOM {name} is not a CycloneDX document, Syft makes it again")
        return
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(raw)
    with open(file.parent / "kept.txt", "a") as kept:  # report does not upload these again
        kept.write(name + "\n")
    progress(f"kept SBOM: {file}")


SIZE_UNITS = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4,
              "kb": 1000, "mb": 1000 ** 2, "gb": 1000 ** 3, "tb": 1000 ** 4,
              "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3, "tib": 1024 ** 4}


def size(text):
    """Bytes from a plain number, or a number with a coreutils suffix: K M G T and KiB MiB GiB TiB are
    powers of 1024, KB MB GB TB powers of 1000. An argparse type, so a bad size is a usage error."""
    match = re.fullmatch(r"([0-9]+)\s*([KMGT]|[KMGT]i?B)?", text.strip(), re.IGNORECASE)
    if not match or not int(match[1]):
        raise argparse.ArgumentTypeError(f"{text!r} is not a size: use bytes, or a number with K, M, G, T, "
                                         "KiB, MiB, GiB, TiB (powers of 1024) or KB, MB, GB, TB (powers of 1000)")
    return int(match[1]) * SIZE_UNITS[(match[2] or "").lower()]


def image_bytes(reference, side):
    """The bytes skopeo copy --all moves for reference (by digest): each manifest, config and layer once."""
    seen, total = set(), 0
    waiting = [reference]
    while waiting:
        current = waiting.pop()
        raw = run("skopeo", "inspect", "--raw", *options(side, reference=current), current)
        manifest = json.loads(raw)
        total += len(raw)
        for child in manifest.get("manifests", []):
            if child["digest"] not in seen:
                seen.add(child["digest"])
                waiting.append(current.rsplit("@", 1)[0] + "@" + child["digest"])
        for blob in [manifest.get("config") or {}, *manifest.get("layers", [])]:
            if blob.get("digest") and blob["digest"] not in seen:
                seen.add(blob["digest"])
                total += int(blob.get("size", 0))
    return total


def groups(images, cap):
    """Split images into tars of at most cap bytes, in order. An image larger than cap goes alone. Another tag of
    an image already in the tar (a digest tag) costs nothing: its blobs are stored once."""
    if not cap:
        return [images]
    found, total, held = [[]], 0, set()
    for image in images:
        key = (image["host"], image["repo"], image["digest"])
        need = 0 if key in held else image_bytes(f"docker://{image['host']}/{image['repo']}@{image['digest']}",
                                                 side_of(image["host"]))
        if need > cap:
            progress(f"{image['host']}/{image['repo']}:{image['tag']} is {need} bytes, over --max-size: it goes in a tar of its own")
        if need and found[-1] and total + need > cap:
            found.append([])
            total, held = 0, set()
        found[-1].append(image)
        total += need
        held.add(key)
    return found


def export_tags(entry):
    """registry/repo:tag, repo:tag or repo (every tag) -> [(host, repo, tag)]. No host: MIRROR_REGISTRY."""
    match = REFERENCE.fullmatch(entry.strip())
    if not match or not TARGET.fullmatch(match["repo"]):
        raise MirrorError(f"expected [registry/]repo[/path][:tag], not {entry!r}")
    host = match["host"] or registry("MIRROR_REGISTRY")
    if match["tag"]:
        return [(host, match["repo"], match["tag"])]
    listed = json.loads(run("skopeo", "list-tags", *options(side_of(host), reference=host), f"docker://{host}/{match['repo']}"))
    return [(host, match["repo"], tag) for tag in sorted(listed.get("Tags") or [])]


def share_blobs(layout, seen):
    """Hardlink a blob already stored for an earlier image, so a shared layer is on disk and in the tar once."""
    for path in sorted(layout.glob("*/*")):
        if not re.fullmatch(r"[0-9a-f]{64}", path.name):
            continue
        first = seen.setdefault(path.name, path)
        if first != path and not path.samefile(first):
            link = path.with_name(path.name + ".link")
            try:
                os.link(first, link)
            except OSError:  # a filesystem without hardlinks (exFAT, some shares) keeps both copies
                continue
            os.replace(link, path)


@contextmanager
def staging_dir(near, override=None):
    """A fresh working directory, removed afterwards whatever happens. It is made in override
    (--staging-dir or MIRROR_STAGING_DIR), else beside near, so it is on the disk that needs the space.
    skopeo's own scratch (TMPDIR) goes in it too, never the system /tmp."""
    parent = Path(override or os.environ.get("MIRROR_STAGING_DIR") or near)
    parent.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=".mirror-staging-", dir=parent))
    before = os.environ.get("TMPDIR")
    os.environ["TMPDIR"] = str(directory)
    progress(f"staging: {directory} (removed when done)")
    try:
        yield directory
    finally:
        if before is None:
            os.environ.pop("TMPDIR", None)
        else:
            os.environ["TMPDIR"] = before
        shutil.rmtree(directory, ignore_errors=True)


def named(text):
    """The references a line names: an images.txt line (source and target) names its target:tag in
    MIRROR_REGISTRY, anything else is references separated by spaces."""
    fields = text.split()
    if len(fields) == 2 and not image_problem(*fields, pinned=False):
        return [f"{fields[1]}:{source_match(fields[0].partition('@')[0])['tag']}"]
    return fields


def wanted_images(path, ledger_file, entries, files_from, everything):
    """What export or request takes: the named references, else every catalog image sync has put in
    MIRROR_REGISTRY (everything), else those the ledger has not sent at that digest."""
    entries = [name for text in entries for name in named(text)]
    entries += [name for file in files_from or () for _, text in list_lines(file) for name in named(text)]
    if entries:
        found = [found for entry in entries for found in export_tags(entry)]
        return [each for image in found for each in (image, *companions(*image))]  # companions share their image's tar
    low = registry("MIRROR_REGISTRY")
    ledger = load_ledger(ledger_file, low)
    synced, sent = ledger["synced"], ledger["sent"]
    found = []
    for image in catalog(path):
        record = synced.get(f"{image['target']}:{image['tag']}")
        if not record or record.get("pin") != pin(image):
            how = ("the pipeline has not synced it at this digest; name it to export it anyway"
                   if isinstance(ledger_file, str) else "run sync first")
            progress(f"not synced yet, {how}: {image['target']}:{image['tag']}")
            continue
        last = sent.get(f"{image['target']}:{image['tag']}") or {}
        # Per tag, so a tag added to an image already sent (a digest tag, a version) is sent on its own.
        tags = [t for t in record["tags"]
                if everything or (sent.get(f"{image['target']}:{t}") or {}).get("digest") != record["digest"]]
        proof = provenance_tag(record["digest"])  # sent with its image, and again whenever it changes
        if provenance_of(record) and (tags or (sent.get(f"{image['target']}:{proof}") or {}).get("digest") != record["provenance"]):
            tags = [*tags, proof]
        if tags:
            found += [(low, image["target"], tag) for tag in tags]
        else:
            # The ledger keys on target path and digest, not source: a new source at a sent digest is not sent.
            when = f" on {last['time']}" if last.get("time") else ""
            progress(f"already sent at {record['digest']}{when}, skipped (send again: --all or its name, in a pipeline MIRROR_RESEND_ALL or MIRROR_RESEND_IMAGES): "
                     f"{image['target']}:{image['tag']}")
    return found


def source_images(path, entries, files_from, everything):
    """images.txt lines read from their source registry, never MIRROR_REGISTRY: each lands at its target path
    and digest. A source without a target lands at its path without the host; one without a digest is
    exported at the digest its tag has now."""
    if everything:
        images = []
        for i in catalog(path):
            match = SOURCE.fullmatch(i["source"].partition("@")[0])
            if match:
                images.append({**match.groupdict(), "digest": i["digest"], "target": i["target"]})
            else:
                warn(f"{i['source']}: a Helm repository chart, skipped; export it from MIRROR_REGISTRY after sync")
        return images
    lines = [" ".join(entries)] + [text for file in files_from or () for _, text in list_lines(file)]
    images = []
    for fields in (line.split() for line in lines):
        while fields:
            source = fields.pop(0)
            target = fields.pop(0) if fields and not re.match(rf"(?:{HOST})/", fields[0]) else None
            name, _, digest = source.partition("@")
            match = SOURCE.fullmatch(name)
            if not match:
                raise MirrorError(f"--from-source takes <registry>/<repository>:<tag>[@sha256:<digest>] [<target>], "
                                  f"not {source!r}")
            problem = image_problem(source, target or match["repo"], pinned=bool(digest))
            if problem:
                raise MirrorError(problem)
            images.append({**match.groupdict(), "target": target or match["repo"],
                           "digest": digest or raw_digest(f"docker://{name}", side_of(name))})
    return images


def export(path, ledger_file, entries=(), files_from=None, everything=False, output=None, max_size=None,
           staging=None, base=None, dry_run=False, from_source=False):
    """Copy images out of a registry into tar files, each with a .sha256 beside it. Bytes and digests are
    unchanged: every image is a skopeo dir: copy, which keeps a Docker manifest list as it is.

    Takes the named images, or every synced catalog image with everything. With from_source the names are
    images.txt lines (everything: the whole catalog), read from their source registry at their pinned digest,
    so MIRROR_REGISTRY and the ledger are never read. Reads registries only and changes nothing, the ledger
    included. Returns the tars written.
    With output "-" the one finished tar is written to stdout instead, with no .sha256 (the reader checksums
    the stream) and every message on stderr.
    """
    to_stdout = str(output) == "-"
    if not (entries or files_from or everything):
        raise UsageError("export needs images to copy: name them, give -T FILE, or --all for every synced catalog image")
    if from_source:
        images = source_images(path, entries, files_from, everything)
    else:
        images = [{"host": host, "repo": repository, "tag": tag,
                   "digest": raw_digest(f"docker://{host}/{repository}:{tag}", side_of(host))}
                  for host, repository, tag in dict.fromkeys(wanted_images(path, ledger_file, entries, files_from, everything))]
    if not images:
        progress("nothing to export")
        return []
    output = Path(datetime.now(timezone.utc).strftime("container-images-%Y%m%dT%H%M%SZ.tar") if to_stdout or not output
                  else output)
    if output.suffix != ".tar":
        raise MirrorError(f"{output}: the output must end in .tar")
    batches = groups(images, max_size)
    names = [output] if len(batches) == 1 else [
        output.with_name(f"{output.stem}-{n:03d}-of-{len(batches):03d}.tar") for n in range(1, len(batches) + 1)]
    for name in () if to_stdout else names:
        if name.exists() or name.with_name(name.name + ".sha256").exists():
            raise MirrorError(f"{name} or its .sha256 already exists; choose another --output")
    if dry_run:
        for name, batch in zip(names, batches):
            print(f"would write: {name} and {name.name}.sha256 ({len(batch)} image tag(s))")
            for image in batch:
                print(f"  {image['host']}/{image['repo']}:{image['tag']}@{image['digest']}")
        return []
    if not to_stdout:
        output.parent.mkdir(parents=True, exist_ok=True)
    for name, batch in zip(names, batches):
        write_export(name, batch, staging, base, to_stdout)
    return names


def write_export(tar, images, staging, base, to_stdout=False):
    """One tar: export.json plus one numbered dir: copy per image. The tar is built in staging and moved
    into place, then its .sha256, so a reader of the output directory never sees half a file. With
    to_stdout the finished tar is copied to stdout instead and no .sha256 is written."""
    with staging_dir(tar.parent, staging) as work:
        layout = work / "export"
        layout.mkdir()
        entries, seen = [], {}
        for number, image in enumerate(images, 1):
            name = f"{number:06d}"
            copy(f"docker://{image['host']}/{image['repo']}@{image['digest']}", f"dir:{layout / name}",
                 side_of(image["host"]))
            if "sha256:" + sha256(layout / name / "manifest.json") != image["digest"]:
                raise MirrorError(f"digest changed during export: {image['host']}/{image['repo']}:{image['tag']}")
            share_blobs(layout, seen)
            target = rebase(image.get("target") or image["repo"], base)
            entries.append({"dir": name, "source": f"{image['host']}/{image['repo']}:{image['tag']}",
                            "target": target, "tag": image["tag"], "digest": image["digest"]})
            progress(f"exported: {image['host']}/{image['repo']}:{image['tag']}@{image['digest']}"
                     + (f" as {target}" if target != image["repo"] else ""))
        write_json(layout / EXPORT_INDEX, {"created": datetime.now(timezone.utc).isoformat(), "images": entries})
        built = work / tar.name
        with tarfile.open(built, "w") as stream:  # uncompressed: layers are compressed already
            stream.add(layout, arcname=".")
        if to_stdout:
            with built.open("rb") as finished:
                shutil.copyfileobj(finished, sys.stdout.buffer, 8 * 1024 * 1024)
            sys.stdout.buffer.flush()
            progress(f"wrote {len(entries)} image tag(s), {built.stat().st_size} bytes, to stdout")
            return
        checksum = sha256(built)
        sidecar = work / (tar.name + ".sha256")
        sidecar.write_text(f"{checksum}  {tar.name}\n")
        land(tar, lambda hidden: shutil.move(built, hidden))
        land(tar.with_name(sidecar.name), lambda hidden: shutil.move(sidecar, hidden))
    progress(f"wrote {tar} and {tar.name}.sha256 ({len(entries)} image tag(s), {tar.stat().st_size} bytes)")


def checked(tar):
    """tar's sha256, after checking it against the .sha256 beside it."""
    sidecar = tar.with_name(tar.name + ".sha256")
    if not sidecar.exists():
        raise MirrorError(f"{sidecar.name} is missing; it must travel with {tar.name} "
                          "(import --no-checksum imports a tar without it)")
    digest = sha256(tar)
    if (sidecar.read_text().split() or [""])[0] != digest:
        raise MirrorError(f"{tar.name} does not match {sidecar.name}")
    return digest


def read_index(tar):
    """export.json from a tar, without unpacking the images."""
    with tarfile.open(tar, "r:") as stream:
        for member in stream:
            if member.name.lstrip("./") == EXPORT_INDEX and member.isfile():
                index = json.loads(stream.extractfile(member).read())
                if not isinstance(index, dict) or not isinstance(index.get("images"), list):
                    raise MirrorError(f"{tar.name}: invalid {EXPORT_INDEX}")
                return index
    raise MirrorError(f"{tar.name} holds no {EXPORT_INDEX}; is it an export from this program?")


CI_ATTRIBUTES = {"X-CI-Project": "CI_PROJECT_PATH", "X-CI-Pipeline-Url": "CI_PIPELINE_URL",
                 "X-CI-Commit-Sha": "CI_COMMIT_SHA"}


def header_value(value):
    """A value safe in an HTTP header and so a NiFi attribute: CR and LF removed."""
    return re.sub(r"[\r\n]", "", str(value)).strip()


def ci_attributes():
    """The CI_* variables that are set and non-empty, as attributes; none outside GitLab CI."""
    found = {name: header_value(os.environ.get(variable, "")) for name, variable in CI_ATTRIBUTES.items()}
    return {name: value for name, value in found.items() if value}


def post(path, headers, url, trust, limits, token=None):
    """POST one file to url with headers (a dict)."""
    parts = urllib.parse.urlsplit(url)
    shown = parts._replace(netloc=parts.netloc.rpartition("@")[2]).geturl()  # no credentials in the log
    # HTTP/1.1 keeps the header names as written; HTTP/2 would lowercase them and break a case-sensitive
    # RouteOnAttribute. An empty Expect skips the 100-continue round trip.
    lines = ["Expect:", *(f"{name}: {value}" for name, value in headers.items())]
    with tempfile.TemporaryDirectory(prefix="mirror-post-") as scratch:
        if token:  # read from a 0600 file, so neither ps nor -v shows it
            secret = Path(scratch) / "auth"
            secret.touch(mode=0o600)
            secret.write_text(f"Authorization: Bearer {token}\n")
            lines.append(f"@{secret}")
        status = run("curl", "--http1.1", *trust, "--fail", "--show-error", "--silent", "--connect-timeout", "15",
                     *limits, "--request", "POST", "--output", "/dev/null", "--write-out", "%{http_code}",
                     *[item for header in lines for item in ("--header", header)], "--upload-file", str(path), url)
    code = status.decode().strip()
    if not code.startswith("2"):  # --fail passes a redirect, such as a proxy's login page, as success
        raise MirrorError(f"POST {shown}: HTTP {code}, not accepted; nothing is recorded as sent")
    progress(f"posted to NiFi: {path.name} -> {shown} (HTTP {code}, {path.stat().st_size} bytes)")


def notify(low, images):
    """POST once to MIRROR_REQUEST_URL, with headers the low NiFi routes on (Filename, Content-Type, X-Sha256
    of the body, X-Artifact-Type container-images-request, X-Artifact-Format json, X-Registry, X-Image-Count
    and, in CI, X-CI-Project, X-CI-Pipeline-Url, X-CI-Commit-Sha; the image list stays in the body: a header
    is capped near 8 KB). Body: JSON {"registry", "images": [{repository, tag, digest}], "references":
    "repo:tag" lines}. Nothing when unset."""
    url = os.environ.get("MIRROR_REQUEST_URL", "").strip()
    if not url or not images:
        return
    body = {"registry": low, "images": images,
            "references": "\n".join(f"{i['repository']}:{i['tag']}" for i in images)}
    with tempfile.TemporaryDirectory(prefix="mirror-webhook-") as scratch:
        payload = Path(scratch) / "container-images-request.json"
        payload.write_text(json.dumps(body))
        headers = {"Filename": payload.name, "Content-Type": "application/json", "X-Sha256": sha256(payload),
                   "X-Artifact-Type": "container-images-request", "X-Artifact-Format": "json", **ci_attributes(),
                   "X-Registry": header_value(low), "X-Image-Count": str(len(images))}
        if branch_test():  # the ledger still records it, in the branch's own, as main's would
            progress(f"branch {os.environ.get('CI_COMMIT_BRANCH')}: not posted to NiFi; the request it would post:")
            print("\n".join(f"{name}: {value}" for name, value in headers.items()))
            print(json.dumps(body, indent=2))
            return
        bundle = ca_files("MIRROR_REQUEST_CA_BUNDLE") or ca_files()
        post(payload, headers, url, bundle[2] if bundle else [], ("--max-time", "30", "--retry", "2"),
             os.environ.get("MIRROR_REQUEST_TOKEN", "").strip() or None)


def request_done():
    return "recorded in the branch ledger, not posted:" if branch_test() else "requested"


def request(path, ledger_file, entries=(), files_from=None, everything=False, dry_run=False, hold=None):
    """Ask the low NiFi, through MIRROR_REQUEST_URL, to carry images in MIRROR_REGISTRY: the named ones,
    else every synced catalog image (everything), else those synced and not yet sent at that digest.
    Once the POST succeeds the ledger records each as sent: its digest, the time and, in CI, the pipeline.
    hold is a file of references ending @digest (what the scan blocked) or HOST/REPOSITORY:TAG (what a person
    held): every tag at one of those digests, and its provenance tag, is left out, and the run ends with exit 3
    once the rest are sent."""
    if not os.environ.get("MIRROR_REQUEST_URL", "").strip():
        raise MirrorError("request needs MIRROR_REQUEST_URL")
    low = registry("MIRROR_REGISTRY")
    images = []
    # ponytail: one manifest read per tag; read the ledger's digest instead if a large catalog is too slow.
    for host, repository, tag in dict.fromkeys(wanted_images(path, ledger_file, entries, files_from, everything)):
        if host != low:
            raise MirrorError(f"{host}/{repository}:{tag}: the webhook names images in MIRROR_REGISTRY ({low}) only")
        digest = present_digest(f"docker://{low}/{repository}:{tag}", "MIRROR_REGISTRY")
        if not digest:  # every name is checked before the post, so a typo sends nothing
            raise MirrorError(f"{low}/{repository}:{tag} is not in MIRROR_REGISTRY; check the name, nothing was requested")
        images.append({"repository": repository, "tag": tag, "digest": digest})
    held_digests = hold_digests(hold, images, low)
    held_tags = {provenance_tag(d) for d in held_digests}
    held = [i for i in images if i["digest"] in held_digests or i["tag"] in held_tags]
    images = [i for i in images if i not in held]
    for image in held:
        warn(f"held: {low}/{image['repository']}:{image['tag']}@{image['digest']}")
    if not images and not dry_run:
        progress("nothing new to request")
        held_error(held)
        return
    if dry_run:
        for image in images:
            print(f"would request: {low}/{image['repository']}:{image['tag']}@{image['digest']}")
        ledger = load_ledger(ledger_file, low, create=False)
        for key in stale_sent(ledger) if ledger else []:
            record = ledger["sent"][key]
            print(f"would prune send record: {key}@{record.get('digest', '')} (sent {record.get('time', '?')})")
        return
    notify(low, images)
    ledger = load_ledger(ledger_file, low)
    when = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    pipeline = os.environ.get("CI_PIPELINE_URL", "")
    ledger["sent"].update({f"{i['repository']}:{i['tag']}": {"digest": i["digest"], "time": when, "pipeline": pipeline}
                           for i in images})
    prune_sent(ledger)
    save_ledger(ledger_file, ledger)
    progress(f"{request_done()} {len(images)} image tag(s) from {low}")
    held_error(held)


def hold_digests(hold, images, low):
    """The digests the hold file names: lines ending @digest, or HOST/REPOSITORY:TAG of an image in images."""
    lines = [line.split()[0] for line in (Path(hold).read_text().splitlines() if hold else []) if line.strip()]
    digests = {line.rpartition("@")[2] for line in lines if "@" in line}
    for digest in digests:  # a cut-off digest matches nothing, and the image a person meant to stop would go
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise MirrorError(f"hold {digest!r} is not a whole sha256: digest; nothing was requested")
    for name in (line for line in lines if "@" not in line):  # HOST/REPOSITORY:TAG, as report lists it
        found = {i["digest"] for i in images if f"{low}/{i['repository']}:{i['tag']}" == name}
        if not found:  # a mistyped hold would otherwise send the image a person meant to stop
            raise MirrorError(f"{name} is held, but is not in this send; check the name, nothing was requested")
        digests |= found
    return digests


def held_error(held):
    if held:
        raise Partial(f"{len(held)} image tag(s) held, not sent:\n  "
                      + "\n  ".join(f"{i['repository']}:{i['tag']}" for i in held))


def land(destination, write):
    """Have write fill a hidden .NAME.partial, then rename it to destination in one step on the same
    filesystem. A directory watcher never sees half a file, and import reads only NAME.tar."""
    hidden = destination.with_name(f".{destination.name}.partial")
    try:
        write(hidden)
    except BaseException:
        hidden.unlink(missing_ok=True)  # a full disk or a dropped share leaves nothing behind
        raise
    os.replace(hidden, destination)


def check_entry(image):
    """Refuse an export.json entry that is not a numbered dir, a repository path, a tag and a digest."""
    if (not isinstance(image, dict) or not re.fullmatch(r"[0-9]{6}", str(image.get("dir")))
            or not REPOSITORY.fullmatch(str(image.get("target"))) or not re.fullmatch(TAG, str(image.get("tag")))
            or not re.fullmatch(DIGEST, str(image.get("digest")))):
        raise MirrorError(f"invalid entry in {EXPORT_INDEX}: {image!r}")


def plan_import(tar, high, no_clobber, base):
    """What importing tar would do, printed: push, move a tag, or nothing. Reads the registry only."""
    index = read_index(tar)
    plan = []
    for image in index["images"]:
        check_entry(image)
        target = rebase(image["target"], base)
        present = present_digest(f"docker://{high}/{target}:{image['tag']}", "MIRROR_REGISTRY")
        if present and present != image["digest"] and no_clobber:
            raise MirrorError(f"{high}/{target}:{image['tag']} is {present}, the tar has {image['digest']}; "
                              "--no-clobber does not move a tag")
        plan.append((image, target, present))
    for image, target, present in plan:
        reference = f"{high}/{target}:{image['tag']}"
        if present == image["digest"]:
            print(f"already there: {reference}@{present}")
        elif present:
            print(f"would move tag: {reference} from {present} to {image['digest']}")
        else:
            print(f"would push: {reference}@{image['digest']}")
    progress(f"dry run: {tar.name} holds {len(plan)} image tag(s) for {high}, nothing changed")


def import_tar(tar, staging=None, no_clobber=False, base=None, no_checksum=False, dry_run=False):
    """Push every image in an export tar into MIRROR_REGISTRY, tags and digests unchanged. Every image is
    checked before the first push, so a refusal pushes nothing. A tag already at its digest is skipped.
    With no_checksum a tar whose .sha256 is missing still imports: each image is still checked against
    its digest in export.json, and the registry checks every layer. With dry_run it checks the .sha256 and
    export.json, reads the registry and prints what would be pushed, without unpacking or pushing."""
    high = registry("MIRROR_REGISTRY")
    if no_checksum and not tar.with_name(tar.name + ".sha256").exists():
        warn(f"{tar.name}.sha256 is missing; importing {tar.name} on its image digests alone")
    else:
        checked(tar)
    if dry_run:
        return plan_import(tar, high, no_clobber, base)
    if not hasattr(tarfile, "data_filter"):
        raise MirrorError("import needs Python 3.12, or 3.8.17 to 3.11.4 or later, for safe tar extraction")
    with staging_dir(tar.parent, staging) as layout:
        with tarfile.open(tar, "r:") as stream:  # uncompressed only: the tar's size bounds what unpacks
            stream.extractall(layout, filter="data")
        index = json.loads((layout / EXPORT_INDEX).read_text())
        if not isinstance(index, dict) or not isinstance(index.get("images"), list):
            raise MirrorError(f"invalid {EXPORT_INDEX}")
        plan = []
        for image in index["images"]:
            check_entry(image)
            directory = layout / image["dir"]
            if "sha256:" + sha256(directory / "manifest.json") != image["digest"]:
                raise MirrorError(f"{image['target']}:{image['tag']} does not match its recorded digest")
            proof = PROVENANCE_TAG.fullmatch(image["tag"])
            if proof:
                try:
                    check_provenance(directory, "sha256:" + proof[1])
                except MirrorError as error:
                    raise MirrorError(f"{image['target']}:{image['tag']}: {error}") from error
            target = rebase(image["target"], base)
            destination = f"docker://{high}/{target}:{image['tag']}"
            present = present_digest(destination, "MIRROR_REGISTRY")
            if present and present != image["digest"] and no_clobber:
                raise MirrorError(f"{high}/{target}:{image['tag']} is {present}, the tar has {image['digest']}; "
                                  "--no-clobber does not move a tag")
            plan.append((image, directory, target, destination, present))
        for image, directory, target, destination, present in plan:
            if present == image["digest"]:
                progress(f"already there: {high}/{target}:{image['tag']}@{present}")
            else:
                if present:  # as docker push does: the tag moves, the old image stays reachable by digest
                    progress(f"moving tag: {high}/{target}:{image['tag']} from {present} to {image['digest']}")
                copy(f"dir:{directory}", destination, None, "MIRROR_REGISTRY")
                if raw_digest(destination, "MIRROR_REGISTRY") != image["digest"]:
                    raise MirrorError(f"digest mismatch in MIRROR_REGISTRY after the push: {target}:{image['tag']}")
                progress(f"imported: {high}/{target}:{image['tag']}@{image['digest']}")
    progress(f"{tar.name}: {len(plan)} image tag(s) in {high}, digests verified")


def import_all(sources, staging=None, no_clobber=False, base=None, keep=False, no_checksum=False, dry_run=False):
    """Import tar files, or every tar in a directory. A directory is an inbox: each tar is removed once
    imported, unless keep, and one that fails stays put without holding up the rest. A tar named on its own
    is kept. With dry_run each tar is checked and the plan printed, with a would remove: line for every inbox
    tar, and nothing is pushed or removed."""
    done, failed = 0, []

    def attempt(name, work, remove):
        nonlocal done
        try:
            work()
        except MirrorError as error:
            fail(f"{name}: {error}; left in place")
            failed.append(name)
            return
        done += 1
        if keep:
            return
        if dry_run:
            print(f"would remove: {name}")
        else:
            remove()
            progress(f"removed: {name}")

    for source in map(Path, sources):
        if source.is_dir():
            for tar in sorted(source.glob("*.tar")):
                sidecar = tar.with_name(tar.name + ".sha256")
                if not sidecar.exists() and not no_checksum:
                    progress(f"waiting for {sidecar.name}; skipped (--no-checksum imports it now)")
                    continue
                # The tar first: a .sha256 left alone is never listed.
                attempt(f"{source}/{tar.name}", lambda: import_tar(tar, staging, no_clobber, base, no_checksum, dry_run),
                        lambda: (tar.unlink(), sidecar.unlink(missing_ok=True)))
        else:
            import_tar(source, staging, no_clobber, base, no_checksum, dry_run)
            done += 1
    progress(f"dry run: {done} file(s) would be imported, nothing changed" if dry_run and done
             else f"imported {done} file(s)" if done else "nothing to import")
    if failed:
        raise MirrorError(f"{len(failed)} could not be imported and are left in place: {', '.join(failed)}")


def references(files):
    """Image references in Containerfiles (FROM) and manifests or rendered charts (image:)."""
    found = []
    for name in files:
        text = sys.stdin.read() if name == "-" else safe_path(name).read_text()
        stages = set()
        for number, line in enumerate(text.splitlines(), 1):
            match = re.match(r"\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", line, re.IGNORECASE)
            if match:
                # An earlier stage, not an image; checked before this line's own alias is known.
                if match[1].lower() not in stages and match[1] != "scratch":
                    found.append((match[1], f"{name}:{number}"))
                if match[2]:
                    stages.add(match[2].lower())
                continue
            match = re.match(r"\s*(?:-\s*)?image:\s*[\"']?([^\"'\s#]+)", line)
            if match:
                found.append((match[1], f"{name}:{number}"))
    return found


def check_catalog(path, files):
    """Fail when a referenced image is not in the catalog, by source or target name."""
    names, targets, digests = set(), set(), set()
    for image in catalog(path):
        names.add(image["source"].split("@")[0])
        targets.add(f"{image['target']}:{image['tag']}")
        digests.add(image["digest"])
    missing = 0
    for reference, where in references(files):
        if "$" in reference:
            warn(f"skipped: {reference} ({where}) is built from a variable")
            continue
        name, _, digest = reference.partition("@")
        name = normalise(name)
        if ":" not in name.rsplit("/", 1)[-1]:
            name += ":latest"
        if digest in digests or name in names or name.split("/", 1)[1] in targets:
            continue
        print(f"missing: {reference} ({where})")
        missing += 1
    if missing:
        raise MirrorError(f"{missing} image(s) not in the mirror catalog; add them with {prog()} add")
    progress("every image is in the mirror catalog")


def skopeo_login(host, side, user, password):
    """skopeo login to host as user. password is bytes sent on stdin; None leaves skopeo to ask on the terminal."""
    verify = env_flag(f"{side}_TLS_VERIFY", True) if side else True
    tls = "true" if verify else "false"
    host_match = re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]{1,5})?", host)
    user_match = re.fullmatch(r"[A-Za-z0-9_$][A-Za-z0-9_.@+$\\-]{0,255}", user or "")  # $app, Harbor robot$x+y, DOMAIN\user
    if not host_match:
        raise UsageError(f"{host} is not a registry host[:port], without scheme or path")
    if not user_match:
        raise UsageError("registry user is empty or not a login name")
    trust = options(None, reference=host_match.group(0)) if verify else []
    command = ["skopeo", "login", f"--tls-verify={tls}", *trust, "--username", user_match.group(0), *(["--password-stdin"] if password is not None else []), host_match.group(0)]
    result = subprocess.run(command, input=password, capture_output=password is not None, check=False)
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()[-300:] if password is not None else ""
        raise MirrorError(f"skopeo login {host} failed" + (f": {detail}" if detail else ""))
    progress(f"logged in to {host} as {user}")


def login(host=None, user=None, password_stdin=False):
    """skopeo login, like skopeo login itself: to host as user, the password on stdin with password_stdin.

    Without arguments it logs in to MIRROR_REGISTRY, and to MIRROR_SOURCE_REGISTRY, each when its
    _USERNAME is set (the password is its _PASSWORD). A registry without authentication needs no login.
    With a host or a user it logs in to that one registry, host defaulting to MIRROR_REGISTRY, the user and
    password to that registry's _USERNAME and _PASSWORD.
    """
    if host is None and user is None and not password_stdin:
        for side in ("MIRROR_REGISTRY", "MIRROR_SOURCE_REGISTRY"):
            if os.environ.get(f"{side}_USERNAME"):
                skopeo_login(registry(side), side, os.environ[f"{side}_USERNAME"],
                             os.environ.get(f"{side}_PASSWORD", "").encode())
        return
    host = (host or required_env("MIRROR_REGISTRY")).rstrip("/")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]{1,5})?", host):
        raise UsageError(f"{host} is not a registry host[:port], without scheme or path")
    side = side_of(host)
    user = user or (os.environ.get(f"{side}_USERNAME") if side else None)
    if not user:
        raise UsageError(f"login to {host} needs -u USER" + (f" or {side}_USERNAME" if side else ""))
    if password_stdin:
        password = sys.stdin.buffer.read().rstrip(b"\r\n")
    else:
        stored = os.environ.get(f"{side}_PASSWORD") if side else None
        password = stored.encode() if stored else None
    skopeo_login(host, side, user, password)


EXAMPLES = """
Low side:
  export MIRROR_REGISTRY=registry.low.example.com
  {prog} sync                                    # copy images.txt into MIRROR_REGISTRY, then the webhook request
  {prog} request -T batch.txt                    # ask NiFi again for these images (images.txt lines work)
  {prog} export team/app:v1 -o /media/usb/app.tar   # by hand: a tar and its .sha256

High side:
  export MIRROR_REGISTRY=registry.high.example.com
  {prog} import /mnt/diode/received              # every tar there, removed once imported
  {prog} import /media/usb/carry.tar             # one tar, kept (--no-checksum without its .sha256)
  {prog} verify-provenance team/app:v1          # with MIRROR_PLATFORM: the image is that platform of the pinned index

Run "{prog} <command> -h" for each command's options and examples.
"""


def build_parser():
    raw = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(description=__doc__, epilog=EXAMPLES.replace("{prog}", prog()), formatter_class=raw)
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--catalog", type=Path, default=ROOT / "images.txt", help="image catalog (default images.txt)")
    parser.add_argument("--ledger", help="ledger file, or the https URL of the pipeline's ledger to read without "
                                         "changing it (or MIRROR_LEDGER; default the package registry in CI, "
                                         "else .mirror-ledger.json beside the catalog)")
    parser.add_argument("--registry", metavar="HOST",
                        help="this side's registry, host[:port] (or MIRROR_REGISTRY): the low one for sync, request and "
                             "export, the high one for import")
    parser.add_argument("--source-registry", metavar="HOST",
                        help="an upstream registry images are copied from, e.g. docker.io, that login stores credentials for "
                             "(or MIRROR_SOURCE_REGISTRY)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="print every skopeo and curl command (or MIRROR_VERBOSE=true)")
    parser.add_argument("-q", "--quiet", action="store_true",
                        help="print no progress on stderr; warnings, errors and data stay")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def command(name, summary, examples, about=""):
        return commands.add_parser(name, help=summary, description=summary, epilog=(about + "examples:\n" + examples).replace("{prog}", prog()),
                                   formatter_class=raw)

    def staging_flag(sub):
        sub.add_argument("--staging-dir", type=Path,
                         help="a disk for the working copy and every temporary file, skopeo's included, instead of "
                              "the system /tmp (or MIRROR_STAGING_DIR, which every command reads; default beside the "
                              "tar). What it writes there is removed afterwards")

    def dry_flag(sub, does):
        sub.add_argument("-n", "--dry-run", action="store_true",
                         help=f"print what would happen ({does}) and change nothing")

    def base_flag(sub):
        group = sub.add_mutually_exclusive_group()
        group.add_argument("--rewrite-base-path", metavar="ORG", default=os.environ.get("MIRROR_REWRITE_BASE_PATH"),
                           help="replace the first path segment of every image: team/app -> ORG/app "
                                "(or MIRROR_REWRITE_BASE_PATH)")
        group.add_argument("--strip-components", type=strip_count, metavar="N",
                           default=os.environ.get("MIRROR_STRIP_COMPONENTS") or None,
                           help="remove the first N path segments of every image: with 1, team/prom/prometheus -> "
                                "prom/prometheus (or MIRROR_STRIP_COMPONENTS=N)")

    sync_command = command("sync", "copy every catalog image into MIRROR_REGISTRY; safe to run again",
                           "  {prog} sync\n  {prog} sync --dry-run                             # which tags it would copy",
                           "--dry-run reads both registries and prints a would copy: line per tag; it copies nothing,\n"
                           "saves no ledger and posts no webhook.\n\n")
    dry_flag(sync_command, "tags to copy")
    export_command = command(
        "export", "copy images from a registry into a tar, with a .sha256 beside it",
        "  {prog} export --all                            # every synced catalog image\n"
        "  {prog} export team/prometheus:v3.13.4 team/grafana   # in MIRROR_REGISTRY: a tag, every tag\n"
        "  {prog} export registry.low.example.com/team/app:v1.2.3\n"
        "  {prog} export -T carry.txt -o /share/carry.tar    # one reference per line, - reads stdin\n"
        "  {prog} export --all --max-size 4GiB            # several tars, none over 4 GiB unless one image is\n"
        "  {prog} export team/app --rewrite-base-path new-org-dev  # team/app lands as new-org-dev/app\n"
        "  {prog} export team/app --strip-components 1    # team/prom/prometheus lands as prom/prometheus\n"
        "  {prog} export --all --dry-run                  # the images and tar names; nothing is written\n"
        "  {prog} export --from-source -T images.txt -o carry.tar   # straight from upstream, MIRROR_REGISTRY unused\n"
        "  {prog} export --from-source ghcr.io/org/app:1.0 org-dev/org/app   # one images.txt line\n"
        "  {prog} export team/app:v1 -o - | tee carry.tar | sha256sum   # the tar on stdout, messages on stderr",
        "which images (one of them is required):\n"
        "  names, -T      exactly those references; repo:tag reads MIRROR_REGISTRY, host/repo:tag that host,\n"
        "                 repo with no tag every tag, an images.txt line its target:tag; no ledger check\n"
        "  --all          every catalog image sync has put in MIRROR_REGISTRY\n"
        "  --from-source  names and -T lines are images.txt lines (source [target]), --all the whole catalog,\n"
        "                 copied from the source registry at the pinned digest and landing at the target path;\n"
        "                 MIRROR_REGISTRY and the ledger are never read\n"
        "each image is copied whole by digest (every platform, as the registry holds it). export only reads\n"
        "registries and never changes the ledger.\n\n"
        "what it writes:\n"
        "  NAME.tar        uncompressed: export.json (each image's source, target path, tag, digest) and one\n"
        "                  skopeo dir: copy per image (000001/, 000002/, ...), shared layers stored once\n"
        "  NAME.tar.sha256 written after the tar; both land under a hidden name and are renamed when complete\n"
        "  -o -            one tar on stdout, no .sha256, not with --max-size or --dry-run; a terminal is refused\n"
        "  --dry-run       prints would write: lines with the images of each tar; no tar, no staging directory\n"
        "  --max-size      NAME-001-of-00N.tar and so on, by the sizes the manifests declare; an image over\n"
        "                  the cap goes in a tar of its own\n"
        "  an existing tar or .sha256 of the same name is refused, never overwritten\n"
        "  the staging directory needs about twice the export's size\n\n"
        "check a tar:\n"
        "  sha256sum -c NAME.tar.sha256\n"
        "  tar -xOf NAME.tar ./export.json | python3 -m json.tool\n\n")
    export_command.add_argument("images", nargs="*", help="registry/repo:tag, or repo:tag in MIRROR_REGISTRY; no tag: every tag")
    export_command.add_argument("-T", "--files-from", type=Path, action="append", metavar="FILE",
                                help="a file of image references, one per line, # comments; - is stdin; repeat for more files")
    export_command.add_argument("--all", action="store_true",
                                help="every synced catalog image (or MIRROR_RESEND_ALL=true)")
    export_command.add_argument("-o", "--output", type=Path, help="the tar to write (default container-images-<UTC time>.tar here), or - for stdout, "
                                     "with no .sha256: pipe it to tee and sha256sum")
    export_command.add_argument("--max-size", type=size, default=os.environ.get("MIRROR_EXPORT_MAX_SIZE") or None, metavar="SIZE",
                                help="split into tars of at most this size, e.g. 4GiB or 500MB (or MIRROR_EXPORT_MAX_SIZE; "
                                     "K M G T and KiB MiB GiB TiB are powers of 1024, KB MB GB TB of 1000; default one tar)")
    export_command.add_argument("--from-source", action="store_true",
                                help="read images.txt lines (source [target]) from their upstream registry at the "
                                     "pinned digest, landing at the target path; MIRROR_REGISTRY is never used")
    staging_flag(export_command)
    base_flag(export_command)
    dry_flag(export_command, "the images and the tar names")
    import_command = command(
        "import", "push the images in export tars, or in an inbox directory of them, into MIRROR_REGISTRY, tags and digests unchanged",
        "  {prog} import /mnt/diode/received          # every tar there; each removed once imported\n"
        "  {prog} import /media/usb/carry.tar         # one tar, checked against carry.tar.sha256, kept\n"
        "  {prog} import /mnt/diode/received --rewrite-base-path new-org-dev\n"
        "  {prog} import /mnt/diode/received --strip-components 1   # team/app lands as app\n"
        "  {prog} import /media/usb/carry.tar --no-checksum      # the .sha256 was not copied\n"
        "  {prog} import /mnt/diode/received --dry-run   # the plan, with would remove: for each inbox file",
        "sources:\n"
        "  a tar            imported, then kept\n"
        "  a directory      an inbox: every tar, each removed once imported (-k, --keep leaves it);\n"
        "                   one that fails stays put, a tar without its .sha256 waits\n\n"
        "checks: the .sha256, then every image against its digest in export.json\n"
        "before the first push, so a refusal pushes nothing, then each digest again after the push.\n"
        "tags: one already at its digest is skipped; one at another digest moves, as docker push moves it\n"
        "(--no-clobber refuses the whole tar instead, before any push). Unpacking needs up to twice the tar's size.\n"
        "--dry-run checks each .sha256 and export.json and reads the registry, then prints would push:, would move tag:\n"
        "and would remove: lines. It unpacks nothing, so image contents are checked only by a real import.\n\n")
    import_command.add_argument("sources", nargs="*", type=Path, help="tar files or directories of them")
    import_command.add_argument("-k", "--keep", action="store_true", help="leave imported tars in the inbox directory")
    import_command.add_argument("--no-clobber", action="store_true",
                                help="refuse to move a tag that already points at another digest; by default a tag "
                                     "moves, as docker push moves it")
    import_command.add_argument("--no-checksum", action="store_true",
                                help="import a tar whose .sha256 is missing, on its image digests alone; "
                                     "a .sha256 that is there is still checked")
    staging_flag(import_command)
    base_flag(import_command)
    dry_flag(import_command, "the pushes and the inbox files it would remove")

    proof_command = command(
        "verify-provenance", "check images in MIRROR_REGISTRY against the provenance images sync made beside them",
        "  {prog} verify-provenance                    # every catalog image\n"
        "  {prog} verify-provenance team/app:v1 team/db   # a tag, every tag of a repository",
        "With MIRROR_PLATFORM, sync copies one platform's image out of the upstream index images.txt pins. With\n"
        "MIRROR_PROVENANCE=true as well, it pushes a provenance image beside it, tagged sha256-<image digest hex>.prov, holding the index's exact\n"
        "bytes. This reads only MIRROR_REGISTRY, so it runs offline on the high side. An image passes when\n"
        "images.txt pins it at its own digest (it crossed whole), or when its provenance image's index hashes\n"
        "to the digest it records, lists the image for its platform and, when images.txt names the image, is\n"
        "the digest it pins. Any failure exits 1.\n\n")
    proof_command.add_argument("images", nargs="*", help="repo:tag or repo in MIRROR_REGISTRY, or an images.txt line")

    request_command = command(
        "request", "ask the low NiFi, through MIRROR_REQUEST_URL, to carry images from MIRROR_REGISTRY",
        "  {prog} request                       # synced and not yet sent (sync does this itself)\n"
        "  {prog} request --all                 # every synced catalog image again\n"
        "  {prog} request team/app:v1 team/db   # a tag, every tag of a repository\n"
        "  {prog} request -T images.txt         # images.txt lines work: each names its target:tag\n"
        "  {prog} request -T - --dry-run        # paste lines on stdin, print the request, post nothing",
        "one POST, the same body and headers as the webhook sync sends. Names are references in\n"
        "MIRROR_REGISTRY or images.txt lines; the ledger records each image sent: digest, time, pipeline.\n\n")
    request_command.add_argument("images", nargs="*", help="repo:tag or repo in MIRROR_REGISTRY, or an images.txt line")
    request_command.add_argument("-T", "--files-from", type=Path, action="append", metavar="FILE",
                                 help="a file of references or images.txt lines, one per line; - is stdin")
    request_command.add_argument("--all", action="store_true", help="every synced catalog image (or MIRROR_RESEND_ALL=true)")
    dry_flag(request_command, "the images it would request and the stale send records it would prune")
    request_command.add_argument("--hold", type=Path, metavar="FILE",
                                 help="send nothing at a digest FILE names (lines ending @digest, or HOST/REPOSITORY:TAG of an image "
                                      "in this send); "
                                      "exit 3 once the rest are sent")

    login_command = command(
        "login", "log in to a registry for skopeo, as skopeo login does",
        "  {prog} --registry registry.example.com login -u robot --password-stdin < token.txt\n"
        "  {prog} login docker.io -u user --password-stdin < token.txt\n"
        "  MIRROR_REGISTRY=registry.example.com MIRROR_REGISTRY_USERNAME=robot \\\n"
        "    MIRROR_REGISTRY_PASSWORD=... {prog} login",
        "which registry:\n"
        "  REGISTRY       that registry; with -u or --password-stdin and no REGISTRY, --registry\n"
        "  nothing at all MIRROR_REGISTRY, and MIRROR_SOURCE_REGISTRY, each when its _USERNAME is set,\n"
        "                 with its _PASSWORD. A registry without authentication needs no login\n"
        "the password is never an argument: it comes from --password-stdin, the registry's _PASSWORD, or\n"
        "skopeo asks for it on the terminal.\n\n")
    login_command.add_argument("login_registry", nargs="?", metavar="REGISTRY", help="registry host[:port] to log in to")
    login_command.add_argument("-u", "--username", help="the account (default the registry's _USERNAME variable)")
    login_command.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    add = command("add", "resolve tags to digests and add catalog entries",
                  "  {prog} add docker.io/prom/prometheus:v3.13.4 team/prometheus\n"
                  "  {prog} add docker.io/bitnamicharts/redis:22.0.7 charts/redis   # an OCI Helm chart\n"
                  "  {prog} add -T lists/base.txt -T lists/extra.txt --prefix team   # many images, one per line\n"
                  "  cat list.txt | {prog} add -T - --prefix team",
                  "two forms:\n"
                  "  SOURCE TARGET  one image: registry/repository:tag in full, and its repository path in the registry\n"
                  "  -T FILE        every image a list file names, one per line, # comments, - is stdin, repeatable;\n"
                  "                 a line without a registry host is read as docker pull reads it, without a tag :latest;\n"
                  "                 the target is the source path without its host, under --prefix. What resolves is\n"
                  "                 written even when other lines fail.\n\n")
    add.add_argument("operands", nargs="*", metavar="SOURCE TARGET",
                     help="registry/repository:tag in full, e.g. docker.io/library/alpine:3.20, then the repository "
                          "path in the registry, any depth, e.g. team/prometheus")
    add.add_argument("-T", "--files-from", type=Path, action="append", metavar="FILE",
                     help="a file of image references, one per line, # comments; - is stdin; repeat for more files")
    add.add_argument("--prefix", help="with -T, the repository path the targets go under, e.g. team")
    listing = command("list", "validate and list the image catalog",
                      "  {prog} list\n  {prog} list --unpinned   # sources with no digest yet, for Renovate to pin")
    listing.add_argument("--unpinned", action="store_true", help="list only the sources that have no digest yet")
    waiting = command("pending", "list catalog sources sync has not copied yet, one per line",
                      "  {prog} pending\n  {prog} pending --all --sbom-dir sbom   # every source, for a rescan")
    waiting.add_argument("--all", action="store_true", help="every catalog source, synced or not (with --synced: every synced image)")
    waiting.add_argument("--synced", action="store_true",
                         help="images in MIRROR_REGISTRY not yet sent, as registry/repo:tag@digest: what the pipeline scans")
    waiting.add_argument("--sbom-dir", type=Path, metavar="DIR",
                         help="download into DIR each listed image's SBOM that the sync job kept")
    summary = command("report", "print the scan of LIST as a Markdown table: findings per image, held or passed",
                      "  {prog} report scan.txt --sbom-dir sbom | tee scan-summary.md")
    summary.add_argument("listing", type=Path, metavar="LIST", help="what scan read: registry/repo:tag@digest per line")
    summary.add_argument("--sbom-dir", type=Path, metavar="DIR", default=Path("sbom"),
                         help="the Grype reports, blocked.txt and missing.txt (default sbom)")
    summary.add_argument("--junit", type=Path, metavar="FILE",
                         help="also write FILE, a JUnit report for GitLab's Tests tab: one test per image, failed when held")
    check = command("check", "fail when a Containerfile or manifest uses an image the catalog lacks",
                    "  {prog} check Containerfile\n  helm template chart/ | {prog} check -")
    check.add_argument("files", nargs="+", help="Containerfiles, manifests or - for rendered YAML on stdin")

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "import" and not args.sources:
        parser.error("import needs a tar or a directory")
    if args.command == "export" and str(args.output) == "-":
        if args.max_size:
            parser.error("-o - writes one tar to stdout; it cannot be split by --max-size")
        if args.dry_run:
            parser.error("--dry-run prints its plan on stdout, which -o - keeps for the tar")
        if sys.stdout.isatty():
            parser.error("refusing to write a tar to a terminal; pipe it or give -o FILE")
    if args.command == "add":
        if args.files_from and args.operands:
            parser.error("add takes SOURCE TARGET or -T FILE, not both")
        if not args.files_from and len(args.operands) != 2:
            parser.error("add needs SOURCE TARGET, or -T FILE")
        if args.prefix and not args.files_from:
            parser.error("--prefix goes with -T")
    global QUIET
    QUIET = args.quiet
    if args.ledger:
        os.environ["MIRROR_LEDGER"] = args.ledger
    if args.registry:
        os.environ["MIRROR_REGISTRY"] = args.registry
    if args.source_registry:
        os.environ["MIRROR_SOURCE_REGISTRY"] = args.source_registry
    try:
        if args.verbose or env_flag("MIRROR_VERBOSE"):
            os.environ["MIRROR_VERBOSE"] = "true"
        base = getattr(args, "rewrite_base_path", None)
        if getattr(args, "strip_components", None):
            if base:
                parser.error("--strip-components and --rewrite-base-path (or their MIRROR_ variables) are both set")
            base = args.strip_components
        work = os.environ.get("MIRROR_STAGING_DIR", "").strip()
        if work:  # every command's skopeo and curl temporary files go on this disk instead of the system /tmp
            Path(work).mkdir(parents=True, exist_ok=True)
            os.environ["TMPDIR"] = str(Path(work).resolve())
        ca_files("MIRROR_REQUEST_CA_BUNDLE")
        ca_files()  # before any staging directory moves TMPDIR, and so a bad path fails first
        rate_limit_wait()  # a bad value fails now, not at the first rate limit halfway through a sync
        retention_days()  # likewise, so a bad value never fails request after it has posted but before it saves
        ledger_file = ledger_location(args.catalog)
        if args.command == "sync":
            try:
                sync(args.catalog, ledger_file, args.dry_run)
            finally:  # an image that failed fails the job, after the rest are asked for
                if os.environ.get("MIRROR_REQUEST_URL", "").strip() and not args.dry_run:
                    try:  # what sync synced and no webhook has asked for yet, or everything with MIRROR_RESEND_ALL
                        request(args.catalog, ledger_file, everything=env_flag("MIRROR_RESEND_ALL"))
                    except (MirrorError, OSError) as error:
                        warn(f"webhook not delivered: {error}")
        elif args.command == "request":
            request(args.catalog, ledger_file, args.images, args.files_from, args.all or env_flag("MIRROR_RESEND_ALL"),
                    args.dry_run, args.hold)
        elif args.command == "export":
            export(args.catalog, ledger_file, args.images, args.files_from, args.all or env_flag("MIRROR_RESEND_ALL"), args.output, args.max_size,
                   args.staging_dir, base, args.dry_run, args.from_source)
        elif args.command == "import":
            import_all(args.sources, args.staging_dir, args.no_clobber, base, args.keep, args.no_checksum, args.dry_run)
        elif args.command == "verify-provenance":
            verify_provenance(args.catalog, args.images)
        elif args.command == "login":
            login(args.login_registry, args.username, args.password_stdin)
        elif args.command == "add":
            if args.files_from:
                add_files(args.catalog, args.files_from, args.prefix)
            else:
                add_image(args.catalog, *args.operands)
        elif args.command == "list" and args.unpinned:
            unpinned = []
            catalog(args.catalog, unpinned)
            for source in unpinned:
                print(source)
        elif args.command == "list":
            for image in catalog(args.catalog):
                print(f"{image['source']} -> {image['target']}:{image['tag']}")
        elif args.command == "report":
            report(args.listing, args.sbom_dir, args.junit)
        elif args.command == "pending":
            (synced_images if args.synced else pending)(args.catalog, ledger_file, args.all, args.sbom_dir)
        else:
            check_catalog(args.catalog, args.files)
        return 0
    except UsageError as error:
        parser.error(str(error))
    except Partial as error:
        fail(error)
        return 3
    except (MirrorError, OSError, ValueError, KeyError, TypeError, tarfile.TarError) as error:
        fail(error)
        return 1


if __name__ == "__main__":
    sys.exit(main())
