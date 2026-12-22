"""ImageService -- image management business logic (name 主键).

Responsibilities:
- ``register_image``: insert one row (name+version, idempotent upsert);
  write ``version_key`` and ``uploaded_by`` as promoted columns; store flat
  ``data`` JSON (no ``rootfs`` wrapper); auto-set ``is_default`` when the
  name has no default yet. New §6 fields (``description`` /
  ``package_path`` / ``image_archive_path`` / ``access_mode``) live inside
  ``data``.
- ``ensure_system_image``: create or refresh the single system-owned
  (``uploaded_by="system"``) row for a name; replaces it when its version
  or spec changes, so a built-in image never keeps stale metadata.
- ``query``: return **flat** rows (one row per name version) with optional
  ``name`` / ``framework`` / ``uploaded_by`` filters and SQL-side pagination
  (``LIMIT/OFFSET``). Returns ``(rows, total)`` tuple.
- ``update_image``: partially update mutable fields of one row (§8) -
  ``framework`` as a promoted column, the rest merged into ``data``
  read-modify-write (refreshing ``data.update_time``); primary key /
  ``is_default`` untouched. A framework-only patch leaves ``data`` (and
  ``update_time``) unchanged.
- ``deregister``: verify no in-use instances; delete repo image file (stub)
  and delete the row; promote the latest remaining version to default.
- ``set_default`` / ``get_default_version``: default-version management
  (one default per name).
- ``resolve_launch_spec``: assemble flat launch spec for the gateway.

System-owned rows (``uploaded_by="system"``) are authoritative built-ins: the
public write paths (``register_image`` / ``deregister`` / ``update_image``)
refuse to overwrite, delete, or patch them, so a management-plane call can
never break the seeded carrier. Refreshing a system row is reserved for
``ensure_system_image`` (which writes with ``uploaded_by="system"``).

In-use check: instance rows still carry ``framework`` / ``framework_version``
(instance contract unchanged this batch), so an image is "in use" when an
instance references its display ``framework`` + ``version``. Renaming the
``framework`` of an in-use image is rejected,
so a rename can never orphan instance references.

Persistence goes through ``RegistryTableService``; this service does not
hold a backend/store directly.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Tuple

from a2x_registry.common.ids import image_sid, now_iso
from a2x_registry.register.pagination import (
    MAX_PAGE_SIZE_DEFAULT,
    check_page_size,
    check_total_size,
)
from a2x_registry.register.table_repo import TableRepo

from .errors import (
    ImageInUseError,
    ImageNotFoundError,
    ImagePortConflictError,
    ImageValidationError,
)
from .version_key import version_key

logger = logging.getLogger(__name__)

IMAGE_REGISTRY = "images"
INSTANCE_REGISTRY = "instances"

# Owner of pre-seeded / built-in rows (see the image table schema comment).
SYSTEM_UPLOADED_BY = "system"

# Upload source exposed on query results: built-in rows are "system", every
# other upload (including HTTP registrations) is "thirdparty".
SOURCE_SYSTEM = "system"
SOURCE_THIRDPARTY = "thirdparty"

# Web access-mode port allocation window: a ``web_svc_port`` entry's ``port``
# must be an integer within [WEB_PORT_MIN, WEB_PORT_MAX]. Plain constants for
# now — will become configurable later. (The legacy ``web`` name is NOT
# validated — it was used for a different purpose by old clients.)
WEB_PORT_MIN = 19101
WEB_PORT_MAX = 19200
_WEB_ACCESS_NAME = "web_svc_port"

# Image repo deletion env var.
_ENV_REPO_BASE = "A2X_REGISTRY_REPO_BASE"

# Structured sort spec for image queries (flat, name ASC, version_key DESC).
_IMAGE_ORDER = (
    "name asc",
    "version_key desc",
    "data.created_at desc",
)

# Mutable ``data``-JSON fields patchable via ``update_image`` (§8).
# Everything else inside ``data`` (image_module_version / created_at /
# update_time) is not patchable via the image PATCH endpoint.
_MUTABLE_DATA_FIELDS = (
    "description",
    "package_path",
    "image_archive_path",
    "runtime_spec",
    "access_mode",
    "env_vars",
    "workspace",
    "mounts",
)


class ImageService:
    """Image management business layer."""

    __slots__ = ("_table_svc", "_max_page_size")

    def __init__(
        self, table_svc: TableRepo, max_page_size: int = MAX_PAGE_SIZE_DEFAULT
    ) -> None:
        self._table_svc = table_svc
        self._max_page_size = max_page_size

    # ------------------------------------------------------------------
    # register_image
    # ------------------------------------------------------------------

    def register_image(
        self,
        name: str,
        version: str,
        runtime_spec: Dict[str, Any],
        uploaded_by: str,
        framework: Optional[str] = None,
        description: Optional[str] = None,
        package_path: Optional[str] = None,
        image_archive_path: Optional[str] = None,
        access_mode: Optional[List[Dict[str, Any]]] = None,
        env_vars: Optional[Dict[str, str]] = None,
        workspace: Optional[str] = None,
        mounts: Optional[List[Dict[str, Any]]] = None,
        image_module_version: Optional[str] = None,
        created_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Insert one row (name+version, idempotent upsert).

        ``runtime_spec`` is stored as opaque JSON passthrough. ``data``
        JSON = ``{runtime_spec, access_mode, env_vars, workspace, mounts,
        description, package_path, image_archive_path,
        image_module_version, source, created_at, update_time}``.
        ``created_at`` overrides the generated / preserved timestamp (system
        rows pass an empty value). A new row's ``update_time`` mirrors
        ``created_at``; an upsert refreshes it to the current time. ``source``
        is ``system`` for built-in rows and ``thirdparty`` otherwise.
        """
        if not name or not version:
            raise ImageValidationError("name and version must not be empty")
        if not uploaded_by:
            raise ImageValidationError("uploaded_by must not be empty")

        # web_svc_port access-mode validation (§: range + cross-name conflict).
        web_ports = self._validate_web_ports(access_mode)
        self._assert_ports_free(name, web_ports)

        sid = image_sid(name, version)
        now = now_iso()
        existing = self._table_svc.query(
            IMAGE_REGISTRY,
            {"name": name, "version": version},
        )
        if existing:
            # System-owned rows are authoritative built-ins: only the seeding
            # path (writer == system) may refresh them.
            if (
                existing[0].get("uploaded_by") == SYSTEM_UPLOADED_BY
                and uploaded_by != SYSTEM_UPLOADED_BY
            ):
                raise ImageValidationError(
                    f"image {name}@{version} is system-owned (built-in) "
                    "and cannot be overwritten"
                )
            is_default = bool(existing[0].get("is_default"))
            status = "updated"
            created_at_value = (
                created_at
                if created_at is not None
                else (existing[0].get("data") or {}).get(
                    "created_at", now
                )
            )
            update_time_value = now
        else:
            is_default = not self._has_default(name)
            status = "registered"
            created_at_value = (
                created_at if created_at is not None else now
            )
            update_time_value = created_at_value

        vk = version_key(version)

        data = {
            "runtime_spec": runtime_spec,
            "access_mode": access_mode or [],
            "env_vars": env_vars or {},
            "workspace": workspace,
            "mounts": mounts or [],
            "description": description,
            "package_path": package_path,
            "image_archive_path": image_archive_path,
            "image_module_version": image_module_version,
            "source": self._source_for(uploaded_by),
            "created_at": created_at_value,
            "update_time": update_time_value,
        }

        entry = {
            "service_id": sid,
            "name": name,
            "framework": framework,
            "version": version,
            "version_key": vk,
            "is_default": 1 if is_default else 0,
            "uploaded_by": uploaded_by,
            "data": data,
        }
        self._table_svc.register(IMAGE_REGISTRY, entry)
        logger.info(
            "register_image %s@%s (is_default=%s, status=%s, by=%s)",
            name, version, is_default, status, uploaded_by,
        )
        return {
            "name": name,
            "framework": framework,
            "version": version,
            "status": status,
        }

    # ------------------------------------------------------------------
    # ensure_system_image (built-in / pre-seeded rows)
    # ------------------------------------------------------------------

    def ensure_system_image(
        self,
        *,
        name: str,
        version: str,
        framework: str,
        runtime_spec: Dict[str, Any],
        description: Optional[str] = None,
        access_mode: Optional[List[Dict[str, Any]]] = None,
        env_vars: Optional[Dict[str, str]] = None,
        workspace: Optional[str] = None,
        mounts: Optional[List[Dict[str, Any]]] = None,
        image_module_version: Optional[str] = None,
    ) -> str:
        """Create or refresh the single system-owned row for ``name``.

        Returns ``"unchanged"`` / ``"created"`` / ``"updated"`` / ``"skipped"``.
        A definition change (version, runtime spec, access mode, …) replaces
        the previous system row. Removal bypasses the in-use guard on purpose:
        a built-in image is never launched from the registry, while existing
        instance rows keep their own framework/version references.

        A non-system row occupying the same ``name@version`` is never
        overwritten: ``register_image`` upserts by ``(name, version)`` and
        would rewrite the user's owner/spec/package fields wholesale. Seeding
        is skipped (``"skipped"``) and logged instead.

        An operator-chosen default version is never overridden: the built-in
        row is only promoted to default when the name has no default row at
        all. The default pointer is not part of the row definition, so
        changing it alone keeps the seed ``"unchanged"``.
        """
        desired_access_mode = access_mode or []
        desired_env_vars = env_vars or {}
        desired_mounts = mounts or []
        # Built-in rows have no meaningful creation time; keep the response
        # field empty instead of exposing a synthetic / stale timestamp.
        desired_created_at = ""

        rows = self._table_svc.query(IMAGE_REGISTRY, {"name": name})
        conflict = next(
            (
                row for row in rows
                if row.get("version") == version
                and row.get("uploaded_by") != SYSTEM_UPLOADED_BY
            ),
            None,
        )
        if conflict is not None:
            logger.warning(
                "ensure_system_image %s@%s skipped: non-system row "
                "(uploaded_by=%s) already owns this name+version",
                name, version, conflict.get("uploaded_by"),
            )
            return "skipped"

        system_rows = [
            row for row in rows
            if row.get("uploaded_by") == SYSTEM_UPLOADED_BY
        ]
        if len(system_rows) == 1 and self._system_row_matches(
            system_rows[0],
            version=version,
            framework=framework,
            description=description,
            runtime_spec=runtime_spec,
            access_mode=desired_access_mode,
            env_vars=desired_env_vars,
            workspace=workspace,
            mounts=desired_mounts,
            image_module_version=image_module_version,
            created_at=desired_created_at,
        ):
            return "unchanged"

        self.register_image(
            name=name,
            version=version,
            runtime_spec=runtime_spec,
            uploaded_by=SYSTEM_UPLOADED_BY,
            framework=framework,
            description=description,
            access_mode=desired_access_mode,
            env_vars=desired_env_vars,
            workspace=workspace,
            mounts=desired_mounts,
            image_module_version=image_module_version,
            created_at=desired_created_at,
        )
        keep_sid = image_sid(name, version)
        removed = 0
        for row in system_rows:
            if row.get("service_id") != keep_sid:
                self._table_svc.deregister(IMAGE_REGISTRY, row["service_id"])
                removed += 1
        # 只在 name 下没有任何默认行时才设默认：运维可能已显式把别的版本
        # 设为默认，这里不应覆盖该选择。
        if not any(
            bool(row.get("is_default"))
            for row in self._table_svc.query(IMAGE_REGISTRY, {"name": name})
        ):
            self.set_default(name, version)
        logger.info(
            "ensure_system_image %s@%s (removed %d old row(s))",
            name, version, removed,
        )
        return "updated" if system_rows else "created"

    @staticmethod
    def _system_row_matches(
        row: Dict[str, Any],
        *,
        version: str,
        framework: str,
        description: Optional[str],
        runtime_spec: Dict[str, Any],
        access_mode: List[Dict[str, Any]],
        env_vars: Dict[str, str],
        workspace: Optional[str],
        mounts: List[Dict[str, Any]],
        image_module_version: Optional[str],
        created_at: Optional[str],
    ) -> bool:
        """Return whether an existing system row matches the desired row.

        ``is_default`` is deliberately excluded: the default pointer is a
        management-plane choice, not part of the row definition, so an
        operator promoting another version must not make the seed look stale.
        """
        data = row.get("data", {}) or {}
        return (
            row.get("version") == version
            and row.get("framework") == framework
            and data.get("description") == description
            and data.get("runtime_spec") == runtime_spec
            and (data.get("access_mode") or []) == access_mode
            and (data.get("env_vars") or {}) == env_vars
            and data.get("workspace") == workspace
            and (data.get("mounts") or []) == mounts
            and data.get("image_module_version") == image_module_version
            and (created_at is None or data.get("created_at") == created_at)
        )

    # ------------------------------------------------------------------
    # query (flat + paginated)
    # ------------------------------------------------------------------

    def query(
        self,
        name: Optional[str] = None,
        framework: Optional[str] = None,
        uploaded_by: Optional[str] = None,
        size: int = -1,
        page: int = 1,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Return flat rows (one per version) with optional filters and pagination.

        Returns ``(rows, total)``. ``total`` is the filtered count before
        pagination.
        """
        flt: Dict[str, Any] = {}
        if name:
            flt["name"] = name
        if framework:
            flt["framework"] = framework
        if uploaded_by:
            flt["uploaded_by"] = uploaded_by

        check_page_size(size, self._max_page_size, ImageValidationError)
        if size <= 0:
            # 全量：计数前置早拒，超阈值不加载/序列化全部行。
            total = self._table_svc.count(IMAGE_REGISTRY, query_filter=flt or None)
            check_total_size(total, self._max_page_size, ImageValidationError)
            rows, _ = self._table_svc.query_paginated(
                IMAGE_REGISTRY,
                query_filter=flt or None,
                order_by=_IMAGE_ORDER,
                limit=-1,
                offset=0,
            )
            return [self._row_to_entry(r) for r in rows], total

        offset = max(0, (page - 1) * size)
        rows, total = self._table_svc.query_paginated(
            IMAGE_REGISTRY,
            query_filter=flt or None,
            order_by=_IMAGE_ORDER,
            limit=size,
            offset=offset,
        )
        return [self._row_to_entry(r) for r in rows], total

    # ------------------------------------------------------------------
    # update_image (§8 partial update)
    # ------------------------------------------------------------------

    def update_image(
        self, name: str, version: str, fields: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Partially update mutable fields of one image row (name@version).

        ``fields`` keys ⊆ ``{"framework"} ∪ _MUTABLE_DATA_FIELDS``; at
        least one non-``None`` value required. Primary key ``name`` /
        ``version`` and ``is_default`` are not patchable (the request
        model omits them). ``framework`` is a promoted column; the rest
        live inside the ``data`` JSON and are merged read-modify-write
        (the whole ``data`` blob is patched). Returns the updated entry.

        Renaming ``framework`` while the image is in use raises
        ``ImageInUseError``: instances join on the
        display ``framework``, so a rename would orphan their references
        and make the image deletable. A no-op patch (same
        value) is not blocked.
        """
        if not any(v is not None for v in fields.values()):
            raise ImageValidationError(
                "at least one field must be provided"
            )

        rows = self._table_svc.query(
            IMAGE_REGISTRY, {"name": name, "version": version}
        )
        if not rows:
            raise ImageNotFoundError(f"image {name}@{version} not found")
        row = rows[0]
        if row.get("uploaded_by") == SYSTEM_UPLOADED_BY:
            raise ImageValidationError(
                f"image {name}@{version} is system-owned (built-in) "
                "and cannot be modified"
            )

        # web_svc_port access-mode validation when access_mode is being
        # patched (port moved onto a value used by another name → conflict).
        if fields.get("access_mode") is not None:
            web_ports = self._validate_web_ports(fields["access_mode"])
            self._assert_ports_free(name, web_ports)
        # 改 framework 展示值前按**当前**值做在用校验：改名后持旧值的
        # **存量**实例行（无 image_name、按展示字段关联）不再匹配（镜像
        # 可被删 -> 孤儿实例行）。方向保守——宁可 409 不漏判。带
        # image_name（主键引用）的实例行不受改名影响，不拦截。
        new_framework = fields.get("framework")
        if new_framework is not None and new_framework != row.get("framework"):
            in_use = self._legacy_in_use_instances(
                row.get("framework"), version, name
            )
            if in_use:
                raise ImageInUseError(
                    f"image {name}@{version} still has "
                    f"{len(in_use)} in-use instance(s); renaming "
                    f"framework {row.get('framework')!r} -> "
                    f"{new_framework!r} would orphan their references"
                )

        patch_fields: Dict[str, Any] = {}
        if fields.get("framework") is not None:
            patch_fields["framework"] = fields["framework"]

        data = dict(row.get("data", {}) or {})
        dirty = False
        for key in _MUTABLE_DATA_FIELDS:
            if fields.get(key) is not None:
                data[key] = fields[key]
                dirty = True
        if dirty:
            data["update_time"] = now_iso()
            patch_fields["data"] = data

        updated = self._table_svc.patch(
            IMAGE_REGISTRY, row["service_id"], patch_fields
        )
        logger.info(
            "update_image %s@%s (fields=%s)",
            name, version,
            sorted(k for k, v in fields.items() if v is not None),
        )
        return self._row_to_entry(updated)

    # ------------------------------------------------------------------
    # deregister
    # ------------------------------------------------------------------

    def deregister(self, name: str, version: str) -> Dict[str, Any]:
        """Deregister an image version. Raises ``ImageInUseError`` if in use."""
        rows = self._table_svc.query(
            IMAGE_REGISTRY,
            {"name": name, "version": version},
        )
        if not rows:
            raise ImageNotFoundError(f"image {name}@{version} not found")
        target = rows[0]
        if target.get("uploaded_by") == SYSTEM_UPLOADED_BY:
            raise ImageValidationError(
                f"image {name}@{version} is system-owned (built-in) "
                "and cannot be deregistered"
            )
        was_default = bool(target.get("is_default"))
        framework = target.get("framework")

        in_use = self._in_use_instances(framework, version, name)
        if in_use:
            raise ImageInUseError(
                f"image {name}@{version} still has "
                f"{len(in_use)} in-use instance(s); cannot deregister",
                instances=[
                    str(row.get("service_id") or "")
                    for row in in_use
                    if row.get("service_id")
                ],
            )

        self._delete_repo_image(target.get("data", {}))

        sid = image_sid(name, version)
        self._table_svc.deregister(IMAGE_REGISTRY, sid)

        if was_default:
            self._promote_latest_default(name)

        logger.info(
            "deregister_image %s@%s (was_default=%s)",
            name, version, was_default,
        )
        return {
            "name": name,
            "framework": framework,
            "version": version,
            "status": "deregistered",
        }

    # ------------------------------------------------------------------
    # set_default / get_default_version
    # ------------------------------------------------------------------

    def set_default(self, name: str, version: str) -> Dict[str, Any]:
        """Set the default version for a name."""
        sid = image_sid(name, version)
        rows = self._table_svc.query(
            IMAGE_REGISTRY,
            {"name": name, "version": version},
        )
        if not rows:
            raise ImageNotFoundError(f"image {name}@{version} not found")
        framework = rows[0].get("framework")
        name_rows = self._table_svc.query(IMAGE_REGISTRY, {"name": name})
        for r in name_rows:
            if bool(r.get("is_default")):
                self._table_svc.patch(
                    IMAGE_REGISTRY, r["service_id"], {"is_default": 0}
                )
        self._table_svc.patch(IMAGE_REGISTRY, sid, {"is_default": 1})
        logger.info("set_default %s -> %s", name, version)
        return {
            "name": name,
            "framework": framework,
            "default": version,
            "status": "updated",
        }

    def get_default_version(self, name: str) -> str:
        """Get the default version; fall back to the latest (by version_key DESC)."""
        rows = self._table_svc.query(IMAGE_REGISTRY, {"name": name})
        if not rows:
            raise ImageNotFoundError(f"name {name} has no image records")
        default = self._pick_default_version(rows)
        if default is not None:
            return default
        sorted_rows = self._sort_versions(rows)
        return sorted_rows[0]["version"] if sorted_rows else ""

    # ------------------------------------------------------------------
    # resolve_launch_spec
    # ------------------------------------------------------------------

    def resolve_launch_spec(
        self, name: str, version: Optional[str] = None
    ) -> Dict[str, Any]:
        """Assemble launch spec with runtime_spec passthrough."""
        ver = version or self.get_default_version(name)
        rows = self._table_svc.query(
            IMAGE_REGISTRY,
            {"name": name, "version": ver},
        )
        if not rows:
            raise ImageNotFoundError(f"image {name}@{ver} not found")
        row = rows[0]
        data = row.get("data", {}) or {}
        return {
            "name": name,
            "framework": row.get("framework"),
            "version": ver,
            "runtime_spec": data.get("runtime_spec"),
            "access_mode": data.get("access_mode", []),
            "env_vars": data.get("env_vars", {}),
            "workspace": data.get("workspace"),
            "mounts": data.get("mounts", []),
            "image_module_version": data.get("image_module_version"),
        }

    # ------------------------------------------------------------------
    # internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_web_ports(
        access_mode: Optional[List[Dict[str, Any]]],
    ) -> List[str]:
        """Validate ``web_svc_port`` access-mode ports; return normalized ports.

        A ``web_svc_port`` entry's ``port`` must be an integer (string or
        number) within ``[WEB_PORT_MIN, WEB_PORT_MAX]``; otherwise raises
        ``ImageValidationError`` (400). A missing ``port`` is already
        rejected by the request model (pydantic requires it). Other entry
        names (incl. legacy ``web``) are not constrained. Returns ``[]``
        when no web_svc_port entry exists.
        """
        ports: List[str] = []
        for idx, am in enumerate(access_mode or []):
            if am.get("name") != _WEB_ACCESS_NAME:
                continue
            raw = am.get("port")
            try:
                port = int(str(raw))
            except (TypeError, ValueError):
                raise ImageValidationError(
                    f"access_mode[{idx}].port must be an integer, got {raw!r}"
                ) from None
            if not WEB_PORT_MIN <= port <= WEB_PORT_MAX:
                raise ImageValidationError(
                    f"access_mode[{idx}].port {raw!r} out of range "
                    f"[{WEB_PORT_MIN}, {WEB_PORT_MAX}]"
                )
            ports.append(str(port))
        return ports

    def _assert_ports_free(self, name: str, ports: List[str]) -> None:
        """Raise ``ImagePortConflictError`` (409) when a web_svc_port port is
        already used by an image row of a **different** ``name``.

        Rows sharing the same ``name`` (other versions) may reuse the port.
        Legacy rows with non-integer web_svc_port ports are ignored.
        """
        if not ports:
            return
        used: Dict[str, set] = {}
        for row in self._table_svc.query(IMAGE_REGISTRY, None):
            row_name = row.get("name")
            if row_name == name:
                continue  # same name, other versions: allowed
            for am in (row.get("data") or {}).get("access_mode") or []:
                if am.get("name") != _WEB_ACCESS_NAME:
                    continue
                try:
                    port = str(int(str(am.get("port"))))
                except (TypeError, ValueError):
                    continue  # legacy invalid data: skip
                used.setdefault(port, set()).add(row_name)
        for p in ports:
            if p in used:
                raise ImagePortConflictError(
                    f"web port {p} already used by image name(s): "
                    f"{', '.join(sorted(n for n in used[p] if n))}"
                )

    def _in_use_instances(
        self, framework: Optional[str], version: str, name: str
    ) -> List[Dict[str, Any]]:
        """Instances referencing this image（注销守卫）.

        关联优先级（两层查询均下推 version，避免读回全量同版本行）：
        1. 实例行带 ``data.image_name``（镜像主键引用）→ 按
           ``image_name + version`` **主键关联**——展示字段 ``framework``
           改值 / 多镜像共用同一 framework 值均不再产生误伤或漏判；
           ``image_name`` 指向**其它**镜像的行不阻塞本镜像。
        2. 无 ``image_name`` 的存量行 → 退回展示字段
           ``framework + version`` 匹配（镜像 framework 为空时按其
           ``name`` 兜底，方向保守：只可能误伤、不可能漏判）。
        """
        pk_refs = self._table_svc.query(INSTANCE_REGISTRY, {
            "framework_version": version,
            "data.image_name": name,
        })
        if not framework:
            logger.info(
                "in-use check for image %s@%s falls back to name match "
                "(image framework is empty)", name, version,
            )
            framework = name
        legacy = [
            r for r in self._table_svc.query(INSTANCE_REGISTRY, {
                "framework_version": version,
                "framework": framework,
            })
            if not (r.get("data") or {}).get("image_name")
        ]
        return pk_refs + legacy

    def _legacy_in_use_instances(
        self, framework: Optional[str], version: str, name: str
    ) -> List[Dict[str, Any]]:
        """仅按展示字段关联的存量在用行（framework 改名守卫专用）.

        带 ``image_name``（主键引用）的实例行**不算数**：主键关联不受
        framework 改名影响，改名不会孤儿化它们，无需拦截。
        """
        rows = self._table_svc.query(INSTANCE_REGISTRY, {
            "framework_version": version,
            "framework": framework or name,
        })
        return [
            r for r in rows
            if not (r.get("data") or {}).get("image_name")
        ]

    def _has_default(self, name: str) -> bool:
        rows = self._table_svc.query(
            IMAGE_REGISTRY, {"name": name, "is_default": 1}
        )
        return bool(rows)

    @staticmethod
    def _pick_default_version(rows: List[Dict[str, Any]]) -> Optional[str]:
        for r in rows:
            if bool(r.get("is_default")):
                return r["version"]
        return None

    @staticmethod
    def _sort_versions(
        rows: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Sort by version_key descending (latest first)."""
        return sorted(
            rows,
            key=lambda r: r.get("version_key", ""),
            reverse=True,
        )

    def _promote_latest_default(self, name: str) -> None:
        rows = self._table_svc.query(IMAGE_REGISTRY, {"name": name})
        if not rows:
            return
        latest = self._sort_versions(rows)[0]
        self._table_svc.patch(
            IMAGE_REGISTRY, latest["service_id"], {"is_default": 1}
        )

    @staticmethod
    def _source_for(uploaded_by: Optional[str]) -> str:
        return (
            SOURCE_SYSTEM
            if uploaded_by == SYSTEM_UPLOADED_BY
            else SOURCE_THIRDPARTY
        )

    @staticmethod
    def _row_to_entry(row: Dict[str, Any]) -> Dict[str, Any]:
        """Convert a DB row (merged entry dict) into a image entry."""
        data = row.get("data", {}) or {}
        version = row["version"]
        return {
            "name": row["name"],
            "framework": row.get("framework"),
            "description": data.get("description"),
            "package_path": data.get("package_path"),
            "image_archive_path": data.get("image_archive_path"),
            "version": version,
            "framework_version": version,  # deprecated alias, 过渡期保留
            "is_default": bool(row.get("is_default")),
            "runtime_spec": data.get("runtime_spec"),
            "access_mode": data.get("access_mode", []),
            "workspace": data.get("workspace"),
            "mounts": data.get("mounts", []),
            "env_vars": data.get("env_vars", {}),
            "image_module_version": data.get("image_module_version"),
            "uploaded_by": row.get("uploaded_by"),
            "source": data.get("source")
            or ImageService._source_for(row.get("uploaded_by")),
            "created_at": data.get("created_at"),
            "update_time": data.get("update_time") or data.get("created_at"),
        }

    def _delete_repo_image(self, data: Dict[str, Any]) -> bool:
        """Repo image file deletion stub.

        The imageurl lives inside the opaque ``runtime_spec`` passthrough
        (``data.runtime_spec.rootfs.imageurl``) — never at the data top
        level; ``rootfs`` / ``imageurl`` may be absent (passthrough is not
        validated), so the chain falls back to ``""``.
        """
        repo_base = os.environ.get(_ENV_REPO_BASE, "").strip()
        if not repo_base:
            logger.warning(
                "A2X_REGISTRY_REPO_BASE not configured; skipping repo "
                "image file deletion (stub)"
            )
            return False
        imageurl = (
            ((data.get("runtime_spec") or {}).get("rootfs") or {})
            .get("imageurl")
            or ""
        )
        logger.info(
            "[stub] repo image deletion not implemented: "
            "repo_base=%s imageurl=%s", repo_base, imageurl
        )
        return False
