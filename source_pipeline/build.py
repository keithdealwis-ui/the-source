"""Stage 4 — classify, decide eligibility, validate edges, select the launch corpus.

Pure: reads reconciled claims and the live snapshot, writes the dataset. The clock is
the snapshot's `as_of`, never the wall clock, so a rebuild is byte-identical.
"""
from __future__ import annotations

import re

from . import common, reasons
from .activity import Rules, evaluate, parse_ts
from .licence_detect import detect as detect_licence
from .normalise import choose_name_entry, load_catalogue, merge_renamed, product_group, reconcile

EXECUTORS = {"claude", "claude-heavy", "claude-code", "draper", "jarvis", "archie", "pipeline", ""}

# Fields of a project record, by where the value came from (criterion 14).
IMPORTED_NOTE = "copied from an upstream list at harvest; never refreshed; each value names its source"
LIVE_NOTE = "read from the repository host's API by The Source at live.fetched_at; refreshed on every run"
DERIVED_NOTE = "computed by The Source from live fields and config/policy.yaml"


GENERATED_EXCEPTIONS = "licence_exceptions.generated.yaml"
EDITION_CHECK_APPROVER = "edition-check"
GENERATED_SCHEMA = "the-source.licence-exceptions-generated/1"


def _generated_exception(e: dict) -> dict:
    """An entry written by the automated edition check (edition_check.py). Valid only with its provenance
    (the commit read, the files, when) and the disclosure every recommendation of it must carry."""
    ec = e.get("edition_check") or {}
    ok = (e.get("kind") == "edition_check" and str(e.get("approved_by")) == EDITION_CHECK_APPROVER
          and e.get("approval_ref") and e.get("disclosure") and e.get("core_spdx")
          and re.fullmatch(r"[0-9a-f]{40}", str(ec.get("commit") or "")) and ec.get("files") and ec.get("checked_at"))
    if not ok:
        raise ValueError(f"generated licence exception for {e.get('oss_id')} is not valid: it needs kind "
                         "edition_check, its disclosure, core SPDX and the check's commit, files and checked_at")
    return e


def load_exceptions() -> dict:
    """Hand-approved exceptions (config/licence_exceptions.yaml, a named human approver) and, when
    config/licence_lane.yaml edition_check.generated_exceptions_feed_the_build is true, those the automated edition
    check generated for open-core projects (config/licence_exceptions.generated.yaml). A hand-approved entry wins
    when both name a project. Generated entries are validated either way (_generated_exception)."""
    out = {}
    gen = common.CONFIG / GENERATED_EXCEPTIONS
    lane = common.load_yaml(common.CONFIG / "licence_lane.yaml") or {}
    feeds = (lane.get("edition_check") or {}).get("generated_exceptions_feed_the_build") is True
    gdoc = (common.load_yaml(gen) or {}) if gen.is_file() else {}
    # Only a file that says what it is counts; anything else admits nothing (fail closed).
    for e in (gdoc.get("exceptions") or []) if gdoc.get("schema") == GENERATED_SCHEMA else []:
        _generated_exception(e)
        if feeds:
            out[e["oss_id"].lower()] = e
    doc = common.load_yaml(common.CONFIG / "licence_exceptions.yaml") or {}
    for e in doc.get("exceptions") or []:
        approver = str(e.get("approved_by") or "").strip().lower()
        if approver in EXECUTORS or approver == EDITION_CHECK_APPROVER or not e.get("approval_ref"):
            raise ValueError(
                f"licence exception for {e.get('oss_id')} is not valid: it needs a human "
                "approver and an approval_ref"
            )
        if e.get("class") is not None and (e["class"] not in ("open_core", "source_available")
                                           or len(str(e.get("disclosure") or "")) < 20):
            raise ValueError(f"licence exception for {e.get('oss_id')}: a class needs a disclosure (KEI-930)")
        out[e["oss_id"].lower()] = e
    return out


def corpus_open_core() -> dict:
    """oss_id -> licence of each data/corpus row the licence classification (KEI-919) calls open core."""
    path = common.DATA / "corpus" / "projects.jsonl"
    if not path.exists():
        return {}
    return {r["id"].lower(): r["licence"] for r in common.read_jsonl(path)
            if ((r.get("licence") or {}).get("classification") or {}).get("class") == "open_core"}


def carve_out(lic: dict) -> dict:
    """A host-recognised project whose licence notice carves parts out under other terms (a `LICENSING.md` that puts
    `ee/` under the Elastic licence, say). It stays recognised for its core, but is open core: every recommendation
    carries the disclosure, and every pair must pass the edition-rights check (approved 2026-10-17, Databend
    correction 3). Without an edition check's excluded scope the pair cannot be judged and is not served."""
    cl = lic.get("classification") or {}
    ec = lic.get("edition_check") or {}
    prov = cl.get("provenance") or {}
    return {"basis": "licence_classification", "core_spdx": cl.get("core_spdx"),
            "excluded": cl.get("excluded"), "core_build": ec.get("core_build") or cl.get("core_build"),
            "disclosure": ec.get("disclosure"), "excluded_scope": ec.get("excluded_scope") if ec else None,
            "classification": {"method": cl.get("method"), "commit": prov.get("commit"),
                               "checked_at": prov.get("checked_at")},
            "edition_check": ({"method": ec.get("method"), "commit": (ec.get("provenance") or {}).get("commit"),
                               "checked_at": (ec.get("provenance") or {}).get("checked_at"),
                               "result": ec.get("result"), "reason_code": ec.get("reason_code")} if ec else None)}


def _edition_rights(e: dict, project: dict, saas: dict, exceptions: dict, jobs: dict) -> dict | None:
    """Pair-level edition rights (the amendment's rule 3): None unless the project is open core, admitted by an
    edition-check exception or recognised with a carve-out (carve_out); then whether the product's job relies on
    the excluded parts (edition_check.pair_rights)."""
    from .edition_check import pair_rights

    lic = project["derived"].get("licence") or {}
    exc = exceptions.get(e["oss_id"])
    if exc and exc.get("kind") == "edition_check" and lic.get("exception"):
        scope = exc.get("excluded_scope")
    elif lic.get("recognised") and lic.get("open_core"):
        scope = lic["open_core"]["excluded_scope"]
    else:
        return None
    product = saas.get(e["saas_id"]) or {}
    return pair_rights(scope, jobs.get(product.get("category")))


def load_readings() -> dict:
    """config/licence_readings.yaml (KEI-930 D6): human-approved readings of licences the detector misread."""
    path = common.CONFIG / "licence_readings.yaml"
    doc = (common.load_yaml(path) or {}) if path.exists() else {}
    out = {}
    for r in doc.get("readings") or []:
        approver = str(r.get("approved_by") or "").strip().lower()
        if approver in EXECUTORS or approver == EDITION_CHECK_APPROVER or not r.get("approval_ref"):
            raise ValueError(f"licence reading for {r.get('oss_id')} needs a human approver and an approval_ref")
        out[r["oss_id"].lower()] = r
    return out


def exception_record(exc: dict | None) -> dict | None:
    """The exception as a project's licence verdict carries it; an edition-check one keeps its disclosure."""
    if not exc:
        return None
    out = {"approved_by": exc["approved_by"], "approval_ref": exc["approval_ref"]}
    if exc.get("disclosure") and exc.get("kind") != "edition_check":  # KEI-930: a hand exception's class and disclosure
        out.update(kind="keith_approved", **{"class": exc["class"]}, disclosure=exc["disclosure"],
                   **({"core_spdx": exc["core_spdx"]} if exc.get("core_spdx") else {}))
    if exc.get("kind") == "edition_check":
        ec = exc["edition_check"]
        out.update(kind="edition_check", core_spdx=exc["core_spdx"], disclosure=exc["disclosure"],
                   edition_check={k: ec[k] for k in ("method", "commit", "checked_at")})
    return out


def licence_verdict(live: dict, policy: dict, exceptions: dict, oss_id: str) -> dict:
    allowed = set(policy["licence"]["recognised_spdx"])
    spdx = live.get("licence_spdx")
    recognised = spdx in allowed
    detection = {"method": "host_api", "recognised": recognised}
    probe = live.get("licence_probe")
    if not recognised and probe is not None:
        second = detect_licence(probe.get("root") or [], probe.get("texts") or {})
        second.pop("per_file_text", None)
        if second["recognised"] and not set(second["spdx_components"]) <= allowed:
            second["recognised"] = False
            second["refusal_reasons"].append("matched_licence_not_in_recognised_list")
        detection = second
        if second["recognised"]:
            recognised = True
            spdx = second["spdx"]
    reading = load_readings().get(oss_id)
    if not recognised and reading is not None:  # KEI-930 D6: a reviewed reading of a misread OSI licence
        if reading["spdx"] not in allowed:
            raise ValueError(f"licence reading for {oss_id}: {reading['spdx']} is not a recognised licence")
        recognised, spdx = True, reading["spdx"]
        detection = {"method": "reviewed_reading", "recognised": True, "evidence": reading["evidence"],
                     "approved_by": reading["approved_by"], "approval_ref": reading["approval_ref"]}
    exc = exceptions.get(oss_id)
    return {
        "spdx": spdx,
        "spdx_reported_by_host": live.get("licence_spdx"),
        "name_as_reported": live.get("licence_name"),
        "detection": detection,
        "recognised": recognised,
        "exception": exception_record(exc),
        "usable": bool(recognised or exc),
    }


def licence_issue(live: dict, licence: dict, imported: dict, policy: dict, lane: dict) -> dict | None:
    """Describe what is wrong with a project's licence, for the licence-exception lane.

    Returns None when the licence is recognised. Otherwise a record that states the
    category, the exact reason, what was detected, what upstream lists claimed, and the
    evidence, so the issue cannot be missed or mistaken for a recommendation.
    """
    if licence["recognised"]:
        return None
    allowed = set(policy["licence"]["recognised_spdx"])
    det = licence["detection"]
    probe = live.get("licence_probe")
    per_file = det.get("per_file") or {}
    markers = sorted({m for r in per_file.values() for m in r.get("restriction_markers") or []})
    enterprise_dirs = det.get("enterprise_directories") or []
    files = det.get("licence_files") or []
    host_spdx = live.get("licence_spdx")
    claims = sorted({c["value"] for c in imported["declared_licences"]})
    claimed_open = sorted(c for c in claims if c in allowed)
    sa = [m for m in markers if m in lane["source_available_markers"]]
    oc = [m for m in markers if m in lane["open_core_markers"]]
    matched = sorted({r["spdx"] for r in per_file.values() if r.get("spdx") and r.get("coverage", 0) >= 0.9})

    if probe is None or probe.get("error"):
        category = "undetermined"
        reason = "the repository's licence files could not be read" + (
            f" ({probe['error']})" if probe and probe.get("error") else " on this host")
    elif not files and host_spdx in (None, "NOASSERTION"):
        category = "missing"
        reason = "no licence file at the repository root and the host reports no licence"
    elif sa:
        category = "source_available"
        reason = "licence text contains source-available or use-restricted terms: " + ", ".join(sa)
    elif enterprise_dirs or oc:
        category = "open_core"
        parts = []
        if enterprise_dirs:
            parts.append("enterprise directory at the repository root: " + ", ".join(enterprise_dirs))
        if oc:
            parts.append("licence text scopes or splits the licence: " + ", ".join(oc))
        reason = "; ".join(parts)
    elif markers:
        category = "restricted"
        reason = "licence text adds or removes terms: " + ", ".join(markers)
    elif host_spdx not in (None, "NOASSERTION"):
        category = "non_osi"
        reason = f"the host identifies the licence as {host_spdx}, which is not on the recognised open-source list"
    elif claimed_open:
        category = "conflicting"
        reason = ("upstream lists declare " + ", ".join(claimed_open)
                  + "; the repository's licence files do not match that licence as a plain standard text")
    else:
        category = "unrecognised"
        reason = "licence text is present and matches no reference licence closely enough"
    exc = licence["exception"]
    return {
        "category": category,
        "category_meaning": lane["categories"][category],
        "reason": reason,
        "detected": {
            "host_spdx": host_spdx,
            "host_licence_name": live.get("licence_name"),
            "licence_files": files,
            "closest_standard_licences": matched,
            "enterprise_directories": enterprise_dirs,
            "restriction_markers": markers,
        },
        "upstream_claims": [dict(c) for c in imported["declared_licences"]],
        "upstream_claims_disagree_with_repository": bool(claimed_open),
        "evidence": {
            "basis": "licence files read from the repository host at live.fetched_at",
            "fetched_at": live.get("fetched_at"),
            "per_file": {
                name: {k: r.get(k) for k in ("spdx", "coverage", "leftover_chars", "restriction_markers", "matched", "reason")
                       if k in r}
                for name, r in sorted(per_file.items())
            },
        },
        "review_status": "exception_approved" if exc else "flagged_retained_not_reviewed_individually",
        "retained_under": lane["retained_under"],
        "named_exception": exc,
        "reuse_rights_established": False,
    }


def identity_changed(oss_id: str, project: dict) -> bool:
    """True if a repository was renamed into something its listings never described.

    Lists point at a repository by URL. If that URL now redirects to a repository whose
    name and owner share nothing with any name it was listed under, the project at the
    other end may no longer be the product the list described.
    """
    from .normalise import name_key

    harvested = [h for h in project["harvested_as"] if h != oss_id]
    if not harvested:
        return False
    confirmed = (common.load_yaml(common.CONFIG / "repo_overrides.yaml") or {}).get("confirmed_renames") or {}
    if oss_id in {k.lower() for k in confirmed}:
        return False
    owner, repo = (name_key(x) for x in oss_id.split("/")[1:3])
    known = {name_key(n["value"]) for n in project["imported"]["names"]}
    known |= {name_key(h.split("/")[-1]) for h in harvested}
    known = {k for k in known if len(k) >= 3}
    for mine in (repo, owner):
        if len(mine) >= 3 and any(mine in k or k in mine for k in known):
            return False
    return True


def eligibility(live: dict, maintenance: dict | None, licence: dict | None, drifted: bool = False) -> dict:
    """Decide whether a project may be recommended. Stars are not consulted."""
    reasons = []
    if not live.get("found"):
        err = live.get("error") or "unknown"
        if err == "unsupported_host":
            reasons.append("host_not_independently_verifiable")
        elif err == "not_found":
            reasons.append("repository_not_found")
        else:
            reasons.append("live_verification_failed")
        return {"recommended": False, "exclusion_reasons": reasons}
    if live.get("archived"):
        reasons.append("archived")
    if live.get("disabled"):
        reasons.append("disabled")
    if live.get("empty"):
        reasons.append("empty_repository")
    if not licence["usable"]:
        reasons.append("no_recognised_open_source_licence")
    if maintenance["status"] == "stale":
        reasons.append("stale_no_meaningful_activity_12_months")
    if drifted:
        reasons.append("repository_identity_changed_since_listed")
    return {"recommended": not reasons, "exclusion_reasons": reasons}


def _tally(values) -> dict:
    out: dict = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return out


def lane_of(verdict: dict) -> str:
    """recommendable | licence_exception | rejected.

    The licence-exception lane holds projects whose ONLY shortcoming is the licence.
    A project that is also archived, stale, missing or repurposed is rejected.
    """
    if verdict["recommended"]:
        return "recommendable"
    if verdict["exclusion_reasons"] == ["no_recognised_open_source_licence"]:
        return "licence_exception"
    return "rejected"


def live_view(live: dict) -> dict:
    """The live block published on a project record (observations summarised)."""
    keep = (
        "provider", "fetched_at", "found", "error", "canonical_name", "host_repo_id", "archived",
        "disabled", "empty", "is_fork", "is_mirror", "licence_spdx", "licence_name", "stars",
        "forks", "pushed_at", "created_at", "default_branch",
    )
    out = {k: live.get(k) for k in keep if k in live}
    obs = live.get("observations") or {}
    out["observed"] = {
        "commits_in_12m_window": obs.get("commits_in_window"),
        "commits_inspected": len(obs.get("commits") or []),
        "merged_prs_inspected": len(obs.get("merged_prs") or []),
        "releases_seen": len(obs.get("releases") or []),
        "tags_seen": len(obs.get("tags") or []),
        "issues_closed_12m": obs.get("issues_closed_12m"),
    }
    return out


def served_baseline(policy: dict) -> set | None:
    """The relationships the read layer serves now (data/canonical/relationships.jsonl), which a rebuild must keep
    when policy launch.preserve_served is true. None when the rule is off or there is no canonical layer yet."""
    if not policy["launch"].get("preserve_served"):
        return None
    path = common.DATA / "canonical" / "relationships.jsonl"
    if not path.exists():
        return None
    # A relationship served by launch.catalogue_serving (KEI-930) is re-derived from its evidence on every build;
    # it is not pinned into the ranked selection, or it would be counted against launch.edges_max.
    prev = common.DATASET / "relationships.jsonl"
    via_catalogue = {(e["saas_id"], e["oss_id"]) for e in common.read_jsonl(prev)
                     if (e.get("launch_position") or {}).get("via") == "catalogue_serving"} if prev.exists() else set()
    return {(r["saas_id"], r["oss_id"]) for r in common.read_jsonl(path)} - via_catalogue


def select_launch(saas: dict, edges: list[dict], projects: dict, policy: dict, served: set | None = None) -> dict:
    """The launch corpus: SaaS products by evidence rank to the floor, extended to oss_minimum, a per-product cap
    that keeps the corpus under edges_max (KEI-805; dr-KEI-805-507e4f70).

    With `served` (launch.preserve_served, the amendment of 2026-10-17): every product and relationship the read
    layer already serves stays in, unless the relationship itself is no longer validated; newly eligible projects
    add coverage, they never displace it. The cap applies only to additions, so oss_minimum stays a minimum and
    never a reason to drop a served product."""
    launch = policy["launch"]
    valid = [e for e in edges if e["validation"]["status"] == "validated"]
    served = served or set()
    per_saas: dict[str, list] = {}
    for e in valid:
        per_saas.setdefault(e["saas_id"], []).append(e)

    def saas_rank(sid):
        return (-len(saas[sid]["source_ids"]), -len(per_saas[sid]), saas[sid]["name"].lower())

    ranked = sorted(per_saas, key=saas_rank)
    floor = int(launch["saas_target"])

    def edge_rank(e):
        last = projects[e["oss_id"]]["derived"]["maintenance"]["last_meaningful_activity_at"]
        # more independent sources first, then most recent meaningful activity, then id
        return (-e["source_count"], -parse_ts(last).timestamp(), e["oss_id"])

    def distinct_products(sid):
        """One repository per product per SaaS: later repositories of the same product are skipped. A served
        relationship comes first, so it is never the one skipped."""
        seen, out = set(), []
        for e in sorted(per_saas[sid], key=lambda e: ((e["saas_id"], e["oss_id"]) not in served, edge_rank(e))):
            group = projects[e["oss_id"]]["product_group"]
            if group in seen:
                continue
            seen.add(group)
            out.append(e)
        return sorted(out, key=edge_rank)

    for sid in ranked:
        per_saas[sid] = distinct_products(sid)

    pinned = {sid: sum(1 for e in per_saas[sid] if (e["saas_id"], e["oss_id"]) in served) for sid in ranked}

    def keep_n(sid, cap):
        return max(min(len(per_saas[sid]), cap), pinned.get(sid, 0))

    def kept(sid, cap):
        """The relationships kept for one product, in rank order: every served one, then the best of the rest."""
        room = keep_n(sid, cap) - pinned.get(sid, 0)
        out = []
        for e in per_saas[sid]:
            if (e["saas_id"], e["oss_id"]) in served:
                out.append(e)
            elif room > 0:
                out.append(e)
                room -= 1
        return out

    def measure(chosen):
        cap = launch.get("max_edges_per_saas")
        if cap is None:
            cap = max((len(per_saas[s]) for s in chosen), default=0)
            while cap > 1 and sum(keep_n(s, cap) for s in chosen) > int(launch["edges_max"]):
                cap -= 1
        rows = [e for s in chosen for e in kept(s, cap)]
        products = {projects[e["oss_id"]]["product_group"] for e in rows}
        return cap, len(rows), len(products)

    served_saas = {sid for sid, n in pinned.items() if n}
    chosen = [sid for sid in ranked if sid in set(ranked[:floor]) | served_saas]
    extended_by = 0
    if launch.get("saas_target_is", "fixed") == "floor":
        # Continue down the SAME ranking, one product at a time, until the OSS minimum is
        # reached. Stop early rather than exceed edges_max or shrink the per-SaaS cap.
        base_cap = measure(chosen)[0]
        while len(chosen) < len(ranked) and measure(chosen)[2] < int(launch["oss_minimum"]):
            trial = chosen + [ranked[len(chosen)]]
            cap, n_edges, _ = measure(trial)
            if n_edges > int(launch["edges_max"]) or cap < base_cap:
                break
            chosen = trial
            extended_by += 1
    cap = measure(chosen)[0]
    extended_by = max(0, len(chosen) - min(floor, len(ranked)))  # beyond the floor, by extension or preservation
    picked = {}
    for rank, sid in enumerate(chosen, 1):
        for pos, e in enumerate(kept(sid, cap), 1):
            picked[e["edge_id"]] = {"saas_rank": rank, "position": pos}
    extra = {}
    if served:
        kept_pairs = {(e["saas_id"], e["oss_id"]) for s in chosen for e in kept(s, cap)}
        lost = sorted(served - kept_pairs)
        extra["preserve_served"] = {"served_before": len(served), "kept": len(served & kept_pairs),
                                    "not_kept": [{"saas_id": a, "oss_id": b, "reason": _lost_reason(a, b, edges)}
                                                 for a, b in lost]}
    return {**extra,
        "saas_ranked": chosen,
        "edge_picks": picked,
        "cap_per_saas": cap,
        "saas_floor": floor,
        "saas_added_beyond_floor": extended_by,
        "saas_target_is": launch.get("saas_target_is", "fixed"),
        "saas_with_validated_edges": len(ranked),
    }


def catalogue_served_before(policy: dict) -> set:
    """The relationships launch.catalogue_serving served in the previous build (data/dataset/relationships.jsonl),
    which stay served (keep their slot, not necessarily their position) when launch.preserve_served is true. Empty when the rule is off or there is none."""
    prev = common.DATASET / "relationships.jsonl"
    if not policy["launch"].get("preserve_served") or not prev.exists():
        return set()
    return {(e["saas_id"], e["oss_id"]) for e in common.read_jsonl(prev)
            if (e.get("launch_position") or {}).get("via") == "catalogue_serving"}


def catalogue_serve(sel: dict, edges: list[dict], projects: dict, policy: dict, before: set = frozenset()) -> None:
    """launch.catalogue_serving (KEI-930, a Keith policy gate): after the ranked launch selection, every product in
    the catalogue selection (data/catalogue/selection.json) is served with its fully evaluated recommendations, up
    to max_per_saas and at most edges_max relationships in all (a budget of its own: launch.edges_max still bounds
    the ranked selection), so its catalogue status can be what its evidence supports. Only validated, recommendable,
    exportable relationships whose newest Replacement Fit is a full evaluation that is publishable and credible are
    added; nothing already picked is displaced. Products new to the launch set continue the launch ranks. Off when
    the key is absent or not enabled: the dr-KEI-805-507e4f70 selection, unchanged. Recommendations come from the
    scores the build finds (data/scores/), so a pair fully evaluated after this build is served by the next one.
    With launch.preserve_served, a relationship served this way in `before` (the previous build) that still qualifies
    stays served: a newly evaluated, higher-scoring candidate takes only the room that is left. Being served before
    decides what is served, never the order: positions follow the gate, then the score, so a rebuild is idempotent.
    With catalogue_serving.gate_first (KEI-961, Keith gate-KEI-961-aa90748c), relationships that pass the
    recommendation gate (rec_gate, config/policy.yaml recommendation_gate) are placed before any that fail it, so a
    preserved slot held by a gate-failing relationship yields to an unserved gate-passing one. Preserved gate-passing
    relationships are still selected before new ones, so no recommended relationship is displaced."""
    cs = policy["launch"].get("catalogue_serving") or {}
    sel["catalogue_served"] = []
    if not cs.get("enabled"):
        return
    from . import canonical, catalogue

    from . import rec_gate

    selection = catalogue.load_selection()
    fit, _ = canonical._load_scores()
    cap, budget = int(cs["max_per_saas"]), int(cs["edges_max"])
    gate_first = bool(cs.get("gate_first"))
    gate = rec_gate.load(policy) if gate_first else None
    sel["catalogue_gate_first"] = gate_first
    picked = sel["edge_picks"]
    sel["catalogue_served_relationships"] = 0
    by_saas: dict[str, list] = {}
    for e in edges:
        f = fit.get((e["saas_id"], e["oss_id"]))
        live = projects[e["oss_id"]]["live"]
        if (e["validation"]["status"] == "validated" and not e["share_alike_only"] and f and f["publish"]
                and f["credible_alternative"] and f.get("scoring_path") in catalogue.FULL_PATHS
                and None not in (live.get("stars"), live.get("licence_spdx"), live.get("pushed_at"))):
            passes = (rec_gate.verdict(f, e.get("evidence_class"), e["corroborated"], gate)["recommended"]
                      if gate_first else True)
            by_saas.setdefault(e["saas_id"], []).append((f["score"], e, passes))
    rank = {sid: i for i, sid in enumerate(sel["saas_ranked"], 1)}
    for sid in (selection or {}).get("selected", []):
        if sid not in by_saas:
            continue
        have = [e for e in edges if e["saas_id"] == sid and e["edge_id"] in picked]
        groups = {projects[e["oss_id"]]["product_group"] for e in have}
        room = cap - sum(1 for _, e, _ in by_saas[sid] if e["edge_id"] in picked)
        chosen = []
        for score, e, passes in sorted(by_saas[sid], key=lambda x: (not x[2], (sid, x[1]["oss_id"]) not in before,
                                                                     -x[0], x[1]["oss_id"])):
            if room <= 0 or sel["catalogue_served_relationships"] >= budget:
                break
            g = projects[e["oss_id"]]["product_group"]
            if e["edge_id"] in picked or g in groups:
                continue
            if sid not in rank:
                rank[sid] = len(rank) + 1
                sel["saas_ranked"].append(sid)
                sel["catalogue_served"].append(sid)
            groups.add(g)
            chosen.append((score, e, passes))
            room -= 1
            sel["catalogue_served_relationships"] += 1
        # Being served before decides WHAT is served (KEI-940), never the order: positions follow the gate, then the
        # score. Keyed on `before`, a candidate new in one build moved up in the next, so the build was not idempotent
        # and a rebuild of the committed dataset never matched it (CI red from 2026-10-21).
        for score, e, passes in sorted(chosen, key=lambda x: (not x[2], -x[0], x[1]["oss_id"])):
            picked[e["edge_id"]] = {"saas_rank": rank[sid], "position": len(have) + 1, "via": "catalogue_serving"}
            have.append(e)


def _lost_reason(sid: str, oid: str, edges: list[dict]) -> str:
    e = next((e for e in edges if e["saas_id"] == sid and e["oss_id"] == oid), None)
    if e is None:
        return "no longer claimed by any source"
    if e["validation"]["status"] != "validated":
        return f"no longer validated: {', '.join(e['validation']['reasons'][:4])}"
    return "another repository of the same product is served for this product"


def evidence_class(source_ids: list[str], sources_cfg: dict) -> str:
    """What a relationship rests on: `listed` (an upstream list names the pair), `self_described` (the project's own
    repository says it is an alternative, the intake ledger) or `job_matched` (KEI-930: the project only says it
    does the category's job; a candidate the full evaluation must confirm). The strongest class present wins."""
    kinds = {s["source_id"]: s.get("kind") for s in sources_cfg["sources"]}
    found = {kinds.get(s) for s in source_ids}
    if found - {"intake", "job_match"}:
        return "listed"
    return "self_described" if "intake" in found else "job_matched"


def run() -> dict:
    policy = common.load_policy()
    sources_cfg = common.load_sources()
    rules = Rules(policy)
    exceptions = load_exceptions()
    carve = corpus_open_core()
    jobs = (common.load_yaml(common.CONFIG / "saas_jobs.yaml") or {}).get("categories") or {}
    lane_cfg = common.load_yaml(common.CONFIG / "licence_lane.yaml")
    snapshot = common.read_json(common.LIVE / "snapshot.json")
    from .enrich import policy_fingerprint

    if snapshot.get("maintenance_policy_sha256") != policy_fingerprint(policy):
        # Live verification stops inspecting a repository at the first change that
        # qualifies under the policy in force. Observations gathered under one policy
        # cannot be judged under another.
        raise RuntimeError(
            "the maintenance policy has changed since the live snapshot was taken; "
            "run `python -m source_pipeline verify` (or `run`) to observe again"
        )
    if snapshot.get("lookup_failures"):
        # A lookup that failed looks exactly like a repository with nothing to show.
        raise RuntimeError(
            f"{len(snapshot['lookup_failures'])} host lookups failed during live verification "
            f"(e.g. {snapshot['lookup_failures'][:3]}); the snapshot is not trusted. Run verify again."
        )
    as_of = parse_ts(snapshot["as_of"])
    claims = common.read_jsonl(common.STAGING / "claims.jsonl")
    harvest_stats = common.read_json(common.STAGING / "harvest_stats.json")

    rec = reconcile(claims, sources_cfg)
    missing = sorted(set(rec["oss"]) - set(snapshot["projects"]))
    if missing:
        raise RuntimeError(f"{len(missing)} candidate projects have no live observation, e.g. {missing[:3]}")

    canonical = {
        key: live["canonical_id"]
        for key, live in snapshot["projects"].items()
        if live.get("found") and live.get("canonical_id")
    }
    live_by_canonical = {}
    for key in sorted(snapshot["projects"]):
        live_by_canonical.setdefault(canonical.get(key, key), snapshot["projects"][key])
    merged = merge_renamed(rec, canonical)

    rejections = list(rec["rejections"])
    projects = {}
    for oss_id, project in merged["oss"].items():
        live = live_by_canonical[oss_id]
        maintenance = evaluate(live, rules, as_of) if live.get("found") else None
        licence = licence_verdict(live, policy, exceptions, oss_id) if live.get("found") else None
        verdict = eligibility(live, maintenance, licence, identity_changed(oss_id, project))
        if licence is not None:
            issue = licence_issue(live, licence, project["imported"], policy, lane_cfg)
            licence["status"] = (
                "exception_approved" if licence["exception"] and not licence["recognised"]
                else "recognised" if licence["recognised"] else "issue")
            licence["issue"] = issue
            if licence["recognised"] and oss_id.lower() in carve:
                licence["open_core"] = carve_out(carve[oss_id.lower()])
        host = oss_id.split("/", 1)[0]
        projects[oss_id] = {
            "schema_version": common.SCHEMA_VERSION,
            "oss_id": oss_id,
            "name": project["name"],
            "name_origin": {"block": "imported",
                            "source_id": choose_name_entry(oss_id, project["imported"]["names"])["source_id"]},
            "product_group": product_group(oss_id, project["name"]),
            "host": host,
            "repo_url": "https://" + (
                f"{host}/{live['canonical_name']}" if live.get("canonical_name") else oss_id
            ),
            "harvested_as": project["harvested_as"],
            "imported": project["imported"],
            "live": live_view(live),
            "derived": {
                "evaluated_as_of": snapshot["as_of"],
                "maintenance": maintenance,
                "licence": licence,
                "eligibility": verdict,
                "recommendation_eligible": verdict["recommended"],
                "lane": lane_of(verdict),
                "launch": False,
            },
            "provenance": project["provenance"],
        }
        if not verdict["recommended"]:
            rejections.append(
                {"stage": "eligibility", "reason": ";".join(verdict["exclusion_reasons"]),
                 "oss_id": oss_id, "as_of": snapshot["as_of"]}
            )

    allowed_sources = {
        s["source_id"] for s in sources_cfg["sources"] if s["decision"] in ("allow", "allow_with_conditions")
    }
    review = common.load_yaml(common.CONFIG / "edge_review.yaml")
    review_rejections = {(r["saas"], r["oss"].lower()): r["reason"] for r in review["rejected"]}
    # Job-matched pairs (KEI-930) have their own exhaustive desk review: the full evaluation's core gate cannot
    # discriminate them (they were selected on the very phrase it checks), so every pair is read and the ones
    # whose project is not a counterpart to the product are rejected here.
    jm_path = common.CONFIG / "job_match_review.yaml"
    jm_review = common.load_yaml(jm_path) if jm_path.exists() else {"rejected": [], "reviewed": [],
                                                                       "reviewed_by": None, "reviewed_at": None}
    jm_rejections = {(r["saas"], r["oss"].lower()): r["reason"] for r in jm_review["rejected"]}
    jm_reviewed = {(r["saas"], r["oss"].lower()) for r in jm_review.get("reviewed") or []} | set(jm_rejections)
    unknown = sorted(k for k in review_rejections
                     if k[0] not in rec["saas"] and k[0] not in load_catalogue()[0])
    if unknown:
        raise ValueError(f"edge_review.yaml names SaaS ids that do not exist: {unknown}")
    # Contradictory evidence (KEI-919 S1.5): held for human review, never silently decided.
    queue = reasons.review_queue(projects, merged["edges"], snapshot["as_of"])
    held = {q["claim"]["oss_id"] for q in queue if q["status"] == "open"}
    edges = []
    for e in merged["edges"]:
        project = projects[e["oss_id"]]
        job_only = e["source_ids"] == ["job_match"]
        refusal = (jm_rejections if job_only else review_rejections).get((e["saas_id"], e["oss_id"]))
        if job_only and refusal is None and (e["saas_id"], e["oss_id"]) not in jm_reviewed:
            refusal = "job match not yet desk-reviewed"
        if refusal:
            rejections.append({"stage": "plausibility_review", "reason": refusal, "oss_id": e["oss_id"],
                               "saas_id": e["saas_id"], "reviewed_by": (jm_review if job_only else review)["reviewed_by"],
                               "reviewed_at": (jm_review if job_only else review)["reviewed_at"]})
        rights = _edition_rights(e, project, rec["saas"], exceptions, jobs)
        checks = {
            "passed_plausibility_review": refusal is None,
            "saas_in_reviewed_catalogue": e["saas_id"] in rec["saas"],
            "provenance_present": bool(e["provenance"]),
            "all_sources_licence_allowed": all(p["source_id"] in allowed_sources for p in e["provenance"]),
            "oss_live_verified": bool(project["live"].get("found")),
            "oss_recommendable": project["derived"]["eligibility"]["recommended"],
            "evidence_not_contradicted": e["oss_id"] not in held,
        }
        if rights is not None:  # only on a pair whose project is open core (edition-check exception or carve-out)
            checks["edition_rights_cover_the_job"] = rights["status"] == "covered"
        ok = all(checks.values())
        failed = sorted(k for k, v in checks.items() if not v)
        # Flagged: nothing is wrong with the relationship except the project's licence (or its edition's reach).
        licence_only = [f for f in failed if f != "evidence_not_contradicted"]
        flagged = (licence_only == ["oss_recommendable"] and project["derived"]["lane"] == "licence_exception") or \
            (licence_only == ["edition_rights_cover_the_job"])
        edges.append(
            {
                "schema_version": common.SCHEMA_VERSION,
                "edge_id": f"{e['saas_id']}--{e['oss_id']}",
                "saas_id": e["saas_id"],
                "oss_id": e["oss_id"],
                "relation": e["relation"],
                "provenance": e["provenance"],
                "source_ids": e["source_ids"],
                "source_count": e["source_count"],
                "corroborated": len([s for s in e["source_ids"] if s != "job_match"]) >= 2,
                "evidence_class": evidence_class(e["source_ids"], sources_cfg),
                "share_alike_only": e["share_alike_only"],
                "lane": "recommendable" if ok else ("licence_exception" if flagged else "rejected"),
                "recommendation_eligible": ok,
                "validation": {
                    "status": "validated" if ok else ("flagged_licence_exception" if flagged else "rejected"),
                    "method": "provenance + reviewed catalogue + independent live repository verification + desk review of plausibility; not a test of fitness",
                    "checks": checks,
                    "reasons": sorted(k for k, v in checks.items() if not v)
                    + ([] if ok else project["derived"]["eligibility"]["exclusion_reasons"])
                    + ([f"review: {refusal}"] if refusal else [])
                    + ([f"held_for_review: licence--{e['oss_id']} (contradictory_evidence; see review_queue.jsonl)"]
                       if e["oss_id"] in held else [])
                    + ([f"edition_rights: {rights['status']}: {rights['reason']}"]
                       if rights is not None and rights["status"] != "covered" else []),
                    "plausibility_review": {"reviewed_by": (jm_review if job_only else review)["reviewed_by"],
                                            "reviewed_at": (jm_review if job_only else review)["reviewed_at"],
                                            "outcome": ("rejected" if refusal else
                                                        "left standing" if ok else "not reviewed")},
                    "validated_as_of": snapshot["as_of"],
                },
                "launch": False,
            }
        )

    sel = select_launch(rec["saas"], edges, projects, policy, served_baseline(policy))
    catalogue_serve(sel, edges, projects, policy, catalogue_served_before(policy))
    launch_oss = set()
    for e in edges:
        pick = sel["edge_picks"].get(e["edge_id"])
        if pick:
            e["launch"] = True
            e["launch_position"] = pick
            launch_oss.add(e["oss_id"])
    for oss_id in launch_oss:
        projects[oss_id]["derived"]["launch"] = True

    validated_per_saas: dict[str, int] = {}
    for e in edges:
        if e["validation"]["status"] == "validated":
            validated_per_saas[e["saas_id"]] = validated_per_saas.get(e["saas_id"], 0) + 1
    raw_spellings: dict[str, set] = {}
    for e in edges:
        for p in e["provenance"]:
            raw_spellings.setdefault(e["saas_id"], set()).add(p["claimed_saas_name"])
    saas_rows = []
    for sid, product in rec["saas"].items():
        rank = sel["saas_ranked"].index(sid) + 1 if sid in sel["saas_ranked"] else None
        saas_rows.append(
            {
                "schema_version": common.SCHEMA_VERSION,
                "saas_id": sid,
                "name": product["name"],
                "domain": product["domain"],
                "category": product["category"],
                "aliases": product["aliases"],
                "record_origin": "reviewed_catalogue",
                "imported": {
                    "named_by_sources": product["source_ids"],
                    "spellings_seen": sorted(raw_spellings.get(sid, [])),
                },
                "derived": {
                    "source_count": len(product["source_ids"]),
                    "validated_alternatives": validated_per_saas.get(sid, 0),
                    "launch": rank is not None,
                    "launch_rank": rank,
                },
            }
        )

    source_rows = []
    for s in sorted(sources_cfg["sources"], key=lambda s: s["priority"]):
        row = {k: v for k, v in s.items() if k not in ("parser", "parse_path")}
        row["schema_version"] = common.SCHEMA_VERSION
        row["reviewed_at"] = sources_cfg["reviewed_at"]
        row["reviewed_by"] = sources_cfg["reviewed_by"]
        row["harvest"] = harvest_stats.get(s["source_id"], {})
        if s.get("kind") in ("intake", "job_match"):
            # The ledger as harvested, not as it is now: an admission changes the dataset
            # only when a cycle harvests it (KEI-807).
            row["pinned_commit"] = row["harvest"].get("pinned_commit", row["pinned_commit"])
        source_rows.append(row)

    edges.sort(key=lambda e: e["edge_id"])
    project_rows = [projects[k] for k in sorted(projects)]
    rejections.sort(key=lambda r: (r["stage"], r["reason"], r.get("oss_id") or r.get("repo_url") or "", r.get("saas_id", ""),
                                   r.get("source_id", ""), r.get("locator", ""), r.get("saas_name", "")))

    common.write_json(common.DATASET / "sources.json", source_rows)
    common.write_jsonl(common.DATASET / "saas_products.jsonl", saas_rows)
    common.write_jsonl(common.DATASET / "oss_projects.jsonl", project_rows)
    common.write_jsonl(common.DATASET / "relationships.jsonl", edges)
    reasons.code_all(rejections)
    common.write_jsonl(common.DATASET / "rejections.jsonl", rejections)
    common.write_jsonl(common.DATASET / "review_queue.jsonl", queue)

    lane_rows = [p for p in project_rows if p["derived"]["lane"] == "licence_exception"]
    candidates = [
        {
            "oss_id": p["oss_id"], "name": p["name"], "repo_url": p["repo_url"],
            "recommendation_eligible": False,
            "issue_category": p["derived"]["licence"]["issue"]["category"],
            "reason": p["derived"]["licence"]["issue"]["reason"],
            "detected": p["derived"]["licence"]["issue"]["detected"],
            "upstream_claims": p["imported"]["declared_licences"],
            "review_status": p["derived"]["licence"]["issue"]["review_status"],
            "maintenance": p["derived"]["maintenance"]["status"],
            "relationships_flagged": sum(1 for e in edges if e["oss_id"] == p["oss_id"]
                                         and e["lane"] == "licence_exception"),
        }
        for p in lane_rows
    ]
    candidates.sort(key=lambda c: (-c["relationships_flagged"], c["oss_id"]))
    common.write_json(common.REPORTS / "licence_exception_candidates.json", candidates)
    common.write_json(common.REPORTS / "uncatalogued_saas_names.json", rec["uncatalogued"])

    def count(rows, pred):
        return sum(1 for r in rows if pred(r))

    reason_counts: dict[str, int] = {}
    code_counts: dict[str, int] = {}
    for r in rejections:
        k = f"{r['stage']}:{r['reason']}"
        reason_counts[k] = reason_counts.get(k, 0) + 1
        code_counts[r["code"]] = code_counts.get(r["code"], 0) + 1
    status_counts: dict[str, int] = {}
    for p in project_rows:
        m = p["derived"]["maintenance"]
        k = m["status"] if m else "unverified"
        status_counts[k] = status_counts.get(k, 0) + 1

    launch_edges = [e for e in edges if e["launch"]]
    summary = {
        "schema_version": common.SCHEMA_VERSION,
        "as_of": snapshot["as_of"],
        "publication_status": (common.load_yaml(common.CONFIG / "publication.yaml") or {}).get("status", "internal_not_published"),
        "field_origin": {"imported": IMPORTED_NOTE, "live": LIVE_NOTE, "derived": DERIVED_NOTE},
        "harvest": {
            "entries_read": sum(s.get("entries", 0) for s in harvest_stats.values()),
            "relationship_claims_read": sum(s.get("relationship_claims", 0) for s in harvest_stats.values()),
            "by_source": harvest_stats,
        },
        "reconciled": {
            "oss_candidates_before_identity_merge": len(rec["oss"]),
            "oss_candidates": len(project_rows),
            "renamed_or_duplicate_repositories_merged": len(rec["oss"]) - len(project_rows),
            "saas_products_named": len(saas_rows),
            "relationship_candidates": len(edges),
        },
        "verified": {
            "oss_recommendable": count(project_rows, lambda p: p["derived"]["eligibility"]["recommended"]),
            "oss_rejected": count(project_rows, lambda p: not p["derived"]["eligibility"]["recommended"]),
            "maintenance_status": dict(sorted(status_counts.items())),
            "relationships_validated": count(edges, lambda e: e["validation"]["status"] == "validated"),
            "relationships_flagged_licence_exception": count(
                edges, lambda e: e["validation"]["status"] == "flagged_licence_exception"),
            "relationships_rejected": count(edges, lambda e: e["validation"]["status"] == "rejected"),
            "saas_with_validated_alternatives": sel["saas_with_validated_edges"],
        },
        # Reported apart from the recommendable corpus and from the launch set, so that
        # neither figure is inflated by the other.
        "licence_exception_lane": {
            "note": "retained and flagged; recommendation_eligible is false for every record; "
                    "none is in the launch set or in any export; retention establishes no reuse rights",
            "retained_under": lane_cfg["retained_under"],
            "oss_projects": len(lane_rows),
            "by_issue_category": dict(sorted(_tally(
                p["derived"]["licence"]["issue"]["category"] for p in lane_rows).items())),
            "relationships_flagged": count(edges, lambda e: e["lane"] == "licence_exception"),
            "saas_products_touched": len({e["saas_id"] for e in edges if e["lane"] == "licence_exception"}),
            "named_exceptions_approved": count(project_rows, lambda p: bool(
                p["derived"]["licence"] and p["derived"]["licence"]["exception"])),
            "oss_with_licence_issue_also_rejected_for_other_reasons": count(
                project_rows, lambda p: p["derived"]["lane"] == "rejected" and bool(
                    p["derived"]["licence"] and p["derived"]["licence"]["issue"])),
        },
        "lanes": {
            "oss_projects": dict(sorted(_tally(p["derived"]["lane"] for p in project_rows).items())),
            "relationships": dict(sorted(_tally(e["lane"] for e in edges).items())),
        },
        "launch": {
            "targets": {k: policy["launch"][k] for k in ("saas_target", "oss_minimum", "edges_min", "edges_max")},
            "saas_products": len(sel["saas_ranked"]),
            "oss_projects": len(launch_oss),
            "oss_distinct_products": len({projects[o]["product_group"] for o in launch_oss}),
            "relationships": len(launch_edges),
            "relationships_corroborated_by_2plus_sources": count(launch_edges, lambda e: e["corroborated"]),
            "relationships_share_alike_only": count(launch_edges, lambda e: e["share_alike_only"]),
            "cap_per_saas": sel["cap_per_saas"],
            "saas_target_is": sel["saas_target_is"],
            "saas_target_decision_ref": policy["launch"].get("saas_target_decision_ref"),
            "saas_added_beyond_floor": sel["saas_added_beyond_floor"],
            **({"catalogue_served": sorted(sel["catalogue_served"]),
                "catalogue_served_relationships": sel["catalogue_served_relationships"]}
               if sel.get("catalogue_served_relationships") else {}),
            "saas_named_by_a_single_source": count(
                saas_rows, lambda r: r["derived"]["launch"] and r["derived"]["source_count"] == 1),
        },
        "rejections": {"total": len(rejections), "by_reason": dict(sorted(reason_counts.items())),
                       "by_code": dict(sorted(code_counts.items()))},
        "review_queue": {"total": len(queue), "open": sum(q["status"] == "open" for q in queue),
                         "relationships_held": sum(1 for e in edges
                                                   if not e["validation"]["checks"]["evidence_not_contradicted"])},
    }
    t = summary["launch"]
    summary["launch"]["targets_met"] = {
        "saas_products": (t["saas_products"] >= policy["launch"]["saas_target"]
                          if sel["saas_target_is"] == "floor"
                          else t["saas_products"] == policy["launch"]["saas_target"]),
        "oss_projects": min(t["oss_projects"], t["oss_distinct_products"]) >= policy["launch"]["oss_minimum"],
        "relationships": policy["launch"]["edges_min"] <= t["relationships"] <= policy["launch"]["edges_max"],
    }
    common.write_json(common.DATASET / "summary.json", summary)

    # A validation report left by an earlier build describes a different dataset.
    stale = common.REPORTS / "validation_report.json"
    if stale.exists():
        stale.unlink()
    common.write_manifest(snapshot["as_of"])
    # launch.preserve_served compares this build with what was served before it: a transition, not a property of the
    # dataset, so a rebuild from the committed data could never reproduce it and CI's "committed data equals the
    # rebuild" failed on it. The cycle records it, with every relationship not kept and why, in the run record.
    if "preserve_served" in sel:
        return {**summary, "preserve_served": sel["preserve_served"]}
    return summary
