"""《联合询价披露约定》的纯规则实现。

约定（docs/exchange.md）要点：

1. 企业法人是贡献方，同一企业多个厂区不重复计数；销售账号先按 audience
   解析为同一实际接收组织，共同控制的供电组织 audience 相同。
2. 演练供电方至少需要三家贡献者，才可获知精确电量。
3. 比较两个合计时，每个合计所涵盖的一组「单企单时段报量」是其构成；
   同一企业、同一时段、同一不可变报量版本中同量的分量相减抵销；
   一个合计仅使用部分电量时，留下的差额仍对应这家企业。
4. 两个合计相减后若只留下少于三家企业（且至少一家），后者不得披露。
   这包括同次披露中的两个合计，以及同一受众已经看到的历史合计。
5. 撤回只禁止未来再用该授权；已经看到的合计仍保留在比较范围内。
   询价或成交整体作废只改变可用状态，不删除历史披露。

本模块不接触数据库，方便独立单测。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

#: 演练约定：供电方获知精确电量所需的最少贡献方数。
MIN_CONTRIBUTORS = 3


@dataclass(frozen=True)
class Component:
    """一个合计中的单企单时段分量。

    ``item_id`` 是不可变报量版本的标识（demand 记录 id；修订链上的
    每个版本各自不可变）。``kwh`` 是该合计实际使用到的电量：一个合计
    可以只用某条报量的部分电量，此时差额仍归属于同一企业。
    """

    firm: str
    window: str
    item_id: str
    kwh: int


@dataclass(frozen=True)
class Total:
    """一次对外披露中的一个合计（时段合计或整轮合计）。"""

    label: str
    kwh: int
    components: frozenset[Component]

    @staticmethod
    def build(label: str, components: Iterable[Component]) -> "Total":
        comps = frozenset(components)
        return Total(label=label, kwh=sum(c.kwh for c in comps), components=comps)


@dataclass
class DisclosureDecision:
    """披露闸门的判定结果。"""

    allowed: bool
    reasons: list[str] = field(default_factory=list)
    # 每条未通过的比较：(新合计 label, 历史合计 label, 残留企业列表)
    violations: list[tuple[str, str, list[str]]] = field(default_factory=list)


def _residual_firms(left: Total, right: Total) -> set[str]:
    """两个合计相减后仍残留的贡献企业集合。

    抵销键为（企业, 时段, 不可变报量版本, 电量）。同键分量在两个合计
    中都出现即完全抵销；任一侧未抵销掉的分量（包括只被部分使用而留下
    的差额）所对应的企业计入残留集合。空集表示两个合计构成完全相同，
    对外不增加任何新的精确量信息。
    """

    def key(c: Component) -> tuple[str, str, str, int]:
        return c.firm, c.window, c.item_id, c.kwh

    left_keys = [key(c) for c in left.components]
    right_keys = [key(c) for c in right.components]
    remaining: set[str] = set()
    for k in left_keys:
        matched = _take(right_keys, k)
        if not matched:
            remaining.add(k[0])
    for k in right_keys:
        # 已在上面被对侧抵销掉的键会先被取走，这里剩下的就是右合计独有部分。
        remaining.add(k[0])
    return remaining


def _take(keys: list[tuple[str, str, str, int]], target: tuple[str, str, str, int]) -> bool:
    try:
        keys.remove(target)
        return True
    except ValueError:
        return False


def _check_pair(incoming: Total, prior: Total) -> tuple[bool, list[str]]:
    residual = _residual_firms(incoming, prior)
    if not residual:
        # 构成完全相同：没有新的精确量，可披露（幂等重发场景）。
        return True, []
    if len(residual) < MIN_CONTRIBUTORS:
        firms = sorted(residual)
        return False, [
            f"合计 {incoming.label} 与 {prior.label} 相减后仅剩 {len(firms)} 家贡献方"
            f"（{', '.join(firms)}），少于 {MIN_CONTRIBUTORS} 家，禁止披露"
        ]
    return True, []


def evaluate_disclosure(
    incoming_totals: Sequence[Total],
    historical_totals: Mapping[str, Sequence[Total]],
    audience: str,
) -> DisclosureDecision:
    """判定一组拟披露合计能否发给某个受众。

    ``historical_totals`` 以 audience 为键，给出该受众此前已经看到的
    全部合计（作废的询价也保留，因为作废只改变可用状态）。比较范围：

    - 新合计之间两两比较（同次披露的时段合计与整轮合计）；
    - 每个新合计与该受众的每个历史合计比较。

    另外，单个合计自身的贡献企业数也必须达到下限——它本身就是一条
    要对外给出的精确电量。
    """

    decision = DisclosureDecision(allowed=True)
    seen = list(historical_totals.get(audience, ()))

    for total in incoming_totals:
        own_firms = {c.firm for c in total.components}
        if len(own_firms) < MIN_CONTRIBUTORS:
            decision.allowed = False
            firms = sorted(own_firms)
            reason = (
                f"合计 {total.label} 只有 {len(firms)} 家贡献方"
                f"（{', '.join(firms) or '无'}），不足 {MIN_CONTRIBUTORS} 家"
            )
            decision.reasons.append(reason)
            decision.violations.append((total.label, "<none>", firms))

    for i, total in enumerate(incoming_totals):
        for other in incoming_totals[i + 1 :]:
            ok, reasons = _check_pair(total, other)
            if not ok:
                decision.allowed = False
                decision.reasons.extend(reasons)
                decision.violations.append(
                    (total.label, other.label, sorted(_residual_firms(total, other)))
                )
        for prior in seen:
            ok, reasons = _check_pair(total, prior)
            if not ok:
                decision.allowed = False
                decision.reasons.extend(reasons)
                decision.violations.append(
                    (total.label, prior.label, sorted(_residual_firms(total, prior)))
                )
    return decision
