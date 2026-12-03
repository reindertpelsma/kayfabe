#!/usr/bin/env python3
"""Box-side reporter for the Vast CI broker (stdlib only).

Run by scripts/ci/vast_onstart.sh on the rented box. Subcommands:

  check-env [--write PATH]   validate the KF_* environment contract; on failure post a
                             structured failure to the broker (when the URL, run id and token
                             are themselves valid) and exit 2; otherwise write the root-only
                             env file.
  daemon --log L --done D    tail the payload log, post numbered reports, send heartbeats and,
                             once D appears, post the structured result.

Contract (docs: scripts/ci/README.md, ci/vast-broker/docs/BOX_PROTOCOL.md): every request is
POST <KF_BROKER_URL>/report/<run> with the run token as a Bearer credential, JSON
{seq, kind, text?, result?}. A message keeps its sequence number and its exact bytes until the
broker acknowledges it, so retries are idempotent. Nothing is stripped from the log text (the
Worker and the runner sanitise); line length, chunk size, request count and total bytes are
capped. The token is sent only to KF_BROKER_URL, over HTTPS, and redirects are never followed.
"""

import base64
import argparse
import codecs
import hashlib
import json
import math
import os
import re
import shlex
import ssl
import sys
import time
import urllib.error
import urllib.request

# The Worker reads this exact line at the tested commit before renting (V6); bump it, and
# DEFAULTS.boxProtocol, together whenever the box-facing contract changes.
BOX_PROTOCOL = "7"
# Receipt transport only. The payload separately declares executor support;
# this does not advertise that driver staging or subruns have been implemented.
BOX_RELEASE_MATRIX_RECEIPTS = 1
PROTOCOLS = {BOX_PROTOCOL}
RESULT_PATH = "/workspace/kf-result.json"
LINE_MARK = b"...[line truncated, %d bytes dropped]"
UNKNOWN_HW = {"gpu_name": "unknown", "compute_cap": 0, "driver_version": "unknown"}
EPOCH_LO, EPOCH_HI = 1_000_000_000, 4_102_444_800
SUITE_NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
# 2026-11-17: the standalone full run plans 16 stages and each stage returns one to six rows (merge_bar six, specviewperf three, the others one), so one full run reports up to
# 26 rows plus the failure row of a red stage. The bound was 19 (and the Worker's 20) when a run had fewer stages. ci/vast-broker/src/results.js has the same number
# (test_vast_report_rows pins both).
MAX_SUITE_ROWS = 32
GPU_NAME = re.compile(r"[A-Za-z0-9_. -]{1,100}")
DRIVER = re.compile(r"unknown|[0-9]{3}\.[0-9]{1,3}(?:\.[0-9]{1,2})?")
REASONS = {"payload_missing"}

# Host claims (setup picker): what the box says about its CPU, guest OS versions and guest drivers.
# CLAIMS, never evidence: the Worker re-checks every field with the same patterns
# (ci/vast-broker/src/results.js cleanClaims; shared vectors in host_claims_vectors.json) and no
# verdict reads them. clean_claims is total: invalid fields are dropped, never an error.
CLAIM_KEYS = (
    "cpu_vendor",
    "cpu_model",
    "cpu_arch",
    "host_driver",
    "linux_os_version",
    "linux_driver",
    "windows_os_version",
    "windows_driver",
)
CLAIM_VENDORS = ("amd", "intel", "arm", "other")
CLAIM_ARCHS = ("x86_64", "aarch64")
CLAIM_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ().@+/_-]{0,63}")
CLAIM_OS_VERSION = re.compile(r"[a-z0-9][a-z0-9 ._()+-]{0,31}")
CLAIM_DRIVER = re.compile(r"[0-9]{3,4}\.[0-9]{1,5}(?:\.[0-9]{1,5})?")
# A UUID, a long hex run, an IPv4-shaped number, a URL or an address with a host part.
CLAIM_IDENTIFIER = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}|[0-9a-f]{12,}|[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}"
    r"|://|@[a-z0-9-]+\.",
    re.I,
)
CLAIM_TOKEN = re.compile(r"eyJ[A-Za-z0-9_-]{8,}")  # a run token is an HS256 JWT


def _claim_text(value, pattern):
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        return None
    return None if CLAIM_IDENTIFIER.search(value) or CLAIM_TOKEN.search(value) else value


def clean_claims(raw):
    """A claims dict with every CLAIM_KEYS entry: the value, or None when absent or invalid."""
    out = {key: None for key in CLAIM_KEYS}
    if not isinstance(raw, dict):
        return out
    if raw.get("cpu_vendor") in CLAIM_VENDORS:
        out["cpu_vendor"] = raw["cpu_vendor"]
    if raw.get("cpu_arch") in CLAIM_ARCHS:
        out["cpu_arch"] = raw["cpu_arch"]
    model = raw.get("cpu_model")
    out["cpu_model"] = _claim_text(
        " ".join(model.split()) if isinstance(model, str) else None, CLAIM_MODEL
    )
    for key in ("host_driver", "linux_driver", "windows_driver"):
        out[key] = _claim_text(raw.get(key), CLAIM_DRIVER)
    for key in ("linux_os_version", "windows_os_version"):
        out[key] = _claim_text(raw.get(key), CLAIM_OS_VERSION)
    return out


def _int(lo, hi):
    return lambda v: re.fullmatch(r"[1-9][0-9]{0,15}", v) is not None and lo <= int(v) <= hi


def _broker_url(value):
    pattern = r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~-]+)*"
    if re.fullmatch(pattern, value) is None or len(value) > 300:
        return False
    return not any(part in (".", "..") for part in value.split("/")[3:])


def _match(pattern):
    return lambda v: re.fullmatch(pattern, v) is not None


# The matrix is proposed. Validation transports it without granting execution authority.
def release_subruns_json(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,16384}", value):
        return False
    try:
        parsed = json.loads(base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True))
    except (ValueError, TypeError):
        return False
    return (
        isinstance(parsed, dict)
        and set(parsed) == {"status", "subruns", "cross_subrun"}
        and parsed["status"] in ("proposed", "executable")
        and isinstance(parsed["subruns"], list)
        and len(parsed["subruns"]) <= 32
        and (parsed["cross_subrun"] is None or isinstance(parsed["cross_subrun"], dict))
    )


def _driver_pin_contract():
    # Lazy loading keeps the ordinary reporter standalone when no driver pins are used.
    # The exact-checkout sibling is also available under Python isolated mode.
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("kf_release_driver_pins", Path(__file__).with_name("release_driver_pins.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def valid_driver_pin(pin):
    return _driver_pin_contract().valid_driver_pin(pin)


def decode_driver_pins(value):
    return _driver_pin_contract().decode_driver_pins(value)


def driver_pins_json(value):
    return decode_driver_pins(value) is not None


# The run token is a compact HS256 JWT minted and verified only by the Worker (protocol 7).
TOKEN = r"[A-Za-z0-9_-]{1,64}\.[A-Za-z0-9_-]{1,512}\.[A-Za-z0-9_-]{43}"
# (name, required, check). Optional entries are validated only when present.
SPEC = [
    ("KF_HOST_DRIVER", False, _match(r"[0-9]{3}\.[0-9]{2,3}(?:\.[0-9]{2})?")),
    ("KF_LINUX_GUEST_DRIVER", False, _match(r"[0-9]{3}\.[0-9]{2,3}(?:\.[0-9]{2})?")),
    ("KF_WINDOWS_GUEST_DRIVER", False, _match(r"[0-9]{3}\.[0-9]{2,3}(?:\.[0-9]{2})?")),
    ("KF_WINGATE_GUEST_DRIVER", False, _match(r"[0-9]{3}\.[0-9]{2,3}(?:\.[0-9]{2})?")),
    ("KF_RELEASE_SUBRUNS", False, release_subruns_json),
    ("KF_RELEASE_DRIVER_PINS", False, driver_pins_json),
    ("KF_ACCESS_ID", False, _match(r"[A-Za-z0-9_.-]{1,256}")),
    ("KF_ACCESS_SECRET", False, _match(r"[A-Za-z0-9_.-]{1,256}")),
    ("KF_PROTOCOL", True, lambda v: v in PROTOCOLS),
    ("KF_BROKER_URL", True, _broker_url),
    ("KF_RUN_ID", True, _match(r"[1-9][0-9]{0,19}-[1-9][0-9]{0,19}")),
    ("KF_RUN_TOKEN", True, _match(TOKEN)),
    ("KF_NONCE", True, _match(r"[0-9a-f]{32}")),
    ("KF_SHA", True, _match(r"[0-9a-f]{40}")),
    ("KF_REPO", True, _match(r"[-\w.]+/[-\w.]+")),
    ("KF_RUNNER_NONCE", True, _match(r"[0-9a-f]{64}")),
    ("KF_BOOT_DEADLINE", False, _int(EPOCH_LO, EPOCH_HI)),
    ("KF_HARD_DEADLINE", False, _int(EPOCH_LO, EPOCH_HI)),
    ("KF_SOFT_DEADLINE", True, _int(EPOCH_LO, EPOCH_HI)),
    ("KF_HEARTBEAT_SECONDS", True, _int(1, 900)),
    ("KF_GRACE_PASS", False, _int(1, 3600)),
    ("KF_GRACE_FAIL", True, _int(1, 3600)),
    # The tier, a pure function of the Worker profile (ci/vast-broker/src/tier.js): 1 = master
    # gate with the Windows stage, 0 = die sweep. Absent (an older Worker): the payload's default.
    ("KF_MERGE_WINDOWS", False, _match(r"[01]")),
    # 2026-11-05 (wtier): the run's tier (informational), the release tier's second Windows run on
    # the same box (2) and its extra stages (colon-separated slot names). Absent: today's run.
    ("KF_TIER", False, _match(r"small|middle|large|adhoc")),
    ("KF_WINDOWS_RUNS", False, _match(r"[12]")),
    # 2026-11-07 (windows apps): the Windows apps stage and its profile (docs/design/V3_WINDOWS_APPS_GATE.md).
    # Absent (today's Worker, or a Worker that has not been told to send it): the stage does not run.
    ("KF_WINAPPS", False, _match(r"small|mid|full")),
    # 2026-11-10 (linux apps env): the signed middle tier's Linux apps stage (ci/vast-broker/src/tier.js sends exactly
    # "1"). Without this row load_provider_env and write_env_file dropped it and the box skipped the stage silently.
    # Every KF_* name the Worker can send must be a row here (ci/vast-broker/test/env-contract.test.js).
    ("KF_LINUX_APPS", False, _match(r"1")),
    # 2026-11-06 (setup picker): present only when the Worker accepts the optional host_claims block
    # in a result (ci/vast-broker/src/results.js). Absent (an older Worker): the block is not sent.
    ("KF_HOST_CLAIMS", False, _match(r"1")),
    # 2026-11-07 (run report): present only when the Worker has POST /run-report/<run>
    # (ci/vast-broker/src/index.js). Absent (an older Worker): the box sends no report.
    ("KF_RUN_REPORT", False, _match(r"1")),
    ("KF_STAGES", False, _match(r"[a-z][a-z0-9_]{0,31}(?::[a-z][a-z0-9_]{0,31}){0,3}")),
    # 2026-11-07 (SPECviewperf stage, docs/design/V3_SPEC_GATE.md): the lane of the specviewperf stage slot. It goes with
    # KF_STAGES=specviewperf (release tier only; the payload refuses either alone). Absent: today's run.
    ("KF_SPEC", False, _match(r"lanea|laneb|both")),
    # 2026-11-12 (release rehearsal, docs/design/V3_RELEASE_REHEARSAL.md): the named large-tier rehearsal scope (one die, driver
    # sub-run matrix NOT executed). Exactly "1"; the payload refuses it outside the large tier or together with matrix fields.
    ("KF_RELEASE_REHEARSAL", False, _match(r"1")),
]


def validate_env(env):
    """Return 'NAME: problem' strings (never values) for every contract violation."""
    problems = []
    for name, required, check in SPEC:
        value = env.get(name, "")
        if value == "":
            if required:
                problems.append("%s: missing" % name)
        elif not check(value):
            problems.append("%s: malformed" % name)
    bad = {p.split(":")[0] for p in problems}
    soft, hard = env.get("KF_SOFT_DEADLINE", ""), env.get("KF_HARD_DEADLINE", "")
    if not {"KF_SOFT_DEADLINE", "KF_HARD_DEADLINE"} & bad and soft and hard:
        if int(soft) >= int(hard):
            problems.append("KF_SOFT_DEADLINE: not before KF_HARD_DEADLINE")
    return problems


def write_env_file(path, env):
    """Write the contract variables (only) to a 0600 file in a 0700 directory."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    lines = ["export %s=%s\n" % (n, shlex.quote(env[n])) for n, _, _ in SPEC if env.get(n)]
    temporary = path + ".tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write("".join(lines))
    os.replace(temporary, path)


# --- result ------------------------------------------------------------------------------


class ResultError(Exception):
    pass


def _unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate field")
        out[key] = value
    return out


def _count(value):
    return type(value) is int and 0 <= value <= 10_000_000


def validate_diagnostics(records, *, budget=True):
    """Local result metadata only; never an input to a verdict or a wire extension."""
    if type(records) is not list or len(records) > 128:
        raise ValueError("diagnostic records")
    fields = {"arm", "mode", "rc", "admitted", "text", "sha256", "source_bytes", "dropped_bytes"}
    for item in records:
        if type(item) is not dict or set(item) != fields:
            raise ValueError("diagnostic shape")
        if (
            not isinstance(item["arm"], str)
            or re.fullmatch(r"--[a-z0-9-]{1,40}|guest", item["arm"]) is None
            or item["mode"] not in ("native", "guest")
            or type(item["rc"]) is not int
            or not 0 <= item["rc"] <= 255
            or type(item["admitted"]) is not bool
            or not isinstance(item["text"], str)
            or len(item["text"].encode("utf-8")) > 2048
            or not isinstance(item["sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) is None
            or type(item["source_bytes"]) is not int
            or not 0 <= item["source_bytes"] <= 8 * 1024 * 1024
            or type(item["dropped_bytes"]) is not int
            or not 0 <= item["dropped_bytes"] <= item["source_bytes"]
        ):
            raise ValueError("diagnostic field")
    if budget and len(json.dumps(records, separators=(",", ":")).encode()) > 49152:
        raise ValueError("diagnostic budget")


def diagnostic_record(arm, mode, rc, admitted, text):
    """Keep a small head/tail plus identity of the complete original arm log."""
    raw = text.encode("utf-8")
    limit = 256 if admitted else 2048
    if len(raw) <= limit:
        preview, dropped = text, 0
    else:
        marker = "\n[diagnostic preview: head and tail]\n"
        half = (limit - len(marker)) // 2
        head = raw[:half].decode("utf-8", errors="ignore")
        tail = raw[-half:].decode("utf-8", errors="ignore")
        preview = head + marker + tail
        dropped = len(raw) - len((head + tail).encode())
    item = dict(
        arm=arm,
        mode=mode,
        rc=rc,
        admitted=admitted,
        text=preview,
        sha256=hashlib.sha256(raw).hexdigest(),
        source_bytes=len(raw),
        dropped_bytes=dropped,
    )
    validate_diagnostics([item])
    return item


def compact_diagnostics(records):
    """Bound the local manifest, keeping the first refused arm's preview."""
    validate_diagnostics(records, budget=False)
    result = [dict(item) for item in records]
    first_fault = next((i for i, item in enumerate(result) if not item["admitted"]), None)
    order = [i for i, item in enumerate(result) if item["admitted"]]
    order += [i for i, item in enumerate(result) if not item["admitted"] and i != first_fault]
    for i in order:
        if len(json.dumps(result, separators=(",", ":")).encode()) <= 49152:
            break
        result[i]["text"] = ""
        result[i]["dropped_bytes"] = result[i]["source_bytes"]
    validate_diagnostics(result)
    return result


PROPIMAGE_APPS = ("superposition", "3dmark", "solidworks", "resolve", "edrawings", "edge", "wukong")   # propimage_apps.APPS, Wukong last
PROPIMAGE_EXPECTED_KIND = {"superposition": "FILE", "3dmark": "FILE", "solidworks": "FILE", "resolve": "FILE", "edrawings": "UIA",
                           "edge": "UIA", "wukong": "FILE"}


def validate_propimage_apps(value):
    """The propimage_apps stage's record (scripts/ci/propimage_apps.py): bounded, strictly read, not forwarded. A PASS needs all seven
    apps in order, each PASS with its expected evidence kind; no other verdict may carry an empty reason."""
    token = re.compile(r"[A-Z][A-Z0-9_]{0,31}(:[A-Za-z0-9_]{1,32})?")
    text = re.compile(r"[\x20-\x7e]{0,200}")
    num = lambda v, hi=1 << 40: type(v) is int and 0 <= v <= hi  # noqa: E731
    top = {"schema", "verdict", "sha", "reason", "family", "cpu_vendor", "preflight", "image", "swtpm", "boots", "apps", "failed"}
    ok = type(value) is dict and top <= set(value) <= top | {"error"}
    ok = ok and value["schema"] == 1 and value["verdict"] in ("PASS", "FAIL", "RETRY", "REFUSED", "NOT_RUN")
    ok = ok and type(value["sha"]) is str and re.fullmatch("[0-9a-f]{40}", value["sha"]) is not None
    ok = ok and type(value["reason"]) is str and (token.fullmatch(value["reason"]) is not None or value["reason"] == "")
    ok = ok and ("error" not in value or text.fullmatch(str(value["error"])) is not None)
    ok = ok and value["family"] in (None, "turing", "ampere", "ada", "blackwell") and value["cpu_vendor"] in ("amd", "intel", "other")
    ok = ok and type(value["preflight"]) is list and len(value["preflight"]) <= 16 and all(
        type(r) is dict and set(r) == {"name", "status", "detail"} and re.fullmatch(r"[a-z0-9_]{1,24}", str(r["name"]))
        and r["status"] in ("MATCH", "MISMATCH", "WARN") and text.fullmatch(str(r["detail"])) for r in value["preflight"])
    image = value["image"] if ok else None
    ok = ok and type(image) is dict and set(image) == {"name", "sha256", "size"} and (image["name"] is None or NAME_OK.fullmatch(str(image["name"])))
    ok = ok and (image["sha256"] is None or re.fullmatch("[0-9a-f]{64}", str(image["sha256"]))) and (image["size"] is None or num(image["size"]))
    sw = value["swtpm"] if ok else None
    ok = ok and type(sw) is dict and set(sw) == {"version", "built"} and type(sw["built"]) is bool
    ok = ok and (sw["version"] is None or re.fullmatch(r"[0-9.]{0,16}", str(sw["version"])) is not None)
    boots = value["boots"] if ok else None
    ok = ok and type(boots) is list and len(boots) <= 8
    ok = ok and all(
        type(b) is dict and {"index", "apps", "rc", "secs", "offline"} <= set(b) <= {"index", "apps", "rc", "secs", "offline", "harness", "host_xid_unattributed"}
        and num(b["index"], 8) and type(b["apps"]) is list and all(a in PROPIMAGE_APPS for a in b["apps"])
        and (b["rc"] is None or (type(b["rc"]) is int and -256 <= b["rc"] <= 256)) and num(b["secs"], 1 << 20) and type(b["offline"]) is bool
        and type(b.get("harness", [])) is list and len(b.get("harness", [])) <= 6 and all(
            type(h) is dict and set(h) == {"step", "verdict", "detail"} and all(text.fullmatch(str(v)) for v in h.values()) for h in b.get("harness", []))
        and ("host_xid_unattributed" not in b or (type(b["host_xid_unattributed"]) is dict and set(b["host_xid_unattributed"]) == {"count", "lines"}
                                                 and num(b["host_xid_unattributed"]["count"], 1 << 30) and type(b["host_xid_unattributed"]["lines"]) is list
                                                 and len(b["host_xid_unattributed"]["lines"]) <= 8
                                                 and all(text.fullmatch(str(x)) for x in b["host_xid_unattributed"]["lines"])))
        for b in boots)
    apps = value["apps"] if ok else None
    ok = ok and type(apps) is list and len(apps) <= 7
    names = [a.get("app") for a in apps] if ok and all(type(a) is dict for a in apps) else None
    ok = ok and names is not None and names == [n for n in PROPIMAGE_APPS if n in names]
    guest = {"collected", "live_kernel_events", "codes", "tdr_4101", "nvlddmkm_153"}
    for a in apps if ok else ():
        ok = ok and set(a) == {"app", "verdict", "kind", "secs", "detail", "evidence", "scores", "guest_events", "host_xid"}
        ok = ok and a["verdict"] in ("PASS", "FAIL", "INCONCLUSIVE", "LAUNCH_ONLY", "HARNESS", "NOT_RUN", "MISSING")
        ok = ok and a["kind"] in ("FILE", "UIA", "NONE") and num(a["secs"], 1 << 20) and text.fullmatch(str(a["detail"])) is not None
        ok = ok and type(a["evidence"]) is list and len(a["evidence"]) <= 24 and all(
            type(e) is dict and set(e) == {"file", "bytes", "sha256"} and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", str(e["file"]))
            and num(e["bytes"]) and re.fullmatch("[0-9a-f]{64}", str(e["sha256"])) for e in a["evidence"])
        ok = ok and type(a["scores"]) is dict and len(a["scores"]) <= 4 and all(
            re.fullmatch(r"[a-z0-9_]{1,16}", str(k)) and num(v, 1 << 32) for k, v in a["scores"].items())
        g = a["guest_events"]
        ok = ok and type(g) is dict and set(g) == guest and type(g["collected"]) is bool and num(g["live_kernel_events"], 1 << 20)
        ok = ok and num(g["tdr_4101"], 1 << 20) and num(g["nvlddmkm_153"], 1 << 20) and type(g["codes"]) is list and len(g["codes"]) <= 8
        ok = ok and all(re.fullmatch(r"[A-Za-z0-9?]{0,8}", str(c)) for c in g["codes"])
        x = a["host_xid"]
        ok = ok and type(x) is dict and set(x) == {"count", "lines"} and num(x["count"], 1 << 30) and type(x["lines"]) is list
        ok = ok and len(x["lines"]) <= 8 and all(text.fullmatch(str(t)) for t in x["lines"])
    failed = value["failed"] if ok else None
    ok = ok and type(failed) is list and len(failed) <= 7 and all(f in PROPIMAGE_APPS for f in failed)
    if ok and value["verdict"] == "PASS":
        ok = (names == list(PROPIMAGE_APPS) and not failed and value["reason"] == "" and all(
            a["verdict"] == "PASS" and a["kind"] == PROPIMAGE_EXPECTED_KIND[a["app"]] for a in apps)
            and all(b["offline"] for b in boots) and len(boots) >= 1)
    elif ok:
        ok = value["reason"] != ""
    ok = ok and len(json.dumps(value, separators=(",", ":")).encode()) <= 24576
    if not ok:
        raise ValueError("propimage_apps")


NAME_OK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


# propimage_apps_b_stage.py's application table (scripts/bench/windows/propimage_apps_b.CHECKS, in table order): name -> (lane, enabled).
# A test pins this equal to CHECKS; the validator reads lanes from here and never from the record.
PROPIMAGE_B_ROWS = {
    "gpudiag": ("gate", True), "photoshop": ("discovery", True), "illustrator": ("gate", True), "aftereffects": ("discovery", True),
    "indesign": ("discovery", True), "illustratorsample": ("gate", True), "indesignsample": ("discovery", True), "animatesample": ("gate", False),
    "photoshopsample": ("discovery", True), "photoshopcpu": ("discovery", True), "photoshopprojects": ("discovery", True),
    "indesignprojects": ("discovery", True), "animateprojects": ("discovery", False), "aeprojects": ("discovery", True),
    "aetoggle": ("discovery", True), "aeadv3d": ("discovery", True), "premieretl": ("discovery", True), "amematrix": ("discovery", True),
    "aeparallel4": ("discovery", True), "aeparallel": ("discovery", True), "indesign_s1": ("discovery", True), "indesign_s2": ("discovery", True),
    "indesign_s3": ("discovery", True), "indesign_s4": ("discovery", True), "indesign_s5": ("discovery", True), "indesign_s6": ("discovery", True),
    "acrobat": ("gate", True), "animate": ("gate", False), "premiere": ("gate", True), "mediaencoder": ("discovery", True),
    "lightroom": ("discovery", False), "lightroomlaunch": ("gate", True), "dimension": ("gate", True), "uxp": ("gate", True),
    "bridge": ("discovery", True), "characteranimator": ("discovery", True), "audition": ("discovery", True),
    "dreamweaver": ("discovery", True), "incopy": ("discovery", True), "substance_designer": ("discovery", True), "substance_modeler": ("discovery", True),
    "substance_painter": ("discovery", True), "substance_sampler": ("discovery", True), "substance_stager": ("discovery", True),
    "mediaencoderlaunch": ("discovery", True), "animatelaunch": ("discovery", True),
}
PROPIMAGE_B_PASS = ("PASS", "PASS_LIMITED")
PROPIMAGE_B_CLASSES = ("CRASH", "HANG", "TDR", "XID", "ASSERT", "OUTPUT_MISMATCH")
CENSUS_KEYWORDS = ("unserviced", "foreign_class", "refused", "dead_channel", "walk", "derived_miss", "xid", "tdr")


def validate_propimage_apps_b(value):
    """The propimage_apps_b stage's record (scripts/ci/propimage_apps_b_stage.py): bounded, strictly read, not forwarded. ONLY gate-lane rows
    decide the verdict: a PASS needs every enabled gate row present and PASS or PASS_LIMITED; a discovery row of any verdict never fails
    it and is listed in `breakages` (exactly the discovery rows that did not pass). Disabled rows are `not_run` with their reason. Lanes
    come from PROPIMAGE_B_ROWS, a record's own `lane` must agree with it."""
    token = re.compile(r"[A-Z][A-Z0-9_]{0,40}(:[A-Za-z0-9_]{1,40})?")
    text = re.compile(r"[\x20-\x7e]{0,200}")
    num = lambda v, hi=1 << 40: type(v) is int and 0 <= v <= hi  # noqa: E731
    top = {"schema", "image_set", "verdict", "sha", "reason", "family", "cpu_vendor", "preflight", "image", "swtpm", "boots", "apps", "failed",
           "limited", "breakages", "not_run"}
    ok = type(value) is dict and top | {"error"} >= set(value) >= top
    ok = ok and value["schema"] == 1 and value["image_set"] == "b" and value["verdict"] in ("PASS", "FAIL", "RETRY", "REFUSED")
    ok = ok and type(value["sha"]) is str and re.fullmatch("[0-9a-f]{40}", value["sha"]) is not None
    ok = ok and type(value["reason"]) is str and (token.fullmatch(value["reason"]) is not None or value["reason"] == "")
    ok = ok and ("error" not in value or text.fullmatch(str(value["error"])) is not None)
    ok = ok and value["family"] in (None, "turing", "ampere", "ada", "blackwell") and value["cpu_vendor"] in (None, "amd", "intel", "other")
    ok = ok and type(value["preflight"]) is list and len(value["preflight"]) <= 16 and all(
        type(r) is dict and set(r) == {"name", "status", "detail"} and re.fullmatch(r"[a-z0-9_]{1,24}", str(r["name"]))
        and r["status"] in ("MATCH", "MISMATCH", "WARN") and text.fullmatch(str(r["detail"])) for r in value["preflight"])
    image = value["image"] if ok else None
    ok = ok and type(image) is dict and set(image) == {"name", "sha256", "size"} and (image["name"] is None or NAME_OK.fullmatch(str(image["name"])))
    ok = ok and (image["sha256"] is None or re.fullmatch("[0-9a-f]{64}", str(image["sha256"]))) and (image["size"] is None or num(image["size"]))
    sw = value["swtpm"] if ok else None
    ok = ok and type(sw) is dict and set(sw) == {"version", "built"} and type(sw["built"]) is bool
    ok = ok and (sw["version"] is None or re.fullmatch(r"[0-9.]{0,16}", str(sw["version"])) is not None)
    boots = value["boots"] if ok else None
    ok = ok and type(boots) is list and len(boots) <= 40
    ok = ok and all(
        type(b) is dict and {"index", "apps", "rc", "secs", "offline"} <= set(b) <= {"index", "apps", "rc", "secs", "offline", "harness", "host_xid_unattributed"}
        and num(b["index"], 40) and type(b["apps"]) is list and len(b["apps"]) <= 32 and all(a in PROPIMAGE_B_ROWS for a in b["apps"])
        and (b["rc"] is None or (type(b["rc"]) is int and -256 <= b["rc"] <= 256)) and num(b["secs"], 1 << 20) and type(b["offline"]) is bool
        and type(b.get("harness", [])) is list and len(b.get("harness", [])) <= 6 and all(
            type(h) is dict and set(h) == {"step", "verdict", "detail"} and all(text.fullmatch(str(v)) for v in h.values()) for h in b.get("harness", []))
        and ("host_xid_unattributed" not in b or (type(b["host_xid_unattributed"]) is dict and set(b["host_xid_unattributed"]) == {"count", "lines"}
                                                 and num(b["host_xid_unattributed"]["count"], 1 << 30) and type(b["host_xid_unattributed"]["lines"]) is list
                                                 and len(b["host_xid_unattributed"]["lines"]) <= 8
                                                 and all(text.fullmatch(str(x)) for x in b["host_xid_unattributed"]["lines"])))
        for b in boots)
    apps = value["apps"] if ok else None
    ok = ok and type(apps) is list and len(apps) <= len(PROPIMAGE_B_ROWS)
    names = [a.get("app") for a in apps] if ok and all(type(a) is dict for a in apps) else None
    table = list(PROPIMAGE_B_ROWS)
    ok = ok and names is not None and names == [n for n in table if n in names]
    for a in apps if ok else ():
        ok = ok and {"app", "lane", "verdict", "kind", "limited", "secs", "detail", "evidence", "gpu", "host_xid", "census"} <= set(a) <= {
            "app", "lane", "verdict", "kind", "limited", "secs", "detail", "evidence", "gpu", "host_xid", "census", "platform", "path"}
        ok = ok and a["lane"] == PROPIMAGE_B_ROWS[a["app"]][0]
        ok = ok and a["verdict"] in ("PASS", "PASS_LIMITED", "FAIL", "INCONCLUSIVE", "HARNESS", "NOT_RUN", "MISSING")
        ok = ok and a["kind"] in ("FILE", "UIA", "NONE") and type(a["limited"]) is bool and a["limited"] == (a["verdict"] == "PASS_LIMITED")
        ok = ok and num(a["secs"], 1 << 20) and text.fullmatch(str(a["detail"])) is not None
        ok = ok and ("platform" not in a or text.fullmatch(str(a["platform"])) is not None) and ("path" not in a or text.fullmatch(str(a["path"])) is not None)
        ok = ok and type(a["evidence"]) is list and len(a["evidence"]) <= 24 and all(
            type(e) is dict and set(e) == {"file", "bytes", "sha256"} and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", str(e["file"]))
            and re.fullmatch("[0-9a-f]{64}", str(e["sha256"])) and num(e["bytes"]) for e in a["evidence"])
        g = a["gpu"]
        ok = ok and type(g) is dict and set(g) <= {"required", "verdict", "peak"}
        ok = ok and (not g or (set(g) == {"required", "verdict", "peak"} and type(g["required"]) is list and len(g["required"]) <= 4
                               and all(re.fullmatch(r"[a-z0-9_]{1,8}", str(r)) for r in g["required"]) and re.fullmatch(r"[A-Z]{0,8}", str(g["verdict"]))
                               and type(g["peak"]) is dict and len(g["peak"]) <= 12 and all(
                                   re.fullmatch(r"[a-z0-9_]{1,16}", str(k)) and (v is None or (type(v) in (int, float) and -(1 << 40) < v < 1 << 40))
                                   for k, v in g["peak"].items())))
        ok = ok and (a["verdict"] not in PROPIMAGE_B_PASS or a["kind"] in ("FILE", "UIA"))
        x = a["host_xid"]
        ok = ok and type(x) is dict and set(x) == {"count", "lines"} and num(x["count"], 1 << 30) and type(x["lines"]) is list
        ok = ok and all(text.fullmatch(str(t)) for t in x["lines"]) and len(x["lines"]) <= 8
        ok = ok and census_ok(a["census"], num, text)
    failed = value["failed"] if ok else None
    gate = [n for n in (names or ()) if PROPIMAGE_B_ROWS[n][0] == "gate"] if ok else []
    bad_gate = [a["app"] for a in apps if a["lane"] == "gate" and a["verdict"] not in PROPIMAGE_B_PASS] if ok else []
    ok = ok and type(failed) is list and len(failed) <= len(PROPIMAGE_B_ROWS) and all(f in gate for f in failed)
    lim = value["limited"] if ok else None
    ok = ok and type(lim) is list and lim == [a["app"] for a in apps if a["verdict"] == "PASS_LIMITED"]
    br = value["breakages"] if ok else None
    ok = ok and type(br) is list and len(br) <= len(PROPIMAGE_B_ROWS)
    want = [a["app"] for a in apps if a["lane"] == "discovery" and a["verdict"] not in PROPIMAGE_B_PASS] if ok else []
    ok = ok and [b.get("row") if type(b) is dict else None for b in br] == want and all(
        type(b) is dict and set(b) == {"row", "verdict", "class", "census"} and b["class"] in PROPIMAGE_B_CLASSES
        and b["verdict"] == next(a["verdict"] for a in apps if a["app"] == b["row"]) and type(b["census"]) is dict
        and set(b["census"]) == {"lines", "counts"} and num(b["census"]["lines"], 1 << 30) and type(b["census"]["counts"]) is dict
        and set(b["census"]["counts"]) <= set(CENSUS_KEYWORDS) and all(num(v, 1 << 30) for v in b["census"]["counts"].values()) for b in br)
    nr = value["not_run"] if ok else None
    ok = ok and type(nr) is dict and len(nr) <= len(PROPIMAGE_B_ROWS) and all(
        k in PROPIMAGE_B_ROWS and not PROPIMAGE_B_ROWS[k][1] and k not in names and type(v) is str and 0 < len(v) <= 160 and text.fullmatch(v)
        for k, v in nr.items())
    if ok and value["verdict"] == "PASS":
        # only gate rows decide: every enabled gate row present and passing, none failed, every disabled row listed as not_run with its reason
        ok = (all(n in names for n in table if PROPIMAGE_B_ROWS[n] == ("gate", True)) and not bad_gate and value["reason"] == "" and not failed
              and set(nr) == {n for n in table if not PROPIMAGE_B_ROWS[n][1] and n not in names}
              and len(boots) >= 1 and all(b["offline"] for b in boots))
    elif ok:
        ok = value["reason"] != ""
    ok = ok and len(json.dumps(value, separators=(",", ":")).encode()) <= 49152
    if not ok:
        raise ValueError("propimage_apps_b")


# matlab_stage.py's rows (scripts/bench/linux/matlab_rows.ROWS keys, in table order). A test pins this equal to the table; lanes come from the record (the Worker's
# list decides them), the validator only bounds them.
MATLAB_ROWS = ("gpu_info", "gpu_matmul", "gpu_fft", "gpu_solve", "dl_train", "parpool_gpu", "cuda_kernel", "mem_oversub")
MATLAB_VERDICTS = ("PASS", "FAIL", "HARNESS", "NOT_RUN")
MATLAB_CLASSES = ("CRASH", "HANG", "XID", "TDR", "ASSERT", "OUTPUT_MISMATCH", "GPU_NOT_USED", "BAD_RESULT")


def validate_matlab(value):
    """The matlab stage's record (scripts/ci/matlab_stage.py, schema kayfabe.matlab-rows/1): bounded, strictly read, not forwarded. A PASS record has no gate-lane
    FAIL, no HARNESS row, no row missing and, under strict, no NOT_RUN row; a discovery row of any verdict never fails it and every discovery FAIL is listed in
    `breakages`."""
    text = re.compile(r"[\x20-\x7e]{0,200}")
    token = re.compile(r"[A-Z][A-Z0-9_]{0,40}(:[A-Za-z0-9_]{1,40}){0,2}")
    num = lambda v, hi=1 << 40: type(v) is int and 0 <= v <= hi  # noqa: E731
    top = {"schema", "verdict", "reason", "sha", "strict", "isolation", "gpu", "family", "image", "driver", "rows", "breakages", "boots", "summary", "exit_code"}
    ok = type(value) is dict and set(value) == top
    ok = ok and value["schema"] == "kayfabe.matlab-rows/1" and value["verdict"] in ("PASS", "FAIL", "RETRY", "SKIPPED")
    ok = ok and type(value["sha"]) is str and re.fullmatch("[0-9a-f]{40}", value["sha"]) is not None
    ok = ok and type(value["reason"]) is str and (token.fullmatch(value["reason"]) is not None or value["reason"] == "")
    ok = ok and type(value["strict"]) is bool and value["isolation"] in ("row", "shared") and num(value["exit_code"], 4)
    ok = ok and value["family"] in (None, "turing", "ampere", "ada", "blackwell") and text.fullmatch(str(value["summary"])) is not None
    g = value["gpu"] if ok else None
    ok = ok and type(g) is dict and set(g) == {"gpu_name", "compute_cap", "memory_mib"} and (g["gpu_name"] is None or text.fullmatch(str(g["gpu_name"])) is not None)
    ok = ok and all(g[k] is None or num(g[k], 1 << 24) for k in ("compute_cap", "memory_mib"))
    image = value["image"] if ok else None
    ok = ok and type(image) is dict and {"sha256", "size", "source", "pin_enforced"} <= set(image) <= {"sha256", "size", "source", "pin_enforced", "ref"}
    ok = ok and (image["sha256"] is None or re.fullmatch("[0-9a-f]{64}", str(image["sha256"]))) and (image["size"] is None or num(image["size"]))
    ok = ok and image["source"] in ("pin", "user") and type(image["pin_enforced"]) is bool and (image.get("ref") is None or NAME_OK.fullmatch(str(image.get("ref"))))
    drv = value["driver"] if ok else None
    ok = ok and type(drv) is dict and {"version", "sha256", "source"} <= set(drv) <= {"version", "sha256", "source", "ref"} and drv["source"] in ("pin", "user")
    ok = ok and (drv["version"] is None or re.fullmatch(r"[0-9]+\.[0-9]+(\.[0-9]+)?", str(drv["version"]))) and (drv["sha256"] is None or re.fullmatch("[0-9a-f]{64}", str(drv["sha256"])))
    rows = value["rows"] if ok else None
    ok = ok and type(rows) is list and 1 <= len(rows) <= len(MATLAB_ROWS)
    if ok:
        names = [r.get("row") if type(r) is dict else None for r in rows]
        ok = names == [n for n in MATLAB_ROWS if n in names] and len(set(names)) == len(names)
    row_keys = {"row", "lane", "verdict", "failure_class", "reason", "rc", "secs", "checks", "gpu", "census", "host_xid", "findings", "facts", "result"}
    ok = ok and all(
        type(r) is dict and set(r) == row_keys and r["lane"] in ("gate", "discovery") and r["verdict"] in MATLAB_VERDICTS
        and (r["failure_class"] is None or r["failure_class"] in MATLAB_CLASSES) and (r["failure_class"] is not None) == (r["verdict"] == "FAIL")
        and text.fullmatch(str(r["reason"])) is not None and (r["rc"] is None or (type(r["rc"]) is int and -256 <= r["rc"] <= 256)) and num(r["secs"], 1 << 20)
        and (r["host_xid"] is None or num(r["host_xid"], 1 << 30))
        and type(r["checks"]) is dict and set(r["checks"]) == {"n", "failed", "flag_disagrees"} and num(r["checks"]["n"], 256) and num(r["checks"]["flag_disagrees"], 256)
        and type(r["checks"]["failed"]) is list and len(r["checks"]["failed"]) <= 8 and all(NAME_OK.fullmatch(str(x)) for x in r["checks"]["failed"])
        and type(r["findings"]) is list and len(r["findings"]) <= 8 and all(text.fullmatch(str(x)) for x in r["findings"])
        and type(r["gpu"]) is dict and len(json.dumps(r["gpu"])) <= 2048 and type(r["census"]) is dict and len(json.dumps(r["census"])) <= 2048
        and type(r["facts"]) is dict and len(json.dumps(r["facts"])) <= 1024
        and type(r["result"]) is dict and set(r["result"]) == {"sha256", "bytes"} and (r["result"]["sha256"] is None or re.fullmatch("[0-9a-f]{64}", str(r["result"]["sha256"])))
        for r in (rows or []))
    bad = [r for r in (rows or []) if ok and r["verdict"] == "FAIL" and r["lane"] == "discovery"]
    ok = ok and type(value["breakages"]) is list and [b.get("row") if type(b) is dict else None for b in value["breakages"]] == [r["row"] for r in bad]
    ok = ok and all(set(b) == {"row", "class", "reason", "host_xid"} and b["class"] in MATLAB_CLASSES and text.fullmatch(str(b["reason"])) is not None and num(b["host_xid"], 1 << 30)
                    for b in value["breakages"])
    boots = value["boots"] if ok else None
    ok = ok and type(boots) is list and len(boots) <= 24 and all(
        type(b) is dict and set(b) == {"index", "rows", "secs", "refused"} and num(b["index"], 24) and num(b["secs"], 1 << 20) and type(b["rows"]) is list
        and all(x in MATLAB_ROWS for x in b["rows"]) and (b["refused"] is None or token.fullmatch(str(b["refused"]))) for b in boots)
    if ok and value["verdict"] == "PASS":
        ok = (value["reason"] == "" and not any(r["verdict"] == "HARNESS" or (r["verdict"] == "FAIL" and r["lane"] == "gate") for r in rows)
              and not (value["strict"] and any(r["verdict"] == "NOT_RUN" for r in rows)) and value["exit_code"] == 0
              and any(r["verdict"] == "PASS" for r in rows))
    elif ok:
        ok = value["reason"] != "" or value["verdict"] == "SKIPPED"
    ok = ok and len(json.dumps(value, separators=(",", ":")).encode()) <= 49152
    if not ok:
        raise ValueError("matlab")


def census_ok(c, num, text):
    """A row's census as the stage records it: {} (none taken) or {lines, counts, xid, ids} with the fixed keyword set, at most 8 ids per keyword."""
    if c == {}:
        return True
    return (type(c) is dict and set(c) == {"lines", "counts", "xid", "ids"} and num(c["lines"], 1 << 30) and num(c["xid"], 1 << 30)
            and type(c["counts"]) is dict and set(c["counts"]) <= set(CENSUS_KEYWORDS) and all(num(v, 1 << 30) for v in c["counts"].values())
            and type(c["ids"]) is dict and set(c["ids"]) <= set(CENSUS_KEYWORDS) and all(
                type(v) is list and len(v) <= 8 and all(type(i) is str and text.fullmatch(i) and len(i) <= 24 for i in v) for v in c["ids"].values()))


def validate_propimage_run(value):
    """The generic proprietary-image runner's record (scripts/ci/propimage_images.py, schema kayfabe.propimage-run/1): bounded, strictly read,
    not forwarded. PASS needs at least one PASS image, every image PASS or NOT_RUN, and for a PASS image every app PASS and every boot's
    clock and network proven; every other verdict carries a reason."""
    text = re.compile(r"[\x20-\x7e]{0,200}")
    word = re.compile(r"[A-Za-z0-9_:.-]{0,80}")
    num = lambda v, hi=1 << 40: type(v) is int and 0 <= v <= hi  # noqa: E731
    verdicts = ("PASS", "FAIL", "RETRY", "REFUSED", "SKIPPED")
    classes = ("MISSING_INPUT", "NO_DRIVER", "NOT_INSTALLED", "NOT_PROVIDED", "CONSTRAINT")
    top = {"schema", "verdict", "sha", "reason", "family", "cpu_vendor", "preflight", "images", "strict", "pins_enforced", "summary", "strict_failures", "breakages", "platform", "rows"}
    ok = type(value) is dict and top <= set(value) <= top | {"error", "swtpm"} and value["schema"] == "kayfabe.propimage-run/1"
    # 2026-11-17: the swtpm of the run, as in the legacy stage's record: {version, built} (built = this run built 0.10.1 under /opt/tpm)
    swtpm = value.get("swtpm", {"version": None, "built": False}) if ok else None
    ok = ok and type(swtpm) is dict and set(swtpm) == {"version", "built"} and type(swtpm["built"]) is bool
    ok = ok and (swtpm["version"] is None or (type(swtpm["version"]) is str and re.fullmatch(r"[0-9.]{1,16}", swtpm["version"]) is not None))
    ok = ok and value["verdict"] in verdicts and type(value["sha"]) is str and re.fullmatch("[0-9a-f]{40}", value["sha"]) is not None
    ok = ok and type(value["reason"]) is str and word.fullmatch(value["reason"]) is not None and ("error" not in value or text.fullmatch(str(value["error"])))
    ok = ok and value["family"] in (None, "turing", "ampere", "ada", "blackwell") and value["cpu_vendor"] in (None, "amd", "intel", "other")
    ok = ok and type(value["preflight"]) is list and len(value["preflight"]) <= 16 and all(
        type(r) is dict and set(r) == {"name", "status", "detail"} and re.fullmatch(r"[a-z0-9_]{1,24}", str(r["name"]))
        and r["status"] in ("MATCH", "MISMATCH", "WARN") and text.fullmatch(str(r["detail"])) for r in value["preflight"])
    sm = value["summary"] if ok else None
    ok = ok and type(value["strict"]) is bool and value["pins_enforced"] is value["strict"] and type(sm) is dict and set(sm) == {"ran", "passed", "failed", "skipped", "classes", "lanes"}
    ok = ok and all(num(sm[k], 4096) for k in ("ran", "passed", "failed", "skipped")) and sm["passed"] + sm["failed"] == sm["ran"]
    ok = ok and type(sm["classes"]) is dict and set(sm["classes"]) <= set(classes) and all(num(v, 4096) for v in sm["classes"].values())
    ok = ok and sum(sm["classes"].values()) == sm["skipped"]
    ok = ok and type(sm["lanes"]) is dict and set(sm["lanes"]) == {"gate", "discovery"} and all(
        type(v) is dict and set(v) == {"ran", "passed"} and num(v["ran"], 4096) and num(v["passed"], 4096) and v["passed"] <= v["ran"] for v in sm["lanes"].values())
    ok = ok and value["platform"] == "kf3"
    classes_of_failure = ("CRASH", "HANG", "TDR", "XID", "ASSERT", "OUTPUT_MISMATCH")
    br = value["breakages"] if ok else None
    ok = ok and type(br) is list and len(br) <= 32 and all(
        type(b) is dict and set(b) == {"row", "class", "reason", "host_xid"} and word.fullmatch(str(b["row"])) and b["class"] in classes_of_failure
        and text.fullmatch(str(b["reason"])) and num(b["host_xid"], 1 << 30) for b in br)
    sf = value["strict_failures"] if ok else None
    ok = ok and type(sf) is list and len(sf) <= 32 and all(
        type(f) is dict and set(f) == {"image", "app", "class", "reason"} and f["class"] in classes and word.fullmatch(str(f["image"]))
        and (f["app"] is None or word.fullmatch(str(f["app"]))) and word.fullmatch(str(f["reason"])) for f in sf)
    rows = value["rows"] if ok else None
    rkeys = {"die", "family", "host_driver", "guest_driver", "kf3_rev", "image", "app", "row", "lane", "platform", "result", "failure_class", "reason", "duration_s",
             "started_utc", "ended_utc"}
    iso = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
    ok = ok and type(rows) is list and len(rows) <= 96 and all(
        type(r) is dict and set(r) == rkeys and (r["die"] is None or text.fullmatch(str(r["die"]))) and r["family"] in (None, "turing", "ampere", "ada", "blackwell")
        and (r["host_driver"] is None or re.fullmatch(r"\d+\.\d+(\.\d+)?", str(r["host_driver"]))) and (r["guest_driver"] is None or re.fullmatch(r"\d+\.\d+(\.\d+)?", str(r["guest_driver"])))
        and (r["kf3_rev"] is None or re.fullmatch("[0-9a-f]{40}", str(r["kf3_rev"]))) and word.fullmatch(str(r["image"])) and (r["app"] is None or word.fullmatch(str(r["app"])))
        and word.fullmatch(str(r["row"])) and r["lane"] in ("gate", "discovery") and r["platform"] == "kf3" and r["result"] in ("PASS", "FAIL", "SKIPPED")
        and r["failure_class"] in (None,) + classes_of_failure and (r["reason"] is None or text.fullmatch(str(r["reason"])))
        and (r["duration_s"] is None or num(r["duration_s"], 1 << 24)) and all(r[k] is None or iso.fullmatch(str(r[k])) for k in ("started_utc", "ended_utc"))
        and (r["result"] != "PASS" or (r["failure_class"] is None and r["reason"] is None)) and (r["result"] != "FAIL" or (r["failure_class"] is not None and r["reason"]))
        for r in rows)
    images = value["images"] if ok else None
    ok = ok and type(images) is list and len(images) <= 8
    keys = {"label", "kind", "mode", "source", "verdict", "reason", "skip_class", "guest_driver", "decided", "boots", "apps", "not_run", "breakages", "unsupported"}
    for im in images if ok else ():
        ok = ok and type(im) is dict and keys <= set(im) <= keys | {"error"} and im["verdict"] in verdicts and im["kind"] in ("prebuilt", "built")
        ok = ok and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", str(im["label"])) and im["mode"] in (None, "ci", "plain")
        ok = ok and type(im["reason"]) is str and word.fullmatch(im["reason"]) is not None and (im["verdict"] in ("PASS",) or im["reason"] != "")
        src = im["source"] if ok else None
        skeys = {"from", "name", "sha256", "size", "pin_sha256", "identity", "expect_sha256"}
        ok = ok and type(src) is dict and skeys <= set(src) <= skeys | {"state_sha256"} and src["from"] in ("official", "file", "url", "pin")
        ok = ok and text.fullmatch(str(src["name"])) and all(src[k] is None or re.fullmatch("[0-9a-f]{64}", str(src[k]))
                                                              for k in ("sha256", "pin_sha256", "expect_sha256", "state_sha256") if k in src)
        # identity pins (docs/design/V3_PINS_ARE_DEPLOYMENT_DATA.md): the record always says what was read and what the pin said; a pin that did
        # not match is only possible in a run that did not enforce pins, and a pin that matched needs a computed hash equal to it
        ok = ok and src["identity"] in ("none", "match", "differs", "unverifiable") and (src["size"] is None or num(src["size"], 1 << 50))
        ok = ok and (src["identity"] == "none") == (src["pin_sha256"] is None)
        ok = ok and (src["identity"] != "match" or src["sha256"] == src["pin_sha256"]) and (src["identity"] != "differs" or src["sha256"] not in (None, src["pin_sha256"]))
        ok = ok and (not value["pins_enforced"] or src["identity"] in ("none", "match") or im["verdict"] == "REFUSED")
        ok = ok and (src["expect_sha256"] is None or im["verdict"] == "REFUSED" or src["sha256"] == src["expect_sha256"])
        ok = ok and type(im["boots"]) is list and len(im["boots"]) <= 16 and all(
            type(b) is dict and {"index", "apps", "rc", "secs", "clock", "net", "proven"} <= set(b) <= {"index", "apps", "rc", "secs", "clock", "net",
                                                                                                 "proven", "host_xid_unattributed", "started_utc", "ended_utc"}
            and type(b["proven"]) is bool and type(b["apps"]) is list and all(re.fullmatch(r"[a-z0-9_]{1,32}", str(a)) for a in b["apps"])
            and (b["rc"] is None or (type(b["rc"]) is int and -256 <= b["rc"] <= 256)) and num(b["secs"], 1 << 20)
            and b["clock"] in (None, "real", "recorded") and b["net"] in (None, "off", "on") for b in im["boots"])
        ok = ok and type(im["apps"]) is list and len(im["apps"]) <= 32 and type(im["not_run"]) is list and len(im["not_run"]) <= 64
        ok = ok and all(type(a) is dict and set(a) == {"app", "verdict", "kind", "secs", "detail", "evidence", "scores", "guest_events", "host_xid", "lane", "outcome"}
                        and a["lane"] in ("gate", "discovery") and a["outcome"] in ("PASS", "FAIL", "BREAKAGE")
                        and re.fullmatch(r"[a-z0-9_]{1,32}", str(a["app"])) and a["kind"] in ("FILE", "UIA", "NONE")
                        and a["verdict"] in ("PASS", "FAIL", "INCONCLUSIVE", "LAUNCH_ONLY", "HARNESS", "NOT_RUN", "MISSING")
                        and text.fullmatch(str(a["detail"])) and type(a["evidence"]) is list and len(a["evidence"]) <= 24
                        and type(a["scores"]) is dict and len(a["scores"]) <= 4 for a in im["apps"])
        ok = ok and all(type(n) is dict and set(n) == {"app", "reason", "class"} and word.fullmatch(str(n["app"])) and word.fullmatch(str(n["reason"]))
                        and n["class"] in classes for n in im["not_run"])
        ok = ok and (im["skip_class"] in classes if im["verdict"] == "SKIPPED" else im["skip_class"] is None)
        ok = ok and type(im["unsupported"]) is list and len(im["unsupported"]) <= 64 and all(text.fullmatch(str(u)) for u in im["unsupported"])
        if ok and im["verdict"] == "PASS":
            ok = bool(im["apps"]) and all(a["verdict"] == "PASS" for a in im["apps"] if a["lane"] == "gate") and all(b["proven"] for b in im["boots"] if b["rc"] != 125)
    if ok and value["verdict"] == "PASS":
        ok = (bool(images) and all(i["verdict"] in ("PASS", "SKIPPED") for i in images) and any(i["verdict"] == "PASS" for i in images)
              and value["reason"] == "" and not sf)
        if ok and value["strict"]:        # a strict PASS has no skip anywhere: zero skips is the assertion
            ok = sm["skipped"] == 0 and all(i["verdict"] == "PASS" and not i["not_run"] for i in images)
    elif ok:
        ok = value["reason"] != ""
    if ok and value["strict"] and value["verdict"] == "FAIL" and value["reason"].startswith("STRICT_SKIP"):
        ok = bool(sf)
    ok = ok and len(json.dumps(value, separators=(",", ":")).encode()) <= 49152
    if not ok:
        raise ValueError("propimage_run")


def validate_matrix_receipts(value):
    """Bounded evidence claims; selected drivers/required rows are checked by the Worker."""
    axes = {"host_driver", "linux_guest_driver", "windows_guest_driver"}
    if (type(value) is not dict or set(value) != {"schema_version", "die", "rows"}
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or type(value["die"]) is not str or re.fullmatch(r"[A-Z][A-Z0-9_]{1,23}", value["die"]) is None
            or type(value["rows"]) is not list or not 1 <= len(value["rows"]) <= 64):
        raise ValueError("matrix receipts")
    seen = set()
    for row in value["rows"]:
        if (type(row) is not dict or set(row) != {"id", "drivers", "windows_guest_abi", "verdict"}
                or type(row["id"]) is not str or re.fullmatch(r"[a-z][a-z0-9_]{0,63}", row["id"]) is None
                or row["id"] in seen or row["verdict"] not in ("PASS", "FAIL", "RETRY", "UNATTRIBUTED")
                or type(row["windows_guest_abi"]) is not str
                or re.fullmatch(r"[0-9]{3}\.[0-9]{2,3}(?:\.[0-9]{2})?", row["windows_guest_abi"]) is None
                or type(row["drivers"]) is not dict or set(row["drivers"]) != axes
                or any(type(v) is not str or re.fullmatch(r"[0-9]{3}\.[0-9]{2,3}(?:\.[0-9]{2})?", v) is None
                       for v in row["drivers"].values())):
            raise ValueError("matrix receipt row")
        seen.add(row["id"])


def validate_install_flow(value):
    """The install_flow stage's record (scripts/ci/install_flow.py): bounded, read and validated, not forwarded."""
    name = re.compile(r"[a-z][a-z0-9_.-]{0,47}")
    keys = {"schema", "verdict", "sha", "docs", "steps", "root_steps", "substitutions", "binary", "guest", "reason"}
    ok = type(value) is dict and {"schema", "verdict", "sha", "docs", "steps", "root_steps"} <= set(value) <= keys
    ok = ok and value["schema"] == 1 and value["verdict"] in ("PASS", "FAIL")
    ok = ok and type(value["sha"]) is str and re.fullmatch("[0-9a-f]{40}", value["sha"]) is not None
    ok = ok and type(value["docs"]) is dict and 1 <= len(value["docs"]) <= 8
    ok = ok and all(name.fullmatch(k) and type(v) is str and re.fullmatch("[0-9a-f]{64}", v) for k, v in value["docs"].items())
    ok = ok and type(value["steps"]) is list and len(value["steps"]) <= 32
    ok = ok and all(type(s) is dict and type(s.get("step")) is str and name.fullmatch(s["step"]) and type(s.get("rc")) is int
                    for s in value["steps"])
    ok = ok and type(value["root_steps"]) is list and len(value["root_steps"]) <= 32
    ok = ok and all(type(s) is str and name.fullmatch(s) for s in value["root_steps"])
    ok = ok and len(json.dumps(value, separators=(",", ":")).encode()) <= 8192
    if not ok:
        raise ValueError("install_flow")


def validate_rootless(value):
    """The record of a --rootless run (scripts/ci/kfroot.py Record): bounded, strictly read, not forwarded. Every step names an audited
    kfroot step (or `unaudited`); a VIOLATED verdict needs a refused kfroot call or an unaudited step."""
    name = re.compile(r"[a-z][a-z0-9_.-]{0,47}")
    text = re.compile(r"[\x20-\x7e]{0,160}")
    keys = {"schema", "verdict", "user", "memlock_raised", "stages", "steps", "refused", "unaudited"}
    ok = type(value) is dict and set(value) == keys and value["schema"] == 1
    ok = ok and value["verdict"] in ("ROOTLESS", "ROOT_STAGES_APPROVED", "VIOLATED") and type(value["memlock_raised"]) is bool
    ok = ok and type(value["user"]) is str and re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", value["user"]) is not None
    ok = ok and type(value["stages"]) is dict and len(value["stages"]) <= 24 and all(
        name.fullmatch(k) and type(v) is dict and set(v) == {"as", "status"} and v["as"] in ("setup", "user", "self_drop", "root_stage")
        and v["status"] in ("probed", "not_yet_run", "not_applicable") for k, v in value["stages"].items())
    ok = ok and type(value["steps"]) is list and len(value["steps"]) <= 64 and all(
        type(s) is dict and set(s) == {"step", "stage", "rc", "source", "detail"} and name.fullmatch(str(s["step"]))
        and type(s["rc"]) is int and s["source"] in ("payload", "bootstrap", "script") and text.fullmatch(str(s["stage"]))
        and text.fullmatch(str(s["detail"])) for s in value["steps"])
    ok = ok and type(value["refused"]) is list and len(value["refused"]) <= 16 and all(
        type(r) is dict and set(r) == {"stage", "line"} and text.fullmatch(str(r["stage"])) and text.fullmatch(str(r["line"])) for r in value["refused"])
    ok = ok and type(value["unaudited"]) is list and len(value["unaudited"]) <= 8 and all(type(u) is str and text.fullmatch(u) for u in value["unaudited"])
    ok = ok and (value["verdict"] != "ROOTLESS" or not (value["refused"] or value["unaudited"]))
    ok = ok and (value["verdict"] != "VIOLATED" or bool(value["refused"] or value["unaudited"]))
    ok = ok and len(json.dumps(value, separators=(",", ":")).encode()) <= 16384
    if not ok:
        raise ValueError("rootless")


def validate_kfml(value):
    """The kfml stage's record (scripts/ci/kfml_stage.py): bounded, strictly read, not forwarded. Rows carry only a name, a status, a
    printable reason, a wall time and scalar metrics (and, on a NOT_RUN row, an optional `skip_code` of fixed shape); the die/driver facts are printable strings or numbers. A PASS verdict needs a PASS row
    and no FAIL row; NOT_RUN needs every row NOT_RUN; a FAIL verdict needs a reason or a FAIL row."""
    name = re.compile(r"[a-z][a-z0-9_.-]{0,47}")
    text = re.compile(r"[\x20-\x7e]{0,200}")
    keys = {"schema", "verdict", "sha", "tier", "run_id", "facts", "steps", "rows", "reason", "where", "transfer"}
    ok = type(value) is dict and {"schema", "verdict", "sha", "tier", "facts", "steps", "rows"} <= set(value) <= keys
    ok = ok and value.get("where", "host") in ("host", "guest")
    transfer = value.get("transfer", {})
    ok = ok and type(transfer) is dict and set(transfer) <= {"wheelhouse_bytes", "wheelhouse_build_s", "src_bytes", "copy_bytes", "copy_s", "install_s"}
    ok = ok and all(type(v) in (int, float) and 0 <= v < 1e13 for v in transfer.values())
    ok = ok and value["schema"] == 1 and value["verdict"] in ("PASS", "FAIL", "NOT_RUN") and value["tier"] in ("mid", "large")
    ok = ok and type(value["sha"]) is str and re.fullmatch("[0-9a-f]{40}", value["sha"]) is not None
    ok = ok and type(value.get("run_id", "")) is str and re.fullmatch("[A-Za-z0-9_.-]{0,48}", value.get("run_id", "")) is not None
    ok = ok and type(value.get("reason", "")) is str and text.fullmatch(value.get("reason", "")) is not None
    facts = value["facts"]
    ok = ok and type(facts) is dict and len(facts) <= 8 and set(facts) <= {
        "gpu_name", "compute_cap", "vram_gb", "driver", "driver_cuda", "cuda", "torch", "flavor"}
    ok = ok and all(type(v) in (int, float) or (type(v) is str and text.fullmatch(v)) for v in facts.values())
    steps = value["steps"]
    ok = ok and type(steps) is list and len(steps) <= 8 and all(
        type(s) is dict and set(s) == {"step", "rc", "s"} and s["step"] in ("plan", "probe", "wheelhouse", "copy", "verify", "setup", "fetch-data", "run")
        and type(s["rc"]) is int and type(s["s"]) in (int, float) for s in steps)
    rows = value["rows"]
    ok = ok and type(rows) is list and len(rows) <= 8
    if ok:
        for r in rows:
            ok = ok and type(r) is dict and {"name", "status", "reason", "wall_s", "metrics"} <= set(r) <= {"name", "status", "reason", "wall_s", "metrics", "skip_code"}
            ok = ok and type(r["name"]) is str and name.fullmatch(r["name"]) is not None
            ok = ok and r["status"] in ("PASS", "FAIL", "NOT_RUN") and type(r["reason"]) is str and text.fullmatch(r["reason"]) is not None
            ok = ok and type(r["wall_s"]) in (int, float) and 0 <= r["wall_s"] < 1e7
            ok = ok and type(r["metrics"]) is dict and len(r["metrics"]) <= 12 and all(
                type(k) is str and len(k) <= 48 and (type(v) in (int, float, bool)) for k, v in r["metrics"].items())
            ok = ok and (r["status"] == "PASS" or r["reason"] != "")  # a NOT_RUN or FAIL row names its reason
            if "skip_code" in r:  # the shape only: whether the code is in the vocabulary is graded by vast_payload.py (kfml_skip_codes)
                ok = ok and r["status"] == "NOT_RUN" and type(r["skip_code"]) is str and re.fullmatch(r"[A-Z][A-Z0-9_]{0,39}", r["skip_code"]) is not None
    if ok:
        status = [r["status"] for r in rows]
        if value["verdict"] == "PASS":
            ok = "PASS" in status and "FAIL" not in status
        elif value["verdict"] == "NOT_RUN":
            ok = bool(rows) and all(x == "NOT_RUN" for x in status)
        else:
            ok = "FAIL" in status or value.get("reason", "") != ""
    ok = ok and len(json.dumps(value, separators=(",", ":")).encode()) <= 8192
    if not ok:
        raise ValueError("kfml")


def validate_apps_discovery(value):
    """The apps_discovery stage's record (scripts/ci/apps_discovery_stage.py): bounded, strictly read, not forwarded. DISCOVERY lane: a row that RAN and failed is a
    KNOWN_BREAKAGE, a row that did not run is NOT_RUN and is named in `not_run`; a PASS verdict has no NOT_RUN row."""
    name = re.compile(r"[a-z][a-z0-9_]{0,39}")
    text = re.compile(r"[\x20-\x7e]{0,120}")
    keys = {"schema", "verdict", "sha", "run_id", "rows", "steps", "not_run", "breakages", "host_control", "reason", "guest_rc", "private_python", "nvcodec_host_control"}
    ok = type(value) is dict and {"schema", "verdict", "sha", "run_id", "steps"} <= set(value) <= keys
    ok = ok and value["schema"] == 1 and value["verdict"] in ("PASS", "FAIL", "RETRY", "PARTIAL")
    ok = ok and type(value["sha"]) is str and re.fullmatch("[0-9a-f]{40}", value["sha"]) is not None
    ok = ok and type(value["run_id"]) is str and re.fullmatch("[A-Za-z0-9_.-]{1,48}", value["run_id"]) is not None
    ok = ok and type(value.get("reason", "")) is str and text.fullmatch(value.get("reason", "")) is not None
    ok = ok and value.get("host_control", "absent") in ("present", "absent")
    ok = ok and type(value.get("private_python", "")) is str and text.fullmatch(value.get("private_python", "")) is not None
    ok = ok and type(value.get("nvcodec_host_control", "")) is str and text.fullmatch(value.get("nvcodec_host_control", "")) is not None
    steps = value["steps"]
    ok = ok and type(steps) is list and len(steps) <= 10 and all(
        type(x) is dict and set(x) == {"step", "rc", "s"} and name.fullmatch(x["step"]) and type(x["rc"]) is int and type(x["s"]) is int for x in steps)
    rows = value.get("rows", [])
    most = 8                                              # six rows today; the bound is a little above
    ok = ok and type(rows) is list and len(rows) <= most
    if ok:
        for r in rows:
            ok = ok and type(r) is dict and {"name", "status", "guest", "host", "reason"} <= set(r) <= {"name", "status", "guest", "host", "reason", "dcgm", "class", "findings"}
            ok = ok and name.fullmatch(str(r.get("name"))) is not None and r.get("status") in ("PASS", "KNOWN_BREAKAGE", "NOT_RUN")
            ok = ok and all(type(r.get(k)) is str and text.fullmatch(r[k]) is not None for k in ("guest", "host", "reason"))
            ok = ok and (r["status"] == "PASS" or r["reason"] != "")
            ok = ok and r.get("class", "GUEST_ONLY") in ("GUEST_ONLY", "AGREEMENT", "UNCLASSIFIED")
            found = r.get("findings", [])                                  # the host control's findings of nvcodec_matrix (apps_discovery_stage.py compare_with_guest)
            ok = ok and type(found) is list and len(found) <= 8 and all(
                type(f) is dict and set(f) == {"case", "guest", "host", "class", "why"} and name.fullmatch(str(f["case"]))
                and f["guest"] in ("PASS", "NOT_SUPPORTED", "FAIL", "MISMATCH", "NOT_RUN", "-") and f["host"] in ("PASS", "NOT_SUPPORTED", "FAIL", "MISMATCH", "NOT_RUN", "-")
                and f["class"] in ("GUEST_ONLY", "AGREEMENT", "UNCLASSIFIED") and type(f["why"]) is str and text.fullmatch(f["why"]) is not None for f in found)
    for key in ("not_run", "breakages"):
        ok = ok and type(value.get(key, [])) is list and len(value.get(key, [])) <= 8 and all(type(x) is str and name.fullmatch(x) for x in value.get(key, []))
    ok = ok and (value["verdict"] != "PASS" or not value.get("not_run"))
    ok = ok and (value["verdict"] != "PASS" or bool(rows))
    ok = ok and len(json.dumps(value, separators=(",", ":")).encode()) <= 8192
    if not ok:
        raise ValueError("apps_discovery")


def validate_windows_open_rows(value):
    """The windows_open_rows stage's record (vast_payload.windows_open_rows_rows): bounded, strictly read, not forwarded."""
    name = re.compile(r"[a-z][a-z0-9_]{0,47}")
    keys = {"profile", "expected", "ran", "passed", "breakages", "not_run_by_design", "not_run", "sha"}
    ok = type(value) is dict and set(value) == keys and value["profile"] == "open_source"
    ok = ok and all(type(value[k]) is int and 0 <= value[k] <= 64 for k in ("expected", "ran", "passed"))
    ok = ok and value["passed"] <= value["ran"] <= value["expected"]
    ok = ok and type(value["sha"]) is str and re.fullmatch("[0-9a-f]{40}", value["sha"]) is not None
    for key in ("breakages", "not_run_by_design", "not_run"):
        ok = ok and type(value[key]) is list and len(value[key]) <= 16 and all(type(x) is str and name.fullmatch(x) for x in value[key])
    ok = ok and len(json.dumps(value, separators=(",", ":")).encode()) <= 4096
    if not ok:
        raise ValueError("windows_open_rows")


def validate_full(value):
    """The `full` record of a --full run (scripts/ci/standalone_full.record): the stages planned, the stages explicitly skipped, whether the run is complete."""
    name = re.compile(r"[a-z][a-z0-9_]{0,31}")
    ok = type(value) is dict and set(value) == {"manifest", "stages", "skipped", "complete", "by_design"} and type(value["manifest"]) is int and 1 <= value["manifest"] <= 99
    ok = ok and type(value["complete"]) is bool
    for key in ("stages", "skipped", "by_design"):
        ok = ok and type(value[key]) is list and len(value[key]) <= 24 and all(type(x) is str and name.fullmatch(x) for x in value[key])
    ok = ok and (not value["complete"] or not value["skipped"])
    if not ok:
        raise ValueError("full")


def validate_net_bytes(value):
    """The bytes the box's default interface moved while each stage ran (vast_payload.record_net). Read, validated and not forwarded:
    it only calibrates ci/vast-broker/bandwidth.json (scripts/ci/bandwidth_calibrate.py)."""
    ok = type(value) is dict and set(value) == {"interface", "stages"}
    ok = ok and type(value["interface"]) is str and re.fullmatch(r"[A-Za-z0-9_.:-]{1,32}", value["interface"]) is not None
    stages = value["stages"] if ok else None
    ok = ok and type(stages) is dict and len(stages) <= 24
    ok = ok and all(type(k) is str and re.fullmatch(r"[a-z][a-z0-9_]{0,31}", k) for k in stages)
    ok = ok and all(type(v) is dict and set(v) == {"rx", "tx"} and all(type(n) is int and 0 <= n <= 1 << 50 for n in v.values())
                    for v in stages.values())
    if not ok:
        raise ValueError("net_bytes")


def read_result_file(path):
    """Strictly parse local results, including optional bounded arm diagnostics."""
    with open(path, "rb") as source:
        raw = source.read(65537)
    try:
        if len(raw) > 65536:
            raise ValueError("size")
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        allowed = {
            "verdict",
            "suites",
            "hardware",
            "nonce",
            "sha",
            "runner_nonce",
            "diagnostics",
            "host_reference",
            "host_claims",
            "matrix_receipts",
            "instruction_sha256",
            "selection",
            "propimage_apps",
            "propimage_apps_b",
            "propimage_run",
            "matlab",
            "apps_discovery",
            "windows_open_rows",
            "rootless",
            "full",
            "install_flow",
            "kfml",
            "net_bytes",
        }
        if type(doc) is not dict or not {"verdict", "suites"} <= set(doc) <= allowed:
            raise ValueError("shape")
        # 2026-11-15 provenance of --instruction FILE and of --only/--skip (read, validated, not forwarded)
        if "instruction_sha256" in doc and not (
            type(doc["instruction_sha256"]) is str and re.fullmatch("[0-9a-f]{64}", doc["instruction_sha256"])
        ):
            raise ValueError("instruction hash")
        if "selection" in doc and not (
            type(doc["selection"]) is dict and set(doc["selection"]) == {"only", "skip"}
            and all(type(v) is list and len(v) <= 16 and all(type(x) is str and len(x) <= 32 for x in v)
                    for v in doc["selection"].values())
        ):
            raise ValueError("selection")
        if "propimage_apps" in doc:
            validate_propimage_apps(doc["propimage_apps"])
            if doc["verdict"] == "PASS" and doc["propimage_apps"]["verdict"] not in ("PASS", "NOT_RUN"):
                raise ValueError("propimage_apps verdict")
        if "propimage_apps_b" in doc:
            validate_propimage_apps_b(doc["propimage_apps_b"])
            if doc["verdict"] == "PASS" and doc["propimage_apps_b"]["verdict"] != "PASS":
                raise ValueError("propimage_apps_b verdict")
        if "propimage_run" in doc:
            validate_propimage_run(doc["propimage_run"])
            if doc["verdict"] == "PASS" and doc["propimage_run"]["verdict"] != "PASS":
                raise ValueError("propimage_run verdict")
        if "matlab" in doc:
            validate_matlab(doc["matlab"])
            if doc["verdict"] == "PASS" and doc["matlab"]["verdict"] != "PASS":
                raise ValueError("matlab verdict")
        if "install_flow" in doc:
            validate_install_flow(doc["install_flow"])
        if "rootless" in doc:
            validate_rootless(doc["rootless"])
        if "kfml" in doc:
            validate_kfml(doc["kfml"])
            if doc["verdict"] == "PASS" and doc["kfml"]["verdict"] == "FAIL":
                raise ValueError("kfml verdict")
        if "apps_discovery" in doc:
            validate_apps_discovery(doc["apps_discovery"])
            if doc["verdict"] == "PASS" and doc["apps_discovery"]["verdict"] != "PASS":
                raise ValueError("apps_discovery verdict")
        if "windows_open_rows" in doc:
            validate_windows_open_rows(doc["windows_open_rows"])
            if doc["verdict"] == "PASS" and doc["windows_open_rows"]["not_run"]:
                raise ValueError("windows_open_rows verdict")
        if "full" in doc:
            validate_full(doc["full"])
        if "net_bytes" in doc:
            validate_net_bytes(doc["net_bytes"])
        if doc["verdict"] not in ("PASS", "FAIL", "UNAVAILABLE", "PROVIDER_FAULT"):
            raise ValueError("verdict")
        if "matrix_receipts" in doc:
            validate_matrix_receipts(doc["matrix_receipts"])
            if doc["verdict"] == "PASS" and any(r["verdict"] != "PASS" for r in doc["matrix_receipts"]["rows"]):
                raise ValueError("matrix receipt verdict")
        if "host_reference" in doc and doc["host_reference"] not in (
            "GREEN",
            "NOT_GREEN",
            "MISSING",
        ):
            raise ValueError("host reference")
        rows = doc["suites"]
        if type(rows) is not list or not 1 <= len(rows) <= MAX_SUITE_ROWS:
            raise ValueError("suites")
        for row in rows:
            if type(row) is not dict or set(row) != {"name", "pass", "fail", "skip"}:
                raise ValueError("row")
            if not isinstance(row["name"], str) or not SUITE_NAME.fullmatch(row["name"]):
                raise ValueError("name")
            if not all(_count(row[k]) for k in ("pass", "fail", "skip")):
                raise ValueError("count")
        if len({row["name"] for row in rows}) != len(rows):
            raise ValueError("duplicate suite")
        if "diagnostics" in doc:
            validate_diagnostics(doc["diagnostics"])
        hardware = doc.get("hardware")
        if hardware is not None:
            ok = type(hardware) is dict and set(hardware) == set(UNKNOWN_HW)
            ok = ok and isinstance(hardware["gpu_name"], str)
            ok = ok and GPU_NAME.fullmatch(hardware["gpu_name"]) is not None
            ok = ok and type(hardware["compute_cap"]) is int
            ok = ok and 0 <= hardware["compute_cap"] <= 2000
            ok = ok and isinstance(hardware["driver_version"], str)
            ok = ok and DRIVER.fullmatch(hardware["driver_version"]) is not None
            if not ok:
                raise ValueError("hardware")
        return doc
    except (ValueError, UnicodeError) as error:
        raise ResultError(str(error)) from None


def _ensure_fail(rows, name):
    for row in rows:
        if row["name"] == name:
            row["fail"] = max(row["fail"], 1)
            return
    rows.append({"name": name, "pass": 0, "fail": 1, "skip": 0})


def final_result(env, rc, timed_out, reason, path):
    """Build the structured result. Exit status and log text never supply a PASS."""
    rows, hardware, verdict = [], dict(UNKNOWN_HW), "FAIL"
    reference = {}
    claims = {}
    matrix_receipts = None
    if reason in REASONS:
        _ensure_fail(rows, reason)
    else:
        try:
            doc = read_result_file(path)
            bound = {"nonce": env["KF_NONCE"], "sha": env["KF_SHA"]}
            bound["runner_nonce"] = env["KF_RUNNER_NONCE"]
            if any(key in doc and doc[key] != value for key, value in bound.items()):
                raise ResultError("binding")
            verdict, rows = doc["verdict"], [dict(row) for row in doc["suites"]]
            hardware = dict(doc.get("hardware") or UNKNOWN_HW)
            if "host_reference" in doc:
                reference["host_reference"] = doc["host_reference"]
            if "host_claims" in doc:
                claims = {k: v for k, v in clean_claims(doc["host_claims"]).items() if v is not None}
            matrix_receipts = doc.get("matrix_receipts")
        except FileNotFoundError:
            if not timed_out:
                _ensure_fail(rows, "result_missing")
        except ResultError:
            _ensure_fail(rows, "result_invalid")
    complete = bool(rows) and all(r["fail"] == 0 and r["skip"] == 0 and r["pass"] > 0 for r in rows)
    known = hardware["gpu_name"] != "unknown" and hardware["driver_version"] != "unknown"
    if timed_out:
        verdict = "FAIL"
        _ensure_fail(rows, "timeout")
    elif rc != 0 and verdict == "PASS":
        verdict = "FAIL"
        _ensure_fail(rows, "app_exit")
    elif verdict == "PASS" and not (complete and known and hardware["compute_cap"] >= 750):
        verdict = "FAIL"
        _ensure_fail(rows, "incomplete")
    if verdict != "PASS" and not any(row["fail"] > 0 for row in rows):
        _ensure_fail(rows, "unavailable" if verdict == "UNAVAILABLE" else "payload_fail")
    return {
        "nonce": env["KF_NONCE"],
        "sha": env["KF_SHA"],
        "runner_nonce": env["KF_RUNNER_NONCE"],
        "verdict": verdict,
        "suites": rows,
        "hardware": hardware,
        # Only to a Worker that asked for it (KF_HOST_CLAIMS=1): an older Worker refuses the key.
        **({"host_claims": claims} if claims and env.get("KF_HOST_CLAIMS") == "1" else {}),
        **({"matrix_receipts": matrix_receipts} if matrix_receipts is not None and env.get("KF_RELEASE_SUBRUNS") else {}),
        **reference,
    }


# --- transport ---------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


USER_AGENT = "kayfabe-vast-box/7"


class HttpsTransport:
    """HTTPS POST to one fixed URL; no proxies, no redirects; token only in that header."""

    def __init__(self, token, timeout=10.0, access=None):
        self.token = token
        ident, secret = (access or {}).get("KF_ACCESS_ID"), (access or {}).get("KF_ACCESS_SECRET")
        # The Cloudflare Access pair the Worker injected, sent only when both halves are set.
        self.access = (
            {"CF-Access-Client-Id": ident, "CF-Access-Client-Secret": secret}
            if ident and secret
            else {}
        )
        self.timeout = timeout
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        )

    def post(self, url, body):
        """Return (status, parsed JSON or None); status None means no HTTP answer."""
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + self.token,
            # Cloudflare answers Python's default urllib User-Agent with 403 error 1010 before
            # Access sees the request (measured on a real box, 2026-10-25).
            "User-Agent": USER_AGENT,
        }
        headers.update(self.access)
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                status, raw = response.status, response.read(65536)
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read(65536)
        except (urllib.error.URLError, OSError, ValueError):
            return None, None
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, None


# --- reporter ----------------------------------------------------------------------------


class Limits:
    def __init__(self, **kw):
        self.chunk = 8192  # bytes of log text per post
        self.flush = 3.0  # seconds before pending text is posted
        self.min_gap = 1.0  # seconds between request starts (Worker: 20 per 10 s)
        self.poll = 0.5
        self.retry_base, self.retry_cap, self.rate_backoff = 1.0, 30.0, 10.0
        self.final_budget = 300.0
        self.max_posts, self.max_bytes = 1500, 3_000_000
        self.max_requests, self.hard_requests = 1500, 1950
        self.line_cap = 4000
        self.buffer_cap = 1 << 20
        # When a cap binds, the END of the log is what survives (gate visibility, 2026-10-26): the
        # last tail_posts chunks are reserved for it, and so are tail_requests requests.
        self.tail_posts = 2
        self.tail_requests = 8
        self.__dict__.update(kw)


GAP_MARK = "[kf-report] %d bytes omitted\n"


class LineCapper:
    """Cap every line at `cap` bytes, marking truncation; state survives chunk boundaries."""

    def __init__(self, cap):
        self.cap, self.col, self.dropped = cap, 0, 0

    def feed(self, data):
        out = bytearray()
        pieces = data.split(b"\n")
        for index, piece in enumerate(pieces):
            room = self.cap - self.col
            if len(piece) <= room:
                out += piece
                self.col += len(piece)
            else:
                out += piece[: max(room, 0)]
                self.dropped += len(piece) - max(room, 0)
                self.col = self.cap
            if index < len(pieces) - 1:
                if self.dropped:
                    out += LINE_MARK % self.dropped
                out += b"\n"
                self.col, self.dropped = 0, 0
        return bytes(out)


class Reporter:
    def __init__(self, base, run, token, heartbeat, limits=None, transport=None, clock=None):
        self.url = "%s/report/%s" % (base, run)
        self.heartbeat = heartbeat
        self.limits = limits or Limits()
        self.transport = transport or HttpsTransport(token)
        self.clock = clock or time.monotonic
        self.sleep = time.sleep
        self.capper = LineCapper(self.limits.line_cap)
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.text, self.omitted = "", 0
        self.seq = self.posts = self.bytes = self.requests = self.attempts = 0
        self.pending = self.ack = self.last_req = None
        self.next_try, self.dead, self.fallback_used = 0.0, False, False
        self.progress_acked = False
        self.progress_refused = False
        self.gap = 0  # bytes dropped since the last post; announced at the head of the next one
        self.tail_mode = False  # a cap binds: only the newest tail_keep bytes are kept
        self.finishing = False
        self.last_ok = self.last_post = self.clock()

    def say(self, message):
        print("[kf-report] " + message, flush=True)

    def feed(self, data):
        self.text += self.decoder.decode(self.capper.feed(data))
        self._drop_oldest(self._tail_keep() if self.tail_mode else self.limits.buffer_cap)

    def _tail_keep(self):
        return self.limits.chunk * self.limits.tail_posts

    def _drop_oldest(self, keep):
        """Keep at most `keep` bytes of unsent text, the NEWEST ones; the gap is announced later."""
        if len(self.text) * 4 <= keep:
            return
        raw = self.text.encode()
        if len(raw) <= keep:
            return
        kept = raw[len(raw) - keep :].decode("utf-8", "ignore")
        dropped = len(raw) - len(kept.encode())
        self.text = kept
        self.omitted += dropped
        self.gap += dropped

    def _over(self, body_size, reserve):
        """Would this post break a cap? `reserve` keeps room for the end of the log."""
        limits = self.limits
        posts = min(limits.tail_posts, limits.max_posts // 2) if reserve else 0
        requests = min(limits.tail_requests, limits.max_requests // 4) if reserve else 0
        size = (
            min(limits.tail_posts * (limits.chunk + 256), limits.max_bytes // 4) if reserve else 0
        )
        return (
            self.posts + posts >= limits.max_posts
            or self.bytes + body_size + size > limits.max_bytes
            or self.requests + requests >= limits.max_requests
        )

    def _fit_tail(self):
        """At the end: the newest text that the remaining post, byte and request caps still allow."""
        limits = self.limits
        posts = max(0, min(limits.max_posts - self.posts, limits.max_requests - self.requests))
        room = max(0, limits.max_bytes - self.bytes)
        self._drop_oldest(min(posts * limits.chunk, room))
        while self.text:
            size = len(self.text.encode()) + len(GAP_MARK % (self.gap + 10**9))
            needed = -(-size // limits.chunk)
            if needed <= posts and len(json.dumps(self.text)) + 80 * needed <= room:
                return
            self._drop_oldest(max(0, len(self.text.encode()) * 7 // 8 - 1))

    def _message(self, kind, text=None, result=None):
        self.seq += 1
        payload = {"seq": self.seq, "kind": kind}
        if text is not None:
            payload["text"] = text
        if result is not None:
            payload["result"] = result
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode()
        self.pending = {"kind": kind, "body": body, "text": text, "result": result}
        self.attempts, self.next_try = 0, 0.0
        self.last_post = self.clock()

    def progress(self, text):
        self._message("progress", text)

    def _build_log(self, force):
        limits = self.limits
        if not self.text or not (force or len(self.text) >= limits.chunk or self._flush_due()):
            return
        if self.finishing:
            self._fit_tail()
            if not self.text:
                return
        prefix = GAP_MARK % self.gap if self.gap else ""
        room = limits.chunk - len(prefix)
        chunk = self.text[:room]
        if len(chunk.encode()) > room:
            chunk = chunk.encode()[:room].decode("utf-8", "ignore")
        body_size = len(json.dumps({"seq": self.seq + 1, "kind": "log", "text": prefix + chunk}))
        if self._over(body_size, reserve=not self.finishing):
            if self.finishing:
                self.omitted += len(self.text.encode())
                self.text = ""
            else:
                self.tail_mode = True
                self._drop_oldest(self._tail_keep())
            return
        self.text = self.text[len(chunk) :]
        self.posts += 1
        self._message("log", prefix + chunk)
        self.gap = 0
        self.bytes += len(self.pending["body"])

    def _flush_due(self):
        return self.clock() - self.last_post >= self.limits.flush

    def pump(self, force=False):
        """Send, retry or build at most one request; never blocks beyond one HTTP call."""
        if self.dead:
            self.pending = None
            return
        if self.pending is None:
            self._build_log(force)
        if self.pending is None and self.clock() - self.last_ok >= self.heartbeat:
            self._message("log", "")
        if self.pending is not None:
            self._attempt()

    def _attempt(self):
        now, limits = self.clock(), self.limits
        if now < self.next_try:
            return
        if self.last_req is not None and now - self.last_req < limits.min_gap:
            return
        if self.requests >= limits.hard_requests:
            self.say("request budget exhausted; reporting stopped")
            self.dead, self.pending = True, None
            return
        self.last_req, self.requests = now, self.requests + 1
        status, doc = self.transport.post(self.url, self.pending["body"])
        message, state = self.pending, (doc or {}).get("state") if isinstance(doc, dict) else None
        if status == 200:
            self.pending, self.attempts, self.last_ok = None, 0, self.clock()
            if message["kind"] == "progress":
                self.progress_acked = True
            if message["kind"] == "result":
                self.ack = doc if isinstance(doc, dict) else {}
            return
        if status in (401, 403, 404):
            self.say("broker refused the report (HTTP %d); reporting stopped" % status)
            self.dead, self.pending = True, None
            return
        if status in (400, 413):
            if message["kind"] == "progress":
                self.progress_refused = True
            self.say("broker rejected a %s report (HTTP %d)" % (message["kind"], status))
            self.pending = None
            if message["kind"] == "result" and not self.fallback_used and self.fallback:
                self.fallback_used = True
                self._message("result", self.fallback_text, self.fallback)
            else:
                self.omitted += len((message["text"] or "").encode())
            return
        self.attempts += 1
        delay = min(limits.retry_cap, limits.retry_base * 2 ** min(self.attempts - 1, 10))
        if status == 429:
            delay = max(delay, limits.rate_backoff)
        elif status == 409 and state == "REPORT_SEQUENCE":
            self.say("sequence conflict; continuing with the next number")
            body = json.loads(message["body"])
            self.pending = None
            self._message(body["kind"], body.get("text"), body.get("result"))
            return
        self.next_try = now + delay

    fallback = None
    fallback_text = "Result was rejected; sending a conservative failure."

    def finish(self, result, note, fallback=None):
        """Drain the text, then deliver `result` (if any). Returns the broker's ack or None."""
        self.fallback = fallback
        self.finishing = True
        end = self.clock() + self.limits.final_budget
        built = result is None
        while not self.dead and self.clock() < end:
            if self.pending is None:
                self._build_log(True)
            if self.pending is None and not self.text:
                if built:
                    break
                text = note
                if self.omitted:
                    text += " Sender omitted %d raw bytes beyond its bounds." % self.omitted
                self._message("result", text, result)
                built = True
            if self.pending is not None:
                self._attempt()
            self.sleep(min(self.limits.poll, 0.05))
        if self.pending is not None or self.dead:
            return None
        return self.ack if result is not None else {}


# --- daemon ------------------------------------------------------------------------------


class LogTail:
    def __init__(self, path):
        self.path, self.offset = path, 0

    def read(self):
        try:
            with open(self.path, "rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                if size < self.offset:
                    self.offset = 0
                handle.seek(self.offset)
                data = handle.read(1 << 20)
        except OSError:
            return b""
        self.offset += len(data)
        return data


def read_done(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.read(512).split("\n")
    except OSError:
        return None
    fields = dict(line.split("=", 1) for line in lines if "=" in line)
    try:
        rc = int(fields["rc"])
    except (KeyError, ValueError):
        return None
    reason = fields.get("reason")
    return {"rc": rc, "timeout": fields.get("timeout") == "1", "reason": reason}


def fail_result(env, name):
    return {
        "nonce": env["KF_NONCE"],
        "sha": env["KF_SHA"],
        "runner_nonce": env["KF_RUNNER_NONCE"],
        "verdict": "FAIL",
        "suites": [{"name": name, "pass": 0, "fail": 1, "skip": 0}],
        "hardware": dict(UNKNOWN_HW),
    }


def make_limits(args):
    names = "poll flush min_gap retry_base retry_cap rate_backoff final_budget".split()
    names += "max_posts max_bytes line_cap".split()
    return Limits(**{n: getattr(args, n) for n in names if getattr(args, n) is not None})


def make_reporter(env, args):
    heartbeat = env.get("KF_HEARTBEAT_SECONDS", "")
    seconds = int(heartbeat) if heartbeat.isdigit() and int(heartbeat) > 0 else 600
    return Reporter(
        env["KF_BROKER_URL"],
        env["KF_RUN_ID"],
        env["KF_RUN_TOKEN"],
        seconds,
        make_limits(args),
        transport=HttpsTransport(env["KF_RUN_TOKEN"], access=env),
    )


def run_daemon(args, env):
    problems = validate_env(env)
    if problems:
        print("[kf-report] environment contract violated: " + "; ".join(problems))
        return 2
    reporter = make_reporter(env, args)
    tail, soft = LogTail(args.log), int(env["KF_SOFT_DEADLINE"])
    reporter.progress("Box ready; payload starting")
    ready_fd = getattr(args, "ready_fd", None)
    done = None
    while done is None:
        data = tail.read()
        if data:
            reporter.feed(data)
        done = read_done(args.done)
        if done is None and time.time() > soft + 180:
            reporter.say("payload overran the soft deadline; reporting a timeout")
            done = {"rc": 124, "timeout": True, "reason": None}
        if done is None:
            reporter.pump()
            if ready_fd is not None and (
                reporter.progress_acked or reporter.dead or reporter.progress_refused
            ):
                os.write(ready_fd, b"READY\n" if reporter.progress_acked else b"REFUSED\n")
                os.close(ready_fd)
                ready_fd = None
            time.sleep(reporter.limits.poll)
    for data in iter(tail.read, b""):
        reporter.feed(data)
    result = final_result(env, done["rc"], done["timeout"], done["reason"], args.result)
    fallback = fail_result(env, "result_rejected")
    ack = reporter.finish(result, "Suite complete.", fallback)
    if ack is None:
        reporter.say("result not delivered; the backup log is %s" % args.log)
        return 3
    grace = max(int(env.get("KF_GRACE_PASS") or 0), int(env["KF_GRACE_FAIL"]))
    seconds = ack.get("grace_remaining_seconds")
    left = (
        str(math.ceil(seconds / 60))
        if type(seconds) is int and 0 <= seconds <= grace
        else "unknown"
    )
    print(
        "Use kf-box-kill [reason] to end this box early; Worker reports %s minutes remaining "
        "(hard TTL included)." % left,
        flush=True,
    )
    return 0 if result["verdict"] == "PASS" and not reporter.fallback_used else 1


def load_provider_env(env, path="/etc/environment"):
    """Read missing contract fields from Vast VM data; never source shell code.

    Process values win. Provider account/instance credentials and all unrelated
    fields are ignored. The ordinary strict validator still decides acceptance.
    """
    result = dict(env)
    missing = {name for name, _, _ in SPEC if not result.get(name)}
    if not missing:
        return result
    try:
        with open(path, "rb") as source:
            raw = source.read(65537)
    except FileNotFoundError:
        return result
    if len(raw) > 65536:
        raise ValueError("provider environment too large")
    seen = set()
    for line in raw.decode("utf-8").splitlines():
        name, separator, value = line.partition("=")
        name = name.strip()
        if not separator or name not in missing:
            continue
        if name in seen:
            raise ValueError("duplicate provider contract field")
        seen.add(name)
        words = shlex.split(value, comments=False, posix=True)
        if len(words) > 1:
            raise ValueError("invalid provider contract field")
        result[name] = words[0] if words else ""
    return result


def run_check_env(args, env):
    try:
        env = load_provider_env(env, getattr(args, "provider_env", "/etc/environment"))
    except (OSError, ValueError, UnicodeError):
        sys.stderr.write("onstart: provider environment is invalid\n")
        return 2
    problems = validate_env(env)
    if not problems:
        if args.write:
            write_env_file(args.write, env)
        return 0
    text = "onstart: environment contract violated:\n" + "".join("  %s\n" % p for p in problems)
    sys.stderr.write(text)
    bad = {p.split(":")[0] for p in problems}
    if not bad & {"KF_BROKER_URL", "KF_RUN_ID", "KF_RUN_TOKEN"}:
        reporter = make_reporter(env, args)
        reporter.feed(text.encode())
        binding = {"KF_NONCE", "KF_SHA", "KF_RUNNER_NONCE"}
        result = None if bad & binding else fail_result(env, "env_contract")
        reporter.finish(result, "Environment contract violated.")
    return 2


def parser():
    top = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = top.add_subparsers(dest="command", required=True)
    for name in ("check-env", "daemon"):
        p = sub.add_parser(name)
        for option in ("poll", "flush", "min-gap", "retry-base", "retry-cap", "rate-backoff"):
            p.add_argument("--" + option, type=float)
        p.add_argument("--final-budget", type=float)
        for option in ("max-posts", "max-bytes", "line-cap"):
            p.add_argument("--" + option, type=int)
        if name == "check-env":
            p.add_argument("--write")
            p.add_argument("--provider-env", default="/etc/environment")
        else:
            p.add_argument("--log", required=True)
            p.add_argument("--done", required=True)
            p.add_argument("--result", default=RESULT_PATH)
            p.add_argument("--ready-fd", type=int)
    return top


def main(argv=None, env=None):
    args = parser().parse_args(argv)
    env = os.environ if env is None else env
    return (run_daemon if args.command == "daemon" else run_check_env)(args, env)


if __name__ == "__main__":
    sys.exit(main())
