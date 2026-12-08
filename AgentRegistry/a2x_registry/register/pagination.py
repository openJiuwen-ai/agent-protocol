"""列表查询分页上限：镜像/实例列表共用的常量与守卫。

按约定集中存放可配置常量（括号内标注环境变量名与默认值），由
``backend/startup.py`` 读取后经构造函数注入，业务代码不直接读环境变量。
守卫只负责判定与抛错，异常类型由调用方传入（默认 ``ValidationError``，
镜像/实例服务传各自的领域子类，router 统一映射 400）。
"""

from __future__ import annotations

from .errors import ValidationError

# ══ 可配置常量（环境变量注入）════════════════════════════════════

# 列表单页与全量结果上限（A2X_REGISTRY_MAX_PAGE_SIZE，默认 4000）；
# size 或全量匹配行数严格大于该值 → 400，等于放行。
MAX_PAGE_SIZE_ENV = "A2X_REGISTRY_MAX_PAGE_SIZE"
MAX_PAGE_SIZE_DEFAULT = 4000


def check_page_size(
    size: int, limit: int, exc: type[ValidationError] = ValidationError
) -> None:
    """显式单页大小超限 → 抛错（在任何 DB 调用前拒绝）。"""
    if size > limit:
        raise exc(f"size={size} exceeds max page size {limit}")


def check_total_size(
    total: int, limit: int, exc: type[ValidationError] = ValidationError
) -> None:
    """全量结果数超限 → 抛错（计数前置早拒，提示改用分页）。"""
    if total > limit:
        raise exc(
            f"result set ({total} rows) exceeds max page size {limit}; "
            f"paginate with size<={limit}"
        )