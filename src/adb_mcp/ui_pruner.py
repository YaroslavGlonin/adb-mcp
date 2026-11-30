"""Парсинг и агрессивное сжатие ``uiautomator`` XML + кэш элементов.

Главная цель модуля — экономия контекста LLM: из дампа на 20-40 КБ остаётся
несколько строк по одному элементу на строку, с готовыми координатами центра.

Что выбрасывается:
  * невидимые узлы (``visible-bounds="[0,0][0,0]"``, пустой или нулевой ``bounds``);
  * узлы полностью вне экрана;
  * пустые контейнеры (FrameLayout/LinearLayout/ViewGroup/…) без текста,
    content-desc и интерактивности — вместе со всем поддеревом;
  * декоративные ImageView без content-desc/текста/интерактивности;
  * обёрточные цепочки «родитель → единственный полезный потомок»;
  * все служебные атрибуты (index/enabled/focusable/focused/checked/drawing-order…),
    которые только раздувают контекст.

Для каждого полезного узла считается центр ``[cx, cy]`` из ``bounds`` и
присваивается сквозной индекс ``#1, #2, …``; маппинг
``{device_id: {index: (cx, cy, metadata)}}`` хранится в :class:`UiCache`.
"""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass, field

#: Пары координат внутри значения атрибута: ``[x1,y1][x2,y2]``.
_BOUNDS_PAIR_RE = re.compile(r"\[\s*(-?\d+)\s*,\s*(-?\d+)\s*\]\s*\[\s*(-?\d+)\s*,\s*(-?\d+)\s*\]")
_HIERARCHY_RE = re.compile(r"<\?xml.*?<hierarchy", re.DOTALL)
_XML_INVALID_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

#: Классы-контейнеры: сами по себе бесполезны без текста/интерактивности/потомков.
CONTAINER_CLASSES: frozenset[str] = frozenset(
    {
        "android.widget.FrameLayout",
        "android.widget.LinearLayout",
        "android.widget.RelativeLayout",
        "android.widget.TableLayout",
        "android.widget.TableRow",
        "android.widget.GridLayout",
        "android.view.ViewGroup",
        "android.view.View",
        "android.widget.Space",
        "androidx.appcompat.widget.LinearLayoutCompat",
        "androidx.constraintlayout.widget.ConstraintLayout",
        "androidx.cardview.widget.CardView",
        "androidx.coordinatorlayout.widget.CoordinatorLayout",
        "androidx.viewpager.widget.ViewPager",
        "androidx.viewpager2.widget.ViewPager2",
        "androidx.recyclerview.widget.RecyclerView",
        "android.widget.ListView",
        "android.widget.GridView",
        "android.widget.ScrollView",
        "android.widget.HorizontalScrollView",
        "android.widget.ToggleButton",
    }
)

#: Классы, которые интересны всегда (поля ввода, кнопки, переключатели).
INTERACTIVE_CLASS_SUFFIXES: tuple[str, ...] = (
    "Button",
    "ImageButton",
    "EditText",
    "AutoCompleteTextView",
    "CheckBox",
    "RadioButton",
    "Switch",
    "ToggleButton",
    "Spinner",
    "CheckedTextView",
    "TabItem",
    "SeekBar",
    "RatingBar",
)

SHORT_NAMES: dict[str, str] = {
    "android.widget.Button": "Btn",
    "android.widget.ImageButton": "Btn",
    "android.widget.EditText": "Edit",
    "android.widget.AutoCompleteTextView": "Edit",
    "android.widget.TextView": "Txt",
    "android.widget.ImageView": "Img",
    "android.widget.CheckBox": "Chk",
    "android.widget.RadioButton": "Radio",
    "android.widget.Switch": "Sw",
    "android.widget.Spinner": "Spin",
    "android.widget.SeekBar": "Seek",
    "android.widget.ProgressBar": "Prog",
    "android.widget.ScrollView": "Scroll",
    "androidx.recyclerview.widget.RecyclerView": "List",
    "android.widget.ListView": "List",
    "android.widget.GridView": "Grid",
    "androidx.viewpager.widget.ViewPager": "Pager",
    "androidx.viewpager2.widget.ViewPager2": "Pager",
    "androidx.cardview.widget.CardView": "Card",
    "android.widget.FrameLayout": "Box",
    "android.widget.LinearLayout": "Box",
    "android.widget.RelativeLayout": "Box",
    "android.view.ViewGroup": "Box",
    "android.view.View": "View",
}

MAX_TEXT_LEN = 80
MAX_DESC_LEN = 60
MAX_ID_LEN = 64


@dataclass(slots=True)
class UiNode:
    """Полезный элемент UI, готовый для тапа по индексу."""

    index: int
    cx: int
    cy: int
    bounds: tuple[int, int, int, int]
    cls: str
    short: str
    depth: int
    clickable: bool = False
    long_clickable: bool = False
    scrollable: bool = False
    checkable: bool = False
    selected: bool = False
    password: bool = False
    text: str | None = None
    content_desc: str | None = None
    resource_id: str | None = None
    package: str | None = None

    @property
    def interactive(self) -> bool:
        return self.clickable or self.long_clickable or self.scrollable or self.checkable

    def to_metadata(self) -> dict[str, object]:
        return {
            "index": self.index,
            "cx": self.cx,
            "cy": self.cy,
            "bounds": list(self.bounds),
            "class": self.cls,
            "short": self.short,
            "text": self.text,
            "content_desc": self.content_desc,
            "resource_id": self.resource_id,
            "package": self.package,
            "clickable": self.clickable,
            "scrollable": self.scrollable,
            "checkable": self.checkable,
            "depth": self.depth,
        }


@dataclass(slots=True)
class PrunedUi:
    """Результат сжатия: текст для LLM + метрики сжатия."""

    nodes: list[UiNode]
    text: str
    raw_bytes: int
    pruned_bytes: int
    reduction_percent: float
    kept: int
    dropped: int
    dropped_containers: int
    dropped_decorative: int
    dropped_invisible: int
    generation: int
    truncated: bool = False
    interactive_only: bool = False

    @property
    def mapping(self) -> dict[int, tuple[int, int, dict[str, object]]]:
        """``{index: (cx, cy, metadata)}`` — ровно та форма, что лежит в кэше."""
        return {node.index: (node.cx, node.cy, node.to_metadata()) for node in self.nodes}


@dataclass(slots=True)
class CacheEntry:
    generation: int
    nodes: dict[int, UiNode]
    screen: tuple[int, int] | None
    updated_at: float
    interactive_only: bool

    @property
    def mapping(self) -> dict[int, tuple[int, int, dict[str, object]]]:
        return {index: (node.cx, node.cy, node.to_metadata()) for index, node in self.nodes.items()}


class UiCache:
    """Кэш ``{device_id: {index: (cx, cy, metadata)}}`` в памяти процесса."""

    def __init__(self, ttl_seconds: float = 120.0) -> None:
        self._entries: dict[str, CacheEntry] = {}
        self._ttl = ttl_seconds

    def store(
        self,
        device_id: str,
        nodes: Iterable[UiNode],
        *,
        screen: tuple[int, int] | None = None,
        interactive_only: bool = False,
    ) -> int:
        previous = self._entries.get(device_id)
        generation = (previous.generation + 1) if previous else 1
        self._entries[device_id] = CacheEntry(
            generation=generation,
            nodes={node.index: node for node in nodes},
            screen=screen,
            updated_at=time.monotonic(),
            interactive_only=interactive_only,
        )
        return generation

    def entry(self, device_id: str) -> CacheEntry | None:
        entry = self._entries.get(device_id)
        if entry is None:
            return None
        if self._ttl and time.monotonic() - entry.updated_at > self._ttl:
            # Кэш устарел по TTL: считаем элементы протухшими.
            return None
        return entry

    def mapping(self, device_id: str) -> dict[int, tuple[int, int, dict[str, object]]] | None:
        entry = self.entry(device_id)
        return entry.mapping if entry else None

    def invalidate(self, device_id: str | None = None) -> None:
        if device_id is None:
            self._entries.clear()
        else:
            self._entries.pop(device_id, None)

    def generation(self, device_id: str) -> int:
        entry = self.entry(device_id)
        return entry.generation if entry else 0


@dataclass(slots=True)
class _Draft:
    """Промежуточный узел до присвоения индексов."""

    cls: str
    short: str
    text: str | None
    content_desc: str | None
    resource_id: str | None
    package: str | None
    bounds: tuple[int, int, int, int] | None
    clickable: bool
    long_clickable: bool
    scrollable: bool
    checkable: bool
    selected: bool
    password: bool
    own_useful: bool
    interactive_class: bool
    children: list[_Draft] = field(default_factory=list)


def parse_dump(raw: str) -> ET.Element:
    """Разбирает дамп, отрезая служебный хвостadb (``UI hierchary dumped to: …``).

    Raises:
        ValueError: XML отсутствует или испорчен.
    """
    if raw is None:
        raise ValueError("дамповый XML пустой")
    text = _XML_INVALID_CHARS.sub("", raw)
    start_match = _HIERARCHY_RE.search(text)
    start = start_match.start() if start_match else text.find("<hierarchy")
    end = text.rfind("</hierarchy>")
    if start < 0 or end < 0:
        raise ValueError("в дампе нет <hierarchy>…</hierarchy> — XML повреждён")
    fragment = text[start : end + len("</hierarchy>")]
    try:
        return ET.fromstring(fragment)
    except ET.ParseError as exc:
        raise ValueError(f"не удалось разобрать XML дамп: {exc}") from exc


def _attr(element: ET.Element, name: str) -> str:
    value = element.get(name)
    return value if value is not None else ""


def _parse_bounds(value: str) -> tuple[int, int, int, int] | None:
    match = _BOUNDS_PAIR_RE.search(value)
    if not match:
        return None
    x1, y1, x2, y2 = (int(part) for part in match.groups())
    return x1, y1, x2, y2


def _short_class(cls: str) -> str:
    if cls in SHORT_NAMES:
        return SHORT_NAMES[cls]
    tail = cls.rsplit(".", 1)[-1] if cls else "Node"
    return tail[:12] or "Node"


def _draft_from(element: ET.Element) -> _Draft:
    cls = _attr(element, "class")
    text = _attr(element, "text").strip() or None
    content_desc = _attr(element, "content-desc").strip() or None
    resource_id = _attr(element, "resource-id").strip() or None
    package = _attr(element, "package").strip() or None
    bounds = _parse_bounds(_attr(element, "bounds"))
    password = _attr(element, "password") == "true"
    if password and text:
        # Не тащим содержимое пароля в контекст LLM.
        text = None
    clickable = _attr(element, "clickable") == "true"
    long_clickable = _attr(element, "long-clickable") == "true"
    scrollable = _attr(element, "scrollable") == "true"
    checkable = _attr(element, "checkable") == "true"
    selected = _attr(element, "selected") == "true"
    interactive_class = cls.endswith(INTERACTIVE_CLASS_SUFFIXES)
    own_useful = bool(text) or bool(content_desc) or clickable or long_clickable or scrollable or checkable or interactive_class
    return _Draft(
        cls=cls,
        short=_short_class(cls),
        text=text,
        content_desc=content_desc,
        resource_id=resource_id,
        package=package,
        bounds=bounds,
        clickable=clickable,
        long_clickable=long_clickable,
        scrollable=scrollable,
        checkable=checkable,
        selected=selected,
        password=password,
        own_useful=own_useful,
        interactive_class=interactive_class,
    )


def _is_invisible(element: ET.Element, screen: tuple[int, int] | None) -> bool:
    visible_match = _BOUNDS_PAIR_RE.search(_attr(element, "visible-bounds"))
    if visible_match:
        x1, y1, x2, y2 = (int(part) for part in visible_match.groups())
        if x2 <= x1 or y2 <= y1:
            return True
    bounds = _parse_bounds(_attr(element, "bounds"))
    if bounds is None:
        return True
    x1, y1, x2, y2 = bounds
    if x2 <= x1 or y2 <= y1:
        return True
    if screen is not None:
        width, height = screen
        if x2 <= 0 or y2 <= 0 or x1 >= width or y1 >= height:
            return True
    return False


def _build_drafts(
    element: ET.Element,
    screen: tuple[int, int] | None,
    stats: dict[str, int],
) -> list[_Draft]:
    """Рекурсивно строит полезное поддерево, отбрасывая мусор целиком."""
    drafts: list[_Draft] = []
    for child in list(element):
        tag = child.tag
        if tag != "node":
            drafts.extend(_build_drafts(child, screen, stats))
            continue
        if _is_invisible(child, screen):
            stats["dropped_invisible"] += 1
            continue
        draft = _draft_from(child)
        draft.children = _build_drafts(child, screen, stats)

        if draft.own_useful:
            # Кликабельный контейнер с единственным текстовым потомком схлопываем:
            # тап по родитку = тап по потомку, один ряд списка = одна строка.
            tappable = draft.clickable or draft.long_clickable or draft.checkable or draft.interactive_class
            if (
                tappable
                and not draft.interactive_class
                and len(draft.children) == 1
                and not draft.text
                and not draft.content_desc
            ):
                child_draft = draft.children[0]
                if not child_draft.children:
                    merged = _Draft(
                        cls=child_draft.cls,
                        short=child_draft.short,
                        text=child_draft.text,
                        content_desc=child_draft.content_desc,
                        resource_id=draft.resource_id or child_draft.resource_id,
                        package=child_draft.package,
                        bounds=draft.bounds or child_draft.bounds,
                        clickable=draft.clickable or child_draft.clickable,
                        long_clickable=draft.long_clickable or child_draft.long_clickable,
                        scrollable=draft.scrollable,
                        checkable=draft.checkable,
                        selected=draft.selected or child_draft.selected,
                        password=child_draft.password,
                        own_useful=True,
                        interactive_class=child_draft.interactive_class,
                    )
                    drafts.append(merged)
                    continue
            drafts.append(draft)
            continue

        if draft.children:
            # Контейнер бесполезен сам по себе, но полезны его потомки:
            # обёртка исчезает, полезные потомки всплывают вверх (скроллируемую
            # обёртку оставляем — по ней удобно делать swipe).
            if draft.scrollable and draft.cls in CONTAINER_CLASSES:
                drafts.append(draft)
            else:
                drafts.extend(draft.children)
        elif draft.cls in CONTAINER_CLASSES:
            stats["dropped_container"] += 1
        else:
            stats["dropped_decorative"] += 1
    return drafts


def _descendant_label(draft: _Draft) -> str | None:
    """Первая содержательная подпись среди потомков — для тапа по строке списка."""
    for child in draft.children:
        if child.password:
            continue
        label = child.content_desc or child.text
        if label:
            return label
        nested = _descendant_label(child)
        if nested:
            return nested
    return None


def _filter_interactive(drafts: list[_Draft]) -> list[_Draft]:
    """Оставляет только интерактивные элементы.

    Интерактивные потомки сохраняются (иначе список из кликабельных строк
    схлопнулся бы в один скроллируемый контейнер), а текстовая подпись строки
    поднимается на кликабельного предка, чтобы LLM понял, что это за строка.
    """
    kept: list[_Draft] = []
    for draft in drafts:
        children = _filter_interactive(draft.children)
        target = draft.clickable or draft.long_clickable or draft.checkable or draft.interactive_class
        if not (target or draft.scrollable):
            kept.extend(children)
            continue
        if target and not draft.text and not draft.content_desc:
            draft.text = _descendant_label(draft)
        draft.children = children
        kept.append(draft)
    return kept


def _flatten(drafts: list[_Draft], depth: int, out: list[_Draft], depths: dict[int, int]) -> None:
    for draft in drafts:
        marker = id(draft)
        depths[marker] = depth
        out.append(draft)
        if draft.children:
            _flatten(draft.children, depth + 1, out, depths)


def _center(bounds: tuple[int, int, int, int]) -> tuple[int, int]:
    x1, y1, x2, y2 = bounds
    return (x1 + x2) // 2, (y1 + y2) // 2


def _clip(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    cleaned = " ".join(value.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def _render_line(node: UiNode) -> str:
    parts = [f"#{node.index}", f"[{node.short}]"]
    if node.text:
        parts.append(f'"{node.text}"')
    if node.content_desc:
        parts.append(f'desc="{node.content_desc}"')
    if node.resource_id:
        parts.append(f"id={node.resource_id}")
    if node.password:
        parts.append("password")
    parts.append(f"center=({node.cx},{node.cy})")
    x1, y1, x2, y2 = node.bounds
    parts.append(f"bounds=[{x1},{y1}][{x2},{y2}]")
    flags: list[str] = []
    if node.clickable:
        flags.append("clickable")
    if node.long_clickable:
        flags.append("long-clickable")
    if node.scrollable:
        flags.append("scrollable")
    if node.checkable:
        flags.append("checkable")
    if node.selected:
        flags.append("selected")
    if flags:
        parts.append(" ".join(flags))
    return " ".join(parts)


def prune_dump(
    raw: str,
    *,
    only_interactive: bool = False,
    max_nodes: int = 120,
    generation: int = 1,
    screen: tuple[int, int] | None = None,
    rotation: int = 0,
    device_id: str | None = None,
) -> PrunedUi:
    """Сжимает сырой XML дампа в компактный текст для LLM.

    Args:
        raw: сырой вывод ``uiautomator dump`` (можно со служебным хвостом).
        only_interactive: оставить только кликабельные/скроллируемые/поля ввода.
        max_nodes: максимум элементов в выдаче (защита от гигантских экранов).
        generation: номер поколения кэша для отображения.
        screen: ``(width, height)`` экрана в текущей ориентации — для отсечения офкран-узлов.
        rotation: ориентация экрана (0/1/2/3); если не передана — берётся из атрибута ``rotation`` дампа.
        device_id: только для заголовка строки.
    """
    root = parse_dump(raw)
    rotation = rotation or int(root.get("rotation") or 0)
    raw_bytes = len(raw.encode("utf-8", "ignore"))
    stats = {"dropped_container": 0, "dropped_decorative": 0, "dropped_invisible": 0}
    total_nodes = raw.count("<node")

    drafts = _build_drafts(root, screen, stats)
    if only_interactive:
        drafts = _filter_interactive(drafts)

    flat: list[_Draft] = []
    depths: dict[int, int] = {}
    _flatten(drafts, 1, flat, depths)

    nodes: list[UiNode] = []
    for index, draft in enumerate(flat, start=1):
        bounds = draft.bounds or (0, 0, 0, 0)
        cx, cy = _center(bounds)
        nodes.append(
            UiNode(
                index=index,
                cx=cx,
                cy=cy,
                bounds=bounds,
                cls=draft.cls or "unknown",
                short=draft.short,
                depth=depths.get(id(draft), 1),
                clickable=draft.clickable,
                long_clickable=draft.long_clickable,
                scrollable=draft.scrollable,
                checkable=draft.checkable,
                selected=draft.selected,
                password=draft.password,
                text=_clip(draft.text, MAX_TEXT_LEN),
                content_desc=_clip(draft.content_desc, MAX_DESC_LEN),
                resource_id=_clip(draft.resource_id, MAX_ID_LEN),
                package=draft.package,
            )
        )

    truncated = len(nodes) > max_nodes
    shown = nodes[:max_nodes]

    header = "# tap_element(device_id, index) — по номеру #N"
    if only_interactive:
        header = "# только интерактивные элементы; tap_element(device_id, index) по #N"
    lines: list[str] = [header]
    if device_id:
        lines.append(f"# device {device_id}")
    if screen:
        turned = f" rotation {rotation * 90}°" if rotation else ""
        lines.append(f"# screen {screen[0]}x{screen[1]}{turned}")
    lines.extend(_render_line(node) for node in shown)

    kept = len(shown)
    dropped = max(total_nodes - kept, 0)
    footer_stats = (
        f"# kept {kept} / raw nodes {total_nodes} | "
        f"удалено: {stats['dropped_container']} контейнеров, "
        f"{stats['dropped_decorative']} декоративных, {stats['dropped_invisible']} невидимых"
    )
    if truncated:
        footer_stats += f" | ПОКАЗАНО ПЕРВЫХ {max_nodes}: слишком большое дерево, используйте скролл/поиск"

    # Статистика «сырые байты → байты ответа» входит в сам ответ, поэтому её собственную
    # длину учитываем итерацией (обычно сходится за 2 прохода).
    stats_line = ""
    for _ in range(4):
        provisional = "\n".join([*lines, footer_stats, stats_line])
        size = len(provisional.encode("utf-8"))
        percent = 0.0 if raw_bytes == 0 else max(0.0, round((1 - size / raw_bytes) * 100, 1))
        candidate = f"# размер: raw {raw_bytes} B → {size} B (-{percent}%)"
        if candidate == stats_line:
            break
        stats_line = candidate

    # pruned_bytes = фактический размер ответа LLM (служебные строки + статистика).
    text = "\n".join([*lines, footer_stats, stats_line])
    pruned_bytes = len(text.encode("utf-8"))
    reduction = 0.0 if raw_bytes == 0 else round((1 - pruned_bytes / raw_bytes) * 100, 1)

    return PrunedUi(
        nodes=shown,
        text=text,
        raw_bytes=raw_bytes,
        pruned_bytes=pruned_bytes,
        reduction_percent=max(0.0, reduction),
        kept=kept,
        dropped=dropped,
        dropped_containers=stats["dropped_container"],
        dropped_decorative=stats["dropped_decorative"],
        dropped_invisible=stats["dropped_invisible"],
        generation=generation,
        truncated=truncated,
        interactive_only=only_interactive,
    )


def node_label(node: UiNode) -> str:
    """Человекочитаемая подпись узла: текст, иначе content-desc, иначе имя resource-id."""
    for value in (node.text, node.content_desc):
        if value:
            return value
    if node.resource_id:
        return node.resource_id.rsplit("/", 1)[-1]
    return node.short


def find_nodes(nodes: Iterable[UiNode], query: str) -> list[UiNode]:
    """Узлы, в которых ``query`` встречается в тексте, content-desc или resource-id.

    Порядок «как его хочет агент»: сначала кликабельные узлы, затем точное совпадение,
    затем более короткая подпись (она ближе к самому элементу, чем длинный заголовок
    родителя), затем номер в дереве. Регистр не важен; ``query`` находится и внутри
    ``resource-id`` (например ``item_1`` для ``com.example.app:id/item_1``).
    """
    needle = (query or "").strip().casefold()
    if not needle:
        return []

    ranked: list[tuple[bool, bool, int, int, UiNode]] = []
    for node in nodes:
        haystacks = [
            value.casefold() for value in (node.text, node.content_desc, node.resource_id) if value
        ]
        if not any(needle in value for value in haystacks):
            continue
        exact = any(value == needle for value in haystacks)
        ranked.append((not node.clickable, not exact, len(node_label(node)), node.index, node))

    ranked.sort(key=lambda item: item[:4])
    return [item[4] for item in ranked]
