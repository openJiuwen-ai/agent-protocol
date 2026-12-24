"""RegistryService — multi-dataset business logic orchestrator.

Maintains an in-memory merged view per dataset. service.json is pure output.
All mutable state (_entries, _output_cache, _taxonomy_states) is protected by _lock.
"""

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from a2x_registry.common.auth_context import AuthContext
from a2x_registry.common.db import Backend
from a2x_registry.common.ids import now_iso

from .agent_card import build_description, fetch_agent_card
from .errors import NotFoundError, RegistryNotFoundError, ValidationError
from .table_repo import TableRepo
from .models import (
    AgentCard,
    DeregisterResponse,
    GenericServiceData,
    RegisterA2ARequest,
    RegisterGenericRequest,
    RegisterResponse,
    RegistryEntry,
    RegistryStatus,
    SkillData,
    SkillResponse,
    TaxonomyState,
    UpdateResponse,
)
from .store import RegistryStore, generate_service_id
from .validation import (
    DEFAULT_ALLOWED_VERSIONS,
    DEFAULT_FORMAT_CONFIG,
    SUPPORTED_SERVICE_TYPES,
    ValidationResult,
    normalize_format_config,
    validate_agent_card,
    validate_service,
)

# Embedding-model literals live in the vector domain but are exposed via a
# zero-heavy-dep submodule so the lite install path can import them safely.
from a2x_registry.vector.utils.embedding_constants import (
    DEFAULT_EMBEDDING_MODEL,
    EMBEDDING_MODELS,
)

logger = logging.getLogger(__name__)

USER_CONFIG_FILE = "user_config.json"
API_CONFIG_FILE  = "api_config.json"

# Concurrency of the outbound agent-card fetch fan-out. Bounded by what the
# remote endpoints tolerate rather than by local CPU.
_DEFAULT_AGENT_CARD_WORKERS = 10
try:
    _AGENT_CARD_WORKERS = int(
        os.environ.get("A2X_REGISTRY_AGENT_CARD_WORKERS", "") or _DEFAULT_AGENT_CARD_WORKERS
    )
except ValueError:
    logger.warning(
        "ignoring invalid A2X_REGISTRY_AGENT_CARD_WORKERS (using %s)", _DEFAULT_AGENT_CARD_WORKERS
    )
    _AGENT_CARD_WORKERS = _DEFAULT_AGENT_CARD_WORKERS
# ---------------------------------------------------------------------------
# Dataset name validation
#
# Dataset names become directory names directly under ``database_dir``. Any
# name that can escape that root (``.``, ``..``, path separators, NUL, drive
# letters) must be rejected *before* it reaches the filesystem — otherwise a
# caller-supplied ``..`` turns (for example) ``delete_dataset`` into
# ``shutil.rmtree(<database_dir>/..)`` and wipes the whole registry home
# directory. Names are deliberately validated with a deny-list rather than a
# strict allow-list so existing datasets (including non-ASCII names) keep
# working.
#
# Two tiers on purpose:
#   * ``reject_unsafe_path_segment`` — platform independent minimum, applied
#     wherever a path is built. Guarantees a single plain segment.
#   * ``validate_dataset_name`` — strict policy, applied to *caller supplied*
#     names only (create / delete / upload). Platform specific rules are
#     Windows-only because those names alias other directories only there; on
#     POSIX they are legal and may already exist on disk, and rejecting them
#     would make historical datasets impossible to delete.
# Containment of the *resolved* path is enforced in
# ``RegistryService.dataset_dir`` (a single safe segment can still be a
# symlink pointing outside the root).
# ---------------------------------------------------------------------------
_MAX_DATASET_NAME_LEN = 200
_WINDOWS_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *{f"com{i}" for i in range(1, 10)},
    *{f"lpt{i}" for i in range(1, 10)},
}
# Characters that turn a name into a multi-segment path (or a device path) on
# every platform.
_UNSAFE_SEGMENT_CHARS = ("/", "\\", "\x00")


def reject_unsafe_path_segment(name: str) -> str:
    """Return ``name`` if it is exactly one plain path segment, else raise ValueError."""
    if not isinstance(name, str) or not name:
        raise ValueError("dataset name must be a non-empty string")
    if name in (".", ".."):
        raise ValueError(f"invalid dataset name: {name!r}")
    for ch in _UNSAFE_SEGMENT_CHARS:
        if ch in name:
            raise ValueError(f"invalid dataset name: path separator or NUL in {name!r}")
    return name


def validate_dataset_name(name: str, *, enforce_max_length: bool = True) -> str:
    """Return ``name`` if it is a safe dataset directory name, else raise ValueError.

    Strict, caller-facing policy. Rules whose only effect is aliasing an
    existing directory (reserved device names, drive letters, trailing
    dots/spaces, leading/trailing whitespace) are enforced on Windows only.

    ``enforce_max_length=False`` is for *deleting* an existing dataset: the
    length cap is an input policy for creation, and a dataset created by an
    older build (POSIX allows names far longer than
    ``_MAX_DATASET_NAME_LEN``) must stay deletable. Path safety and
    containment are still enforced by ``dataset_dir``.
    """
    reject_unsafe_path_segment(name)
    if enforce_max_length and len(name) > _MAX_DATASET_NAME_LEN:
        raise ValueError(f"invalid dataset name: too long ({len(name)} > {_MAX_DATASET_NAME_LEN})")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError(f"invalid dataset name: control character in {name!r}")
    if os.name == "nt":
        if name.strip() != name:
            raise ValueError(f"invalid dataset name: leading/trailing whitespace: {name!r}")
        if ":" in name:
            raise ValueError(f"invalid dataset name: ':' is not allowed in {name!r}")
        if name != name.rstrip(" ."):
            raise ValueError(
                f"invalid dataset name: trailing dot/space aliases another directory: {name!r}"
            )
        if name.split(".")[0].lower() in _WINDOWS_RESERVED_NAMES:
            raise ValueError(f"invalid dataset name: {name!r} is a reserved device name")
    return name


BUILD_CONFIG_FILE = "build_config.json"
TAXONOMY_FILE    = "taxonomy.json"
CLASS_FILE       = "class.json"

DEFAULT_RESERVATION_TTL = 30  # seconds


@dataclass
class _Lease:
    """In-memory reservation lease — SQS visibility-timeout style.

    Volatile by design: not persisted, cleared on restart (correct: leases
    are short — surviving restart isn't useful). Uses time.monotonic() so
    NTP jumps can't break TTL.
    """
    holder_id: str
    acquired_at: float   # time.monotonic()
    expires_at: float    # time.monotonic() + ttl_seconds


class RegistryService:
    """Multi-dataset registry service.

    Thread-safety: a single _lock protects all mutable state
    (_entries, _output_cache, _taxonomy_states). File I/O is delegated to
    RegistryStore which has its own lock for api_config writes.
    """

    def __init__(
        self,
        database_dir: Path,
        allowed_a2a_versions: Optional[Set[str]] = None,
    ):
        self._database_dir = database_dir
        # Cached resolved root used by dataset_dir() containment checks.
        self._resolved_database_dir: Optional[Path] = None
        # Legacy knob kept for callers that still pass an a2a allow-list. When
        # set, it overrides the per-dataset register_config.json for a2a.
        self._allowed_a2a_versions = allowed_a2a_versions
        self._stores: Dict[str, RegistryStore] = {}
        # Protected by _lock:
        self._entries: Dict[str, Dict[str, RegistryEntry]] = {}
        self._output_cache: Dict[str, List[dict]] = {}
        self._taxonomy_states: Dict[str, TaxonomyState] = {}
        # dataset -> {type: min_version}; populated lazily from register_config.json
        self._format_configs: Dict[str, Dict[str, str]] = {}
        # dataset -> bool; populated lazily from auth_config.json.
        # File-missing default is False so pre-auth datasets stay anonymous.
        self._auth_required_cache: Dict[str, bool] = {}
        # dataset -> dict; populated lazily from lease_config.json. Default
        # is {"enabled": False, ...} so pre-heartbeat datasets stay permanent.
        # See docs/heartbeat_design.md.
        self._lease_config_cache: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        # dataset -> mutex serialising skill *upload* against *deregister*
        # (see _skill_lifecycle_lock). Kept out of _lock on purpose: these
        # operations span disk I/O and must not block unrelated registry work.
        self._skill_locks: Dict[str, threading.Lock] = {}
        # Reservation leases — protected by _lock, lazy-swept on access.
        # No background daemon, no disk persistence. Restart clears them.
        self._leases: Dict[Tuple[str, str], _Lease] = {}
        # Optional callback: called with dataset name whenever service.json content changes.
        # Used by SearchService to keep the vector index in sync.
        self._on_service_changed = None
        # Heartbeat: optional callback (dataset, service_id) -> bool that the
        # heartbeat module installs at startup. Default no-op so the registry
        # behaves identically to pre-heartbeat when the module isn't loaded
        # (lite mode, no heartbeat init, etc.). Affects list_services /
        # list_entries / reserve_services filtering.
        self._unhealthy_check = lambda dataset, service_id: False
        # Cluster: optional callback (dataset, service_id, op, entry) invoked
        # after every successful local CRUD so the cluster module can
        # replicate the change. Default no-op → behaves identically when the
        # cluster module isn't loaded. ``op`` is "register" | "update" |
        # "deregister"; ``entry`` is the resulting RegistryEntry (None on
        # deregister).
        self._on_mutation = lambda dataset, service_id, op, entry: None

    # -----------------------------------------------------------------------
    # Startup
    # -----------------------------------------------------------------------

    def startup(self) -> Dict[str, TaxonomyState]:
        """Initialize all datasets. Returns {dataset: TaxonomyState}.

        Startup is single-threaded (called once from app.py), so no lock
        contention. We still acquire _lock when writing shared state.
        """
        datasets = self._discover_datasets()
        logger.info("Discovered %d datasets with registration config: %s", len(datasets), datasets)

        # Phase 1: Load config files and collect URL entries to fetch
        url_entries: List[tuple] = []  # [(dataset, entry), ...]
        for dataset in datasets:
            store = self._get_store(dataset)
            user_entries = store.load_user_config()
            api_entries = store.load_api_config()

            # Merge: api overrides user on same ID; validate entries against the
            # dataset's register_config.json (type allow-list + per-type min_version).
            merged = {}
            for e in user_entries + api_entries:
                vr = self._validate_entry(dataset, e, skip_a2a_url_only=True)
                if vr is not None and not vr.valid:
                    logger.warning("Skipping invalid %s '%s' in %s: %s",
                                   e.type, e.service_id, dataset, "; ".join(vr.errors))
                    continue
                merged[e.service_id] = e
                if e.agent_card_url:
                    url_entries.append((dataset, e))

            # Load skill folders (lowest priority — don't override user_config/api_config)
            skill_entries = store.load_skills()
            for e in skill_entries:
                if e.service_id in merged:
                    continue
                vr = self._validate_entry(dataset, e)
                if vr is not None and not vr.valid:
                    logger.warning("Skipping invalid skill '%s' in %s: %s",
                                   e.service_id, dataset, "; ".join(vr.errors))
                    continue
                merged[e.service_id] = e

            with self._lock:
                self._entries[dataset] = merged

        # Phase 2: Parallel fetch agent_card_urls
        if url_entries:
            self._fetch_agent_cards_parallel(url_entries)
            # Re-validate freshly fetched A2A entries against the dataset's
            # register_config. An entry whose card still fails validation is
            # dropped (matches Phase 1 behavior for inline cards).
            for dataset, entry in url_entries:
                if entry.agent_card is None:
                    continue
                vr = self._validate_entry(dataset, entry)
                if vr is not None and not vr.valid:
                    logger.warning("Dropping invalid A2A '%s' in %s after fetch: %s",
                                   entry.service_id, dataset, "; ".join(vr.errors))
                    with self._lock:
                        self._entries.get(dataset, {}).pop(entry.service_id, None)

        # Phase 3: Generate output and compute taxonomy states
        result = {}
        for dataset in datasets:
            store = self._get_store(dataset)

            # Persist fresh agent_card snapshots
            with self._lock:
                api_entries = [e for e in self._entries[dataset].values() if e.source == "api_config"]
            if api_entries:
                store.save_api_batch(api_entries)

            self._regenerate_output(dataset)
            state = self._init_taxonomy_state(dataset)
            result[dataset] = state

            count = len(self._output_cache.get(dataset, []))
            logger.info("Dataset '%s': %d services, taxonomy=%s", dataset, count, state.value)

        return result

    # -----------------------------------------------------------------------
    # Register
    # -----------------------------------------------------------------------

    def _ensure_dataset_initialized(self, dataset: str) -> None:
        """If ``dataset`` has no ``vector_config.json``, fully initialize it
        with default embedding model + formats. Idempotent and race-safe.

        Lets register_* succeed against a missing namespace without leaving
        a half-formed dataset behind (no vector_config / no register_config).
        Embedding model and formats can be changed later via the dedicated
        ``POST /vector-config`` and ``POST /register-config`` endpoints.
        """
        config_file = self.dataset_dir(dataset) / "vector_config.json"
        if config_file.exists():
            return
        # Idempotent file writes via the same helper create_dataset uses.
        # Tolerates an existing-but-half-formed directory (legacy data).
        self._init_dataset_files(
            dataset, DEFAULT_EMBEDDING_MODEL, dict(DEFAULT_FORMAT_CONFIG),
        )
        logger.info("Auto-initialized dataset '%s' with defaults", dataset)

    def register_generic(
        self,
        req: RegisterGenericRequest,
        caller: Optional[AuthContext] = None,
    ) -> RegisterResponse:
        """Register a generic service.

        ``caller`` is set by the FastAPI dependency when the target namespace
        requires auth; ``None`` (default) preserves the legacy anonymous
        path so call sites that don't yet thread auth keep compiling.
        """
        self._assert_can_register(caller)
        dataset = req.dataset
        payload = {
            "name": req.name, "description": req.description,
            "url": req.url, "inputSchema": req.inputSchema,
        }
        self._require_valid(dataset, "generic", payload)

        service_id = req.service_id or generate_service_id("generic", req.name)
        entry = RegistryEntry(
            service_id=service_id, type="generic",
            source="api_config" if req.persistent else "ephemeral",
            owner_id=(caller.principal_id if caller is not None else None),
            # lease_ttl is pre-validated by the router's 4-corner matrix
            # check; None means permanent (no heartbeat tracking).
            lease_ttl=req.lease_ttl,
            service_data=GenericServiceData(
                name=req.name, description=req.description,
                inputSchema=req.inputSchema, url=req.url,
            ),
        )
        return self._do_register(dataset, entry, req.persistent)

    def register_a2a(
        self,
        req: RegisterA2ARequest,
        caller: Optional[AuthContext] = None,
    ) -> RegisterResponse:
        """Register an A2A agent (full card or URL)."""
        self._assert_can_register(caller)
        if req.agent_card:
            agent_card = req.agent_card
            agent_card_url = None
        elif req.agent_card_url:
            agent_card = fetch_agent_card(req.agent_card_url)
            agent_card_url = req.agent_card_url
        else:
            raise ValueError("Either agent_card or agent_card_url must be provided")

        dataset = req.dataset
        self._require_valid(dataset, "a2a", agent_card)

        service_id = req.service_id or generate_service_id("agent", agent_card.name)
        entry = RegistryEntry(
            service_id=service_id, type="a2a",
            source="api_config" if req.persistent else "ephemeral",
            owner_id=(caller.principal_id if caller is not None else None),
            lease_ttl=req.lease_ttl,  # pre-validated by router
            agent_card=agent_card, agent_card_url=agent_card_url,
        )
        return self._do_register(dataset, entry, req.persistent)

    def _skill_lifecycle_lock(self, dataset: str) -> threading.Lock:
        """Mutex shared by skill upload and skill deregister for one dataset.

        Both operations touch two layers in sequence — the skill folder on
        disk, then the in-memory entry — and neither order is atomic on its
        own. Without a shared mutex:

        * ``register_skill`` writes the folder first; a 403 discovered
          afterwards would already have destroyed the previous owner's files
          (that is why the ownership check moves ahead of the write), and
        * ``deregister_skill`` deletes the folder first; a re-upload that lands
          in the gap before the entry pop has its brand-new entry removed by
          the deregister.

        One lock per dataset closes both windows; unrelated datasets don't
        serialise against each other. The two locks are held together, so the
        ordering is a real invariant: acquire the lifecycle lock *first* and
        ``_lock`` second, and never take a lifecycle lock while holding
        ``_lock`` (that would invert the order and can deadlock). Disk work is
        done with ``_lock`` released, inside the lifecycle critical section.
        """
        with self._lock:
            lock = self._skill_locks.get(dataset)
            if lock is None:
                lock = self._skill_locks[dataset] = threading.Lock()
            return lock

    def _reclaim_skill_ids_locked(self, dataset: str, service_id: str) -> bool:
        """Re-key skill entries left on a stale id so ``service_id`` is free.

        ``service_id`` is ``hash(name)`` and ``update_service`` renames a folder
        without re-keying its entry, so the skill formerly called ``name`` keeps
        sitting on this very id. Storing a new entry as-is would overwrite that
        other skill's registry record — its folder survives as an orphan and
        the skill disappears from every listing. Moving each stale entry to the
        id derived from the name it carries now (exactly what a restart
        rebuilds from the folders) frees this key without dropping a skill.

        Returns True when ``service_id`` is free afterwards. Must be called
        with ``_lock`` held.
        """
        ds = self._entries.get(dataset, {})
        if service_id not in ds:
            return True
        stale = [
            (sid, entry) for sid, entry in ds.items()
            if entry.source == "skill_folder"
            and entry.skill_data is not None
            and sid != generate_service_id("skill", entry.skill_data.name)
        ]
        # Detach first: while a rename chain is being resolved, an entry whose
        # canonical id is still held by another stale entry must not look like
        # a conflict.
        for sid, _entry in stale:
            del ds[sid]
        for sid, entry in stale:
            canonical = generate_service_id("skill", entry.skill_data.name)
            if canonical in ds:
                # The same name twice (legacy duplicates). Keeping the stale
                # key beats dropping a record; a restart collapses them.
                logger.warning(
                    "Duplicate skill name '%s' in dataset '%s': keeping stale id %s",
                    entry.skill_data.name, dataset, sid,
                )
                ds[sid] = entry
                continue
            # Keep the key and the entry's own ``service_id`` in sync: output
            # records, mutation events and every API response read the field.
            ds[canonical] = entry.model_copy(update={"service_id": canonical})
            logger.info(
                "Re-keyed skill '%s' in dataset '%s': %s -> %s",
                entry.skill_data.name, dataset, sid, canonical,
            )
        return service_id not in ds

    def _find_skill_entry_locked(
        self, dataset: str, service_id: str, name: str,
    ) -> Optional[RegistryEntry]:
        """Find the skill entry an upload named ``name`` would replace.

        Must be called with ``_lock`` held. The folder is identified by the
        skill's own name, never by ``service_id``:

        * Entries keep the id generated from the name they were *first*
          uploaded under — ``update_service`` renames a skill folder without
          re-keying its entry — so a lookup by
          ``generate_service_id("skill", name)`` misses an existing skill
          after a rename and silently skips its ownership check.
        * The reverse also holds, and is worse: ``alpha`` renamed to ``beta``
          still owns ``hash("alpha")``, so a later, unrelated upload named
          ``alpha`` hits that entry. Checking *its* owner either denies the
          real owner of the target folder, or lets the renamed skill's owner
          through and then overwrites that entry — i.e. one skill deleted from
          the registry by an upload of another name.
        * On Windows the folder is case-insensitive, so a case-only variant
          addresses the same directory and must resolve to the same entry.
        """
        ds = self._entries.get(dataset, {})
        exact = None
        folded = None
        for candidate in ds.values():
            if candidate.type != "skill" or candidate.skill_data is None:
                continue
            existing_name = candidate.skill_data.name
            if existing_name == name:
                # Legacy duplicates can claim one name; the canonical entry
                # (id derived from this name) wins so re-uploads keep the id.
                if candidate.service_id == service_id:
                    return candidate
                if exact is None:
                    exact = candidate
                continue
            if (os.name == "nt" and folded is None
                    and existing_name.lower() == name.lower()):
                folded = candidate
        return exact if exact is not None else folded

    def register_skill(
        self,
        dataset: str,
        zip_bytes: bytes,
        caller: Optional[AuthContext] = None,
    ) -> SkillResponse:
        """Upload a skill ZIP, extract to skills/{name}/, register entry.

        Auto-initializes the dataset with defaults if it doesn't exist
        (same behavior as register_a2a / register_generic).
        """
        self._assert_can_register(caller)
        self._ensure_dataset_initialized(dataset)
        # Enforce skill allow-list before touching disk — avoids saving a ZIP
        # the dataset will never accept.
        self._require_type_allowed(dataset, "skill")

        store = self._get_store(dataset)
        # The name has to be known before anything is written. save_skill_zip
        # now stages the new tree, but an ownership check that ran after it
        # would still have replaced the real owner's files before the 403.
        # peek_skill_name parses + validates the same way, read-only.
        name = store.peek_skill_name(zip_bytes)
        service_id = generate_service_id("skill", name)

        with self._skill_lifecycle_lock(dataset):
            with self._lock:
                existing = self._find_skill_entry_locked(dataset, service_id, name)
                # On replace, perform the same owner check as update_service so
                # provider X can't re-upload over provider Y's skill folder.
                # The lookup tolerates a renamed entry and a Windows case-only
                # variant: both address the folder this upload is about to
                # replace, so skipping their owner check would hand them to
                # any caller.
                if existing is not None:
                    if caller is not None:
                        self._assert_owner(existing, caller)
                    # Reuse the entry's id: update_service renames a skill
                    # without re-keying it, so adding the id derived from the
                    # new name would leave two entries for one folder.
                    service_id = existing.service_id
                elif not self._reclaim_skill_ids_locked(dataset, service_id):
                    # This id is held by a skill whose name is neither this
                    # upload's nor a renamable variant of it: never overwrite
                    # another skill's record, refuse instead.
                    raise ValueError(
                        f"Service id '{service_id}' is already used by another skill"
                    )

            skill_data = store.save_skill_zip(zip_bytes)

            # Post-extraction re-validation — trivially passes v0.0
            # (save_skill_zip already enforced name+description) but will flag
            # issues once a skill v1.0+ adds stricter checks.
            self._require_valid(dataset, "skill", skill_data)

            entry = RegistryEntry(
                service_id=service_id,
                type="skill",
                source="skill_folder",
                owner_id=(caller.principal_id if caller is not None else None),
                skill_data=skill_data,
            )

            with self._lock:
                ds = self._entries.setdefault(dataset, {})
                status = "updated" if service_id in ds else "registered"
                ds[service_id] = entry

            self._regenerate_output(dataset)
            self._mark_taxonomy_stale(dataset)
            self._emit_mutation(dataset, service_id,
                                "update" if status == "updated" else "register",
                                entry)
        return SkillResponse(name=skill_data.name, dataset=dataset,
                             status=status, service_id=service_id)

    def deregister_skill(
        self,
        dataset: str,
        name: str,
        caller: Optional[AuthContext] = None,
    ) -> SkillResponse:
        """Remove a skill folder and its registry entry.

        Upload and deregister share ``_skill_lifecycle_lock``: the two steps
        below are only consistent when no re-upload of the same skill can
        interleave, otherwise the deregister would pop the fresh entry created
        between ``remove_skill`` and the pop.
        """
        service_id = generate_service_id("skill", name)

        with self._skill_lifecycle_lock(dataset):
            with self._lock:
                ds = self._entries.get(dataset, {})
                if service_id not in ds:
                    return SkillResponse(name=name, dataset=dataset, status="not_found")
                if caller is not None:
                    self._assert_owner(ds[service_id], caller)

            # Delete on disk *before* dropping the in-memory entry: name
            # validation (or an IO error) must not leave the registry claiming
            # the skill is gone while the folder and service.json still list
            # it. A ValueError here surfaces as 400 and leaves every layer
            # untouched.
            store = self._get_store(dataset)
            store.remove_skill(name)

            with self._lock:
                self._entries.get(dataset, {}).pop(service_id, None)

            self._regenerate_output(dataset)
            self._mark_taxonomy_stale(dataset)
            self._emit_mutation(dataset, service_id, "deregister", None)
        return SkillResponse(name=name, dataset=dataset, status="deleted",
                             service_id=service_id)

    def get_skill_zip(self, dataset: str, name: str) -> bytes:
        """Pack a skill folder into a ZIP and return bytes."""
        return self._get_store(dataset).get_skill_zip(name)

    # -----------------------------------------------------------------------
    # Update (partial field merge)
    # -----------------------------------------------------------------------

    # Fields the update endpoint accepts per type. For a2a we accept anything
    # — the AgentCard model has ``extra="allow"`` and the update contract is
    # "add or replace, never remove". Generic and Skill have strict schemas.
    _GENERIC_UPDATE_FIELDS = {"name", "description", "inputSchema", "url"}
    _SKILL_UPDATE_FIELDS   = {"name", "description", "license"}

    def update_service(self, dataset: str, service_id: str,
                       updates: Dict[str, Any],
                       caller: Optional[AuthContext] = None) -> UpdateResponse:
        """Partially update a service by top-level field upsert.

        Semantics:
          - Each key in ``updates`` replaces the matching field on the entry;
            keys that don't exist yet are added (only for types that accept
            extras, i.e. a2a).
          - No format validation — updates never remove required fields, so the
            original validation guarantees still hold.
          - If ``name`` or ``description`` actually changed, marks the
            dataset's taxonomy STALE so the next search re-evaluates it.
          - Rejects updates to ``user_config`` entries (edit the file instead).
          - For skill entries, persists to ``SKILL.md`` on disk; a name change
            also renames the ``skills/{name}/`` folder.
          - When ``caller`` is provided, enforces owner / admin authorization
            against ``entry.owner_id``.

        Raises:
          RegistryNotFoundError — service_id not found in dataset
          ValueError            — user_config source / unknown fields / rename collision
          PermissionError       — ``caller`` provided and lacks owner / admin rights
        """
        if not isinstance(updates, dict):
            raise ValueError("updates must be a dict of {field: value}")

        with self._lock:
            ds = self._entries.get(dataset, {})
            entry = ds.get(service_id)
            if entry is None:
                raise RegistryNotFoundError(
                    f"Service '{service_id}' not found in dataset '{dataset}'"
                )
            if entry.source == "user_config":
                raise ValueError(
                    "Cannot update user_config entries via API. "
                    "Edit user_config.json directly and restart.")
            if caller is not None:
                self._assert_owner(entry, caller)

        # Apply the merge outside the lock — disk writes happen here.
        if entry.type == "generic":
            new_entry, changed = self._apply_generic_updates(entry, updates)
        elif entry.type == "a2a":
            new_entry, changed = self._apply_a2a_updates(entry, updates)
        elif entry.type == "skill":
            new_entry, changed = self._apply_skill_updates(dataset, entry, updates)
        else:
            raise ValueError(f"Unsupported entry type: {entry.type!r}")

        # Commit the new in-memory entry. If a concurrent deregister removed
        # the entry during our disk I/O, don't resurrect it — the deregister
        # wins. The already-applied disk side-effects (renamed folder, rewritten
        # SKILL.md) will be reconciled on next startup.
        with self._lock:
            ds = self._entries.get(dataset, {})
            if service_id not in ds:
                raise RegistryNotFoundError(
                    f"Service '{service_id}' was removed during update in dataset '{dataset}'"
                )
            ds[service_id] = new_entry

        # Persist: api_config entries round-trip to disk; skill_folder entries
        # were updated in place during _apply_skill_updates; ephemeral stays
        # in-memory only.
        if new_entry.source == "api_config":
            self._get_store(dataset).save_api_entry(new_entry)

        self._regenerate_output(dataset)

        taxonomy_affected = bool({"name", "description"} & changed)
        if taxonomy_affected:
            self._mark_taxonomy_stale(dataset)

        self._emit_mutation(dataset, service_id, "update", new_entry)
        return UpdateResponse(
            service_id=service_id, dataset=dataset, status="updated",
            changed_fields=sorted(changed), taxonomy_affected=taxonomy_affected)

    def _apply_generic_updates(self, entry: RegistryEntry,
                               updates: Dict[str, Any]):
        unknown = set(updates) - self._GENERIC_UPDATE_FIELDS
        if unknown:
            raise ValueError(
                f"Unknown generic fields: {sorted(unknown)}. "
                f"Allowed: {sorted(self._GENERIC_UPDATE_FIELDS)}")
        current = entry.service_data.model_dump() if entry.service_data else {}
        changed = {k for k, v in updates.items() if current.get(k) != v}
        current.update(updates)
        new_data = GenericServiceData(**current)
        return entry.model_copy(update={"service_data": new_data}), changed

    def _apply_a2a_updates(self, entry: RegistryEntry,
                           updates: Dict[str, Any]):
        if entry.agent_card is None:
            raise ValueError("Cannot update a2a entry with no resolved agent_card")
        current = entry.agent_card.model_dump()
        changed = {k for k, v in updates.items() if current.get(k) != v}
        current.update(updates)
        new_card = AgentCard(**current)
        return entry.model_copy(update={"agent_card": new_card}), changed

    def _apply_skill_updates(self, dataset: str, entry: RegistryEntry,
                             updates: Dict[str, Any]):
        unknown = set(updates) - self._SKILL_UPDATE_FIELDS
        if unknown:
            raise ValueError(
                f"Unknown skill fields: {sorted(unknown)}. "
                f"Allowed: {sorted(self._SKILL_UPDATE_FIELDS)}")
        if entry.skill_data is None:
            raise ValueError("skill entry has no skill_data")

        current = entry.skill_data.model_dump()
        changed = {k for k, v in updates.items() if current.get(k) != v}
        merged = dict(current)
        merged.update(updates)

        store = self._get_store(dataset)
        old_name = current["name"]
        new_name = merged["name"]

        # Rename folder first so subsequent SKILL.md write targets the new path.
        if new_name != old_name:
            store.rename_skill(old_name, new_name)
            merged["skill_path"] = f"skills/{new_name}"

        # Rewrite frontmatter — only the actually-changed fields to preserve
        # any other YAML keys the user may have kept in the file.
        md_updates = {k: merged[k] for k in ("name", "description", "license")
                      if k in changed and merged.get(k) is not None}
        if md_updates:
            store.update_skill_md(new_name, md_updates)

        new_data = SkillData(**merged)
        return entry.model_copy(update={"skill_data": new_data}), changed

    def _do_register(self, dataset: str, entry: RegistryEntry, persistent: bool) -> RegisterResponse:
        """Shared logic for register_generic and register_a2a.

        Auto-initializes the dataset (defaults: all-MiniLM-L6-v2 + all
        formats at v0.0) if no ``vector_config.json`` exists yet, so
        registration to a fresh namespace doesn't leave a half-formed dir.
        """
        self._ensure_dataset_initialized(dataset)
        with self._lock:
            ds = self._entries.setdefault(dataset, {})
            status = "updated" if entry.service_id in ds else "registered"
            ds[entry.service_id] = entry

        if persistent:
            self._get_store(dataset).save_api_entry(entry)
        self._regenerate_output(dataset)
        self._mark_taxonomy_stale(dataset)
        self._emit_mutation(dataset, entry.service_id,
                            "update" if status == "updated" else "register", entry)
        return RegisterResponse(service_id=entry.service_id, dataset=dataset, status=status)

    # -----------------------------------------------------------------------
    # Deregister
    # -----------------------------------------------------------------------

    def deregister(self, dataset: str, service_id: str,
                   caller: Optional[AuthContext] = None) -> DeregisterResponse:
        """Deregister a service.

        Raises:
          RegistryNotFoundError — service_id not found in dataset
          ValueError            — entry source is user_config / skill_folder
          PermissionError       — ``caller`` provided and lacks owner / admin rights
        """
        with self._lock:
            ds = self._entries.get(dataset, {})
            if service_id not in ds:
                raise RegistryNotFoundError(
                    f"Service '{service_id}' not found in dataset '{dataset}'"
                )

            entry = ds[service_id]
            if entry.source == "user_config":
                raise ValueError("Cannot deregister user_config entries via API. Edit user_config.json instead.")
            if entry.source == "skill_folder":
                raise ValueError("Cannot deregister skill entries via generic API. Use DELETE /skills/{name} instead.")
            if caller is not None:
                self._assert_owner(entry, caller)

            source = entry.source
            del ds[service_id]

        if source == "api_config":
            self._get_store(dataset).remove_api_entry(service_id)
        self._regenerate_output(dataset)
        self._mark_taxonomy_stale(dataset)
        self._emit_mutation(dataset, service_id, "deregister", None)
        return DeregisterResponse(service_id=service_id, status="deregistered")

    # ----- Authorization helpers (used by all mutating service methods) ----

    @staticmethod
    def _assert_can_register(caller: Optional[AuthContext]) -> None:
        """Reject registration by ``user`` role principals.

        Only ``admin`` and ``provider`` can introduce new services into
        an auth-required namespace. The namespace-access check already
        happened upstream in the FastAPI dep. ``caller is None`` means
        we're on the legacy anonymous path — no role check applies.
        """
        if caller is None or caller.is_admin:
            return
        if caller.role != "provider":
            raise PermissionError(
                f"Role {caller.role!r} cannot register services; "
                f"need admin or provider"
            )

    @staticmethod
    def _assert_owner(entry: RegistryEntry, caller: AuthContext) -> None:
        """Raise ``PermissionError`` if ``caller`` may not mutate ``entry``.

        Rules:
          - admin short-circuits everything
          - entries with ``owner_id=None`` (legacy / pre-auth / unclaimed)
            are admin-only — provider/user get 403
          - otherwise owner_id must equal caller.principal_id

        Router layer maps ``PermissionError → 403`` via the ``_run`` helper.
        """
        if caller.is_admin:
            return
        if entry.owner_id is None:
            raise PermissionError(
                "System / unclaimed service: admin role required to mutate"
            )
        if entry.owner_id != caller.principal_id:
            raise PermissionError(
                f"Service {entry.service_id!r} is owned by another principal"
            )

    # -----------------------------------------------------------------------
    # Taxonomy state
    # -----------------------------------------------------------------------

    def get_taxonomy_state(self, dataset: str) -> Optional[TaxonomyState]:
        """Return cached taxonomy state, or None if dataset is not registry-managed."""
        with self._lock:
            return self._taxonomy_states.get(dataset)

    def check_taxonomy_state(self, dataset: str) -> Optional[TaxonomyState]:
        """Return taxonomy state, re-checking STALE and NONEXISTENT states.

        Returns None for datasets not managed by this registry instance.
        Datasets registered after startup never went through the startup
        state pass, so a managed dataset with no cached state is resolved
        lazily here instead of being reported as unmanaged.

        NONEXISTENT is re-derived on every call: ``a2x-build`` and other
        external builders write the tree without going through this process,
        so a cached NONEXISTENT would otherwise block search until restart.
        """
        with self._lock:
            managed = dataset in self._entries
            state = self._taxonomy_states.get(dataset)
        if not managed:
            # Pre-built datasets are validated by the search side's file
            # checks; never report a cached state for them.
            return None
        if state is None:
            state = self._compute_taxonomy_state(dataset)
            with self._lock:
                self._taxonomy_states[dataset] = state
            logger.info("Dataset '%s': taxonomy state resolved, state=%s",
                        dataset, state.value)
            return state
        if state not in (TaxonomyState.STALE, TaxonomyState.NONEXISTENT):
            return state

        # Stale (services changed) or NONEXISTENT (an external build may have
        # written the tree since) → recompute from the files on disk.
        new_state = self._compute_taxonomy_state(dataset)
        with self._lock:
            self._taxonomy_states[dataset] = new_state
        logger.info("Dataset '%s': taxonomy re-checked, state=%s", dataset, new_state.value)
        return new_state

    def refresh_taxonomy_state(self, dataset: str) -> Optional[TaxonomyState]:
        """Recompute and cache taxonomy state after a build writes new output.

        Called from the build runner on success so a cached NONEXISTENT /
        UNAVAILABLE state does not outlive the build that fixed it. Returns
        None for datasets that do not exist and for datasets this registry
        does not manage: ``_output_cache`` has no service list for those, so
        hashing it would never match build_config.json and would pin a freshly
        built pre-built dataset as UNAVAILABLE.
        """
        with self._lock:
            managed = dataset in self._entries
            if not managed:
                self._taxonomy_states.pop(dataset, None)
        if not managed or not self.dataset_exists(dataset):
            return None
        state = self._compute_taxonomy_state(dataset)
        with self._lock:
            self._taxonomy_states[dataset] = state
        logger.info("Dataset '%s': taxonomy state refreshed, state=%s",
                    dataset, state.value)
        return state

    # -----------------------------------------------------------------------
    # Query (read-only, return snapshots)
    # -----------------------------------------------------------------------

    def list_services(self, dataset: str) -> List[dict]:
        """Return cached output for a dataset (raw, no liveness filtering)."""
        with self._lock:
            return list(self._output_cache.get(dataset, []))

    def list_entries(self, dataset: str) -> List[RegistryEntry]:
        """Return all RegistryEntry objects for a dataset (includes source info, no filter)."""
        with self._lock:
            return list(self._entries.get(dataset, {}).values())

    def is_unhealthy(self, dataset: str, service_id: str) -> bool:
        """Return True if heartbeat module marked this service unhealthy.

        Default (no heartbeat module loaded) → always False. The router calls
        this during list/get to apply ``include_unhealthy=false`` filtering;
        ``reserve_services`` calls it internally to skip unhealthy candidates.
        Cheap dict lookup in the heartbeat store; no I/O.
        """
        try:
            return bool(self._unhealthy_check(dataset, service_id))
        except Exception:
            # Defensive: a buggy heartbeat module must not break list_services.
            logger.exception("unhealthy_check raised for (%s, %s)", dataset, service_id)
            return False

    def set_unhealthy_check(self, callback) -> None:
        """Install the heartbeat unhealthy predicate (called once at startup).

        ``callback(dataset, service_id) -> bool``. Mirrors the
        ``set_on_service_changed`` pattern — single injection point, default
        no-op so the registry runs identically when no heartbeat module is
        loaded (lite mode, no startup init, etc.).
        """
        self._unhealthy_check = callback or (lambda d, s: False)

    def set_on_mutation(self, callback) -> None:
        """Install the cluster replication hook (called once at startup).

        ``callback(dataset, service_id, op, entry)`` runs after every
        successful local CRUD. Mirrors ``set_unhealthy_check`` — single
        injection point, default no-op so the registry runs identically
        when the cluster module isn't loaded.
        """
        self._on_mutation = callback or (lambda d, s, o, e: None)

    def _emit_mutation(self, dataset: str, service_id: str, op: str,
                       entry: Optional[RegistryEntry]) -> None:
        """Fire the cluster hook defensively — a sync failure must never
        break the CRUD that already committed locally."""
        try:
            self._on_mutation(dataset, service_id, op, entry)
        except Exception as exc:  # noqa: BLE001 — replication is best-effort
            logger.warning("cluster: on_mutation hook failed (%s, %s, %s): %s",
                           dataset, service_id, op, exc)

    def get_entry(self, dataset: str, service_id: str) -> Optional[RegistryEntry]:
        """Get a single registry entry."""
        with self._lock:
            return self._entries.get(dataset, {}).get(service_id)

    def get_status(self, dataset: Optional[str] = None) -> RegistryStatus:
        """Get registry status summary."""
        with self._lock:
            datasets_to_check = [dataset] if dataset else list(self._entries.keys())
            total = 0
            by_source: Dict[str, int] = {}
            for ds in datasets_to_check:
                for entry in self._entries.get(ds, {}).values():
                    total += 1
                    by_source[entry.source] = by_source.get(entry.source, 0) + 1
            all_datasets = list(self._entries.keys())

        return RegistryStatus(total_services=total, by_source=by_source, datasets=all_datasets)

    def dataset_dir(self, dataset: str) -> Path:
        """Return the on-disk directory for a dataset.

        Lets callers (build pipeline, search service, frontend export
        helpers) ask "where does this dataset live?" without rebuilding
        the path from PROJECT_ROOT themselves.

        The *resolved* directory must be a direct child of
        ``database_dir``. A single safe segment is not enough on its own: an
        existing ``<database_dir>/<name>`` symlink can point anywhere, and
        every read/delete path built from it would then act outside the
        root.

        Raises ValueError for names that are not one plain segment, or whose
        resolved path leaves ``database_dir``.
        """
        reject_unsafe_path_segment(dataset)
        path = self._database_dir / dataset
        if path.resolve().parent != self._database_root():
            raise ValueError(
                f"invalid dataset name: {dataset!r} resolves outside the "
                "registry database directory"
            )
        return path

    def existing_dataset_dir(self, dataset: str) -> Path:
        """Validated dataset dir, asserting that the dataset exists.

        Two failure modes on purpose, so the router layer can map them:
        ``ValueError`` → 400 (invalid or escaping name) and
        ``RegistryNotFoundError`` → 404 (valid name, no such dataset). Used by
        read endpoints that previously probed ``database_dir / dataset``
        themselves — that probe ran before any name validation, so a hostile
        name made them do I/O outside the registry root.
        """
        ds_dir = self.dataset_dir(dataset)
        if not ds_dir.is_dir():
            raise RegistryNotFoundError(f"Dataset '{dataset}' not found")
        return ds_dir

    def _database_root(self) -> Path:
        """Resolved ``database_dir`` (cached; a symlinked root is fine)."""
        if self._resolved_database_dir is None:
            self._resolved_database_dir = self._database_dir.resolve()
        return self._resolved_database_dir

    def service_json_path(self, dataset: str) -> Path:
        """Return the path to ``service.json`` for a dataset (the unified
        output file used by downstream build / search / vector pipelines)."""
        return self.dataset_dir(dataset) / "service.json"

    def query_path(self, dataset: str) -> Path:
        """Path to ``query/query.json`` (evaluation query set)."""
        return self.dataset_dir(dataset) / "query" / "query.json"

    def taxonomy_dir(self, dataset: str) -> Path:
        """Directory holding ``taxonomy.json`` / ``class.json`` etc."""
        return self.dataset_dir(dataset) / "taxonomy"

    def taxonomy_path(self, dataset: str) -> Path:
        """Path to ``taxonomy.json`` (built tree structure)."""
        return self.taxonomy_dir(dataset) / "taxonomy.json"

    def class_path(self, dataset: str) -> Path:
        """Path to ``class.json`` (per-category labels + descriptions)."""
        return self.taxonomy_dir(dataset) / "class.json"

    def chroma_dir(self) -> Path:
        """Shared ChromaDB directory (one per database root, not per dataset)."""
        return self._database_dir / "chroma"

    def dataset_exists(self, name: str) -> bool:
        """True if ``<database_dir>/<name>`` is a directory inside the root.

        Lighter-weight than ``list_datasets_with_counts``: doesn't require
        a ``service.json``, so empty datasets (just created, no entries)
        are detected. Used by the auth router to validate namespace lists
        when admin creates a non-admin principal.

        Hostile names never reach the filesystem: a name that is not a single
        plain segment, or that resolves outside ``database_dir``, yields
        ``False`` rather than a traversed existence check.
        """
        if not self._database_dir.exists():
            return False
        try:
            ds_dir = self.dataset_dir(name)
        except ValueError:
            return False
        return ds_dir.is_dir()

    def list_datasets(self) -> List[str]:
        """Return all dataset directory names. Order: alphabetical.

        A directory counts as a dataset when it carries a dataset marker: a
        registration config (``user_config.json`` / ``api_config.json`` /
        ``register_config.json`` / ``skills/``) or a ``service.json`` written
        by registration. Datasets that only have ``service.json`` (e.g.
        legacy ones) are listed too, matching :meth:`list_datasets_with_counts`
        and :meth:`dataset_exists`.

        Directories sharing ``_database_dir`` without any marker are not
        reported. In particular the shared ChromaDB store
        (:meth:`chroma_dir`) lives at ``<database_dir>/chroma`` — a plain
        sub-directory scan reports it as a dataset, which leaks a phantom
        namespace into the CLI listing, cluster namespace negotiation and
        ``dataset in list_datasets()`` style guards.
        """
        return [
            d.name for d in self._safe_dataset_dirs()
            if (d / "service.json").exists() or self._has_registration_config(d)
        ]

    @staticmethod
    def _has_registration_config(dataset_dir: Path) -> bool:
        """True when ``dataset_dir`` carries a registration config marker."""
        return (
            (dataset_dir / USER_CONFIG_FILE).exists()
            or (dataset_dir / API_CONFIG_FILE).exists()
            or (dataset_dir / "register_config.json").exists()
            or (dataset_dir / "skills").is_dir()
        )

    def list_datasets_with_counts(self) -> List[Dict[str, Any]]:
        """List all datasets on disk with their service + query counts.

        Walks ``self._database_dir`` and returns one dict per dataset
        directory that has a ``service.json`` (i.e., has been registered
        to at least once). Each dict has keys:

          - ``name``: dataset name (directory name)
          - ``service_count``: number of entries in ``service.json``
          - ``query_count``: number of entries in ``query/query.json``
            (0 if the file is missing or malformed)
        """
        if not self._database_dir.exists():
            return []
        out: List[Dict[str, Any]] = []
        for d in self._safe_dataset_dirs():
            service_file = d / "service.json"
            if not service_file.exists():
                continue
            try:
                svc_count = len(json.loads(service_file.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                svc_count = 0
            query_file = d / "query" / "query.json"
            q_count = 0
            if query_file.exists():
                try:
                    q_count = len(json.loads(query_file.read_text(encoding="utf-8")))
                except (OSError, json.JSONDecodeError):
                    pass
            out.append({
                "name": d.name,
                "service_count": svc_count,
                "query_count": q_count,
            })
        return out

    def set_on_service_changed(self, callback) -> None:
        """Register a callback(dataset: str) invoked when service.json content changes.

        Called after the file is written, from the same thread that triggered the
        change. The callback should be non-blocking (e.g. schedule background work).
        """
        self._on_service_changed = callback

    # -----------------------------------------------------------------------
    # Reservation leases (in-memory, side-table, no disk persistence)
    # -----------------------------------------------------------------------

    def _sweep_expired_leases_locked(self, now: float) -> None:
        """Drop expired leases. Caller must hold _lock."""
        expired = [k for k, lease in self._leases.items() if lease.expires_at <= now]
        for k in expired:
            del self._leases[k]

    def is_leased(self, dataset: str, service_id: str) -> bool:
        """Return True if there's an unexpired lease on (dataset, service_id)."""
        now = time.monotonic()
        with self._lock:
            self._sweep_expired_leases_locked(now)
            return (dataset, service_id) in self._leases

    def reserve_services(
        self,
        dataset: str,
        filters: Dict[str, str],
        n: int,
        ttl_seconds: int,
        holder_id: Optional[str],
        caller: Optional[AuthContext] = None,
    ) -> Tuple[str, float, List[dict]]:
        """Atomically filter-AND-claim up to n unleased matching services.

        Returns (holder_id, expires_at_unix, reservations) where reservations
        is a list of wrapped service entries (same shape as list_services).

        Authorization:
          - When ``caller`` is provided, ``holder_id`` is forcibly set to
            ``caller.principal_id``; any caller-supplied value is logged
            and discarded. This prevents lease forgery (T2 in the threat
            model).
          - When ``caller`` is None (anon namespace path), the existing
            behavior is preserved: caller-supplied ``holder_id`` is kept,
            or a UUID is generated.

        TOCTOU-safe: filter+claim happens under _lock. ``ttl_seconds`` is
        clamped to >= 1.
        """
        if n < 0:
            raise ValueError(f"n must be >= 0, got {n}")
        if ttl_seconds < 1:
            raise ValueError(f"ttl_seconds must be >= 1, got {ttl_seconds}")
        if caller is not None:
            # Coerce: client-provided holder_id is ignored in auth-required
            # namespaces. The auth dependency already enforced that caller
            # has access to ``dataset`` before we get here.
            holder_id = caller.principal_id
        elif holder_id is None:
            holder_id = f"holder_{uuid.uuid4().hex}"

        if n == 0:
            # n=0 means "claim nothing"; the claim loop below appends before
            # checking the limit, so it would otherwise lease one service.
            return holder_id, time.time() + ttl_seconds, []

        now_mono = time.monotonic()
        now_wall = time.time()
        expires_at_mono = now_mono + ttl_seconds
        expires_at_wall = now_wall + ttl_seconds

        with self._lock:
            self._sweep_expired_leases_locked(now_mono)

            # Build wrapped lookup once for shape-preservation in the response.
            wrapped_by_id = {s["id"]: s for s in self._output_cache.get(dataset, [])}

            claimed: List[dict] = []
            for entry in sorted(
                self._entries.get(dataset, {}).values(),
                key=lambda e: e.service_id,
            ):
                if (dataset, entry.service_id) in self._leases:
                    continue
                # Skip entries that heartbeat marked unhealthy — don't lease
                # what we'd never want callers to talk to. No-op when the
                # heartbeat module isn't loaded (default callback is False).
                if self.is_unhealthy(dataset, entry.service_id):
                    continue
                if not self._entry_matches_filters(entry, filters):
                    continue
                wrapped = wrapped_by_id.get(entry.service_id)
                if wrapped is None:
                    continue
                claimed.append(wrapped)
                if len(claimed) >= n:
                    break

            for wrapped in claimed:
                self._leases[(dataset, wrapped["id"])] = _Lease(
                    holder_id=holder_id,
                    acquired_at=now_mono,
                    expires_at=expires_at_mono,
                )

        return holder_id, expires_at_wall, claimed

    def _entry_matches_filters(self, entry, filters: Dict[str, str]) -> bool:
        """Match an entry against filter dict using the same semantics as
        the GET /services filter endpoint, including the default-online rule.
        """
        if entry.type == "a2a" and entry.agent_card:
            raw = entry.agent_card.model_dump(exclude_none=True)
        elif entry.type == "generic" and entry.service_data:
            raw = entry.service_data.model_dump()
        elif entry.type == "skill" and entry.skill_data:
            raw = entry.skill_data.model_dump()
        else:
            return False
        for k, v in filters.items():
            if k == "status" and v == "online" and "status" not in raw:
                continue
            if k not in raw or str(raw[k]) != v:
                return False
        return True

    def release_reservation(
        self,
        dataset: str,
        holder_id: str,
        service_ids: Optional[List[str]] = None,
        caller: Optional[AuthContext] = None,
    ) -> List[str]:
        """Release leases held by ``holder_id``.

        - service_ids=None: release ALL leases under holder_id (bulk).
        - service_ids=[...]: release only those sids (per-sid). Sids not held
          by this holder are silently skipped (idempotent).

        Returns the list of sids actually released.

        Authorization (when ``caller`` is provided):
          - admin can release any holder's leases
          - any other role can only release their own (holder_id ==
            caller.principal_id); else ``PermissionError``

        Raises PermissionError if a requested sid IS leased but under a
        different holder (caller is trying to release someone else's lease).
        """
        if caller is not None and not caller.is_admin and holder_id != caller.principal_id:
            raise PermissionError(
                f"Cannot release leases of another holder ({holder_id!r})"
            )
        with self._lock:
            self._sweep_expired_leases_locked(time.monotonic())
            released: List[str] = []
            if service_ids is None:
                for (ds, sid), lease in list(self._leases.items()):
                    if ds == dataset and lease.holder_id == holder_id:
                        del self._leases[(ds, sid)]
                        released.append(sid)
            else:
                for sid in service_ids:
                    key = (dataset, sid)
                    lease = self._leases.get(key)
                    if lease is None:
                        continue  # idempotent: already gone or never held
                    if lease.holder_id != holder_id:
                        raise PermissionError(
                            f"Lease on '{sid}' is held by a different holder"
                        )
                    del self._leases[key]
                    released.append(sid)
            return released

    def release_lease_by_sid(
        self,
        dataset: str,
        service_id: str,
        caller: Optional[AuthContext] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Release ANY lease on (dataset, service_id) regardless of holder.

        Used by the teammate-self path: the agent itself doesn't know who
        leased it. In the legacy anonymous flow the SDK-level _owned check
        is the authorization gate.

        When ``caller`` is provided (auth-required namespace), the caller
        must either be the entry owner OR be admin — otherwise we'd let
        any authenticated principal evict any other principal's lease.

        Returns (released, prev_holder_id). Idempotent: if no lease exists,
        returns (False, None).
        """
        if caller is not None:
            with self._lock:
                entry = self._entries.get(dataset, {}).get(service_id)
            if entry is not None:
                # If the entry is unclaimed (owner_id=None) admin-only;
                # if owned, owner-only. Admin short-circuits both.
                self._assert_owner(entry, caller)
        with self._lock:
            self._sweep_expired_leases_locked(time.monotonic())
            key = (dataset, service_id)
            lease = self._leases.pop(key, None)
            if lease is None:
                return False, None
            return True, lease.holder_id

    def extend_reservation(
        self,
        dataset: str,
        holder_id: str,
        ttl_seconds: int,
        caller: Optional[AuthContext] = None,
    ) -> float:
        """Extend all of holder_id's leases in `dataset` by ttl_seconds.

        Returns the new expires_at_unix (wall-clock, for client display).
        Raises RegistryNotFoundError if holder_id has no live leases (to
        force callers to face the lost-work case explicitly).

        When ``caller`` is provided, only the holder themselves (or admin)
        may extend.
        """
        if ttl_seconds < 1:
            raise ValueError(f"ttl_seconds must be >= 1, got {ttl_seconds}")
        if caller is not None and not caller.is_admin and holder_id != caller.principal_id:
            raise PermissionError(
                f"Cannot extend leases of another holder ({holder_id!r})"
            )
        now_mono = time.monotonic()
        now_wall = time.time()
        new_mono = now_mono + ttl_seconds
        new_wall = now_wall + ttl_seconds
        with self._lock:
            self._sweep_expired_leases_locked(now_mono)
            owned = [
                key for key, lease in self._leases.items()
                if key[0] == dataset and lease.holder_id == holder_id
            ]
            if not owned:
                raise RegistryNotFoundError(
                    f"No live leases for holder '{holder_id}' in dataset '{dataset}'"
                )
            for key in owned:
                self._leases[key].expires_at = new_mono
        return new_wall

    # -----------------------------------------------------------------------
    # Internal — output generation
    # -----------------------------------------------------------------------

    def _get_store(self, dataset: str) -> RegistryStore:
        if dataset not in self._stores:
            self._stores[dataset] = RegistryStore(self.dataset_dir(dataset))
        return self._stores[dataset]

    def _regenerate_output(self, dataset: str) -> bool:
        """Rebuild output cache, write service.json if content changed. Returns True if changed."""
        with self._lock:
            entries = self._entries.get(dataset, {})
            output = [self._entry_to_output(e) for e in entries.values()]
            old_output = self._output_cache.get(dataset)
            changed = output != old_output
            self._output_cache[dataset] = output

        if changed:
            self._get_store(dataset).write_service_json(output)
            if self._on_service_changed:
                self._on_service_changed(dataset)
        return changed

    def _entry_to_output(self, entry: RegistryEntry) -> dict:
        """Convert a RegistryEntry to service.json output format.

        Output schema: {id, type, name, description, metadata, owner_id?}
          - description: system-generated; used by taxonomy build (LLM text input)
          - metadata:    for A2A = full agent card; for generic = {url?, inputSchema?}
          - owner_id:    present iff the entry has one (auth-required namespace);
                         absent for legacy / anonymous / user_config entries —
                         keeps the on-disk JSON byte-equal to pre-auth output
                         when no auth has happened yet.
        """
        if entry.type == "skill" and entry.skill_data:
            sd = entry.skill_data
            out = {
                "id": entry.service_id,
                "type": "skill",
                "name": sd.name,
                "description": sd.description,
                "metadata": {
                    "skill_path": sd.skill_path,
                    "license": sd.license,
                    "files": sd.files,
                },
            }
        elif entry.type == "generic" and entry.service_data:
            sd = entry.service_data
            metadata: dict = {}
            if sd.inputSchema:
                metadata["inputSchema"] = sd.inputSchema
            if sd.url:
                metadata["url"] = sd.url
            out = {
                "id": entry.service_id,
                "type": "generic",
                "name": sd.name,
                "description": sd.description,
                "metadata": metadata,
            }
        elif entry.type == "a2a" and entry.agent_card:
            card = entry.agent_card
            out = {
                "id": entry.service_id,
                "type": "a2a",
                "name": card.name,
                "description": build_description(card),   # agent desc + skills (for taxonomy build)
                "metadata": card.model_dump(exclude_none=True),
            }
        else:
            # a2a with unresolved card (URL fetch failed)
            out = {
                "id": entry.service_id,
                "type": "a2a",
                "name": entry.service_id,
                "description": f"Unresolved agent card: {entry.agent_card_url or 'unknown'}",
                "metadata": {},
            }
        # Expose owner_id at the wrapper top level ONLY when present, so:
        #  (a) the backward-compat lockfile test against pre-auth output
        #      still passes (anon entries stay byte-equal), and
        #  (b) auth-required entries surface their owner to clients (the
        #      SDK can use this to render "owned by me" UI hints).
        if entry.owner_id:
            out["owner_id"] = entry.owner_id
        return out

    # -----------------------------------------------------------------------
    # Internal — taxonomy state
    # -----------------------------------------------------------------------

    def _init_taxonomy_state(self, dataset: str) -> TaxonomyState:
        """Compute initial taxonomy state on startup and cache it."""
        state = self._compute_taxonomy_state(dataset)
        with self._lock:
            self._taxonomy_states[dataset] = state
        return state

    def _compute_taxonomy_state(self, dataset: str) -> TaxonomyState:
        """Compare current service hash against build_config.json's stored hash."""
        taxonomy_dir      = self.dataset_dir(dataset) / "taxonomy"
        build_config_path = taxonomy_dir / BUILD_CONFIG_FILE
        taxonomy_path     = taxonomy_dir / TAXONOMY_FILE
        class_path        = taxonomy_dir / CLASS_FILE

        # A2XSearch opens all three files; a half-written build must read as
        # NONEXISTENT, not AVAILABLE, or the search path raises FileNotFoundError.
        if not (build_config_path.exists()
                and taxonomy_path.exists()
                and class_path.exists()):
            return TaxonomyState.NONEXISTENT

        stored_hash = _read_build_hash(build_config_path)
        if stored_hash is None:
            return TaxonomyState.NONEXISTENT

        with self._lock:
            current_services = self._output_cache.get(dataset, [])
        current_hash = _compute_build_hash(current_services)

        return TaxonomyState.AVAILABLE if current_hash == stored_hash else TaxonomyState.UNAVAILABLE

    def _mark_taxonomy_stale(self, dataset: str):
        """Mark taxonomy STALE after a CRUD operation (only if currently AVAILABLE)."""
        with self._lock:
            if self._taxonomy_states.get(dataset) == TaxonomyState.AVAILABLE:
                self._taxonomy_states[dataset] = TaxonomyState.STALE

    # -----------------------------------------------------------------------
    # Dataset lifecycle
    # -----------------------------------------------------------------------

    def create_dataset(
        self,
        name: str,
        embedding_model: Optional[str] = None,
        formats: Optional[Dict[str, Any]] = None,
        auth_required: bool = False,
    ) -> Path:
        """Create a new empty dataset directory with vector + register configs.

        Args:
            name: Dataset folder name under ``database/``.
            embedding_model: Vector embedding model key. ``None`` resolves
                to ``vector.utils.embedding.DEFAULT_EMBEDDING_MODEL``.
            formats: Per-type min_version map. Defaults to all three types
                at ``v0.0``. Unknown types / versions are silently dropped.
            auth_required: When ``True``, mutations on this dataset will
                require a valid API key with namespace access (enforced at
                the router/dependency layer). Default ``False`` preserves
                the legacy anonymous behavior for back-compat — every
                dataset created before this parameter existed reads back
                as ``required: false`` (from ``RegistryStore.load_auth_config``
                missing-file default).

        Returns the dataset directory path.
        Raises ValueError if the dataset already exists, or if a non-default
        ``formats`` normalizes to an empty dict (which would reject every
        registration).
        """
        validate_dataset_name(name)
        ds_dir = self.dataset_dir(name)
        if ds_dir.exists():
            raise ValueError(f"Dataset '{name}' already exists")
        if embedding_model is None:
            embedding_model = DEFAULT_EMBEDDING_MODEL
        # Validate formats first so we fail fast before touching disk.
        normalized = self._normalize_or_default_formats(formats)
        self._init_dataset_files(name, embedding_model, normalized, auth_required)
        logger.info("Created dataset '%s' (embedding: %s, formats: %s, auth_required: %s)",
                    name, embedding_model, normalized, auth_required)
        return ds_dir

    def _normalize_or_default_formats(
        self, formats: Optional[Dict[str, Any]],
    ) -> Dict[str, str]:
        """Resolve a caller-supplied ``formats`` arg to a usable map.

        - ``None`` → defaults (all three types at v0.0)
        - dict → normalized via ``normalize_format_config``; raises if the
          result is empty (would reject every registration)
        """
        if formats is None:
            return dict(DEFAULT_FORMAT_CONFIG)
        normalized = normalize_format_config(formats)
        if not normalized:
            raise ValueError(
                "formats must declare at least one valid type/version. "
                f"Supported types: {list(SUPPORTED_SERVICE_TYPES)}")
        return normalized

    def _init_dataset_files(
        self,
        name: str,
        embedding_model: str,
        formats: Dict[str, str],
        auth_required: bool = False,
    ) -> None:
        """Idempotent: create the dataset dir + write the per-dataset configs.

        Single source of truth for "what files make a dataset valid"
        (used by both ``create_dataset`` happy-path and
        ``_ensure_dataset_initialized``'s reconcile fallback). Never
        clobbers an existing config file, so:

        - manually-set embedding models survive an auto-init (e.g. user
          ran ``POST /vector-config`` before the first register)
        - manually-restricted formats survive an auto-init (e.g. user
          ran ``POST /register-config`` before the first register)
        - the ``auth_config.json`` file is only written here when the
          caller explicitly requested ``auth_required=True``. If they
          didn't (the default), we leave the file absent — which the
          loader interprets as ``required: false`` — preserving the
          backward-compat invariant for every legacy dataset on disk.
        """
        validate_dataset_name(name)
        ds_dir = self.dataset_dir(name)
        ds_dir.mkdir(parents=True, exist_ok=True)
        (ds_dir / "query").mkdir(exist_ok=True)
        if not (ds_dir / "vector_config.json").exists():
            self.set_vector_config(name, embedding_model)
        if not (ds_dir / "register_config.json").exists():
            self.set_register_config(name, formats)
        if auth_required and not (ds_dir / "auth_config.json").exists():
            self._get_store(name).write_auth_config(required=True)
            self._auth_required_cache[name] = True

    def delete_dataset(self, name: str) -> None:
        """Delete a dataset directory and all internal caches.

        Raises ValueError if the dataset directory does not exist.

        The name is validated with ``enforce_max_length=False``: the length cap
        is a creation-input policy, and a legacy dataset whose name exceeds it
        is still listed/readable — it must therefore also be deletable.
        ``dataset_dir`` keeps the path-safety and containment checks.
        """
        import shutil
        validate_dataset_name(name, enforce_max_length=False)
        ds_dir = self.dataset_dir(name)
        if not ds_dir.exists():
            raise ValueError(f"Dataset '{name}' does not exist")
        with self._lock:
            self._entries.pop(name, None)
            self._output_cache.pop(name, None)
            self._taxonomy_states.pop(name, None)
            self._stores.pop(name, None)
            self._format_configs.pop(name, None)
            self._auth_required_cache.pop(name, None)
            self._lease_config_cache.pop(name, None)
        shutil.rmtree(ds_dir)
        logger.info("Deleted dataset '%s'", name)

    # -----------------------------------------------------------------------
    # Per-namespace auth gating (Phase A: storage + read; enforcement in Phase D)
    # -----------------------------------------------------------------------

    def is_auth_required(self, dataset: str) -> bool:
        """Return whether mutations on ``dataset`` require an authenticated caller.

        Lazy: reads ``auth_config.json`` once per dataset and caches the
        boolean. Missing file → ``False`` (backward-compat default — every
        dataset created before this code shipped reads as anonymous).
        Cache is invalidated by :meth:`set_auth_config` and
        :meth:`delete_dataset`. Pre-Phase D, no caller actually enforces
        this; the helper is wired in here so storage + service stay in
        sync regardless of router timing.
        """
        cached = self._auth_required_cache.get(dataset)
        if cached is not None:
            return cached
        # Don't bother reading disk if the dataset isn't even there — treat
        # as anonymous; the caller will get a 404 elsewhere.
        # ``dataset_dir`` (not a raw join) so a caller-supplied name cannot
        # probe directories outside the registry root: an unsafe name raises
        # ValueError, which the router maps to 400 — the read path must not
        # perform unvalidated I/O outside ``database_dir``.
        if not self.dataset_dir(dataset).exists():
            return False
        cfg = self._get_store(dataset).load_auth_config()
        required = bool(cfg.get("required", False))
        self._auth_required_cache[dataset] = required
        return required

    def set_auth_config(self, dataset: str, required: bool) -> Dict[str, Any]:
        """Toggle the ``auth_required`` flag on an existing dataset.

        Admin-only at the router layer. Writes ``auth_config.json`` and
        invalidates the in-memory cache so the next request reads the new
        value. Returns the persisted config dict.
        """
        if not self.dataset_dir(dataset).exists():
            raise ValueError(f"Dataset '{dataset}' does not exist")
        self._get_store(dataset).write_auth_config(required=required)
        self._auth_required_cache[dataset] = bool(required)
        return {"required": bool(required), "schema_version": 1}

    # -----------------------------------------------------------------------
    # Per-namespace heartbeat / lease gating (storage + read; enforcement in
    # heartbeat module + router layer)
    # -----------------------------------------------------------------------

    def get_lease_config(self, dataset: str) -> Dict[str, Any]:
        """Return the heartbeat lease config for ``dataset``.

        Lazy: reads ``lease_config.json`` once per dataset and caches.
        Missing file → ``{"enabled": False, ...}`` (backward-compat default —
        every dataset created before this code shipped reads as
        no-heartbeat-supported). Cache invalidated by ``set_lease_config``
        and ``delete_dataset``. Identical shape to ``is_auth_required``
        cache pattern.
        """
        cached = self._lease_config_cache.get(dataset)
        if cached is not None:
            return cached
        # Don't read disk for nonexistent datasets — caller hits 404 elsewhere.
        # ``dataset_dir`` validates the name first, so an unsafe name can never
        # turn this probe into I/O outside ``database_dir``.
        if not self.dataset_dir(dataset).exists():
            from .store import LEASE_CONFIG_DEFAULT
            return dict(LEASE_CONFIG_DEFAULT)
        cfg = self._get_store(dataset).load_lease_config()
        self._lease_config_cache[dataset] = cfg
        return cfg

    def set_lease_config(
        self, dataset: str, *,
        enabled: bool, min_ttl: int, max_ttl: int, grace_period: int,
    ) -> Dict[str, Any]:
        """Toggle / configure the heartbeat lease policy on a dataset.

        Admin-only at the router layer. Writes ``lease_config.json`` (with
        bound sanity in store layer), invalidates the cache, returns the
        persisted config. Bound validation errors propagate as ``ValueError``
        → 400 via the existing ``_run`` mapper.
        """
        if not self.dataset_dir(dataset).exists():
            raise ValueError(f"Dataset '{dataset}' does not exist")
        self._get_store(dataset).write_lease_config(
            enabled=enabled, min_ttl=min_ttl, max_ttl=max_ttl,
            grace_period=grace_period,
        )
        cfg = {
            "enabled": bool(enabled),
            "min_ttl": int(min_ttl),
            "max_ttl": int(max_ttl),
            "grace_period": int(grace_period),
            "schema_version": 1,
        }
        self._lease_config_cache[dataset] = cfg
        return cfg

    # -----------------------------------------------------------------------
    # Internal — unified format validation
    # -----------------------------------------------------------------------

    def get_register_config(self, dataset: str) -> Dict[str, str]:
        """Return the effective ``{type: min_version}`` map for a dataset.

        Resolution order:
          1. cached in-memory copy (if already read this session)
          2. ``<dataset>/register_config.json`` (normalized; unknown types dropped)
          3. default — all three types allowed from ``v0.0``
        Missing file → returns defaults AND caches them (does not write).
        """
        with self._lock:
            cached = self._format_configs.get(dataset)
        if cached is not None:
            return dict(cached)
        cfg = self._get_store(dataset).load_register_config()
        if cfg is None:
            cfg = dict(DEFAULT_FORMAT_CONFIG)
        with self._lock:
            self._format_configs[dataset] = dict(cfg)
        return dict(cfg)

    def get_vector_config(self, dataset: str) -> Dict[str, Any]:
        """Return ``{embedding_model, embedding_dim}`` for a dataset.

        If ``vector_config.json`` is missing, returns the system default
        without writing it (callers can use this to render a "current
        effective" view without forcing a write).
        """
        cfg = self._get_store(dataset).load_vector_config()
        if cfg is not None:
            return dict(cfg)
        return {
            "embedding_model": DEFAULT_EMBEDDING_MODEL,
            "embedding_dim": EMBEDDING_MODELS[DEFAULT_EMBEDDING_MODEL]["dim"],
        }

    def set_vector_config(
        self,
        dataset: str,
        embedding_model: Optional[str] = None,
        embedding_dim: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Persist a new embedding config for a dataset.

        Resolves ``embedding_dim`` from the ``EMBEDDING_MODELS`` table when
        only ``embedding_model`` is provided; raises ``ValueError`` if the
        model is unknown and no explicit dim was given.

        The caller is responsible for triggering any vector-index rebuild
        side effects (e.g. ``SearchService.schedule_vector_sync``).
        """
        model_name = embedding_model or DEFAULT_EMBEDDING_MODEL
        info = EMBEDDING_MODELS.get(model_name)
        dim = info["dim"] if info else embedding_dim
        if dim is None:
            raise ValueError(
                f"Unknown embedding model '{model_name}'; provide embedding_dim explicitly"
            )
        self._get_store(dataset).write_vector_config(model_name, dim)
        return {"embedding_model": model_name, "embedding_dim": dim}

    def set_register_config(self, dataset: str, formats: Dict[str, Any]) -> Dict[str, str]:
        """Persist a new ``formats`` mapping for a dataset.

        Unknown types / versions are silently dropped (see ``normalize_format_config``).
        If the resulting map is empty, raises ``ValueError`` — a dataset with
        no allowed formats would reject every registration.
        """
        cfg = normalize_format_config(formats)
        if not cfg:
            raise ValueError(
                "formats must declare at least one valid type with a known version; "
                f"supported types: {list(SUPPORTED_SERVICE_TYPES)}")
        self._get_store(dataset).write_register_config(cfg)
        with self._lock:
            self._format_configs[dataset] = dict(cfg)
        return dict(cfg)

    def _require_type_allowed(self, dataset: str, service_type: str) -> str:
        """Ensure ``service_type`` is allowed by the dataset config; return its min_version."""
        cfg = self.get_register_config(dataset)
        if service_type not in cfg:
            raise ValueError(
                f"Service type '{service_type}' is not allowed for dataset '{dataset}'. "
                f"Allowed: {sorted(cfg.keys())}")
        return cfg[service_type]

    def _require_valid(self, dataset: str, service_type: str, payload: Any) -> ValidationResult:
        """Validate or raise ValueError. Returns the passing ValidationResult."""
        min_version = self._require_type_allowed(dataset, service_type)
        # Legacy override: fixed a2a allow-list from constructor wins for a2a.
        if service_type == "a2a" and self._allowed_a2a_versions is not None:
            result = validate_agent_card(payload, self._allowed_a2a_versions)
        else:
            result = validate_service(service_type, payload, min_version)
        if not result.valid:
            raise ValueError(
                f"{service_type} payload failed validation for dataset '{dataset}': "
                + "; ".join(result.errors))
        if result.warnings:
            logger.info("%s payload passed as %s (%s) with warnings: %s",
                        service_type, result.matched_version, dataset,
                        "; ".join(result.warnings))
        return result

    def _validate_entry(self, dataset: str, entry: RegistryEntry,
                        skip_a2a_url_only: bool = False) -> Optional[ValidationResult]:
        """Startup-side validation. Returns None when validation is skipped
        (e.g. an A2A entry whose card has not yet been fetched).
        """
        cfg = self.get_register_config(dataset)
        if entry.type not in cfg:
            return ValidationResult(
                valid=False, service_type=entry.type,
                errors=[f"service type '{entry.type}' not allowed in dataset '{dataset}'"])
        min_version = cfg[entry.type]

        if entry.type == "a2a":
            if entry.agent_card is None:
                # URL-only entries are validated after the fetch phase.
                return None if skip_a2a_url_only else ValidationResult(
                    valid=False, service_type="a2a",
                    errors=["agent_card not present (URL fetch not yet completed)"])
            if self._allowed_a2a_versions is not None:
                return validate_agent_card(entry.agent_card, self._allowed_a2a_versions)
            return validate_service("a2a", entry.agent_card, min_version)

        if entry.type == "generic" and entry.service_data:
            payload = {
                "name": entry.service_data.name,
                "description": entry.service_data.description,
            }
            return validate_service("generic", payload, min_version)

        if entry.type == "skill" and entry.skill_data:
            payload = {
                "name": entry.skill_data.name,
                "description": entry.skill_data.description,
            }
            return validate_service("skill", payload, min_version)

        return ValidationResult(
            valid=False, service_type=entry.type,
            errors=["entry has no payload to validate"])

    def _fetch_agent_cards_parallel(self, url_entries: List[tuple]):
        with ThreadPoolExecutor(max_workers=_AGENT_CARD_WORKERS) as executor:
            futures = {
                executor.submit(fetch_agent_card, entry.agent_card_url): (dataset, entry)
                for dataset, entry in url_entries
            }
            for future in as_completed(futures):
                dataset, entry = futures[future]
                try:
                    card = future.result()
                    with self._lock:
                        entry.agent_card = card
                    logger.info("Fetched agent card '%s' from %s", entry.service_id, entry.agent_card_url)
                except Exception as e:
                    if entry.agent_card:
                        logger.warning("Failed to fetch %s, using cached snapshot: %s", entry.agent_card_url, e)
                    else:
                        logger.warning("Failed to fetch %s, no cache: %s", entry.agent_card_url, e)

    # -----------------------------------------------------------------------
    # Internal — dataset discovery / global config
    # -----------------------------------------------------------------------

    def _safe_dataset_dirs(self) -> List[Path]:
        """Dataset directories directly under ``database_dir``, unsafe ones skipped.

        Discovery/read paths must not abort on a legacy directory name
        (leading/trailing spaces, ``:``, a Windows device name) or on a
        symlink pointing outside the root: log a warning and move on, so the
        remaining datasets still load instead of the service failing to
        start.
        """
        if not self._database_dir.exists():
            return []
        out: List[Path] = []
        for d in sorted(self._database_dir.iterdir()):
            if not d.is_dir():
                continue
            try:
                self.dataset_dir(d.name)
            except ValueError as exc:
                logger.warning("Skipping dataset directory %r: %s", d.name, exc)
                continue
            out.append(d)
        return out

    def _discover_datasets(self) -> List[str]:
        """Dataset names under ``database_dir``, in alphabetical order.

        Only directories carrying a dataset marker count as datasets, so the
        shared ChromaDB store (``chroma_dir()``) and stray directories are not
        reported. Directories that are not a plain segment or that resolve
        outside ``database_dir`` are skipped (and logged) by
        :meth:`_safe_dataset_dirs`, so one odd entry on disk cannot make
        listing fail for every other dataset.
        """
        return [
            d.name for d in self._safe_dataset_dirs()
            if self._has_registration_config(d)
        ]


# ---------------------------------------------------------------------------
# Module-level utilities
# ---------------------------------------------------------------------------

def _compute_build_hash(services: List[dict]) -> str:
    """Hash name+description pairs only, order-independent.

    Only these two fields are used by taxonomy build (LLM classification),
    so only they should trigger a rebuild when changed.
    """
    pairs = sorted((s["name"], s.get("description", "")) for s in services)
    return hashlib.sha256(json.dumps(pairs, ensure_ascii=False).encode()).hexdigest()


def _read_build_hash(build_config_path: Path) -> Optional[str]:
    """Read service_hash from build_config.json, or None if absent/invalid."""
    try:
        with open(build_config_path, "r", encoding="utf-8") as f:
            return json.load(f).get("service_hash")
    except (json.JSONDecodeError, OSError):
        return None


# ===========================================================================
# RegistryTableService — SQL-backed generic CRUD over named registries
# ===========================================================================
#
# Routes each named registry to its physical table via registry_meta
# (name → kind → table). Provides create_registry / register / patch /
# deregister / query for the service / image / instance kinds.
#
# Pure recorder: no auth, no heartbeat, no external calls. Business logic
# lives in the image / instance modules which call this service for
# persistence. The existing RegistryService above remains the A2X
# forward-compat layer (file-based multi-dataset); this class is the
# internal SQL-backed CRUD surface used by image / instance management.

# Valid kinds and their physical table names (table name == kind).
_VALID_KINDS = frozenset(("service", "image", "instance"))

# Promoted (hot) columns per kind — stored as real indexed columns.
# Everything else in an entry goes into the `data` JSON blob.
_KIND_PROMOTED: Dict[str, tuple] = {
    "service": ("type", "source", "name", "description"),
    "image": ("name", "framework", "version", "version_key", "is_default", "uploaded_by"),
    "instance": ("kind", "framework", "framework_version", "node", "user"),
}

# Per-kind column layout for INSERT and ON-CONFLICT UPDATE.
# insert_cols includes service_id + promoted + data (+ timestamps for service).
# update_cols is the subset refreshed on upsert (excludes service_id and
# created_at so the original creation time is preserved).
_KIND_LAYOUT: Dict[str, Dict[str, tuple]] = {
    "service": {
        "insert_cols": (
            "service_id", "type", "source", "name", "description",
            "data", "created_at", "updated_at",
        ),
        "update_cols": (
            "type", "source", "name", "description", "data", "updated_at",
        ),
    },
    "image": {
        "insert_cols": (
            "service_id", "name", "framework", "version",
            "version_key", "is_default", "uploaded_by", "data",
        ),
        "update_cols": (
            "name", "framework", "version",
            "version_key", "is_default", "uploaded_by", "data",
        ),
    },
    "instance": {
        "insert_cols": (
            "service_id", "kind", "framework", "framework_version",
            "node", "user", "data",
        ),
        "update_cols": (
            "kind", "framework", "framework_version", "node", "user", "data",
        ),
    },
}


def _quote_col(col: str) -> str:
    """Quote a column name for SQL (handles reserved words like 'user').

    Double-quotes are standard SQL identifier quoting; SQLite accepts them.
    """
    return f'"{col}"'


def _sql_order_item(item: str) -> str:
    """Translate a ``"<field> <asc|desc>"`` order item to an SQL ORDER BY fragment.

    ``field`` is a promoted column or a ``data.<key>`` reference (mapped to
    ``json_extract(data, '$.<key>')``, mirroring the etcd backend which reads
    the key from the flattened row dict). A missing / unrecognised direction
    falls back to ASC. Safe because callers pass fixed per-kind constants,
    never user input.
    """
    parts = item.split()
    field = parts[0]
    direction = parts[1].upper() if len(parts) > 1 else "ASC"
    if direction not in ("ASC", "DESC"):
        direction = "ASC"
    if field.startswith("data."):
        field_sql = f"json_extract(data, '$.{field[len('data.'):]}')"
    else:
        field_sql = _quote_col(field)
    return f"{field_sql} {direction}"


def _build_upsert_sql(table: str, insert_cols: tuple, update_cols: tuple) -> str:
    """Build an INSERT ... ON CONFLICT DO UPDATE upsert statement.

    The column names come from the internal _KIND_LAYOUT constant (never
    from external input), so embedding them in SQL is safe. All values are
    passed as parameterized placeholders by the caller.
    """
    col_list = ", ".join(_quote_col(c) for c in insert_cols)
    placeholders = ", ".join("?" for _ in insert_cols)
    set_clause = ", ".join(
        f"{_quote_col(c)}=excluded.{_quote_col(c)}" for c in update_cols
    )
    return (
        f"INSERT INTO {table} (registry, {col_list}) VALUES (?, {placeholders}) "
        f"ON CONFLICT(registry, service_id) DO UPDATE SET {set_clause}"
    )


def _row_to_entry(row: dict) -> dict:
    """Convert a raw DB row dict to an entry dict.

    Drops the internal `registry` column and parses the `data` JSON string
    back to a dict so callers see a clean merged entry.
    """
    entry = {k: v for k, v in row.items() if k != "registry"}
    raw_data = entry.get("data")
    if isinstance(raw_data, str):
        entry["data"] = json.loads(raw_data)
    return entry


class RegistryTableService(TableRepo):
    """SQL-backed generic CRUD over named registries.

    Routes each named registry to its physical table via registry_meta
    (name -> kind -> table). Provides create_registry / register / patch /
    deregister / query for the service / image / instance kinds.

    Pure recorder: no auth, no heartbeat, no external calls. The image and
    instance modules inject this service for persistence and layer their own
    business logic on top.

    Satisfies the ``TableRepo`` interface structurally; ``image`` / ``instance``
    depend only on that interface, so an ``EtcdTableRepo`` can be injected
    instead without touching them.
    """

    __slots__ = ("_backend",)

    def __init__(self, backend: "Backend") -> None:
        self._backend = backend

    # ------------------------------------------------------------------
    # registry_meta management
    # ------------------------------------------------------------------

    def create_registry(self, name: str, kind: str) -> None:
        """Idempotently register (name -> kind) in registry_meta.

        Re-registering the same (name, kind) is a no-op. An unknown kind
        raises ValidationError.
        """
        if kind not in _VALID_KINDS:
            raise ValidationError(f"unknown kind: {kind!r}")
        self._backend.execute(
            "INSERT OR IGNORE INTO registry_meta(registry, kind) VALUES (?, ?)",
            (name, kind),
        )

    def list_registries(self) -> Dict[str, str]:
        """Return {name: kind} for all registered registries."""
        rows = self._backend.query(
            "SELECT registry, kind FROM registry_meta"
        )
        return {r["registry"]: r["kind"] for r in rows}

    def get_kind(self, name: str) -> Optional[str]:
        """Return kind for name, or None if not registered."""
        rows = self._backend.query(
            "SELECT kind FROM registry_meta WHERE registry=?",
            (name,),
        )
        return rows[0]["kind"] if rows else None

    def _require_kind(self, name: str) -> str:
        """Return kind for name; raise NotFoundError if not registered."""
        kind = self.get_kind(name)
        if kind is None:
            raise NotFoundError(f"registry '{name}' not found")
        return kind

    # ------------------------------------------------------------------
    # register (upsert)
    # ------------------------------------------------------------------

    def register(self, name: str, entry: dict) -> dict:
        """Upsert entry by service_id in the registry's physical table.

        Extracts promoted columns and the `data` JSON blob from the entry,
        builds a parameterized upsert, then returns the stored row as a
        merged entry dict. Raises NotFoundError if the registry is unknown,
        ValidationError if the entry lacks service_id.
        """
        kind = self._require_kind(name)
        sid = entry.get("service_id")
        if not sid:
            raise ValidationError("entry missing service_id")

        layout = _KIND_LAYOUT[kind]
        promoted = _KIND_PROMOTED[kind]
        data_json = json.dumps(entry.get("data", {}), ensure_ascii=False)
        ts = now_iso()

        # Build column -> value for all insert columns (plus registry).
        val_map: Dict[str, Any] = {
            "registry": name,
            "service_id": sid,
            "data": data_json,
        }
        for col in promoted:
            val_map[col] = entry.get(col)
        if "created_at" in layout["insert_cols"]:
            val_map["created_at"] = ts
            val_map["updated_at"] = ts

        insert_cols = layout["insert_cols"]
        # Values: registry first, then insert_cols in order.
        values = (val_map["registry"],) + tuple(
            val_map[c] for c in insert_cols
        )
        sql = _build_upsert_sql(kind, insert_cols, layout["update_cols"])
        self._backend.execute(sql, values)
        return self._fetch_one(kind, name, sid)

    # ------------------------------------------------------------------
    # patch (partial update)
    # ------------------------------------------------------------------

    def patch(self, name: str, service_id: str, fields: dict) -> dict:
        """Partially update a row's promoted columns and/or data.

        Only keys in the kind's promoted set or `data` are accepted; unknown
        keys raise ValidationError. For the service kind, updated_at is
        refreshed. Raises NotFoundError if the registry or row is absent.
        """
        kind = self._require_kind(name)
        if not fields:
            raise ValidationError("fields must not be empty")

        promoted = _KIND_PROMOTED[kind]
        allowed = set(promoted) | {"data"}
        for col in fields:
            if col not in allowed:
                raise ValidationError(f"cannot patch unknown column: {col!r}")

        # Existence check (also covers NotFoundError for missing row).
        self._fetch_one(kind, name, service_id)

        set_parts = []
        args: list = []
        for col, val in fields.items():
            if col == "data":
                args.append(json.dumps(val, ensure_ascii=False))
            else:
                args.append(val)
            set_parts.append(f"{_quote_col(col)}=?")

        # Refresh updated_at for service kind (has timestamps).
        if "created_at" in _KIND_LAYOUT[kind]["insert_cols"]:
            set_parts.append('"updated_at"=?')
            args.append(now_iso())

        args.extend([name, service_id])
        sql = (
            f"UPDATE {kind} SET {', '.join(set_parts)} "
            f"WHERE registry=? AND service_id=?"
        )
        self._backend.execute(sql, tuple(args))
        return self._fetch_one(kind, name, service_id)

    # ------------------------------------------------------------------
    # deregister (idempotent delete)
    # ------------------------------------------------------------------

    def deregister(self, name: str, service_id: str) -> bool:
        """Delete a row by service_id. Returns True if deleted, False if absent.

        Unknown registry or missing row both yield False (idempotent).
        """
        kind = self.get_kind(name)
        if kind is None:
            return False
        existing = self._backend.query(
            f"SELECT 1 FROM {kind} WHERE registry=? AND service_id=?",
            (name, service_id),
        )
        if not existing:
            return False
        self._backend.execute(
            f"DELETE FROM {kind} WHERE registry=? AND service_id=?",
            (name, service_id),
        )
        return True

    # ------------------------------------------------------------------
    # query (read with optional equality filter)
    # ------------------------------------------------------------------

    def query(self, name: str, query_filter: Optional[dict] = None) -> List[dict]:
        """Return rows for the registry, optionally filtered by hot columns.

        Filter keys must be in the kind's promoted set or `service_id`;
        unknown keys raise ValidationError. An unknown registry yields an
        empty list (no error). Each row is returned as a merged entry dict
        (promoted columns + parsed data JSON).
        """
        kind = self.get_kind(name)
        if kind is None:
            return []

        where, args = self._build_where(name, kind, query_filter)
        sql = f"SELECT * FROM {kind} WHERE {where}"
        rows = self._backend.query(sql, tuple(args))
        return [_row_to_entry(r) for r in rows]

    def query_paginated(
        self,
        name: str,
        query_filter: Optional[dict] = None,
        only_status: Optional[str] = None,
        order_by: Sequence[str] = (),
        limit: int = -1,
        offset: int = 0,
    ) -> tuple[list[dict], int]:
        """Return (rows, total) with optional ordering and pagination.

        ``order_by`` is a structured sequence of ``"<field> <asc|desc>"`` items
        (callers pass fixed per-kind constants, never user input). A
        ``data.<key>`` field is translated to ``json_extract(data, '$.key')``
        for the SQL backend; the etcd backend reads it from the flattened row.

        ``only_status`` keeps only rows whose persisted ``data.status``
        equals the value; a missing ``data.status`` (legacy schema) defaults
        to ``运行`` via ``COALESCE`` (used for the instance
        ``include_unhealthy=False`` push-down). ``None`` keeps all rows.

        When ``limit > 0``, ``LIMIT/OFFSET`` is appended and ``total`` is
        the count of all rows matching the filter (before pagination).
        When ``limit <= 0``, all rows are returned and ``total`` equals
        ``len(rows)`` (no separate COUNT query).
        """
        kind = self.get_kind(name)
        if kind is None:
            return [], 0

        where, args = self._build_where(name, kind, query_filter)
        status_sql, status_args = self._status_where(only_status)
        where += status_sql
        args += status_args

        sql = f"SELECT * FROM {kind} WHERE {where}"
        count_args = tuple(args)
        if order_by:
            order_clause = ", ".join(_sql_order_item(o) for o in order_by)
            sql += f" ORDER BY {order_clause}"
        if limit > 0:
            sql += " LIMIT ? OFFSET ?"
            args = args + [limit, offset]

        rows = self._backend.query(sql, tuple(args))
        entries = [_row_to_entry(r) for r in rows]

        if limit > 0:
            total = self._count_where(kind, where, count_args)
        else:
            total = len(entries)
        return entries, total

    def count(
        self,
        name: str,
        query_filter: Optional[dict] = None,
        only_status: Optional[str] = None,
    ) -> int:
        """Filtered row count without materializing or sorting rows.

        ``only_status`` semantics match ``query_paginated`` (missing
        ``data.status`` defaults to 运行). Unknown registry → 0.
        """
        kind = self.get_kind(name)
        if kind is None:
            return 0
        where, args = self._build_where(name, kind, query_filter)
        status_sql, status_args = self._status_where(only_status)
        return self._count_where(
            kind, where + status_sql, tuple(args + status_args)
        )

    @staticmethod
    def _status_where(only_status: Optional[str]) -> tuple[str, list]:
        """WHERE fragment + args for the persisted-status push-down."""
        if only_status is None:
            return "", []
        return (
            " AND COALESCE(json_extract(data, '$.status'), '运行') = ?",
            [only_status],
        )

    def _count_where(
        self, kind: str, where: str, args: tuple,
    ) -> int:
        """Return the count of rows matching the given WHERE clause."""
        rows = self._backend.query(
            f"SELECT COUNT(*) AS c FROM {kind} WHERE {where}",
            args,
        )
        return rows[0]["c"] if rows else 0

    def _build_where(
        self, name: str, kind: str, filter: Optional[dict] = None,
    ) -> tuple[str, list]:
        """Build a WHERE clause string and args list from a filter dict.

        Returns ``("registry=? AND col1=? ...", [name, val1, ...])``.
        """
        parts = ["registry=?"]
        args: list = [name]
        if filter:
            allowed = set(_KIND_PROMOTED[kind]) | {"service_id"}
            for col, val in filter.items():
                # data.<key> 过滤键：匹配 JSON 内部字段（与 order_by 的
                # data.<key> 引用同约定；键名来自固定调用点，非用户输入）。
                if col.startswith("data.") and len(col) > len("data."):
                    key = col[len("data."):]
                    parts.append(f"json_extract(data, '$.{key}')=?")
                    args.append(val)
                    continue
                if col not in allowed:
                    raise ValidationError(
                        f"cannot filter on unknown column: {col!r}"
                    )
                parts.append(f"{_quote_col(col)}=?")
                args.append(val)
        return " AND ".join(parts), args

    # ------------------------------------------------------------------
    # internal fetch
    # ------------------------------------------------------------------

    def _fetch_one(self, kind: str, name: str, sid: str) -> dict:
        """Fetch a single row and return it as a merged entry dict.

        Raises NotFoundError if the row does not exist.
        """
        rows = self._backend.query(
            f"SELECT * FROM {kind} WHERE registry=? AND service_id=?",
            (name, sid),
        )
        if not rows:
            raise NotFoundError(
                f"{kind} '{sid}' not found in registry '{name}'"
            )
        return _row_to_entry(rows[0])
